import gc
import gzip
import logging
import os
import re
import xml.etree.ElementTree as ET
import zlib
from bisect import bisect_right
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from xml.parsers import expat

from core import limits
from core.models import EPGChannel, ParseWarning, Program, normalize_guide_id

logger = logging.getLogger(__name__)

# expat 2.4.1 added the input-amplification limits that reject entity-expansion bombs
# (billion laughs, quadratic blowup); ElementTree never fetches external entities. Those
# two together are why the EPG parser does not need defusedxml, so refuse older expat.
_MIN_EXPAT_VERSION = (2, 4, 1)
_CANCEL_CHECK_PROGRAMMES = 2000
# Length of a programme without a stop time that has no later programme to end at.
_DEFAULT_DURATION = timedelta(hours=1)
_LEADING_BYTES = b"\xef\xbb\xbf \t\r\n"
_HTML_STARTS = (b"<!doctype html", b"<html")
_WEB_PAGE_MESSAGE = (
    "This is a web page, not an XMLTV guide. Check the guide address and that the account is still active."
)


class _DamagedGuide(ValueError):
    """The XML or compressed stream broke off; programmes read before that point are good."""


class _PastRange(ValueError):
    """A date beyond the supported range; as a stop time it means "no end"."""


class _XmlStream:
    """Skips whitespace and BOMs ahead of the XML declaration and rejects HTML pages."""

    def __init__(self, stream):
        self._stream = stream
        self._started = False

    def read(self, size: int = -1) -> bytes:
        if self._started:
            return self._stream.read(size)
        self._started = True
        head = b""
        while len(head) < len(_HTML_STARTS[0]):
            data = self._stream.read(size)
            if not data:
                break
            head = (head + data).lstrip(_LEADING_BYTES)
        if head[:32].lower().startswith(_HTML_STARTS):
            raise ValueError(_WEB_PAGE_MESSAGE)
        return head


class _LimitedReader:
    """File-like wrapper that refuses to yield more than ``limit`` decompressed bytes."""

    def __init__(self, stream, limit: int):
        self._stream = stream
        self._limit = limit
        self._count = 0

    def read(self, size: int = -1) -> bytes:
        # Never request more than one byte past the limit so a bomb cannot inflate in memory.
        remaining = self._limit - self._count + 1
        size = remaining if size is None or size < 0 else min(size, remaining)
        data = self._stream.read(size)
        self._count += len(data)
        if self._count > self._limit:
            raise ValueError(f"Decompressed EPG data exceeds the {self._limit} byte limit")
        return data


_DATE_14_RE = re.compile(r"^(\d{14})(?:\s*([+-]\d{4}|[+-]\d{2}:\d{2}|Z))?")
_DATE_12_RE = re.compile(r"^(\d{12})(?:\s*([+-]\d{4}|[+-]\d{2}:\d{2}|Z))?")
# Keyed by the offset in minutes, which is bounded (only valid |offset| < 24h are stored).
_TZ_CACHE: dict[int, timezone] = {}
_LAST_MOMENT = datetime(9998, 12, 31, 23, 59, 59, tzinfo=UTC)


