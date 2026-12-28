import logging
from collections.abc import Sequence

from core.errors import RepositoryError
from core.models import Playlist, PlaylistReference, PlaylistSourceType, XtreamCredentials
from core.redaction import redact_identity
from infra.db.source_data import (
    Rebind,
    apply_relink,
    count_source_data,
    delete_source_data,
    has_displaced_data,
    move_source_data,
    plan_relink,
)
from infra.db.sqlite_connection import SQLiteConnection

logger = logging.getLogger(__name__)

_KNOWN_TYPES = tuple(source_type.value for source_type in PlaylistSourceType)


class PlaylistRepository:
    def __init__(self, db: SQLiteConnection):
        self.db = db

    def save_playlists(
        self,
        playlists: Sequence[PlaylistReference],
        *,
        rebinds: Sequence[Rebind] = (),
        removed: Sequence[str] = (),
    ) -> None:
        """Replace the library; in the same transaction move or delete the data of changed sources."""
        try:
            with self.db.transaction() as conn:
                move_source_data(conn, rebinds)
                delete_source_data(conn, removed)
                # Entries of a type this version does not know are kept as they are.
                conn.execute("DELETE FROM playlists WHERE source_type IN (?, ?, ?)", _KNOWN_TYPES)
                for playlist in playlists:
                    self._insert_playlist(conn, playlist)
        except Exception as exc:
            logger.error("Failed to save playlists: %s", exc)
            raise RepositoryError(
                "The playlist library could not be saved, so nothing was changed. Try again."
            ) from exc

    def rebind_source(self, old: PlaylistReference, new: PlaylistReference) -> None:
        """Move a source to a new identity or account, with everything saved for it, or not at all."""
        rebinds = [(old, new)]
        if old.source_identity != new.source_identity:
            rebinds.append((new, new))  # rows already there may still carry an older password
        try:
            with self.db.transaction() as conn:
                move_source_data(conn, rebinds)
                self._rebind_entry(conn, old, new)
        except Exception as exc:
            logger.error("Failed to update the saved data of a %s source: %s", new.source_type.value, exc)
            raise RepositoryError(
                "Your favorites and history could not be moved to the updated source. Reload it to try again."
            ) from exc

    def has_displaced_data(self, playlist: Playlist) -> bool:
        with self.db.get_connection() as conn:
            return has_displaced_data(conn, playlist)

    def relink_source_data(self, playlist: Playlist) -> dict[str, str]:
        """Move saved rows to their channels' new URLs and return ``{old URL: new URL}``. M3U only."""
        reference = playlist.source_reference
        if reference is not None and reference.source_type == PlaylistSourceType.XTREAM:
            return {}  # its stream URLs are rebuilt from the account
        try:
            with self.db.get_connection() as conn:
                plan = plan_relink(conn, playlist)
            if plan.writes:  # only then is the write lock needed
                with self.db.transaction() as conn:
                    plan = plan_relink(conn, playlist)
                    apply_relink(conn, plan)
            return plan.urls
        except Exception as exc:
            logger.error("Failed to update saved stream addresses: %s", type(exc).__name__)
            raise RepositoryError(
                "Your favorites and history could not be updated to the new channel addresses. "
                "Reload the source to try again."
            ) from exc

    def _rebind_entry(self, conn, old: PlaylistReference, new: PlaylistReference) -> None:
        """Update the library row; if the new identity is already listed, that row remains."""
        identity = old.source_identity
        if identity != new.source_identity:
            listed = conn.execute("SELECT 1 FROM playlists WHERE source_identity = ?", (new.source_identity,))
            if listed.fetchone():
                conn.execute("DELETE FROM playlists WHERE source_identity = ?", (identity,))
                identity = new.source_identity
        # Name and load metadata stay; values[1:9] are the connection fields.
        values = self._playlist_values(new)
        conn.execute(
            """
            UPDATE playlists
            SET source_type = ?, path = ?, is_url = ?, source_identity = ?,
                xtream_server_url = ?, xtream_username = ?, xtream_password = ?, xtream_output = ?
            WHERE source_identity = ?
            """,
            (*values[1:9], identity),
        )

    def count_source_data(self, identity: str) -> tuple[int, int]:
        try:
            with self.db.get_connection() as conn:
                return count_source_data(conn, identity)
        except Exception as exc:
            logger.error("Failed to count saved data of a source: %s", exc)
            raise RepositoryError("Failed to count favorites and history") from exc

    def get_playlists(self) -> list[PlaylistReference]:
        try:
            with self.db.get_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT
                        name,
                        source_type,
                        path,
                        is_url,
                        source_identity,
                        xtream_server_url,
                        xtream_username,
                        xtream_password,
                        xtream_output,
                        channel_count,
                        last_loaded_at,
                        last_status,
                        last_error
                    FROM playlists
                    ORDER BY
                        CASE WHEN last_loaded_at = '' THEN 1 ELSE 0 END,
                        last_loaded_at DESC,
                        name COLLATE NOCASE ASC
                    """
                )
                rows = cursor.fetchall()
                known = [row for row in rows if row["source_type"] in _KNOWN_TYPES]
                if len(known) < len(rows):
                    logger.warning("Skipped %s playlist(s) of an unknown type; they are kept", len(rows) - len(known))
                return [self._row_to_reference(row) for row in known]
        except Exception as exc:
            logger.error("Failed to load playlists: %s", exc)
            raise RepositoryError("Failed to load playlists") from exc

    def upsert_playlist(self, playlist: PlaylistReference) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO playlists (
                        name,
                        source_type,
                        path,
                        is_url,
                        source_identity,
                        xtream_server_url,
                        xtream_username,
                        xtream_password,
                        xtream_output,
                        channel_count,
                        last_loaded_at,
                        last_status,
                        last_error
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_identity) DO UPDATE SET
                        name = excluded.name,
                        source_type = excluded.source_type,
                        path = excluded.path,
                        is_url = excluded.is_url,
                        xtream_server_url = excluded.xtream_server_url,
                        xtream_username = excluded.xtream_username,
                        xtream_password = CASE
                            WHEN excluded.xtream_password = '' THEN playlists.xtream_password
                            ELSE excluded.xtream_password
                        END,
                        xtream_output = excluded.xtream_output
                    """,
                    self._playlist_values(playlist),
                )
        except Exception as exc:
            logger.error("Failed to upsert playlist %s: %s", redact_identity(playlist.source_identity), exc)
            raise RepositoryError("Failed to upsert playlist") from exc

    def delete_playlist(self, identity: str) -> None:
        """Remove a source together with its favorites and history."""
        try:
            with self.db.transaction() as conn:
                delete_source_data(conn, [identity])
                conn.execute(
                    "DELETE FROM playlists WHERE source_identity = ?",
                    (identity,),
                )
        except Exception as exc:
            logger.error("Failed to delete playlist %s: %s", redact_identity(identity), exc)
            raise RepositoryError("Failed to delete playlist") from exc

    def get_playlist_by_identity(self, identity: str) -> PlaylistReference | None:
        try:
            with self.db.get_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT
                        name,
                        source_type,
                        path,
                        is_url,
                        source_identity,
                        xtream_server_url,
                        xtream_username,
                        xtream_password,
                        xtream_output,
                        channel_count,
                        last_loaded_at,
                        last_status,
                        last_error
                    FROM playlists
                    WHERE source_identity = ?
                    """,
                    (identity,),
                )
                row = cursor.fetchone()
                if not row or row["source_type"] not in _KNOWN_TYPES:
                    return None
                return self._row_to_reference(row)
        except Exception as exc:
            logger.error("Failed to load playlist %s: %s", redact_identity(identity), exc)
            raise RepositoryError("Failed to load playlist") from exc

    def update_playlist_metadata(
        self,
        identity: str,
        *,
        channel_count: int,
        last_loaded_at: str,
        last_status: str,
        last_error: str = "",
    ) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE playlists
                    SET channel_count = ?,
                        last_loaded_at = ?,
                        last_status = ?,
                        last_error = ?
                    WHERE source_identity = ?
                    """,
                    (channel_count, last_loaded_at, last_status, last_error, identity),
                )
        except Exception as exc:
            logger.error("Failed to update playlist metadata for %s: %s", redact_identity(identity), exc)
            raise RepositoryError("Failed to update playlist metadata") from exc

    def _insert_playlist(self, conn, playlist: PlaylistReference) -> None:
        conn.execute(
            """
            INSERT INTO playlists (
                name,
                source_type,
                path,
                is_url,
                source_identity,
                xtream_server_url,
                xtream_username,
                xtream_password,
                xtream_output,
                channel_count,
                last_loaded_at,
                last_status,
                last_error
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._playlist_values(playlist),
        )

    @staticmethod
    def _playlist_values(playlist: PlaylistReference) -> tuple[object, ...]:
        xtream = playlist.normalized_xtream() if playlist.source_type == PlaylistSourceType.XTREAM else None
        return (
            playlist.name,
            playlist.source_type.value,
            (
                playlist.normalized_url()
                if playlist.source_type == PlaylistSourceType.URL
                else playlist.normalized_path()
                if playlist.source_type == PlaylistSourceType.FILE
                else ""
            ),
            1 if playlist.source_type == PlaylistSourceType.URL else 0,
            playlist.source_identity,
            xtream.server_url if xtream else "",
            xtream.username if xtream else "",
            xtream.password if xtream else "",
            xtream.output if xtream else "",
            playlist.channel_count,
            playlist.last_loaded_at,
            playlist.last_status,
            playlist.last_error,
        )

    @staticmethod
    def _row_to_reference(row) -> PlaylistReference:
        source_type = PlaylistSourceType(row["source_type"])
        xtream = None
        if source_type == PlaylistSourceType.XTREAM:
            xtream = XtreamCredentials(
                server_url=row["xtream_server_url"] or "",
                username=row["xtream_username"] or "",
                password=row["xtream_password"] or "",
                output=row["xtream_output"] or "ts",
            ).normalized()
        return PlaylistReference(
            name=row["name"],
            path=row["path"] or "",
            source_type=source_type,
            xtream=xtream,
            channel_count=row["channel_count"] or 0,
            last_loaded_at=row["last_loaded_at"] or "",
            last_status=row["last_status"] or "",
            last_error=row["last_error"] or "",
        )
