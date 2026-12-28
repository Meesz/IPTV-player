import logging
from collections.abc import Mapping

from core.errors import RepositoryError
from infra.db.sqlite_connection import SQLiteConnection

logger = logging.getLogger(__name__)


class SettingsRepository:
    def __init__(self, db: SQLiteConnection):
        self.db = db

    def save_setting(self, key: str, value: str) -> None:
        self.save_settings({key: value})

    def save_settings(self, values: Mapping[str, str]) -> None:
        """Write a batch of settings, all or none."""
        try:
            with self.db.transaction() as conn:
                conn.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", list(values.items()))
        except Exception as exc:
            names = ", ".join(values)
            logger.error("Failed to save settings %s: %s", names, exc)
            raise RepositoryError(f"Failed to save settings: {names}") from exc

    def get_all(self) -> dict[str, object]:
        """Every stored value as it is; the caller validates each one."""
        try:
            with self.db.get_connection() as conn:
                # One undecodable value must not make the others unreadable.
                conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
                return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}
        except Exception as exc:
            logger.error("Failed to read settings: %s", exc)
            raise RepositoryError("Failed to read settings") from exc

    def get_setting(self, key: str, default: str = "") -> str:
        try:
            with self.db.get_connection() as conn:
                cursor = conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
                row = cursor.fetchone()
                return default if row is None or row["value"] is None else row["value"]
        except Exception as exc:
            logger.error("Failed to get setting %s: %s", key, exc)
            raise RepositoryError(f"Failed to read setting '{key}'") from exc
