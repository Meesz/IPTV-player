import logging
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from datetime import UTC, datetime
from itertools import batched

from core.errors import RepositoryError
from core.models import Program, normalize_guide_id
from infra.db.sqlite_connection import EPG_STAGING_PREFIX, EPG_TABLE_SQL, SQLiteConnection

logger = logging.getLogger(__name__)

# Rows per committed insert: how long one step of a guide save holds the write lock.
SAVE_CHUNK_ROWS = 5_000
# Gap between steps for writers that only rely on SQLite's busy handler.
SAVE_PAUSE_SECONDS = 0.003


class EPGRepository:
    def __init__(self, db: SQLiteConnection):
        self.db = db

    def save_all(
        self,
        programs_by_channel: dict[str, list[Program]],
        *,
        cancel_callback: Callable[[], bool] | None = None,
        settings: Mapping[str, str] | None = None,
    ) -> None:
        """Replace the guide cache: fill a staging table, then swap it in at once.

        ``settings`` describe the new guide and are written in the same transaction as the swap.
        Rows are committed in short steps so other writers are not held up, and
        readers see the previous guide until the swap. Cancellation (checked
        between steps and before the swap) or a failure drops the staging table.
        """
        rows = (
            (
                normalize_guide_id(channel_id),
                int(self._normalize_time(program.start_time).timestamp()),
                int(self._normalize_time(program.end_time).timestamp()),
                program.title,
                program.description,
            )
            for channel_id, programs in programs_by_channel.items()
            for program in programs
        )
        # A table of its own per save, so overlapping saves cannot mix rows.
        # The creation time tells a later startup whether the table can still be in use.
        staging = f"{EPG_STAGING_PREFIX}{int(time.time())}_{uuid.uuid4().hex}"
        # OR REPLACE: a repeated (channel_id, start_time) keeps the later row.
        insert = f"""
            INSERT OR REPLACE INTO {staging}
            (channel_id, start_time, end_time, title, description)
            VALUES (?, ?, ?, ?, ?)
        """
        cancelled: CancelledError | None = None
        try:
            with self.db.get_connection() as conn:
                # Where SQLite zeroes freed pages by default, dropping the old guide
                # rewrites all of them while holding the write lock. Guides are not secret.
                conn.execute("PRAGMA secure_delete=OFF")
                try:
                    with self.db.bulk_step(conn):
                        conn.execute(EPG_TABLE_SQL.format(table=staging))
                    for chunk in batched(rows, SAVE_CHUNK_ROWS):
                        self._ensure_not_cancelled(cancel_callback)
                        with self.db.bulk_step(conn):
                            conn.executemany(insert, chunk)
                        time.sleep(SAVE_PAUSE_SECONDS)
                    self._swap(conn, staging, cancel_callback, settings or {})
                except CancelledError as exc:
                    # Re-raised outside, so a cancel is not logged as a database error.
                    cancelled = exc
                    self._drop_staging(conn, staging)
                except BaseException:
                    self._drop_staging(conn, staging)
                    raise
        except Exception as exc:
            logger.error("Failed to save EPG cache: %s", exc)
            raise RepositoryError("Failed to persist EPG cache") from exc
        if cancelled is not None:
            raise cancelled

    def _swap(
        self,
        conn: sqlite3.Connection,
        staging: str,
        cancel_callback: Callable[[], bool] | None,
        settings: Mapping[str, str],
    ) -> None:
        with self.db.bulk_step(conn):
            # Checked while holding the write lock, so a superseded save cannot replace a newer guide.
            self._ensure_not_cancelled(cancel_callback)
            conn.execute("DROP TABLE epg_data")
            conn.execute(f"ALTER TABLE {staging} RENAME TO epg_data")
            conn.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", list(settings.items()))

    def _drop_staging(self, conn: sqlite3.Connection, staging: str) -> None:
        try:
            with self.db.bulk_step(conn):
                conn.execute(f"DROP TABLE IF EXISTS {staging}")
        except sqlite3.Error as exc:
            # The next start removes it.
            logger.warning("Could not remove an unfinished guide save: %s", exc)

    @staticmethod
    def _ensure_not_cancelled(cancel_callback: Callable[[], bool] | None) -> None:
        if cancel_callback is not None and cancel_callback():
            raise CancelledError("EPG cache save cancelled")

    def has_programs(self) -> bool:
        """Whether any guide is cached, without reading it."""
        try:
            with self.db.get_connection() as conn:
                return conn.execute("SELECT 1 FROM epg_data LIMIT 1").fetchone() is not None
        except Exception as exc:
            logger.error("Failed to check the EPG cache: %s", exc)
            raise RepositoryError("Failed to query the EPG cache") from exc

    @staticmethod
    def _id_forms(channel_id: str) -> tuple[str, str]:
        """The ID as given (caches from older versions) and as ``save_all`` now stores it."""
        return channel_id.strip(), normalize_guide_id(channel_id)

    def clear(self) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM epg_data")
        except Exception as exc:
            logger.error("Failed to clear EPG data: %s", exc)
            raise RepositoryError("Failed to clear EPG cache") from exc

    def get_current_program(
        self,
        channel_id: str,
        current_time: datetime | None = None,
    ) -> Program | None:
        try:
            effective_time = int(self._normalize_time(current_time).timestamp())
            with self.db.get_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT * FROM epg_data
                    WHERE channel_id IN (?, ?)
                    AND start_time <= ?
                    AND end_time > ?
                    ORDER BY start_time DESC
                    LIMIT 1
                    """,
                    (*self._id_forms(channel_id), effective_time, effective_time),
                )
                row = cursor.fetchone()
                if row:
                    return Program(
                        title=row["title"] or "",
                        start_time=datetime.fromtimestamp(row["start_time"], tz=UTC),
                        end_time=datetime.fromtimestamp(row["end_time"], tz=UTC),
                        description=row["description"] or "",
                    )
            return None
        except Exception as exc:
            logger.error(
                "Failed to get current program for channel %.80s: %s",
                channel_id,
                exc,
            )
            raise RepositoryError("Failed to query current EPG program") from exc

    def get_upcoming_programs(
        self,
        channel_id: str,
        limit: int = 5,
        current_time: datetime | None = None,
    ) -> list[Program]:
        try:
            effective_time = int(self._normalize_time(current_time).timestamp())
            with self.db.get_connection() as conn:
                cursor = conn.execute(
                    # start_time > now (not end_time > now) so the currently-airing
                    # program is excluded, matching EPGChannel.get_upcoming_programs.
                    # Otherwise the now-playing program would also appear as the first
                    # "upcoming" entry when data is served from the DB cache.
                    # GROUP BY: an older cache may hold one start under both ID forms.
                    """
                    SELECT * FROM epg_data
                    WHERE channel_id IN (?, ?)
                    AND start_time > ?
                    GROUP BY start_time
                    ORDER BY start_time
                    LIMIT ?
                    """,
                    (*self._id_forms(channel_id), effective_time, limit),
                )
                return [
                    Program(
                        title=row["title"] or "",
                        start_time=datetime.fromtimestamp(row["start_time"], tz=UTC),
                        end_time=datetime.fromtimestamp(row["end_time"], tz=UTC),
                        description=row["description"] or "",
                    )
                    for row in cursor.fetchall()
                ]
        except Exception as exc:
            logger.error(
                "Failed to get upcoming programs for channel %.80s: %s",
                channel_id,
                exc,
            )
            raise RepositoryError("Failed to query upcoming EPG programs") from exc

    @staticmethod
    def _normalize_time(current_time: datetime | None) -> datetime:
        if current_time is None:
            return datetime.now(UTC)
        if current_time.tzinfo is None:
            return current_time.replace(tzinfo=UTC)
        return current_time.astimezone(UTC)
