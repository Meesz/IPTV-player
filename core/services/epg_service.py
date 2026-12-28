import logging
from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import UTC, datetime
from pathlib import Path

from core import limits
from core.bounded_download import download, temporary_download
from core.errors import NetworkError, ParsingError, RepositoryError, ValidationError
from core.models import EPGChannel, ParseWarning, Program, normalize_guide_id
from core.redaction import redact_text, redact_url
from infra.db.epg_repository import EPGRepository
from infra.parsers.epg_parser import EPGParser

logger = logging.getLogger(__name__)

# How the "last_epg_loaded_at" setting is written.
LOADED_AT_FORMAT = "%Y-%m-%d %H:%M"


class EPGService:
    def __init__(self, repository: EPGRepository):
        self.repository = repository
        self._channels: dict[str, EPGChannel] = {}
        self._last_warnings: list[ParseWarning] = []

    def load_epg_from_path(
        self,
        path: str,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> None:
        self._load(path, path, progress_callback=progress_callback, cancel_callback=cancel_callback)

    def _load(
        self,
        path: str,
        source: str,
        *,
        progress_callback: Callable[[str], None] | None,
        cancel_callback: Callable[[], bool] | None,
        owner: str = "",
    ) -> None:
        """Load the file at ``path``; messages call it ``source`` (never a temporary path).

        ``owner`` is the identity of the source offering the guide, "" for one the user chose.
        """
        path_obj = Path(path)
        if not path_obj.exists():
            raise FileNotFoundError(f"EPG file not found: {path}")
        self._last_warnings = []
        self._ensure_not_cancelled(cancel_callback)
        parsed_channels: dict[str, EPGChannel]
        warnings: list[ParseWarning]
        try:
            self._emit_progress(progress_callback, "Parsing EPG data")
            parsed_channels, warnings = EPGParser.parse_with_warnings(str(path_obj), cancel_callback=cancel_callback)
        except (CancelledError, ParsingError):
            raise
        except ValueError as exc:
            logger.error("Failed to load EPG file %s: %s", source, exc)
            raise ParsingError(f"Failed to parse EPG file {source}: {exc}") from exc
        except Exception as exc:
            logger.error("Unexpected EPG parser failure for %s: %s", source, exc)
            raise

        try:
            self._ensure_not_cancelled(cancel_callback)
            self._emit_progress(progress_callback, "Saving EPG cache")
            self.repository.save_all(
                {key: epg.programs for key, epg in parsed_channels.items()},
                cancel_callback=cancel_callback,
                # Saved with the guide, so a cancel that comes too late cannot mislabel it.
                settings={
                    "last_epg_xtream_identity": owner,
                    "last_epg_loaded_at": datetime.now().strftime(LOADED_AT_FORMAT),
                },
            )
        except RepositoryError:
            logger.error("Failed to persist EPG data for %s", source)
            raise
        if cancel_callback is not None and cancel_callback():
            self._channels = {}  # the cache was replaced all the same, so read the guide from there
            raise CancelledError("EPG load cancelled")
        self._channels = parsed_channels
        self._last_warnings = warnings

    def load_epg_from_url(
        self,
        url: str,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
        source_identity: str | None = None,
    ) -> None:
        """``source_identity`` is set for a guide that source offers, unset for one the user typed."""
        try:
            self._ensure_not_cancelled(cancel_callback)
            self._emit_progress(progress_callback, "Downloading EPG")
            # The parser detects gzip from the content, so the suffix does not matter.
            with temporary_download(".xml") as tmp_path:
                download(
                    url,
                    what="guide",
                    max_bytes=limits.MAX_EPG_DOWNLOAD_BYTES,
                    deadline_seconds=limits.EPG_DOWNLOAD_DEADLINE_SECONDS,
                    path=tmp_path,
                    cancel_callback=cancel_callback,
                    source_identity=source_identity,
                )
                self._load(
                    str(tmp_path),
                    redact_url(url),
                    progress_callback=progress_callback,
                    cancel_callback=cancel_callback,
                    owner=source_identity or "",
                )
        except (CancelledError, NetworkError, ParsingError, ValidationError):
            raise
        except Exception as exc:
            logger.error("Unexpected EPG URL load failure (%s): %s", redact_url(url), redact_text(str(exc)))
            raise

    def clear_epg(self) -> None:
        self._channels = {}
        self._last_warnings = []
        self.repository.clear()

    def get_program_for_channel(self, channel_id: str, current_time=None) -> Program | None:
        current_time = self._normalize_time(current_time)
        loaded = self._channels.get(normalize_guide_id(channel_id))
        if loaded is not None:
            return loaded.get_current_program(current_time)
        return self.repository.get_current_program(channel_id, current_time=current_time)

    def get_upcoming_programs(
        self,
        channel_id: str,
        limit: int = 5,
        current_time=None,
    ) -> list[Program]:
        current_time = self._normalize_time(current_time)
        loaded = self._channels.get(normalize_guide_id(channel_id))
        if loaded is not None:
            return loaded.get_upcoming_programs(
                current_time=current_time,
                limit=limit,
            )
        return self.repository.get_upcoming_programs(
            channel_id,
            limit,
            current_time=current_time,
        )

    def has_guide(self) -> bool:
        """Whether a guide is loaded now or cached from an earlier session."""
        return bool(self._channels) or self.repository.has_programs()

    @property
    def loaded_channels(self) -> list[str]:
        return sorted(self._channels.keys())

    @property
    def last_warnings(self) -> list[ParseWarning]:
        return list(self._last_warnings)

    @staticmethod
    def _emit_progress(
        callback: Callable[[str], None] | None,
        message: str,
    ) -> None:
        if callback is not None:
            callback(message)

    @staticmethod
    def _normalize_time(current_time: datetime | None) -> datetime:
        if current_time is None:
            return datetime.now(UTC)
        if current_time.tzinfo is None:
            return current_time.replace(tzinfo=UTC)
        return current_time.astimezone(UTC)

    @staticmethod
    def _ensure_not_cancelled(callback: Callable[[], bool] | None) -> None:
        if callback is not None and callback():
            raise CancelledError("EPG load cancelled")
