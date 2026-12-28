"""Saved channels, zapping and resuming when a source's stream addresses change."""

# ruff: noqa: F811  (the wiring tests' fixtures are imported, then named as arguments)

import random
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication
from test_main_window_wiring import (  # noqa: F401  (fixtures)
    NEWS_URL,
    _HoldPool,
    _reload_settings,
    _wait_for_render,
    db_path,
    held,
    loaded_window,
    make_window,
    other_playlist_file,
    played_urls,
    playlist_file,
)

from core.errors import RepositoryError
from core.models import Channel, ChannelQuery, Playlist, PlaylistReference, PlaylistSourceType
from core.services.playlist_service import PlaylistService
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.settings_repository import SettingsRepository
from infra.db.sqlite_connection import SQLiteConnection
from ui.widgets.left_panel import _unsaved_source


def _source(path: Path) -> PlaylistReference:
    return PlaylistReference(name=path.name, path=str(path), source_type=PlaylistSourceType.FILE)


def _rotate(path: Path, token: str = "t2") -> None:
    """The same channels under new stream URLs, as after a new token."""
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("news-one", f"news-{token}").replace("sport-one", f"sport-{token}"), "utf-8")


def _reload(qapp, window, path: Path) -> None:
    window.playlist_controller.load_playlist(_source(path))
    _wait_for_render(qapp, window)


def _channel(window, name: str) -> Channel:
    return next(c for c in window.playlist_controller.get_current_playlist().channels if c.name == name)


def _saved(window) -> tuple[list[str], list[str]]:
    favorites = window.favorites_controller.get_favorites()
    recent = window.history_controller.get_recent_channels()
    return [c.url for c in favorites], [c.url for c in recent]


