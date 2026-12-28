import logging
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import CancelledError
from pathlib import Path

from core import limits
from core.bounded_download import Download, download, is_http_url, temporary_download
from core.errors import NetworkError, ParsingError, RepositoryError, ValidationError
from core.models import (
    ALL_CATEGORIES,
    Channel,
    ChannelQuery,
    ParseWarning,
    Playlist,
    PlaylistReference,
    PlaylistSourceType,
    category_group,
)
from core.redaction import redact_identity, redact_text, redact_url
from infra.db.playlist_repository import PlaylistRepository
from infra.parsers.m3u_parser import M3UParser
from infra.providers.xtream_client import XtreamClient

logger = logging.getLogger(__name__)

# What separates a word from a number ("RTL 4", "RTL-4"). Two numbers stay apart: "2 4" is not "24".
_LETTER_DIGIT_GAP = re.compile(r"(?<=[^\W\d_])[\s._-]+(?=\d)|(?<=\d)[\s._-]+(?=[^\W\d_])")


# Letters NFKD does not take apart, as people type them without that keyboard.
_PLAIN_LETTERS = str.maketrans(
    {
        "ł": "l",
        "ø": "o",
        "đ": "d",
        "ð": "d",
        "ħ": "h",
        "ŧ": "t",
        "ŋ": "n",
        "ı": "i",  # noqa: RUF001  (the dotless i is meant)
        "æ": "ae",
        "œ": "oe",
        "þ": "th",
    }
)
_UNDECOMPOSED = re.compile(f"[{''.join(map(chr, _PLAIN_LETTERS))}]")


def _fold(text: str) -> str:
    """``text`` as search compares it: without accents, case, or a gap between a word and its number."""
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = text.casefold()
    if _UNDECOMPOSED.search(text):
        text = text.translate(_PLAIN_LETTERS)
    return _LETTER_DIGIT_GAP.sub("", text)


def _index_for_search(playlist: Playlist) -> dict[int, str]:
    if not playlist.search_texts:
        groups: dict[str, str] = {}
        for channel in playlist.channels:
            group = groups.get(channel.group)
            if group is None:
                group = groups[channel.group] = _fold(channel.group or "Uncategorized")
            playlist.search_texts[id(channel)] = f"{_fold(channel.name)}\n{group}"
    return playlist.search_texts


