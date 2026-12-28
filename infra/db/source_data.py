"""Rows that belong to one playlist source: favorites, history and the saved restart state.

Every function runs inside a transaction the caller opened.
"""

import sqlite3
from collections.abc import Callable, Sequence

from core.models import Playlist, PlaylistReference, PlaylistSourceType, stream_url_rebinder

# (entry as it was, entry as it is now)
Rebind = tuple[PlaylistReference, PlaylistReference]

_TABLES = ("favorites", "recent_channels")


def move_source_data(conn: sqlite3.Connection, rebinds: Sequence[Rebind]) -> None:
    """Make favorites, history and settings follow their sources to new identities and accounts."""
    _move_settings(conn, rebinds)
    # Read everything before writing, so swapped or chained identities cannot mix.
    moves = {table: _changed_rows(conn, table, rebinds) for table in _TABLES}
    _rewrite(conn, moves)


def has_unlisted_data(conn: sqlite3.Connection, identities: Sequence[str], playlist: Playlist) -> bool:
    return any(
        playlist.get_channel_by_url(row["url"]) is None
        for table in _TABLES
        for identity in identities
        for row in conn.execute(f"SELECT url FROM {table} WHERE playlist_path = ?", (identity,))
    )


def relink_source_data(conn: sqlite3.Connection, playlist: Playlist) -> dict[str, str]:
    """Give saved rows whose URL the source no longer lists the URL of their one namesake.

    Rows without exactly one are left as they are. Returns ``{old URL: new URL}``.
    """
    moved: dict[str, str] = {}
    moves: dict[str, list[dict]] = {table: [] for table in _TABLES}
    for table in _TABLES:
        query = f"SELECT rowid AS row_id, * FROM {table} WHERE playlist_path = ? ORDER BY rowid"
        for row in conn.execute(query, (playlist.source_path,)):
            if playlist.get_channel_by_url(row["url"]) is not None:
                continue
            channel = playlist.find_namesake(row["name"], row["group_name"] or "")
            if channel is not None:
                moves[table].append({**dict(row), "url": channel.url})
                moved[row["url"]] = channel.url
    _rewrite(conn, moves)
    # So that the next start still resumes, even if nothing plays before then.
    conn.executemany(
        "UPDATE settings SET value = ? WHERE key = 'last_channel_url' AND value = ?",
        [(new, old) for old, new in moved.items()],
    )
    return moved


def _rewrite(conn: sqlite3.Connection, moves: dict[str, list[dict]]) -> None:
    """Replace each changed row by its new form, merging rows that end up equal."""
    for table, changed in moves.items():
        conn.executemany(f"DELETE FROM {table} WHERE rowid = ?", [(row["row_id"],) for row in changed])

    # A row already at the destination wins over a favorite moved onto it.
    conn.executemany(
        """
        INSERT OR IGNORE INTO favorites (id, name, url, playlist_path, group_name, logo, epg_id)
        VALUES (:id, :name, :url, :playlist_path, :group_name, :logo, :epg_id)
        """,
        moves["favorites"],
    )
    # For history the most recently played of two colliding rows wins.
    conn.executemany(
        """
        INSERT INTO recent_channels (url, playlist_path, name, group_name, logo, epg_id, played_at)
        VALUES (:url, :playlist_path, :name, :group_name, :logo, :epg_id, :played_at)
        ON CONFLICT(url, playlist_path) DO UPDATE SET
            name = excluded.name,
            group_name = excluded.group_name,
            logo = excluded.logo,
            epg_id = excluded.epg_id,
            played_at = excluded.played_at
        WHERE excluded.played_at > recent_channels.played_at
        """,
        moves["recent_channels"],
    )


def delete_source_data(conn: sqlite3.Connection, identities: Sequence[str]) -> None:
    for table in _TABLES:
        conn.executemany(f"DELETE FROM {table} WHERE playlist_path = ?", [(identity,) for identity in identities])


def count_source_data(conn: sqlite3.Connection, identity: str) -> tuple[int, int]:
    """Return ``(favorites, history entries)`` saved for a source."""
    favorites, history = (
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE playlist_path = ?", (identity,)).fetchone()[0]
        for table in _TABLES
    )
    return favorites, history


def _url_mover(old: PlaylistReference, new: PlaylistReference) -> Callable[[str], str]:
    # Only Xtream stream URLs are built from the source; M3U channel URLs come from the playlist itself.
    if old.source_type == new.source_type == PlaylistSourceType.XTREAM:
        return stream_url_rebinder(old.normalized_xtream(), new.normalized_xtream())
    return lambda url: url


def _changed_rows(conn: sqlite3.Connection, table: str, rebinds: Sequence[Rebind]) -> list[dict]:
    changed = []
    for old, new in rebinds:
        old_identity, new_identity = old.source_identity, new.source_identity
        query = f"SELECT rowid AS row_id, * FROM {table} WHERE playlist_path = ? ORDER BY rowid"
        move_url = _url_mover(old, new)
        for row in conn.execute(query, (old_identity,)):
            url = move_url(row["url"])
            if url != row["url"] or new_identity != old_identity:
                changed.append({**dict(row), "url": url, "playlist_path": new_identity})
    return changed


def _move_settings(conn: sqlite3.Connection, rebinds: Sequence[Rebind]) -> None:
    by_identity = {old.source_identity: (old, new) for old, new in rebinds}
    saved = dict(
        conn.execute(
            "SELECT key, value FROM settings "
            "WHERE key IN ('last_playlist_identity', 'last_channel_url', 'last_epg_xtream_identity')"
        ).fetchall()
    )
    updates: dict[str, str] = {}

    active = by_identity.get(saved.get("last_playlist_identity") or "")
    if active:
        old, new = active
        # The last channel belongs to the active source, so it is only touched for that one.
        updates["last_channel_url"] = _url_mover(old, new)(saved.get("last_channel_url") or "")
        if old.source_identity != new.source_identity:
            path = {
                PlaylistSourceType.FILE: new.normalized_path,
                PlaylistSourceType.URL: new.normalized_url,
            }.get(new.source_type, str)()
            updates["last_playlist_identity"] = new.source_identity
            updates["last_playlist_path"] = path
            updates["last_playlist_source_type"] = new.source_type.value

    guide = by_identity.get(saved.get("last_epg_xtream_identity") or "")
    if guide:
        updates["last_epg_xtream_identity"] = guide[1].source_identity

    conn.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", list(updates.items()))