class EPGParser:
    """Parser for XMLTV EPG payloads."""

    @staticmethod
    def parse_date(date_str: str) -> datetime:
        if not date_str:
            raise ValueError("Empty date")
        normalized = date_str.strip()
        match = _DATE_14_RE.match(normalized)
        if not match:
            match = _DATE_12_RE.match(normalized)
            if not match:
                raise ValueError(f"Unsupported date format: {date_str[:40]}")

        base = match.group(1)
        tz = match.group(2)
        dt = EPGParser._naive_datetime(base)
        # Near year 1 or 9999 an offset or a local-time conversion overflows.
        if not 1900 <= dt.year < 9999:
            error = _PastRange if dt.year >= 9999 else ValueError
            raise error(f"Date out of range: {base}")

        if not tz or tz == "Z":
            return dt.replace(tzinfo=UTC)

        normalized_tz = tz.replace(":", "")
        sign = 1 if normalized_tz.startswith("+") else -1
        offset = sign * (int(normalized_tz[1:3]) * 60 + int(normalized_tz[3:5]))
        tzinfo = _TZ_CACHE.get(offset)
        if tzinfo is None:
            tzinfo = timezone(timedelta(minutes=offset))  # raises ValueError for |offset| >= 24h
            _TZ_CACHE[offset] = tzinfo
        return dt.replace(tzinfo=tzinfo).astimezone(UTC)

    @staticmethod
    def _parse_stop(stop: str) -> datetime:
        try:
            return EPGParser.parse_date(stop)
        except _PastRange:
            return _LAST_MOMENT  # guides write a year 9999 stop for "no end"

    @staticmethod
    def _naive_datetime(base: str) -> datetime:
        """Build the naive datetime for a 12/14 digit string.

        Plain ASCII digits with in-range fields take a fast path. Anything else
        (non-ASCII digits, out-of-range fields) is delegated to ``strptime`` so the
        accepted inputs and the raised ``ValueError`` messages stay unchanged.
        """
        if base.isascii():
            try:
                return datetime(
                    int(base[0:4]),
                    int(base[4:6]),
                    int(base[6:8]),
                    int(base[8:10]),
                    int(base[10:12]),
                    int(base[12:14]) if len(base) == 14 else 0,
                )
            except ValueError:
                pass
        return datetime.strptime(base, "%Y%m%d%H%M") if len(base) == 12 else datetime.strptime(base, "%Y%m%d%H%M%S")

    @staticmethod
    def parse(file_path: str, *, cancel_callback: Callable[[], bool] | None = None) -> dict[str, EPGChannel]:
        parsed, _warnings = EPGParser.parse_with_warnings(file_path, cancel_callback=cancel_callback)
        return parsed

    @staticmethod
    def parse_with_warnings(
        file_path: str,
        *,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, EPGChannel], list[ParseWarning]]:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"EPG file not found: {file_path}")

        if os.path.getsize(file_path) == 0:
            raise ValueError("EPG file is empty")

        # The parse allocates millions of long-lived objects and no cycles; generational GC
        # passes over them are pure overhead. Restore the caller's GC state afterwards.
        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            return EPGParser._parse_stream(file_path, cancel_callback)
        finally:
            if gc_was_enabled:
                gc.enable()

    @staticmethod
    def _parse_stream(
        file_path: str,
        cancel_callback: Callable[[], bool] | None,
    ) -> tuple[dict[str, EPGChannel], list[ParseWarning]]:
        epg_data: dict[str, EPGChannel] = {}
        seen: dict[tuple[str, int], int] = {}
        duplicates = 0
        without_channel = 0
        invalid_dates = 0
        first_invalid = ("", "")
        without_stop: dict[str, list[Program]] = {}
        damage: _DamagedGuide | None = None
        try:
            for index, program in enumerate(EPGParser._iter_programmes(file_path)):
                if cancel_callback is not None and index % _CANCEL_CHECK_PROGRAMMES == 0 and cancel_callback():
                    raise CancelledError("EPG parsing cancelled")
                channel_id = normalize_guide_id(program.get("channel", ""))
                if not channel_id:
                    without_channel += 1
                    continue

                try:
                    start_time = EPGParser.parse_date(program.get("start", ""))
                    stop = program.get("stop", "").strip()
                    end_time = EPGParser._parse_stop(stop) if stop else start_time + _DEFAULT_DURATION
                except (ValueError, OverflowError) as exc:
                    if not invalid_dates:
                        first_invalid = (channel_id[:80], str(exc)[:120])
                    invalid_dates += 1
                    continue

                program_model = Program(
                    title=EPGParser._child_text(program, "title") or "No Title",
                    start_time=start_time,
                    end_time=end_time,
                    description=EPGParser._child_text(program, "desc"),
                    category=EPGParser._child_text(program, "category"),
                )
                if not stop:
                    without_stop.setdefault(channel_id, []).append(program_model)

                channel = epg_data.setdefault(channel_id, EPGChannel(channel_id=channel_id))
                # Same key granularity as the DB (channel, whole-second UTC start):
                # a later duplicate replaces the earlier one in place.
                key = (channel_id, int(start_time.timestamp()))
                existing_index = seen.get(key)
                if existing_index is None:
                    seen[key] = len(channel.programs)
                    channel.programs.append(program_model)
                else:
                    channel.programs[existing_index] = program_model
                    duplicates += 1
        except _DamagedGuide as exc:
            if not epg_data:
                raise
            damage = exc

        if not epg_data:
            raise ValueError("No programs found in EPG file")

        EPGParser._infer_stops(epg_data, without_stop)
        total = sum(len(channel.programs) for channel in epg_data.values())
        if without_channel:
            logger.warning("Skipped %s programme(s) without a channel", without_channel)
        if without_stop:
            logger.info("Inferred the end of %s programme(s) without a stop time", sum(map(len, without_stop.values())))
        warnings = EPGParser._summarize(total, damage, invalid_dates, first_invalid, duplicates)
        logger.info("EPG loaded: %s channels, %s programs", len(epg_data), total)
        return epg_data, warnings

    @staticmethod
    def _summarize(
        total: int,
        damage: _DamagedGuide | None,
        invalid_dates: int,
        first_invalid: tuple[str, str],
        duplicates: int,
    ) -> list[ParseWarning]:
        """One stored warning (and at most one log line) per kind of problem."""
        warnings: list[ParseWarning] = []
        if damage is not None:
            logger.warning("EPG is damaged after %s programmes: %s", total, damage)
            warnings.append(
                ParseWarning(
                    code="damaged_guide",
                    message=f"The guide is damaged after {total} programmes; the rest was skipped",
                    context=str(damage),
                )
            )
        if invalid_dates:
            channel_id, reason = first_invalid
            logger.warning(
                "Skipped %s programme(s) with an invalid date (first: %s: %s)", invalid_dates, channel_id, reason
            )
            warnings.append(
                ParseWarning(
                    code="invalid_program_date",
                    message=f"Skipped {invalid_dates} programme(s) with an invalid date",
                    context=f"first on channel '{channel_id}': {reason}",
                )
            )
        if duplicates:
            warnings.append(
                ParseWarning(
                    code="duplicate_programme",
                    message=f"Replaced {duplicates} duplicate programme(s) sharing channel and start time",
                    context=f"{duplicates} duplicate(s)",
                )
            )
        return warnings

    @staticmethod
    def _infer_stops(epg_data: dict[str, EPGChannel], without_stop: dict[str, list[Program]]) -> None:
        """End each programme lacking a stop time where the channel's next one starts."""
        for channel_id, programs in without_stop.items():
            starts = sorted(program.start_time for program in epg_data[channel_id].programs)
            for program in programs:
                following = bisect_right(starts, program.start_time)
                if following < len(starts):
                    program.end_time = starts[following]

    @staticmethod
    def _iter_programmes(file_path: str) -> Iterator[ET.Element]:
        """Stream ``<programme>`` elements in document order.

        Raises for a non-``tv`` root before yielding anything. Each element is cleared and
        detached once the consumer asks for the next one, so memory stays flat. Malformed
        XML is only detected when the stream reaches it, so yielded data is provisional
        until the generator is exhausted.
        """
        if expat.version_info < _MIN_EXPAT_VERSION:
            found = ".".join(map(str, expat.version_info))
            raise ValueError(
                f"EPG parsing requires expat 2.4.1 or newer (found {found}); "
                "older expat cannot reject XML entity-expansion attacks"
            )
        with open(file_path, "rb") as stream:
            signature = stream.read(2)
            stream.seek(0)

            try:
                if signature == b"\x1f\x8b":
                    with gzip.GzipFile(fileobj=stream) as gz_stream:
                        limited = _LimitedReader(gz_stream, limits.MAX_EPG_DECOMPRESSED_BYTES)
                        yield from EPGParser._iter_events(_XmlStream(limited))
                else:
                    yield from EPGParser._iter_events(_XmlStream(stream))
            except ET.ParseError as exc:
                line, column = exc.position
                raise _DamagedGuide(f"Malformed XML in EPG file (line {line}, column {column}): {exc}") from exc
            except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
                raise _DamagedGuide(f"The compressed guide is damaged or incomplete: {exc}") from exc

    @staticmethod
    def _iter_events(source: Any) -> Iterator[ET.Element]:
        local_names: dict[str, str] = {}
        root: ET.Element | None = None
        for event, elem in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                if root is None:
                    # The first start event is the document root.
                    root = elem
                    if EPGParser._local_name(elem.tag).lower() == "html":
                        raise ValueError(_WEB_PAGE_MESSAGE)
                    if EPGParser._local_name(elem.tag) != "tv":
                        raise ValueError("Invalid XMLTV format: missing root 'tv'")
                continue
            tag = elem.tag
            name = local_names.get(tag)
            if name is None:
                name = local_names[tag] = EPGParser._local_name(tag)
            if name == "programme":
                yield elem
                elem.clear()
                # Drop processed siblings (programmes, unread channels, closed wrappers) from
                # the root. Open wrappers stay reachable through the parser's own stack, so
                # later children are still attached to them and parsed.
                if root is not None:  # always true: the first start event set it
                    del root[:]

    @staticmethod
    def _local_name(tag: str) -> str:
        return tag.rsplit("}", maxsplit=1)[-1]

    @staticmethod
    def _child_text(node: ET.Element, child_name: str) -> str:
        """The first non-empty text among the children with this name."""
        for child in node:
            if EPGParser._local_name(child.tag) == child_name:
                text = (child.text or "").strip()
                if text:
                    return text
        return ""