class PlaylistService:
    def __init__(
        self,
        repository: PlaylistRepository,
        *,
        xtream_client: XtreamClient | None = None,
    ):
        self.repository = repository
        self.xtream_client = xtream_client or XtreamClient()
        self._current_playlist: Playlist | None = None

    @property
    def current_playlist(self) -> Playlist | None:
        return self._current_playlist

    def load_playlist(
        self,
        source: PlaylistReference | str,
        is_url: bool = False,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
        update_current: bool = True,
    ) -> Playlist:
        reference = self._resolve_reference(source, is_url=is_url)
        normalized = self._normalize_reference(reference)
        logger.info(
            "Loading playlist source type=%s identity=%s",
            normalized.source_type.value,
            redact_identity(normalized.source_identity),
        )

        if normalized.source_type == PlaylistSourceType.FILE:
            self._ensure_file(normalized.path)
            playlist = self._load_from_file(
                normalized,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                update_current=update_current,
            )
        elif normalized.source_type == PlaylistSourceType.URL:
            playlist = self._load_from_url(
                normalized,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                update_current=update_current,
            )
        else:
            playlist = self._load_from_xtream(
                normalized,
                progress_callback=progress_callback,
                cancel_callback=cancel_callback,
                update_current=update_current,
            )

        final_reference = playlist.source_reference or normalized
        playlist.source_reference = final_reference
        playlist.source_path = final_reference.source_identity
        playlist.name = final_reference.display_label()
        self._apply_source_path(playlist)
        _index_for_search(playlist)  # here, off the GUI thread, so the first keystroke is quick
        self._prepare_relink(playlist)
        if update_current:
            self._current_playlist = playlist
        logger.info(
            "Playlist load completed type=%s identity=%s channels=%s",
            final_reference.source_type.value,
            redact_identity(final_reference.source_identity),
            len(playlist.channels),
        )
        return playlist

    def save_playlist_reference(self, reference: PlaylistReference) -> None:
        self.repository.upsert_playlist(self._normalize_reference(reference))

    def remove_playlist_reference(
        self,
        source: PlaylistReference | str,
        is_url: bool | None = None,
    ) -> None:
        """Remove a source together with its favorites and history."""
        reference = self._resolve_reference(source, is_url=is_url)
        self.repository.delete_playlist(self._normalize_reference(reference).source_identity)

    def source_data_counts(
        self,
        source: PlaylistReference | str,
        is_url: bool | None = None,
    ) -> tuple[int, int]:
        """Return ``(favorites, history entries)`` that removing the source would delete."""
        reference = self._resolve_reference(source, is_url=is_url)
        return self.repository.count_source_data(self._normalize_reference(reference).source_identity)

    def rebind_source(self, old: PlaylistReference, new: PlaylistReference) -> None:
        """Keep favorites, history and restart state with a source whose identity or account changed."""
        self.repository.rebind_source(self._normalize_reference(old), self._normalize_reference(new))

    def rebind_loaded_source(self, playlist: Playlist) -> None:
        """After a successful Xtream load, bring saved data up to the address and password that worked."""
        reference = playlist.source_reference
        if reference is not None and reference.source_type == PlaylistSourceType.XTREAM:
            try:
                self.rebind_source(playlist.replaced_reference or reference, reference)
            except RepositoryError:
                self._keep_previous_identity(playlist)
                raise

    def relink_saved_rows(self, playlist: Playlist) -> None:
        """Move favorites and history whose stream URL the loaded source has changed."""
        playlist.relinked_urls = self.repository.relink_source_data(playlist)

    def _prepare_relink(self, playlist: Playlist) -> None:
        """Index names on the loading thread when ``relink_saved_rows`` is going to need them."""
        identities = [playlist.source_path]
        if playlist.replaced_reference:
            identities.append(playlist.replaced_reference.source_identity)
        try:
            if self.repository.has_unlisted_data(identities, playlist):
                playlist.find_namesake("", "")
        except Exception as exc:  # only a head start: the load must not fail over it
            logger.debug("Could not prepare the saved data check: %s", type(exc).__name__)

    def _keep_previous_identity(self, playlist: Playlist) -> None:
        """Nothing was moved, so stay on the entry that holds the saved data; the next load tries again."""
        previous = playlist.replaced_reference
        if previous is None:
            return
        playlist.unmerged_reference = playlist.source_reference
        playlist.source_reference = previous
        playlist.replaced_reference = None
        playlist.source_path = previous.source_identity
        self._apply_source_path(playlist)

    def get_saved_playlists(self) -> list[PlaylistReference]:
        return self.repository.get_playlists()

    def get_saved_playlist_by_identity(self, identity: str) -> PlaylistReference | None:
        return self.repository.get_playlist_by_identity(identity)

    def get_saved_playlist(
        self,
        source: PlaylistReference | str,
        is_url: bool | None = None,
    ) -> PlaylistReference | None:
        reference = self._resolve_reference(source, is_url=is_url)
        return self.repository.get_playlist_by_identity(self._normalize_reference(reference).source_identity)

    def query_channels(self, playlist: Playlist, query: ChannelQuery) -> list[Channel]:
        selected_category = query.category or ALL_CATEGORIES
        # A separator at a word's edge is gone from the names once folded ("NPO 1 - Extra", "rtl-").
        words = [word for word in (_fold(part).strip("._-") for part in query.text.split()) if word]

        if selected_category == ALL_CATEGORIES:
            channels = list(playlist.channels)
        else:
            channels = list(playlist.get_channels_by_category(category_group(selected_category)))

        if words:
            if not query.current_category_only:
                channels = list(playlist.channels)
            texts = _index_for_search(playlist)
            for word in words:  # every word, in any order, in the name or the group
                channels = [channel for channel in channels if word in texts[id(channel)]]

        return self._sort_channels(channels, query.sort_mode, query.favorite_keys)

    def search_channels(
        self,
        query: str,
        *,
        playlist: Playlist | None = None,
        category: str = "All",
        current_category_only: bool = True,
        sort_mode: str = "name_asc",
        favorite_keys: set[tuple[str, str]] | None = None,
    ) -> list[Channel]:
        target_playlist = playlist or self._current_playlist
        if not target_playlist:
            return []
        return self.query_channels(
            target_playlist,
            ChannelQuery(
                category=category,
                text=query,
                current_category_only=current_category_only,
                sort_mode=sort_mode,
                favorite_keys=favorite_keys or set(),
            ),
        )

    def set_current_playlist(self, playlist: Playlist | None) -> None:
        self._current_playlist = playlist

    def import_playlists(
        self,
        playlists: list[PlaylistReference],
        *,
        active_playlist_path: str = "",
        previous_identities: Mapping[str, str] | None = None,
    ) -> str:
        """Replace the library and return the active source's identity, which an edit may have changed.

        ``previous_identities`` maps the identity an edited entry had to the one it has now; its
        favorites and history move with it. Passing a mapping (empty if nothing was edited) also
        states that any other entry missing from ``playlists`` was removed, so its favorites and
        history are deleted. Without a mapping nothing is deleted.
        """
        current = {item.source_identity: item for item in self.repository.get_playlists()}
        normalized_playlists = self._normalize_references(playlists)
        upcoming = {item.source_identity: item for item in normalized_playlists}
        moved = {old: new for old, new in (previous_identities or {}).items() if old in current and new in upcoming}
        active = moved.get(active_playlist_path, active_playlist_path)
        if active_playlist_path in current and active not in upcoming:
            raise ValidationError("Cannot remove the active playlist from the library")

        rebinds = [(current[old], upcoming[new]) for old, new in moved.items()]
        # An entry that kept its identity may still have a new password.
        rebinds += [
            (current[identity], item)
            for identity, item in upcoming.items()
            if identity in current
            and identity not in moved
            and item.source_type == PlaylistSourceType.XTREAM
            and current[identity].normalized_xtream() != item.normalized_xtream()
        ]
        removed = []
        if previous_identities is not None:
            removed = [identity for identity in current if identity not in upcoming and identity not in moved]
        self.repository.save_playlists(normalized_playlists, rebinds=rebinds, removed=removed)
        return active

    def update_playlist_metadata(
        self,
        source: PlaylistReference | str,
        *,
        channel_count: int,
        last_loaded_at: str,
        last_status: str,
        last_error: str = "",
        is_url: bool | None = None,
    ) -> None:
        reference = self._resolve_reference(source, is_url=is_url)
        self.repository.update_playlist_metadata(
            self._normalize_reference(reference).source_identity,
            channel_count=channel_count,
            last_loaded_at=last_loaded_at,
            last_status=last_status,
            last_error=last_error,
        )

    def validate_playlist_reference(
        self,
        reference: PlaylistReference,
        *,
        existing_keys: set[tuple[str, ...]] | None = None,
    ) -> PlaylistReference:
        """Validate an entry that is being added, edited or tested; a playlist file must exist."""
        normalized = self._normalize_reference(reference)
        if normalized.source_type == PlaylistSourceType.FILE:
            self._ensure_file(normalized.path)
        if existing_keys is not None:
            self._claim_identity(normalized, existing_keys)
        return normalized

    @staticmethod
    def _claim_identity(reference: PlaylistReference, existing_keys: set[tuple[str, ...]]) -> None:
        key = reference.identity_key()
        if key in existing_keys:
            summary = reference.source_summary()
            if reference.source_type == PlaylistSourceType.URL:
                summary = redact_url(summary)
            raise ValidationError(f"Duplicate playlist {reference.source_type.value.upper()}: {summary}")
        existing_keys.add(key)

    @staticmethod
    def _ensure_file(path: str) -> None:
        path_obj = Path(path)
        if not path_obj.exists():
            raise ValidationError(
                f"Playlist file not found: {path}. Reconnect the drive or choose the file again in Playlist Manager."
            )
        if not path_obj.is_file():
            raise ValidationError(f"Playlist path is not a file: {path}. Choose an .m3u or .m3u8 file.")

    def probe_playlist_reference(
        self,
        reference: PlaylistReference,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> PlaylistReference:
        normalized = self.validate_playlist_reference(reference)
        playlist = self.load_playlist(
            normalized,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
            update_current=False,
        )
        xtream = (
            normalized.normalized_xtream() if normalized.source_type == PlaylistSourceType.XTREAM else normalized.xtream
        )
        return PlaylistReference(
            name=normalized.name,
            path=normalized.path if normalized.source_type != PlaylistSourceType.FILE else normalized.normalized_path(),
            source_type=normalized.source_type,
            xtream=xtream,
            channel_count=len(playlist.channels),
            last_loaded_at=normalized.last_loaded_at,
            last_status="warning" if playlist.parse_warnings else "ready",
            last_error=playlist.parse_warnings[0].message if playlist.parse_warnings else "",
        )

    def _load_from_file(
        self,
        reference: PlaylistReference,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
        update_current: bool = True,
    ) -> Playlist:
        path = reference.normalized_path()
        self._ensure_not_cancelled(cancel_callback)
        self._emit_progress(progress_callback, "Parsing playlist")
        try:
            playlist = M3UParser.parse(path, cancel_callback=cancel_callback)
        except CancelledError:
            raise
        except FileNotFoundError:
            logger.error("Playlist file not found: %s", path)
            raise
        except ParsingError as exc:
            logger.error("Playlist parsing failed for %s: %s", path, exc)
            raise ParsingError(f"Failed to parse playlist {path}: {exc}") from exc
        except Exception as exc:  # pragma: no cover - parser wraps as ParsingError
            logger.error("Playlist parsing failed for %s: %s", path, exc)
            raise ParsingError(f"Failed to parse playlist: {path}") from exc

        playlist.source_path = reference.source_identity
        playlist.source_reference = reference
        playlist.name = reference.display_label()
        self._ensure_not_cancelled(cancel_callback)
        if update_current:
            self._current_playlist = playlist
        return playlist

    def _load_from_url(
        self,
        reference: PlaylistReference,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
        update_current: bool = True,
    ) -> Playlist:
        url = reference.normalized_url()
        try:
            self._ensure_not_cancelled(cancel_callback)
            self._emit_progress(progress_callback, "Downloading playlist")
            downloaded = self._download_with_retries(url, cancel_callback=cancel_callback)
            with temporary_download(".m3u8") as tmp_path:
                tmp_path.write_bytes(downloaded.content)
                self._ensure_not_cancelled(cancel_callback)
                self._emit_progress(progress_callback, "Parsing playlist")
                try:
                    playlist = M3UParser.parse(
                        str(tmp_path),
                        source_url=url,
                        base_url=downloaded.final_url,
                        source_name=reference.display_label(),
                        cancel_callback=cancel_callback,
                    )
                except ParsingError as exc:
                    raise ParsingError(str(exc).replace(str(tmp_path), redact_url(url))) from exc
            playlist.source_path = reference.source_identity
            playlist.source_reference = reference
            playlist.name = reference.display_label()
            self._ensure_not_cancelled(cancel_callback)
            if update_current:
                self._current_playlist = playlist
            return playlist
        except (NetworkError, ValidationError, ParsingError, CancelledError):
            raise
        except Exception as exc:  # pragma: no cover - fallback
            logger.error("Unexpected playlist URL load failure (%s): %s", redact_url(url), redact_text(str(exc)))
            raise ParsingError(f"Failed to load playlist from URL: {redact_url(url)}") from exc

    def _load_from_xtream(
        self,
        reference: PlaylistReference,
        *,
        progress_callback: Callable[[str], None] | None = None,
        cancel_callback: Callable[[], bool] | None = None,
        update_current: bool = True,
    ) -> Playlist:
        credentials = reference.normalized_xtream()
        effective_credentials = credentials
        logger.info(
            "Starting Xtream playlist load for %s",
            credentials.redacted_summary(),
        )
        self._ensure_not_cancelled(cancel_callback)
        self._emit_progress(progress_callback, "Authenticating Xtream source")
        try:
            auth = self.xtream_client.validate_credentials(credentials, cancel_callback=cancel_callback)
            effective_credentials = auth.credentials
            logger.debug(
                "Xtream authentication phase succeeded for %s",
                effective_credentials.redacted_summary(),
            )
        except (ValidationError, NetworkError, ParsingError):
            logger.exception(
                "Xtream authentication phase failed for %s",
                credentials.redacted_summary(),
            )
            raise
        self._ensure_not_cancelled(cancel_callback)
        self._emit_progress(progress_callback, "Fetching Xtream live channels")
        warnings: list[ParseWarning] = []
        try:
            channels = self.xtream_client.fetch_live_channels(
                effective_credentials, cancel_callback=cancel_callback, warnings=warnings
            )
        except (ValidationError, NetworkError, ParsingError):
            logger.exception(
                "Xtream live channel fetch failed for %s",
                effective_credentials.redacted_summary(),
            )
            raise
        logger.info(
            "Xtream live channel fetch succeeded for %s with %s channels",
            effective_credentials.redacted_summary(),
            len(channels),
        )
        effective_reference = PlaylistReference(
            name=reference.name,
            path="",
            source_type=PlaylistSourceType.XTREAM,
            xtream=effective_credentials,
            channel_count=reference.channel_count,
            last_loaded_at=reference.last_loaded_at,
            last_status=reference.last_status,
            last_error=reference.last_error,
        )
        playlist = Playlist(
            name=reference.display_label(),
            source_path=effective_reference.source_identity,
            source_reference=effective_reference,
            channels=channels,
            parse_warnings=warnings,
            replaced_reference=(
                reference if effective_reference.source_identity != reference.source_identity else None
            ),
        )
        self._ensure_not_cancelled(cancel_callback)
        if update_current:
            self._current_playlist = playlist
        return playlist

    def _download_with_retries(
        self,
        url: str,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> Download:
        return download(
            url,
            what="playlist",
            max_bytes=limits.MAX_PLAYLIST_DOWNLOAD_BYTES,
            deadline_seconds=limits.PLAYLIST_DOWNLOAD_DEADLINE_SECONDS,
            cancel_callback=cancel_callback,
        )

    def _normalize_references(self, playlists: Iterable[PlaylistReference]) -> list[PlaylistReference]:
        seen_keys: set[tuple[str, ...]] = set()
        normalized: list[PlaylistReference] = []
        for playlist in playlists:
            reference = self._normalize_reference(playlist)
            self._claim_identity(reference, seen_keys)
            normalized.append(reference)
        return normalized

    def _normalize_reference(self, reference: PlaylistReference) -> PlaylistReference:
        name = reference.name.strip()
        if not name:
            raise ValidationError("Playlist name is required")

        if reference.source_type == PlaylistSourceType.XTREAM:
            credentials = reference.normalized_xtream()
            if not credentials.server_url:
                raise ValidationError("Xtream server URL is required")
            if not is_http_url(credentials.server_url):
                raise ValidationError("Xtream server URL must be a valid http or https URL")
            if not credentials.username:
                raise ValidationError("Xtream username is required")
            if not credentials.password:
                raise ValidationError("Xtream password is required")
            if credentials.output not in {"ts", "m3u8"}:
                raise ValidationError("Xtream output must be ts or m3u8")
            return PlaylistReference(
                name=name,
                path="",
                source_type=PlaylistSourceType.XTREAM,
                xtream=credentials,
                channel_count=reference.channel_count,
                last_loaded_at=reference.last_loaded_at,
                last_status=reference.last_status,
                last_error=reference.last_error,
            )

        path = self._normalize_source(reference.path, reference.source_type == PlaylistSourceType.URL)
        if reference.source_type == PlaylistSourceType.URL and not is_http_url(path):
            raise ValidationError(f"Invalid playlist URL: {redact_url(path)}")

        return PlaylistReference(
            name=name,
            path=path,
            source_type=reference.source_type,
            channel_count=reference.channel_count,
            last_loaded_at=reference.last_loaded_at,
            last_status=reference.last_status,
            last_error=reference.last_error,
        )

    @staticmethod
    def _normalize_source(path: str, is_url: bool) -> str:
        normalized = path.strip()
        if not normalized:
            raise ValidationError("Playlist source is required")
        if is_url:
            return normalized
        return os.path.abspath(normalized)

    @staticmethod
    def _resolve_reference(
        source: PlaylistReference | str,
        *,
        is_url: bool | None = None,
    ) -> PlaylistReference:
        if isinstance(source, PlaylistReference):
            return source
        if is_url is None:
            is_url = source.startswith(("http://", "https://"))
        normalized_path = source.strip()
        return PlaylistReference(
            name="URL Playlist" if is_url else Path(normalized_path).name or "Playlist",
            path=normalized_path,
            source_type=PlaylistSourceType.URL if is_url else PlaylistSourceType.FILE,
        )

    @staticmethod
    def _emit_progress(callback: Callable[[str], None] | None, message: str) -> None:
        if callback is not None:
            callback(message)

    @staticmethod
    def _ensure_not_cancelled(cancel_callback: Callable[[], bool] | None) -> None:
        if cancel_callback and cancel_callback():
            raise CancelledError("Playlist load cancelled")

    @staticmethod
    def _apply_source_path(playlist: Playlist) -> None:
        for channel in playlist.channels:
            channel.playlist_path = playlist.source_path

    @staticmethod
    def _sort_channels(
        channels: list[Channel],
        sort_mode: str,
        favorite_keys: set[tuple[str, str]],
    ) -> list[Channel]:
        if sort_mode == "name_desc":
            return sorted(channels, key=lambda channel: channel.name.lower(), reverse=True)
        if sort_mode == "group":
            return sorted(
                channels,
                key=lambda channel: (
                    channel.group.lower(),
                    channel.channel_number or 0,
                    channel.name.lower(),
                ),
            )
        if sort_mode == "favorites_first":
            return sorted(
                channels,
                key=lambda channel: (
                    0 if channel.identity_key() in favorite_keys else 1,
                    channel.group.lower(),
                    channel.name.lower(),
                ),
            )
        return sorted(channels, key=lambda channel: channel.name.lower())
