import hashlib
import logging
import os
import re
from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
from urllib.parse import unquote, urljoin

from core.errors import ParsingError
from core.models import Channel, ParseWarning, Playlist

logger = logging.getLogger(__name__)


_EXTINF_RE = re.compile(
    # Duration is any number per the M3U spec (e.g. -1 for live, 0, or a real
    # length). Only the duration field is validated here; channels with a
    # non "-1" duration must not be dropped as malformed. The remainder (the
    # attributes plus the title) is split later, quote-aware, so a comma inside
    # a quoted attribute value does not get mistaken for the title separator.
    r"#EXTINF:\s*(?P<duration>-?\d+(?:\.\d+)?)(?P<rest>.*)$",
    re.IGNORECASE,
)
# Values may be double-quoted, single-quoted, or bare (e.g. ``tvg-id=foo``, ``group-title=Kid's``).
# A key is only tried where its run of word characters starts, so a long run is scanned once.
_ATTRIBUTE_RE = re.compile(r'(?<![\w-])-*(\w[\w-]*)=(?:"([^"]*)"|\'([^\']*)\'|([^\s,"\'][^\s,"]*))')
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
# Only HLS playlists carry these; they describe one stream, not a channel list.
_HLS_TAGS = ("#EXT-X-TARGETDURATION", "#EXT-X-STREAM-INF")
# A "|..." suffix is only treated as playback options when it names one of these.
_SUFFIX_HEADERS = frozenset({"user-agent", "referer", "referrer"})
_CANCEL_CHECK_LINES = 2000


