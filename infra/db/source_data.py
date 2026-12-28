"""Rows that belong to one playlist source: favorites, history and the saved restart state.

Every function that writes runs inside a transaction the caller opened.
"""

import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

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


def has_displaced_data(conn: sqlite3.Connection, playlist: Playlist) -> bool:
    """Whether a saved row's URL no longer lists a channel of its name."""
    return any(
        not playlist.lists(row["url"], row["name"])
        for table in _TABLES
        for row in conn.execute(f"SELECT url, name FROM {table} WHERE playlist_path = ?", (playlist.source_path,))
    )


@dataclass(frozen=True)
class Relink:
    """What following the channels of a reloaded M3U source would change."""

    moves: dict[str, list[tuple[str, int]]]  # table: (new URL, rowid)
    urls: dict[str, str]  # where the channel saved at an old URL is listed now
    resume: str | None  # the new last_channel_url, if that changes

    @property
    def writes(self) -> bool:
        return self.resume is not None or any(self.moves.values())


def plan_relink(conn: sqlite3.Connection, playlist: Playlist) -> Relink:
    """Decide which saved rows move to their one namesake's URL; reads only.

    A row stays if its URL still lists its name or it has no unique namesake. No row is ever
    deleted or merged: one that is in the way of a moving row, and whose name is not listed at
    its URL, is parked at an address of its own.
    """
    moves: dict[str, list[tuple[str, int]]] = {}
    urls: dict[str, str] = {}
    # Where two rows want one URL, the first in this order gets it.
    for table, order in (("favorites", "rowid"), ("recent_channels", "played_at DESC, rowid")):
        query = f"SELECT rowid AS row_id, url, name, group_name FROM {table} WHERE playlist_path = ? ORDER BY {order}"
        rows = conn.execute(query, (playlist.source_path,)).fetchall()
        wanted: dict[int, str] = {}
        for row in rows:
            if not playlist.lists(row["url"], row["name"]):
                channel = playlist.find_namesake(row["name"], row["group_name"] or "")
                if channel is not None:
                    wanted[row["row_id"]] = channel.url
        moving, parked = _place(playlist, rows, wanted)
        changed = moving | parked
        moves[table] = [(url, row_id) for row_id, url in changed.items()]
        for row in rows:
            if table == "favorites":
                url = changed.get(row["row_id"])
            else:  # History is what was played, so it decides, even for a row that cannot move itself.
                url = parked.get(row["row_id"]) or wanted.get(row["row_id"])
            if url:
                urls[row["url"]] = url
            elif table != "favorites":
                urls.pop(row["url"], None)
    saved = conn.execute("SELECT value FROM settings WHERE key = 'last_channel_url'").fetchone()
    return Relink(moves, urls, urls.get(saved["value"]) if saved else None)


def apply_relink(conn: sqlite3.Connection, plan: Relink) -> None:
    for table, moves in plan.moves.items():
        query = f"UPDATE {table} SET url = ? WHERE rowid = ?"
        # Out of the way first: in a chain or a swap a row's target is still taken. No URL has a newline.
        conn.executemany(query, [(f"\n{row_id}", row_id) for _url, row_id in moves])
        conn.executemany(query, moves)
    if plan.resume is not None:  # so that the next start still resumes, even if nothing plays before then
        conn.execute("UPDATE settings SET value = ? WHERE key = 'last_channel_url'", (plan.resume,))


def _place(
    playlist: Playlist, rows: Sequence[sqlite3.Row], wanted: dict[int, str]
) -> tuple[dict[int, str], dict[int, str]]:
    """``(moving, parked)`` as rowid: new URL, leaving every row with a URL of its own.

    ``wanted`` is rowid: target URL, in the order in which rows get a contested one.
    """
    held = {row["url"] for row in rows if playlist.lists(row["url"], row["name"])}
    first: dict[str, int] = {}
    for row_id, target in wanted.items():
        if target not in held:
            first.setdefault(target, row_id)
    moving = {row_id: target for target, row_id in first.items()}
    taken = {row["url"] for row in rows} | first.keys()
    parked: dict[int, str] = {}
    for row in rows:
        if row["url"] in first and row["row_id"] not in moving:
            parked[row["row_id"]] = url = _parking_url(playlist, row["url"], taken)
            taken.add(url)
    return moving, parked


def _parking_url(playlist: Playlist, url: str, taken: set[str]) -> str:
    """``url`` marked with a fragment that no entry and no saved row uses."""
    base = re.sub(r"#unlisted\d*$", "", url) + "#unlisted"
    parked, number = base, 1
    while parked in taken or playlist.get_channel_by_url(parked):
        number += 1
        parked = f"{base}{number}"
    return parked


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
