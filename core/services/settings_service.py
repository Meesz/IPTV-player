import contextlib
import logging
from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from core.errors import RepositoryError
from core.models import PlaylistReference, PlaylistSourceType, Settings, encodable_text
from infra.db.settings_repository import SettingsRepository

logger = logging.getLogger(__name__)

# Keys older versions used; read when the current one is absent and kept in step with it.
_LEGACY_KEYS = {"last_epg_path": "last_epg_file", "last_epg_url": "epg_url"}
_BOOLS = {"true": True, "1": True, "yes": True, "on": True, "false": False, "0": False, "no": False, "off": False}
# Far beyond any real window or volume, and small enough for Qt's C ints.
_MAX_INT = 100_000
_THEMES = ("dark", "light")


class SettingsService:
    """Settings live in memory; the database follows, and unwritten values are retried."""

    def __init__(self, repository: SettingsRepository):
        self.repository = repository
        self._settings = Settings.defaults()
        self._stored: dict[str, object] = {}  # the database as last read or written
        self._pending: dict[str, str] = {}  # values the database does not have yet
        self._unread = False  # the database has not been read yet
        self._read_failed = False  # at startup, so the UI began with defaults
        self._changed: set[str] = set()
        self._load_settings()

    def reload(self) -> None:
        """Re-read saved values after something else wrote them (a source rebind)."""
        try:
            stored = self.repository.get_all()
        except RepositoryError:
            return
        # A saved value that changed was rewritten by someone else, so our unsaved one is stale.
        # Without an earlier read there is nothing to compare with.
        if not self._unread:
            self._pending = {
                key: value for key, value in self._pending.items() if stored.get(key) == self._stored.get(key)
            }
        self._unread = False
        self._stored = stored
        self._settings = self._parse(stored | self._pending, self._settings)

    def _load_settings(self) -> None:
        try:
            self._stored = self.repository.get_all()
        except RepositoryError:
            self._unread = self._read_failed = True
            return
        self._settings = self._parse(self._stored, self._settings)

        # Backward compatibility migration: keep both legacy and new keys in sync.
        for key, legacy in _LEGACY_KEYS.items():
            value, old = self._stored.get(key), self._stored.get(legacy)
            if not value and isinstance(old, str) and old:
                self._pending[key] = old
            elif isinstance(value, str) and old != value:
                self._pending[legacy] = value
        with contextlib.suppress(RepositoryError):
            self._flush()

    @classmethod
    def _parse(cls, stored: Mapping[str, object], base: Settings) -> Settings:
        """Apply each usable stored value to ``base``; a bad one leaves only its own field alone."""
        defaults = Settings.defaults()
        values: dict[str, object] = {}
        for field in fields(Settings):
            raw = stored.get(field.name)
            if not raw and field.name in _LEGACY_KEYS:  # startup seeds the current key empty
                raw = stored.get(_LEGACY_KEYS[field.name]) or raw
            if raw is None:
                continue
            if field.name == "theme" and raw not in _THEMES:
                logger.warning("Ignoring the invalid saved setting %r", field.name)
                continue
            try:
                values[field.name] = cls._parse_value(getattr(defaults, field.name), raw)
            except ValueError:
                logger.warning("Ignoring the invalid saved setting %r", field.name)
        return base.with_updates(**values)

    @classmethod
    def _parse_value(cls, default: object, raw: object) -> object:
        if not isinstance(raw, str):
            raise ValueError("not text")
        if isinstance(default, bool):
            value = _BOOLS.get(raw.strip().lower())
            if value is None:
                raise ValueError("not a boolean")
            return value
        if isinstance(default, int):
            return cls._parse_int(raw)
        if isinstance(default, tuple):
            first, second = (cls._parse_int(part) for part in raw.split(","))
            if not first or not second:
                raise ValueError("empty splitter pane")
            return (first, second)
        return raw

    @staticmethod
    def _parse_int(raw: str) -> int:
        value = int(raw)
        if not 0 <= value <= _MAX_INT:
            raise ValueError("out of range")
        return value

    def get_setting(self, key: str, default: Any = None) -> Any:
        if not hasattr(self._settings, key):
            return default
        return getattr(self._settings, key)

    def save_setting(self, key: str, value: Any) -> None:
        self.save_settings({key: value})

    def save_settings(self, values: Mapping[str, Any], *, displayed: bool = False) -> None:
        """Keep the values, then write everything unsaved in one transaction.

        ``displayed`` marks values copied from the UI rather than changed by the
        user; after a failed startup read the UI only holds guesses, so they are
        dropped. Raises ``RepositoryError`` when the write fails; the values stay
        in memory and go out with the next save.
        """
        if self._unread:
            self.reload()
        if displayed and self._read_failed:
            values = {}
        for key, value in values.items():
            self._remember(key, value)
        self._flush()

    def _flush(self) -> None:
        if not self._pending:
            return
        self.repository.save_settings(self._pending)
        self._stored.update(self._pending)
        self._pending = {}

    def _remember(self, key: str, value: Any) -> None:
        text = self._serialize_value(key, value)
        # The UI started with defaults and echoes them back; only a change away from one is real.
        if (
            self._read_failed
            and not key.startswith("last_")
            and key not in self._changed
            and hasattr(Settings, key)
            and text == self._serialize_value(key, getattr(Settings.defaults(), key))
        ):
            return
        self._changed.add(key)
        rows = {key: text}
        updates: dict[str, Any] = {key: value}
        if key == "last_playlist_path":
            source_type = (
                PlaylistSourceType.URL if text.startswith(("http://", "https://")) else PlaylistSourceType.FILE
            )
            identity = PlaylistReference(name="Playlist", path=text, source_type=source_type).source_identity
            rows["last_playlist_source_type"] = source_type.value
            rows["last_playlist_identity"] = identity
            updates = dict(rows)
        elif key == "last_epg_path":
            rows["last_epg_file"] = text
            updates = {key: text}
        elif key in {"epg_url", "last_epg_url"}:
            rows = {"epg_url": text, "last_epg_url": text}
            updates = {"last_epg_url": text}
        self._settings = self._settings.with_updates(**updates)
        self._pending.update(rows)

    @staticmethod
    def _serialize_value(key: str, value: Any) -> str:
        if key == "splitter_sizes" and isinstance(value, (tuple, list)):
            return ",".join(str(part) for part in value)
        # One value SQLite cannot encode would fail the whole batch, on every retry.
        return encodable_text(str(value))

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def typed(self) -> Settings:
        return self._settings
