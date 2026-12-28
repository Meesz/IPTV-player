"""Saved channels, zapping and resuming when a source's stream addresses change."""

# ruff: noqa: F811  (the wiring tests' fixtures are imported, then named as arguments)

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


def test_rows_that_become_equal_are_merged_keeping_order_and_the_latest_date(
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

    assert _saved(loaded_window) == ([NEWS_URL], [NEWS_URL])
    assert history.get_recent_channels()[0].last_played_at == 200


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
