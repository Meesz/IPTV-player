import logging
from collections.abc import Callable
from concurrent.futures import CancelledError
from datetime import UTC, datetime
from itertools import batched

from core.errors import RepositoryError
from core.models import Program, normalize_guide_id
from infra.db.sqlite_connection import SQLiteConnection

logger = logging.getLogger(__name__)

# Rows per insert between cancellation checks while saving the guide cache.
SAVE_CHUNK_ROWS = 10_000


class EPGRepository:
    def __init__(self, db: SQLiteConnection):
        self.db = db

    def save_all(
        self,
        programs_by_channel: dict[str, list[Program]],
        *,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> None:
        """Replace the guide cache in one transaction.

        Cancellation is checked between insert chunks and before commit; a
        cancelled save rolls back, keeping the previous cache, and releases the
        write lock early so a newer load is not blocked past the busy timeout.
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
        cancelled = False
        try:
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM epg_data")
                for chunk in batched(rows, SAVE_CHUNK_ROWS):
                    if cancel_callback is not None and cancel_callback():
                        cancelled = True
                        break
                    # OR REPLACE: a repeated (channel_id, start_time) keeps the later row.
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO epg_data
                        (channel_id, start_time, end_time, title, description)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        chunk,
                    )
                cancelled = cancelled or (cancel_callback is not None and cancel_callback())
                if cancelled:
                    # Roll back here so get_connection's commit is a no-op, not an error.
                    conn.rollback()
        except Exception as exc:
            logger.error("Failed to save EPG cache: %s", exc)
            raise RepositoryError("Failed to persist EPG cache") from exc
        if cancelled:
            raise CancelledError("EPG cache save cancelled")

    @staticmethod
    def _id_forms(channel_id: str) -> tuple[str, str]:
        """The ID as given (caches from older versions) and as ``save_all`` now stores it."""
        return channel_id.strip(), normalize_guide_id(channel_id)

    def clear(self) -> None:
        try:
            with self.db.get_connection() as conn:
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
                "Failed to get current program for channel %s: %s",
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
                "Failed to get upcoming programs for channel %s: %s",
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