def _press(window, key, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
    QApplication.sendEvent(window, QKeyEvent(QEvent.Type.KeyPress, key, modifiers))


def test_reload_with_new_urls_moves_favorites_history_and_last_channel(
    qapp, loaded_window, db_path, playlist_file, played_urls
):
    news = _channel(loaded_window, "News One")
    loaded_window._toggle_favorite(news)
    loaded_window._on_channel_selected(_channel(loaded_window, "Sport One"))
    loaded_window._on_channel_selected(news)

    _rotate(playlist_file)
    _reload(qapp, loaded_window, playlist_file)

    new_news, new_sport = "http://streams.example/news-t2", "http://streams.example/sport-t2"
    favorites, recent = _saved(loaded_window)
    assert favorites == [new_news]
    assert sorted(recent) == [new_news, new_sport]
    assert _reload_settings(db_path).settings.last_channel_url == new_news
    loaded_window._play_previous_channel()
    assert played_urls[-1] == new_sport


def test_restart_resumes_the_channel_under_its_new_url(
    qapp, make_window, loaded_window, db_path, playlist_file, played_urls
):
    loaded_window._on_channel_selected(_channel(loaded_window, "News One"))
    loaded_window.close()
    played_urls.clear()
    _rotate(playlist_file)

    window = make_window(db_path)
    _wait_for_render(qapp, window)

    assert played_urls == ["http://streams.example/news-t2"]


def test_saved_rows_without_exactly_one_namesake_are_left_alone(qapp, loaded_window, db_path, playlist_file):
    loaded_window._toggle_favorite(_channel(loaded_window, "News One"))
    loaded_window._toggle_favorite(_channel(loaded_window, "Sport One"))
    playlist_file.write_text(
        '#EXTM3U\n#EXTINF:-1 group-title="News",News One\nhttp://streams.example/a\n'
        '#EXTINF:-1 group-title="News",News One\nhttp://streams.example/b\n',
        encoding="utf-8",
    )

    _reload(qapp, loaded_window, playlist_file)

    assert sorted(_saved(loaded_window)[0]) == [NEWS_URL, "http://streams.example/sport-one"]


def test_rows_wanting_the_same_address_both_survive_and_the_latest_one_moves(
    qapp, loaded_window, db_path, playlist_file
):
    identity = _source(playlist_file).source_identity
    database = SQLiteConnection(db_path=db_path)
    favorites, history = FavoritesRepository(database), HistoryRepository(database)
    for token, played_at in (("old", 100), ("older", 200)):
        channel = Channel("News One", f"http://x/{token}", "News", playlist_path=identity)
        favorites.add_favorite(channel)
        history.record_channel(channel, identity, played_at)

    _reload(qapp, loaded_window, playlist_file)

    assert _saved(loaded_window) == ([NEWS_URL, "http://x/older"], [NEWS_URL, "http://x/old"])
    assert history.get_recent_channels()[0].last_played_at == 200


class _Saved:
    """A temporary database with saved rows for one M3U source."""

    def __init__(self, folder: Path):
        self.db = SQLiteConnection(db_path=folder / "saved.db")
        self.repository = PlaylistRepository(self.db)
        self.favorites = FavoritesRepository(self.db)
        self.history = HistoryRepository(self.db)
        self.settings = SettingsRepository(self.db)
        self.reference = _source(folder / "list.m3u")
        self.identity = self.reference.source_identity

    def playlist(self, *entries: tuple[str, str], group: str = "News") -> Playlist:
        channels = [Channel(name, url, group, playlist_path=self.identity) for name, url in entries]
        return Playlist("list", source_path=self.identity, source_reference=self.reference, channels=channels)

    def star(self, *entries: tuple[str, str]) -> None:
        for name, url in entries:
            self.favorites.add_favorite(Channel(name, url, "News", playlist_path=self.identity))

    def played(self, *entries: tuple[str, str]) -> None:
        for played_at, (name, url) in enumerate(entries, start=1):
            self.history.record_channel(Channel(name, url, "News"), self.identity, played_at)

    def rows(self, table: str) -> list[dict]:
        with self.db.get_connection() as conn:
            return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def pairs(self, table: str) -> list[tuple[str, str]]:
        return [(row["name"], row["url"]) for row in self.rows(table)]


@pytest.fixture
def saved(tmp_path) -> _Saved:
    return _Saved(tmp_path)


def test_a_removed_entry_that_shifts_the_addresses_deletes_nothing(saved):
    rows = [("A", "http://x/1"), ("B", "http://x/2"), ("C", "http://x/3")]
    saved.star(*rows)
    saved.played(*rows)
    playlist = saved.playlist(("B", "http://x/1"), ("C", "http://x/2"))

    playlist.relinked_urls = saved.repository.relink_source_data(playlist)

    parked = [("A", "http://x/1#unlisted"), ("B", "http://x/1"), ("C", "http://x/2")]
    assert saved.pairs("favorites") == parked
    assert saved.pairs("recent_channels") == parked
    assert [playlist.locate(url, name, "News").url for name, url in parked[1:]] == ["http://x/1", "http://x/2"]
    assert playlist.locate("http://x/1#unlisted", "A", "News") is None


def test_a_parked_row_decides_the_resume_address_and_the_same_list_changes_nothing_more(saved):
    saved.star(("A", "http://x/1"), ("B", "http://x/2"))
    saved.played(("B", "http://x/2"), ("A", "http://x/1"))
    saved.settings.save_setting("last_channel_url", "http://x/1")
    playlist = saved.playlist(("B", "http://x/1"))

    playlist.relinked_urls = saved.repository.relink_source_data(playlist)

    assert saved.settings.get_setting("last_channel_url") == "http://x/1#unlisted"
    assert playlist.locate("http://x/1", "", "") is None
    before = saved.rows("favorites"), saved.rows("recent_channels")
    with saved.db.get_connection() as observer:
        version = observer.execute("PRAGMA data_version").fetchone()[0]
        saved.repository.relink_source_data(playlist)
        assert observer.execute("PRAGMA data_version").fetchone()[0] == version
    assert (saved.rows("favorites"), saved.rows("recent_channels")) == before


def test_a_parked_row_moves_back_to_its_channel_when_it_is_listed_again(saved):
    saved.star(("A", "http://x/1"), ("B", "http://x/2"))
    saved.repository.relink_source_data(saved.playlist(("B", "http://x/1")))

    saved.repository.relink_source_data(saved.playlist(("B", "http://x/1"), ("A", "http://x/3")))

    assert saved.pairs("favorites") == [("A", "http://x/3"), ("B", "http://x/1")]


def test_parking_skips_a_taken_address_and_never_piles_up_fragments(saved):
    saved.star(("A", "http://x/1#unlisted"), ("B", "http://x/2"))

    saved.repository.relink_source_data(saved.playlist(("B", "http://x/1#unlisted")))

    assert saved.pairs("favorites") == [("A", "http://x/1#unlisted2"), ("B", "http://x/1#unlisted")]


def test_a_lone_row_at_a_reused_address_stays_as_it_is(saved):
    saved.star(("A", "http://x/1"))

    assert saved.repository.relink_source_data(saved.playlist(("Renamed", "http://x/1"))) == {}

    assert saved.pairs("favorites") == [("A", "http://x/1")]


def test_a_row_listed_at_a_shared_address_is_never_parked(saved):
    saved.star(("X", "http://x/1"), ("Y", "http://x/2"))

    saved.repository.relink_source_data(saved.playlist(("X", "http://x/1"), ("Y", "http://x/1")))

    assert saved.pairs("favorites") == [("X", "http://x/1"), ("Y", "http://x/2")]


def test_an_entry_inserted_in_front_moves_the_whole_chain(saved):
    rows = [("A", "http://x/1"), ("B", "http://x/2"), ("C", "http://x/3")]
    saved.star(*rows)
    saved.played(*rows)
    saved.settings.save_setting("last_channel_url", "http://x/1")
    before = saved.rows("favorites"), saved.rows("recent_channels")
    playlist = saved.playlist(("New", "http://x/1"), ("A", "http://x/2"), ("B", "http://x/3"), ("C", "http://x/4"))

    saved.repository.relink_source_data(playlist)

    shifted = [("A", "http://x/2"), ("B", "http://x/3"), ("C", "http://x/4")]
    assert saved.pairs("favorites") == shifted
    assert saved.pairs("recent_channels") == shifted
    assert saved.settings.get_setting("last_channel_url") == "http://x/2"
    after = saved.rows("favorites"), saved.rows("recent_channels")
    assert [[{**row, "url": ""} for row in table] for table in after] == [
        [{**row, "url": ""} for row in table] for table in before
    ]


def test_two_channels_that_swap_addresses_swap_their_rows(saved):
    saved.star(("A", "http://x/1"), ("B", "http://x/2"))

    saved.repository.relink_source_data(saved.playlist(("A", "http://x/2"), ("B", "http://x/1")))

    assert saved.pairs("favorites") == [("A", "http://x/2"), ("B", "http://x/1")]


def test_the_placeholder_name_of_untitled_entries_is_no_namesake(saved):
    saved.star(("Unknown Channel", "http://x/1"))
    playlist = saved.playlist(("Unknown Channel", "http://x/2"))

    assert saved.repository.relink_source_data(playlist) == {}

    assert saved.pairs("favorites") == [("Unknown Channel", "http://x/1")]
    assert playlist.find_namesake("Unknown Channel", "News") is None


def test_xtream_sources_are_left_to_their_own_rebinder(saved):
    saved.star(("A", "http://x/1"))
    playlist = saved.playlist(("A", "http://x/2"))
    playlist.source_reference = PlaylistReference(name="p", source_type=PlaylistSourceType.XTREAM)

    assert saved.repository.relink_source_data(playlist) == {}
    assert saved.pairs("favorites") == [("A", "http://x/1")]


def test_favorite_and_history_that_disagree_on_the_name_each_follow_their_own(saved):
    saved.star(("A", "http://x/1"))
    saved.played(("B", "http://x/1"))
    saved.settings.save_setting("last_channel_url", "http://x/1")
    playlist = saved.playlist(("B", "http://x/1"), ("A", "http://x/2"))

    playlist.relinked_urls = saved.repository.relink_source_data(playlist)

    assert saved.pairs("favorites") == [("A", "http://x/2")]
    assert saved.pairs("recent_channels") == [("B", "http://x/1")]
    # History says what was playing.
    assert saved.settings.get_setting("last_channel_url") == "http://x/1"
    assert playlist.locate("http://x/1", "", "").name == "B"
    assert playlist.locate("http://x/1", "A", "News").url == "http://x/2"


def test_a_twin_that_is_missing_once_keeps_both_saved_rows(saved):
    saved.star(("A", "http://x/1"), ("A", "http://x/2"))
    saved.played(("A", "http://x/1"), ("A", "http://x/2"))

    saved.repository.relink_source_data(saved.playlist(("A", "http://x/3")))

    assert saved.pairs("favorites") == [("A", "http://x/3"), ("A", "http://x/2")]
    assert saved.pairs("recent_channels") == [("A", "http://x/1"), ("A", "http://x/3")]


def test_nothing_to_move_does_not_wait_for_a_locked_database(saved, monkeypatch):
    saved.star(("A", "http://x/1"))
    monkeypatch.setattr("infra.db.sqlite_connection.BUSY_TIMEOUT_SECONDS", 0.1)
    writer = sqlite3.connect(saved.db.db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert saved.repository.relink_source_data(saved.playlist(("A", "http://x/1"))) == {}
    finally:
        writer.close()


def test_random_playlists_never_lose_or_misfile_a_saved_row(tmp_path):
    random_ = random.Random(20261228)
    names, groups = ["A", "B", "C", "D", "E", "Unknown Channel"], ["News", "Sport"]
    urls = [f"http://x/{number}" for number in range(9)]
    saved = _Saved(tmp_path)
    moved_rows = parked_rows = 0
    for _ in range(150):
        with saved.db.transaction() as conn:
            conn.execute("DELETE FROM favorites")
            conn.execute("DELETE FROM recent_channels")
        for url in random_.sample(urls, random_.randint(1, 6)):
            saved.favorites.add_favorite(
                Channel(random_.choice(names), url, random_.choice(groups), playlist_path=saved.identity)
            )
        for url in random_.sample(urls, random_.randint(1, 6)):
            channel = Channel(random_.choice(names), url, random_.choice(groups))
            saved.history.record_channel(channel, saved.identity, random_.randint(1, 50))
        # A shift of the saved rows themselves (with omissions), plus random entries.
        rows = saved.rows("favorites")
        shift = random_.randint(0, 2)
        entries = [
            (row["name"], row["group_name"], urls[(urls.index(row["url"]) + shift) % len(urls)])
            for row in rows
            if random_.random() < 0.8
        ]
        entries += [
            (random_.choice(names), random_.choice(groups), random_.choice(urls)) for _ in range(random_.randint(0, 3))
        ]
        random_.shuffle(entries)
        playlist = saved.playlist()
        for name, group, url in entries:
            playlist.add_channel(Channel(name, url, group))
        before = {table: saved.rows(table) for table in ("favorites", "recent_channels")}

        saved.repository.relink_source_data(playlist)

        for table, old_rows in before.items():
            new_rows = saved.rows(table)
            assert len(new_rows) == len(old_rows)
            assert [{**row, "url": ""} for row in new_rows] == [{**row, "url": ""} for row in old_rows]
            assert len({row["url"] for row in new_rows}) == len(new_rows)
            listed = {(name, url) for name, _group, url in entries}
            holders = {row["url"]: row["name"] for row in new_rows}
            for old, new in zip(old_rows, new_rows, strict=True):
                if new["url"] != old["url"]:
                    assert (old["name"], old["url"]) not in listed
                    if new["url"] == old["url"] + "#unlisted":
                        parked_rows += 1
                        assert old["url"] in holders  # parked only to make room
                    else:
                        moved_rows += 1
                        assert (new["name"], new["group_name"], new["url"]) in entries
                        assert new["name"] != "Unknown Channel"
                # Whoever can move finds its address free, or held by a row that is listed there.
                namesake = playlist.find_namesake(old["name"], old["group_name"])
                if (old["name"], old["url"]) not in listed and namesake is not None:
                    assert (holders.get(namesake.url), namesake.url) in listed
        after = {table: saved.rows(table) for table in before}
        saved.repository.relink_source_data(playlist)
        assert {table: saved.rows(table) for table in before} == after
    assert moved_rows > 50
    assert parked_rows > 10


def _lose_the_first_channel(qapp, window, path: Path, *played: str) -> None:
    """Star and play A, B and C, then reload a list without A that reuses its address and B's."""
    _write(path, ("A", "1"), ("B", "2"), ("C", "3"))
    _reload(qapp, window, path)
    for name in "ABC":
        window._toggle_favorite(_channel(window, name))
    for name in played:
        window._on_channel_selected(_channel(window, name))
    _write(path, ("B", "1"), ("C", "2"))
    _reload(qapp, window, path)


def _names(channels: list[Channel]) -> list[str]:
    return sorted(c.name for c in channels)


def test_page_down_in_favorites_moves_on_past_a_channel_that_followed(qapp, loaded_window, playlist_file, played_urls):
    _lose_the_first_channel(qapp, loaded_window, playlist_file, "B")
    loaded_window.left_panel.tabs.setCurrentIndex(1)

    loaded_window._step_channel(1)

    assert played_urls[-1] == "http://streams.example/2"
    assert loaded_window._current_channel.name == "C"


def test_playing_a_moved_channel_keeps_the_history_of_the_others(qapp, loaded_window, playlist_file):
    _lose_the_first_channel(qapp, loaded_window, playlist_file, "A", "C", "B")

    loaded_window._on_channel_selected(_channel(loaded_window, "C"))

    assert _names(loaded_window.history_controller.get_recent_channels()) == ["A", "B", "C"]


def test_unstarring_a_moved_channel_keeps_the_favorite_that_is_gone(
    qapp, loaded_window, playlist_file, played_urls, monkeypatch
):
    _lose_the_first_channel(qapp, loaded_window, playlist_file)
    toasts = []
    monkeypatch.setattr(loaded_window, "show_notification", lambda message, *a, **k: toasts.append(message))

    loaded_window._toggle_favorite(_channel(loaded_window, "B"))

    remaining = loaded_window.favorites_controller.get_favorites()
    assert _names(remaining) == ["A", "C"]
    loaded_window._on_channel_selected(next(c for c in remaining if c.name == "A"))
    assert played_urls == []
    assert "no longer listed" in toasts[-1]


def test_restart_resumes_the_last_channel_not_its_neighbour(
    qapp, make_window, loaded_window, db_path, playlist_file, played_urls
):
    _lose_the_first_channel(qapp, loaded_window, playlist_file, "A", "B", "C")
    loaded_window.close()
    played_urls.clear()

    window = make_window(db_path)
    _wait_for_render(qapp, window)

    assert played_urls == ["http://streams.example/2"]
    assert window._current_channel.name == "C"


def test_a_failed_relink_write_changes_no_row_and_the_load_goes_on(
    qapp, loaded_window, db_path, playlist_file, monkeypatch
):
    loaded_window._toggle_favorite(_channel(loaded_window, "News One"))
    loaded_window._on_channel_selected(_channel(loaded_window, "Sport One"))
    with SQLiteConnection(db_path=db_path).get_connection() as conn:
        conn.execute("CREATE TRIGGER fail BEFORE UPDATE ON recent_channels BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    toasts = []
    monkeypatch.setattr(loaded_window, "show_notification", lambda message, *a, **k: toasts.append(message))

    _rotate(playlist_file)
    _reload(qapp, loaded_window, playlist_file)

    assert _saved(loaded_window) == ([NEWS_URL], ["http://streams.example/sport-one"])
    assert _channel(loaded_window, "News One").url == "http://streams.example/news-t2"
    assert any("could not be updated" in message for message in toasts)


def _write(path: Path, *entries: tuple[str, str]) -> None:
    lines = [f'#EXTINF:-1 group-title="News",{name}\nhttp://streams.example/{token}\n' for name, token in entries]
    path.write_text("#EXTM3U\n" + "".join(lines), encoding="utf-8")


def test_reused_addresses_never_start_or_star_another_channel(qapp, loaded_window, playlist_file, played_urls):
    _write(playlist_file, ("A", "1"), ("B", "2"))
    _reload(qapp, loaded_window, playlist_file)
    loaded_window._toggle_favorite(_channel(loaded_window, "B"))
    loaded_window._on_channel_selected(_channel(loaded_window, "A"))
    loaded_window._on_channel_selected(_channel(loaded_window, "B"))
    loaded_window._zap_key = loaded_window._current_channel.identity_key()
    stale = loaded_window.favorites_controller.get_favorites()[0]

    _write(playlist_file, ("New", "1"), ("A", "2"), ("B", "3"))
    _reload(qapp, loaded_window, playlist_file)

    assert loaded_window._current_channel.url == loaded_window._zap_key[0] == "http://streams.example/3"
    assert loaded_window._previous_channel.url == "http://streams.example/2"
    starred = [
        c.name
        for c in loaded_window.playlist_controller.get_current_playlist().channels
        if loaded_window._is_favorite(c)
    ]
    assert starred == ["B"]
    loaded_window._on_channel_selected(stale)  # its address now belongs to A
    assert played_urls[-1] == "http://streams.example/3"


def test_unchanged_saved_rows_are_not_written(qapp, loaded_window, db_path, playlist_file):
    loaded_window._toggle_favorite(_channel(loaded_window, "News One"))
    playlist = loaded_window.playlist_controller.get_current_playlist()
    database = SQLiteConnection(db_path=db_path)
    with database.get_connection() as observer:
        before = observer.execute("PRAGMA data_version").fetchone()[0]
        loaded_window.playlist_controller.service.relink_saved_rows(playlist)
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before


def test_clicking_a_saved_channel_that_is_gone_does_not_play_its_dead_url(loaded_window, played_urls, monkeypatch):
    identity = loaded_window.playlist_controller.get_current_playlist().source_path
    toasts = []
    monkeypatch.setattr(loaded_window, "show_notification", lambda message, *a, **k: toasts.append(message))

    loaded_window._on_channel_selected(Channel("Gone", "http://x/dead", "News", playlist_path=identity))
    loaded_window._on_channel_selected(Channel("News One", "http://x/dead", "News", playlist_path=identity))

    assert played_urls == [NEWS_URL]
    assert "no longer listed" in toasts[0]


def test_saving_a_library_without_the_remembered_source_forgets_its_channels(loaded_window):
    loaded_window._last_played = Channel("Old", "http://x/old", playlist_path="file::/gone.m3u")
    loaded_window._previous_channel = loaded_window._last_played
    saved = loaded_window.playlist_controller.get_saved_playlists()

    assert loaded_window._save_playlists_from_dialog(saved, {})

    assert loaded_window._previous_channel is None
    assert loaded_window._last_played is None


@pytest.fixture
def fullscreen(loaded_window, monkeypatch):
    player = loaded_window.right_panel.player_widget
    player.is_fullscreen = True

    def leave():
        player.is_fullscreen = False
        player.end_notice()

    monkeypatch.setattr(player, "_exit_fullscreen", leave)
    return player


def test_stop_keeps_fullscreen_only_while_a_channel_follows_and_leaving_shows_the_window(loaded_window):
    player = loaded_window.right_panel.player_widget
    player.vlc_available, player.player = True, MagicMock()
    player.player.is_playing.return_value = True
    assert player.toggle_fullscreen()

    player.show_notice("Loading other")
    player.stop()
    assert player.is_fullscreen
    assert player.placeholder.text() == "Loading other"

    player.toggle_fullscreen()  # what Esc does
    assert not player.is_fullscreen
    assert player.placeholder.text() != "Loading other"

    player.toggle_fullscreen()
    player.stop()
    assert not player.is_fullscreen


def test_carried_over_channel_is_remembered_without_any_history(
    qapp, loaded_window, db_path, playlist_file, played_urls
):
    loaded_window._on_channel_selected(_channel(loaded_window, "Sport One"))
    loaded_window._on_channel_selected(_channel(loaded_window, "News One"))
    loaded_window.history_controller.clear()

    _rotate(playlist_file)
    _reload(qapp, loaded_window, playlist_file)

    assert _reload_settings(db_path).settings.last_channel_url == "http://streams.example/news-t2"
    assert loaded_window._previous_channel.url == "http://streams.example/sport-t2"


@pytest.fixture
def other_channel(loaded_window, other_playlist_file):
    reference = _source(other_playlist_file)
    loaded_window.playlist_controller.save_playlist_reference(reference)
    return Channel("News Two", "http://streams.example/two", "News", playlist_path=reference.source_identity)


def test_switching_source_in_fullscreen_stays_there_and_names_the_source(
    qapp, loaded_window, held: _HoldPool, fullscreen, other_channel, other_playlist_file
):
    other_playlist_file.write_text(
        '#EXTM3U\n#EXTINF:-1 group-title="News",News Two\nhttp://streams.example/two\n', encoding="utf-8"
    )
    loaded_window._on_channel_selected(other_channel)

    assert fullscreen.placeholder.text() == f"Loading {other_playlist_file.name}"
    held.run_next()
    _wait_for_render(qapp, loaded_window)

    assert fullscreen.is_fullscreen
    assert not fullscreen.placeholder.text().startswith("Loading")


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "not listed"])
def test_fullscreen_is_left_when_the_channel_cannot_follow(
    qapp, loaded_window, held: _HoldPool, fullscreen, other_channel, other_playlist_file, outcome
):
    if outcome == "failed":
        other_playlist_file.unlink()
    elif outcome == "not listed":
        other_playlist_file.write_text("#EXTM3U\n#EXTINF:-1,Else\nhttp://x/else\n", encoding="utf-8")
    loaded_window._on_channel_selected(other_channel)

    if outcome == "cancelled":
        loaded_window._on_loading_cancel_requested()
    else:
        held.run_next()
        for _ in range(50):
            qapp.processEvents()

    assert not fullscreen.is_fullscreen
    assert not fullscreen.placeholder.text().startswith("Loading")


def test_library_save_that_cannot_read_the_active_source_drops_the_stale_list(loaded_window, monkeypatch):
    saved = loaded_window.playlist_controller.get_saved_playlists()

    def unreadable(_identity):
        raise RepositoryError("disk")

    monkeypatch.setattr(loaded_window.playlist_controller, "get_saved_playlist_by_identity", unreadable)

    def save_and_close(dialog):
        assert loaded_window._save_playlists_from_dialog(saved, {})
        return 0

    monkeypatch.setattr("ui.windows.main_window.PlaylistManagerDialog.exec", save_and_close)
    loaded_window._open_playlist_manager()

    assert loaded_window.playlist_controller.get_current_playlist() is None
    assert loaded_window.left_panel.channel_list.channel_model.rowCount() == 0


def test_zapping_another_list_renews_the_recent_order(loaded_window):
    loaded_window._recent_walk = [_channel(loaded_window, "News One")]
    loaded_window.left_panel.tabs.setCurrentIndex(0)

    loaded_window._step_channel(1)

    assert loaded_window._recent_walk == []


def test_previous_channel_survives_an_unreadable_history(loaded_window, monkeypatch):
    def unreadable(**_kwargs):
        raise RepositoryError("disk")

    monkeypatch.setattr(loaded_window.history_controller, "get_recent_channels", unreadable)

    loaded_window._play_previous_channel()


def test_unknown_key_code_with_control_is_ignored(loaded_window):
    _press(loaded_window, 0x0EADBEEF, Qt.KeyboardModifier.ControlModifier)
    assert loaded_window._shortcut_for(loaded_window, 0x0EADBEEF, Qt.KeyboardModifier.ControlModifier) is None


def test_ctrl_l_shows_a_hidden_library_panel(loaded_window):
    action = loaded_window.menu_bar.show_library_panel_action
    action.setChecked(False)

    _press(loaded_window, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)

    assert action.isChecked()
    assert not loaded_window.left_panel.isHidden()


def test_focus_returns_to_the_channel_list_after_a_load(qapp, loaded_window, playlist_file):
    loaded_window.show()
    channel_list = loaded_window.left_panel.channel_list
    channel_list.setFocus()

    _reload(qapp, loaded_window, playlist_file)

    assert loaded_window.focusWidget() is channel_list


def test_theme_menu_stays_enabled_and_works_during_a_load(loaded_window, held: _HoldPool, playlist_file):
    loaded_window.playlist_controller.load_playlist(_source(playlist_file))
    assert loaded_window.menu_bar.theme_menu.isEnabled()

    loaded_window.menu_bar.theme_actions["light"].trigger()

    assert loaded_window._theme == "light"


def test_theme_still_changes_when_settings_cannot_be_saved(loaded_window, monkeypatch):
    def fail(*_args):
        raise RepositoryError("disk full")

    toasts = []
    monkeypatch.setattr(loaded_window, "show_notification", lambda message, *a, **k: toasts.append(message))
    monkeypatch.setattr(loaded_window.settings_controller.service.repository, "save_settings", fail)

    loaded_window.menu_bar.theme_actions["light"].trigger()

    assert loaded_window._theme == "light"
    assert "Could not save your settings" in toasts[0]


@pytest.mark.parametrize(
    ("query", "name"), [("lodz", "Łódź"), ("tromso", "Tromsø"), ("aero", "Ærø"), ("ærø", "Ærø"), ("Łódź", "Łódź")]
)
def test_search_folds_letters_that_do_not_decompose(query, name):
    service = PlaylistService(object())  # type: ignore[arg-type]
    playlist = Playlist(name="p", channels=[Channel(name, "http://x/1"), Channel("Other", "http://x/2")])

    found = service.query_channels(playlist, ChannelQuery(text=query))

    assert [channel.name for channel in found] == [name]


def test_unsaved_xtream_source_label_hides_typed_userinfo():
    label = _unsaved_source("xtream::http://someone:secret@host.example::accountname")

    assert "someone" not in label
    assert "secret" not in label
    assert "accountname" not in label
    assert "host.example" in label