class M3UParser:
    """Parser for M3U/M3U8 playlists."""

    @staticmethod
    def parse(
        file_path: str | Path,
        *,
        source_url: str = "",
        base_url: str = "",
        source_name: str = "",
        cancel_callback: Callable[[], bool] | None = None,
    ) -> Playlist:
        """Parse the playlist file at ``file_path``.

        For a downloaded playlist pass ``source_url`` (what the user added) and
        ``base_url`` (where it was served from, for relative stream URLs).
        ``source_name`` names the single channel of an HLS source.
        """
        file_path = Path(file_path)
        if not file_path.exists():
            raise FileNotFoundError(f"M3U file not found: {file_path}")

        if not file_path.is_file():
            raise ParsingError(f"Playlist path is not a file: {file_path}")

        try:
            payload = file_path.read_bytes()
            file_path_hash = hashlib.md5(payload).hexdigest()
        except OSError as exc:
            raise ParsingError(f"Could not read playlist file: {file_path}") from exc

        lines = M3UParser._decode_lines(payload, file_path)
        warnings: list[ParseWarning] = []
        playlist = Playlist(source_path=str(file_path), source_hash=file_path_hash)
        start = M3UParser._read_header(lines, playlist, warnings)

        directory = str(file_path.absolute().parent)

        def resolve(url: str) -> str:
            if _SCHEME_RE.match(url):
                return url
            if base_url:
                return urljoin(base_url, url)
            return os.path.normpath(os.path.join(directory, url))

        if M3UParser._read_entries(lines, start, playlist, warnings, resolve, cancel_callback):
            source = source_url or str(file_path.absolute())
            playlist = Playlist(source_path=str(file_path), source_hash=file_path_hash)
            playlist.add_channel(Channel(name=source_name or file_path.stem, url=source, group="Uncategorized"))
            return playlist

        if not playlist.channels:
            raise ParsingError("Playlist contains no channels")

        if warnings:
            logger.warning(
                "M3U parse warnings in %s: %s",
                file_path,
                [warning.message for warning in warnings[:5]],
            )
        playlist.parse_warnings = warnings

        return playlist

    @staticmethod
    def _decode_lines(content: bytes, source: Path) -> list[str]:
        """Decode into lines, split on CR/LF only (not on U+2028 or NEL inside a name)."""
        # UTF-16 is only trusted with a BOM: BOM-less single-byte text of even
        # length would otherwise decode as garbage CJK instead of falling back.
        try:
            if content.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = content.decode("utf-16")
            else:
                text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            if content.startswith((b"\xff\xfe", b"\xfe\xff")):
                raise ParsingError(f"Could not decode UTF-16 playlist: {source}") from exc
            return M3UParser._decode_mixed_lines(content.removeprefix(b"\xef\xbb\xbf").splitlines())
        return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    @staticmethod
    def _decode_mixed_lines(raw_lines: list[bytes]) -> list[str]:
        """Decode line by line so one bad byte cannot garble the other lines."""
        lines: list[str | None] = []
        non_ascii = invalid = 0
        for raw in raw_lines:
            non_ascii += not raw.isascii()
            try:
                lines.append(raw.decode("utf-8"))
            except UnicodeDecodeError:
                invalid += 1
                lines.append(None)
        # Mostly invalid means a single-byte file whose few "valid" lines are coincidences.
        legacy_file = invalid * 2 > non_ascii
        return [
            M3UParser._decode_legacy(raw) if legacy_file or line is None else line
            for raw, line in zip(raw_lines, lines, strict=True)
        ]

    @staticmethod
    def _decode_legacy(raw: bytes) -> str:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    @staticmethod
    def _read_header(lines: list[str], playlist: Playlist, warnings: list[ParseWarning]) -> int:
        """Return the index of the first line after the header, storing the guide URL it names."""
        for index, line in enumerate(lines):
            value = line.strip()
            if not value:
                continue
            if value.startswith("#EXTM3U"):
                attrs = M3UParser._parse_attributes(value)
                candidates = f"{attrs.get('url-tvg', '')},{attrs.get('x-tvg-url', '')}".split(",")
                playlist.epg_url = next(
                    (url.strip() for url in candidates if url.strip().lower().startswith(("http://", "https://"))), ""
                )
                return index + 1
            break

        if not any(line.lstrip().startswith("#EXTINF") for line in lines):
            raise ParsingError("Missing #EXTM3U header")
        warnings.append(
            ParseWarning(
                code="missing_header",
                message="The playlist has no #EXTM3U header but was still read. Check the source if channels are missing.",
            )
        )
        return 0

    @staticmethod
    def _read_entries(
        lines: list[str],
        start: int,
        playlist: Playlist,
        warnings: list[ParseWarning],
        resolve: Callable[[str], str],
        cancel_callback: Callable[[], bool] | None,
    ) -> bool:
        """Add the channels to ``playlist``; return True if this is an HLS stream instead."""
        entry: dict[str, str] | None = None
        # A stray HLS tag in a channel list (concatenated files) must not collapse it into one stream.
        hls_tag = has_attributes = has_absolute_url = False
        for index in range(start, len(lines)):
            if cancel_callback is not None and (index - start) % _CANCEL_CHECK_LINES == 0 and cancel_callback():
                raise CancelledError("Playlist parsing cancelled")
            value = lines[index].strip()
            if not value:
                continue

            if value.startswith("#EXTINF"):
                entry = M3UParser._read_extinf(value, warnings)
                has_attributes = has_attributes or bool(entry and entry["attributes"])
            elif value.startswith("#"):
                if value.startswith(_HLS_TAGS):
                    # HLS has these ahead of its first segment, so after real channels it is noise.
                    hls_tag = hls_tag or not has_absolute_url
                if entry is not None:
                    M3UParser._read_directive(value, entry)
            elif entry is None:
                warnings.append(
                    ParseWarning(
                        code="orphan_stream_url",
                        message="Skipped stream URL without a matching EXTINF record",
                        # The line number only: stream URLs can carry passwords.
                        context=f"line {index + 1}",
                    )
                )
            else:
                M3UParser._add_channel(playlist, entry, value, resolve, warnings)
                has_absolute_url = has_absolute_url or bool(_SCHEME_RE.match(value))
                entry = None
        return hls_tag and not has_attributes

    @staticmethod
    def _read_extinf(value: str, warnings: list[ParseWarning]) -> dict[str, str] | None:
        match = _EXTINF_RE.match(value)
        attrs_blob, raw_name = M3UParser._split_extinf_tail(match.group("rest")) if match else ("", None)
        if raw_name is None:
            warnings.append(
                ParseWarning(code="invalid_extinf", message="Skipped malformed EXTINF entry", context=value[:80])
            )
            return None

        attrs = M3UParser._parse_attributes(attrs_blob)
        return {
            "name": raw_name.strip() or attrs.get("tvg-name") or "Unknown Channel",
            "group": attrs.get("group-title", ""),
            "logo": attrs.get("tvg-logo", ""),
            "epg_id": attrs.get("tvg-id", ""),
            "channel_number": attrs.get("tvg-chno", ""),
            "time_shift": attrs.get("tvg-shift", ""),
            "attributes": "yes" if attrs else "",
        }

    @staticmethod
    def _read_directive(value: str, entry: dict[str, str]) -> None:
        """Apply an ``#EXTGRP`` or ``#EXTVLCOPT`` line to the entry it belongs to."""
        tag, _, rest = value.partition(":")
        if tag == "#EXTGRP":
            entry["group"] = entry["group"] or rest.strip()
        elif tag == "#EXTVLCOPT":
            option, _, setting = rest.partition("=")
            option = option.strip().lower()
            if option in ("http-user-agent", "http-referrer"):
                entry[option] = setting.strip()

    @staticmethod
    def _split_url_options(value: str, entry: dict[str, str]) -> str:
        """Strip a ``url|User-Agent=..&Referer=..`` suffix, storing its headers in ``entry``."""
        url, _, suffix = value.partition("|")
        options = {
            key.strip().lower(): unquote(setting).strip()
            for key, _, setting in (part.partition("=") for part in suffix.split("&"))
        }
        if not options.keys() & _SUFFIX_HEADERS:
            return value
        if user_agent := options.get("user-agent"):
            entry["http-user-agent"] = user_agent
        if referrer := options.get("referer") or options.get("referrer"):
            entry["http-referrer"] = referrer
        return url.strip()

    @staticmethod
    def _add_channel(
        playlist: Playlist,
        entry: dict[str, str],
        value: str,
        resolve: Callable[[str], str],
        warnings: list[ParseWarning],
    ) -> None:
        try:
            url = M3UParser._split_url_options(value, entry) if "|" in value else value
            if not url:
                raise ValueError("the stream URL is empty")
            channel = Channel(
                name=entry["name"],
                url=resolve(url),
                group=entry["group"] or "Uncategorized",
                logo=entry["logo"],
                epg_id=entry["epg_id"],
                http_user_agent=entry.get("http-user-agent", ""),
                http_referrer=entry.get("http-referrer", ""),
            )
            if entry["channel_number"]:
                channel.channel_number = M3UParser._parse_int_field(
                    entry["channel_number"], field_name="tvg-chno", warnings=warnings, context=channel.name[:80]
                )
            if entry["time_shift"]:
                channel.time_shift = M3UParser._parse_int_field(
                    entry["time_shift"], field_name="tvg-shift", warnings=warnings, context=channel.name[:80]
                )
            playlist.add_channel(channel)
        except Exception as exc:
            warnings.append(
                ParseWarning(
                    code="invalid_channel_entry",
                    message=f"Skipped invalid playlist entry: {str(exc)[:200]}",
                    context=entry["name"][:80],
                )
            )

    @staticmethod
    def _split_extinf_tail(rest: str) -> tuple[str, str | None]:
        """Split the EXTINF tail into ``(attributes, title)``.

        The title is separated from the attribute block by the first comma that
        is not inside a quoted attribute value, so commas inside values such as
        ``group-title="News, World"`` do not corrupt the channel name. With
        unbalanced quotes there is no such comma, so the last comma is used.
        Returns ``(rest, None)`` when there is no comma at all (a malformed entry).
        """
        quote: str | None = None
        for index, char in enumerate(rest):
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in ('"', "'"):
                quote = char
            elif char == ",":
                return rest[:index], rest[index + 1 :]
        attrs, comma, title = rest.rpartition(",")
        return (attrs, title) if comma else (rest, None)

    @staticmethod
    def _parse_attributes(raw: str) -> dict[str, str]:
        attributes: dict[str, str] = {}
        for match in _ATTRIBUTE_RE.finditer(raw):
            key = match.group(1).lower()
            value = next((group for group in match.groups()[1:] if group is not None), "")
            attributes[key] = value
        return attributes

    @staticmethod
    def _parse_int_field(
        value: str,
        *,
        field_name: str,
        warnings: list[ParseWarning],
        context: str,
    ) -> int:
        try:
            return int(value)
        except ValueError:
            warnings.append(
                ParseWarning(
                    code="invalid_numeric_attribute",
                    message=f"Ignored invalid {field_name} value",
                    context=f"{context}: {value[:40]}",
                )
            )
            return 0
