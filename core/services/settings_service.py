import contextlib
import logging
from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from core.errors import RepositoryError
from core.models import PlaylistReference, PlaylistSourceType, Settings
from infra.db.settings_repository import SettingsRepository

logger = logging.getLogger(__name__)

# Keys older versions used; read when the current one is absent and kept in step with it.
_LEGACY_KEYS = {"last_epg_path": "last_epg_file", "last_epg_url": "epg_url"}
_BOOLS = {"true": True, "1": True, "yes": True, "on": True, "false": False, "0": False, "no": False, "off": False}
# Far beyond any real window or volume, and small enough for Qt's C ints.
_MAX_INT = 100_000


class SettingsService:
    """Settings live in memory; the database follows, and unwritten values are retried."""

    def __init__(self, repository: SettingsRepository):
        self.repository = repository
        self._settings = Settings.defaults()
        self._stored: dict[str, object] = {}  # the database as last read or written
        self._pending: dict[str, str] = {}  # values the database does not have yet
        self._unreadable = False
        self._load_settings()

    def reload(self) -> None:
        """Re-read saved values after something else wrote them (a source rebind)."""
        try:
            stored = self.repository.get_all()
        except RepositoryError:
            return
        # A saved value that changed was rewritten by someone else, so our unsaved one is stale.
        self._pending = {key: value for key, value in self._pending.items() if stored.get(key) == self._stored.get(key)}
        self._stored = stored
        self._settings = self._parse(stored | self._pending, self._settings)

    def _load_settings(self) -> None:
        try:
            self._stored = self.repository.get_all()
        except RepositoryError:
            self._unreadable = True
            return
        self._settings = self._parse(self._stored, self._settings)

        # Backward compatibility migration: keep both legacy and new keys in sync.
        for key, legacy in _LEGACY_KEYS.items():
            value = self._stored.get(key)
            if isinstance(value, str) and self._stored.get(legacy) != value:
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
            if raw is None and field.name in _LEGACY_KEYS:
                raw = stored.get(_LEGACY_KEYS[field.name])
            if raw is None:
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

    def save_settings(self, values: Mapping[str, Any]) -> None:
        """Keep the values, then write everything unsaved in one transaction.

        Raises ``RepositoryError`` when the write fails; the values stay in
        memory and go out with the next save.
        """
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

        # Never having read the database, a default is a guess that could replace good saved data.
        if (
            self._unreadable
            and not key.startswith("last_")
            and key not in self._stored
            and key not in self._pending
            and hasattr(Settings, key)
            and text == self._serialize_value(key, getattr(Settings.defaults(), key))
        ):
            return
        self._pending.update(rows)

    @staticmethod
    def _serialize_value(key: str, value: Any) -> str:
        if key == "splitter_sizes" and isinstance(value, (tuple, list)):
            return ",".join(str(part) for part in value)
        return str(value)

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def typed(self) -> Settings:
        return self._settings
