"""Headless MainWindow wiring: the real app.main.create_window on a tmp_path SQLite file, VLC disabled.

Covers load -> settings/library, channel activation -> play/last channel/history,
favourite toggle, close -> UI state persisted and restart restore (docs/archive/TEST_AUDIT.md F6).
"""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QContextMenuEvent, QFont, QKeyEvent, QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel, QMenu, QMessageBox, QPushButton, QWidget

from app import main as app_main
from core.errors import RepositoryError
from core.models import Channel, Playlist, PlaylistReference, PlaylistSourceType, Program, XtreamCredentials
from core.services.epg_service import EPGService
from core.services.settings_service import SettingsService
from infra.db.epg_repository import EPGRepository
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.settings_repository import SettingsRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.playback.vlc_backend import VLCBackend
from infra.providers.xtream_client import XtreamAuth, XtreamClient
from ui.controllers.epg_controller import EPGController
from ui.styles.themes import Themes
from ui.widgets.notification import NotificationType
from ui.widgets.player_widget import PlayerWidget
from ui.windows import main_window as main_window_module
from ui.windows.main_window import MainWindow

M3U = """#EXTM3U
#EXTINF:-1 tvg-id="news.one" group-title="News",News One
http://streams.example/news-one
#EXTINF:-1 tvg-id="sport.one" group-title="Sports",Sport One
http://streams.example/sport-one
"""
NEWS_URL = "http://streams.example/news-one"


class _SyncPool:
    """Stands in for QThreadPool so background loads run inline."""

    def start(self, worker) -> None:
        worker.run()


def _build_window(db_path: Path) -> MainWindow:
    """Build through the real app factory, so wiring drift in app.main.create_window fails here."""
    window = app_main.create_window()
    assert window.settings_controller.service.repository.db.db_path == db_path
    window.playlist_controller._thread_pool = _SyncPool()
    return window


def _pump_until(qapp, condition, attempts: int = 200) -> None:
    for _ in range(attempts):
        qapp.processEvents()
        if condition():
            return
    pytest.fail("condition not reached while processing Qt events")


def _wait_for_render(qapp, window: MainWindow) -> None:
    _pump_until(
        qapp,
        lambda: (
            window.playlist_controller.get_current_playlist() is not None
            and window._load is None
            and window.left_panel.channel_list.channel_model.rowCount() > 0
        ),
    )


def _reload_settings(db_path: Path) -> SettingsService:
    return SettingsService(SettingsRepository(SQLiteConnection(db_path=db_path)))


@pytest.fixture
def playlist_file(tmp_path) -> Path:
    path = tmp_path / "wiring.m3u"
    path.write_text(M3U, encoding="utf-8")
    return path


@pytest.fixture
def file_identity(playlist_file) -> str:
    return PlaylistReference(
        name=playlist_file.name, path=str(playlist_file), source_type=PlaylistSourceType.FILE
    ).source_identity


@pytest.fixture
def db_path(isolated_home) -> Path:
    """The app's default database; conftest's isolated_home keeps it under tmp_path."""
    return isolated_home / ".simple_iptv" / "database.db"


@pytest.fixture
def played_urls(monkeypatch) -> list[str]:
    """Disable VLC and record what the player widget is asked to play."""
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (False, "VLC disabled in tests")))
    played: list[str] = []
    monkeypatch.setattr(PlayerWidget, "play", lambda self, url, **_kwargs: played.append(url))
    return played


@pytest.fixture
def make_window(qapp, played_urls):
    windows: list[MainWindow] = []

    def factory(path: Path) -> MainWindow:
        window = _build_window(path)
        windows.append(window)
        return window

    yield factory
    for window in windows:
        window.close()
        window.left_panel.cancel_channel_population()
        window.deleteLater()
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def loaded_window(qapp, make_window, db_path, playlist_file):
    window = make_window(db_path)
    window.playlist_controller.load_playlist(str(playlist_file))
    _wait_for_render(qapp, window)
    return window


def _activate_first_channel(qapp, window: MainWindow):
    view = window.left_panel.channel_list
    index = view.channel_model.index(0)
    channel = view.channel_model.channel_at(0)
    view.doubleClicked.emit(index)
    qapp.processEvents()
    return channel


def test_loading_playlist_populates_list_settings_and_library(loaded_window, db_path, playlist_file, file_identity):
    window = loaded_window

    assert window.left_panel.channel_list.channel_model.rowCount() == 2
    settings = _reload_settings(db_path).settings
    assert settings.last_playlist_identity == file_identity
    assert settings.last_playlist_source_type == "file"
    assert settings.last_playlist_path == str(playlist_file)
    saved = PlaylistRepository(SQLiteConnection(db_path=db_path)).get_playlist_by_identity(file_identity)
    assert saved is not None
    assert saved.path == str(playlist_file)


def test_channel_sharing_its_url_keeps_its_name_after_reload_and_source_switch(
    qapp, make_window, db_path, playlist_file, tmp_path, played_urls
):
    url = "http://streams.example/shared"
    twins = tmp_path / "twins.m3u"
    twins.write_text(
        f'#EXTM3U\n#EXTINF:-1 group-title="One",Alpha\n{url}\n#EXTINF:-1 group-title="Two",Beta\n{url}\n',
        encoding="utf-8",
    )
    window = make_window(db_path)
    window.playlist_controller.load_playlist(str(twins))
    _wait_for_render(qapp, window)
    alpha = _activate_first_channel(qapp, window)
    assert alpha.name == "Alpha"

    window.playlist_controller.load_playlist(str(twins))
    _pump_until(qapp, lambda: window._load is None)
    assert (window._current_channel.name, window._current_channel.group) == ("Alpha", "One")

    window.playlist_controller.load_playlist(str(playlist_file))
    _pump_until(qapp, lambda: window._load is None)
    played_urls.clear()
    window.left_panel.recent_list.channel_activated.emit(alpha)
    _pump_until(qapp, lambda: played_urls)

    assert (window._current_channel.name, window._current_channel.group) == ("Alpha", "One")


def test_pending_channel_follows_a_source_upgraded_to_https(loaded_window):
    old, new = (
        PlaylistReference(
            name="Provider",
            source_type=PlaylistSourceType.XTREAM,
            xtream=XtreamCredentials(f"{scheme}://host.example", "ann", "pw"),
        )
        for scheme in ("http", "https")
    )
    loaded_window._pending_channel_url = "http://host.example/live/ann/pw/7.ts"

    loaded_window._persist_playlist_state(
        Playlist(source_path=new.source_identity, source_reference=new, replaced_reference=old)
    )

    assert loaded_window._pending_channel_url == "https://host.example/live/ann/pw/7.ts"


def test_activating_channel_logs_name_but_never_stream_url(qapp, make_window, db_path, playlist_file, caplog):
    with caplog.at_level(logging.DEBUG):
        window = make_window(db_path)
        window.playlist_controller.load_playlist(str(playlist_file))
        _wait_for_render(qapp, window)
        channel = _activate_first_channel(qapp, window)

    assert f"Playing channel {channel.name!r}" in caplog.text
    assert "Playlist 'wiring.m3u' loaded: 2 channels" in caplog.text
    assert channel.url not in caplog.text


def test_activating_channel_plays_and_records_last_channel_and_history(
    qapp, loaded_window, db_path, played_urls, file_identity
):
    channel = _activate_first_channel(qapp, loaded_window)

    assert played_urls == [channel.url]
    assert _reload_settings(db_path).settings.last_channel_url == channel.url
    recent = HistoryRepository(SQLiteConnection(db_path=db_path)).get_recent_channels()
    assert [(c.url, c.playlist_path) for c in recent] == [(channel.url, file_identity)]


def test_favorite_button_toggles_current_channel(qapp, loaded_window, db_path):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    favorites = FavoritesRepository(SQLiteConnection(db_path=db_path))

    window.right_panel.favorite_button.click()
    qapp.processEvents()
    assert favorites.is_favorite(channel) is True

    window.right_panel.favorite_button.click()
    qapp.processEvents()
    assert favorites.is_favorite(channel) is False


def test_failed_saves_while_playing_show_toasts_and_keep_playing(
    qapp, loaded_window, db_path, played_urls, monkeypatch
):
    shown: list[str] = []
    monkeypatch.setattr(loaded_window, "show_notification", lambda message, *_args, **_kwargs: shown.append(message))
    with SQLiteConnection(db_path=db_path).get_connection() as conn:
        for table in ("settings", "recent_channels", "favorites"):
            conn.execute(f"CREATE TRIGGER fail_{table} BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'full'); END")

    channel = _activate_first_channel(qapp, loaded_window)
    loaded_window.right_panel.favorite_button.click()

    assert played_urls == [channel.url]
    assert [message.split(".")[0] for message in shown] == [
        "Could not save your settings",
        "Could not save this channel to your watch history",
        "Could not add this channel to your favorites",
    ]
    assert not any(channel.url in message for message in shown)


@pytest.mark.parametrize(("cached", "title"), [(True, "No guide data for this channel."), (False, "No guide loaded")])
def test_guide_cached_before_restart_is_not_reported_as_missing(make_window, db_path, cached, title):
    if cached:
        program = Program("Old", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 1, tzinfo=UTC))
        EPGRepository(SQLiteConnection(db_path=db_path)).save_all({"other": [program]})
    window = make_window(db_path)

    window._update_epg("missing")

    assert window.right_panel.epg_widget.status_label.text().startswith(title)


def test_window_that_could_not_read_settings_overwrites_nothing_on_close(qapp, make_window, db_path, monkeypatch):
    saved = {
        "theme": "light",
        "window_width": "1500",
        "window_height": "900",
        "splitter_sizes": "500,900",
        "search_text": "news",
        "selected_category": "Sports",
        "active_tab_index": "1",
        "left_panel_visible": "False",
        "is_muted": "True",
    }
    SettingsRepository(SQLiteConnection(db_path=db_path)).save_settings(saved)

    def unreadable(_repository):
        raise RepositoryError("unreadable")

    with monkeypatch.context() as patched:
        patched.setattr(SettingsRepository, "get_all", unreadable)
        window = make_window(db_path)
    window.show()
    window.resize(1100, 800)
    window.settings_controller.reload()
    window.right_panel.volume_slider.setValue(40)
    window.close()

    repository = SettingsRepository(SQLiteConnection(db_path=db_path))
    assert {key: repository.get_setting(key) for key in saved} == saved
    assert repository.get_setting("volume") == "40"


def test_failed_rebind_after_https_upgrade_keeps_the_old_entry_and_retries(
    qapp, make_window, db_path, played_urls, monkeypatch
):
    old = PlaylistReference(
        name="Provider",
        source_type=PlaylistSourceType.XTREAM,
        xtream=XtreamCredentials("http://host.example", "ann", "pw"),
    )
    db = SQLiteConnection(db_path=db_path)
    PlaylistRepository(db).upsert_playlist(old)
    # No saved restart target, so the window starts no load of its own.
    SettingsRepository(db).save_settings({"last_channel_url": "http://host.example/live/ann/pw/2.ts"})

    def authenticate(_client, credentials, **_kwargs):
        return XtreamAuth(replace(credentials.normalized(), server_url="https://host.example"), {})

    def answer(_client, _credentials, params, _cancel=None):
        if params["action"] == "get_live_categories":
            return []
        return [{"stream_id": number, "name": f"Channel {number}"} for number in (1, 2)]

    def refuse(*_args):
        raise RepositoryError("not moved")

    monkeypatch.setattr(XtreamClient, "validate_credentials", authenticate)
    monkeypatch.setattr(XtreamClient, "_request_json", answer)
    monkeypatch.setattr(EPGController, "load_epg_xtream", lambda *_args: True)
    monkeypatch.setattr(MainWindow, "show_notification", lambda *_args, **_kwargs: None)

    with monkeypatch.context() as patched:
        patched.setattr(PlaylistRepository, "rebind_source", refuse)
        window = make_window(db_path)
        window.playlist_controller.load_playlist(old)
        _wait_for_render(qapp, window)
        _pump_until(qapp, lambda: played_urls)

    assert played_urls == ["https://host.example/live/ann/pw/2.ts"]
    assert window._current_channel.playlist_path == old.source_identity
    assert [item.source_identity for item in PlaylistRepository(db).get_playlists()] == [old.source_identity]
    assert _reload_settings(db_path).settings.last_playlist_identity == old.source_identity

    window.playlist_controller.load_playlist(old)
    _pump_until(qapp, lambda: window._load is None)

    new_identity = "xtream::https://host.example::ann::ts"
    assert [item.source_identity for item in PlaylistRepository(db).get_playlists()] == [new_identity]
    assert _reload_settings(db_path).settings.last_playlist_identity == new_identity


def test_closing_window_persists_ui_state(qapp, loaded_window, db_path):
    window = loaded_window
    window.left_panel.category_combo.setCurrentText("Sports")
    window.left_panel.search_bar.setText("sport")
    window.left_panel.tabs.setCurrentIndex(1)
    qapp.processEvents()

    window.close()

    settings = _reload_settings(db_path).settings
    assert settings.selected_category == "Sports"
    assert settings.search_text == "sport"
    assert settings.active_tab_index == 1
    assert settings.splitter_sizes == tuple(window.splitter.sizes())


def test_category_picked_by_search_filters_list_and_survives_restart(qapp, make_window, loaded_window, db_path):
    combo = loaded_window.left_panel.category_combo
    combo.showPopup()
    combo.search_field.setText("spo")
    combo._choose_popup_index(combo.popup_list.currentIndex())
    _wait_for_render(qapp, loaded_window)

    model = loaded_window.left_panel.channel_list.channel_model
    assert [model.channel_at(row).name for row in range(model.rowCount())] == ["Sport One"]
    loaded_window.close()

    restarted = make_window(db_path)
    _wait_for_render(qapp, restarted)

    assert restarted.left_panel.category_combo.currentText() == "Sports"


def test_closing_window_reads_settings_before_shutdown_and_saves_after(loaded_window, monkeypatch):
    calls: list[str] = []
    real_snapshot = loaded_window._settings_snapshot
    real_save = loaded_window.settings_controller.save_settings

    def spy_snapshot():
        calls.append("read")
        return real_snapshot()

    def spy_save(values, **kwargs):
        calls.append("save")
        assert "is_muted" in values
        return real_save(values, **kwargs)

    monkeypatch.setattr(loaded_window, "_settings_snapshot", spy_snapshot)
    monkeypatch.setattr(loaded_window.settings_controller, "save_settings", spy_save)
    monkeypatch.setattr(loaded_window.right_panel.player_widget, "shutdown", lambda: calls.append("shutdown"))

    loaded_window.close()

    assert calls == ["read", "shutdown", "save"]


def test_closing_window_cancels_background_loads(loaded_window, monkeypatch):
    cancelled: list[str] = []
    monkeypatch.setattr(loaded_window.playlist_controller, "cancel_loading", lambda: cancelled.append("playlist"))
    monkeypatch.setattr(loaded_window.epg_controller, "cancel_loading", lambda: cancelled.append("epg"))

    loaded_window.close()

    assert sorted(cancelled) == ["epg", "playlist"]


def test_reloading_saved_playlist_keeps_its_library_name(qapp, make_window, db_path, playlist_file, file_identity):
    window = make_window(db_path)
    window.playlist_controller.save_playlist_reference(
        PlaylistReference(name="My TV", path=str(playlist_file), source_type=PlaylistSourceType.FILE)
    )

    for _ in range(2):
        window.playlist_controller.load_playlist(str(playlist_file))
        _wait_for_render(qapp, window)

    saved = window.playlist_controller.get_saved_playlist_by_identity(file_identity)
    assert saved is not None
    assert saved.name == "My TV"


def test_restart_restores_last_playlist_and_channel(
    qapp, make_window, loaded_window, db_path, played_urls, file_identity
):
    channel = _activate_first_channel(qapp, loaded_window)
    loaded_window.close()
    played_urls.clear()

    restarted = make_window(db_path)
    _wait_for_render(qapp, restarted)

    playlist = restarted.playlist_controller.get_current_playlist()
    assert playlist is not None
    assert playlist.source_reference.source_identity == file_identity
    assert played_urls == [channel.url]


XTREAM_PASSWORD = "s3cret-pass"


@pytest.fixture
def xtream_window(qapp, make_window, db_path, monkeypatch):
    """A window whose active playlist is an Xtream source; guide downloads are recorded, not fetched."""
    window = make_window(db_path)
    window.epg_controller._thread_pool = _SyncPool()
    requested: list[str] = []
    monkeypatch.setattr(EPGService, "load_epg_from_url", lambda self, url, **_kwargs: requested.append(url))
    reference = PlaylistReference(
        name="Provider",
        path="",
        source_type=PlaylistSourceType.XTREAM,
        xtream=XtreamCredentials("http://provider.example:8080/", "user", XTREAM_PASSWORD),
    )
    window.playlist_controller.service.set_current_playlist(
        Playlist(name="Provider", source_path=reference.source_identity, source_reference=reference)
    )
    window.requested_epg_urls = requested
    window.xtream_identity = reference.source_identity
    return window


def test_xtream_epg_url_targets_xmltv_endpoint():
    credentials = XtreamCredentials("http://provider.example:8080/player_api.php", " user ", "p&ss word")
    assert credentials.epg_url() == "http://provider.example:8080/xmltv.php?username=user&password=p%26ss+word"


def test_xtream_guide_auto_load_stores_no_password_in_settings(qapp, xtream_window, db_path):
    window = xtream_window
    window._auto_load_provider_guide()
    qapp.processEvents()

    assert window.requested_epg_urls == [
        f"http://provider.example:8080/xmltv.php?username=user&password={XTREAM_PASSWORD}"
    ]
    settings = _reload_settings(db_path).settings
    assert settings.last_epg_url == ""
    assert settings.last_epg_path == ""
    assert settings.last_epg_xtream_identity == window.xtream_identity
    assert window.menu_bar.epg_url_input.text() == ""
    # Holds only until a channel plays; see the last_channel_url test below.
    with SQLiteConnection(db_path=db_path).get_connection() as conn:
        stored_values = [row[0] for row in conn.execute("SELECT value FROM settings")]
    assert not any(XTREAM_PASSWORD in value for value in stored_values)


def test_playing_xtream_channel_stores_raw_stream_url_as_last_channel(qapp, xtream_window, db_path, played_urls):
    # Documented behaviour (docs/architecture.md): last_channel_url keeps the stream URL as-is,
    # so for Xtream it carries the password, which the playlists table already stores locally.
    window = xtream_window
    stream_url = f"http://provider.example:8080/live/user/{XTREAM_PASSWORD}/101.ts"
    window._play_channel(Channel(name="Provider One", url=stream_url, playlist_path=window.xtream_identity))

    assert played_urls == [stream_url]
    assert _reload_settings(db_path).settings.last_channel_url == stream_url


def test_xtream_guide_is_not_redownloaded_while_cache_is_fresh(qapp, xtream_window):
    window = xtream_window
    window._auto_load_provider_guide()
    qapp.processEvents()
    window._auto_load_provider_guide()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 1

    window.settings_controller.save_setting("last_epg_loaded_at", "2000-01-01 00:00")
    window._auto_load_provider_guide()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 2


def test_switching_xtream_provider_loads_new_guide_despite_fresh_cache(qapp, xtream_window):
    window = xtream_window
    window._auto_load_provider_guide()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 1

    other = PlaylistReference(
        name="Other Provider",
        path="",
        source_type=PlaylistSourceType.XTREAM,
        xtream=XtreamCredentials("http://other.example:8080/", "bob", "other-pass"),
    )
    window.playlist_controller.service.set_current_playlist(
        Playlist(name="Other Provider", source_path=other.source_identity, source_reference=other)
    )
    window._auto_load_provider_guide()
    qapp.processEvents()

    assert window.requested_epg_urls[1:] == ["http://other.example:8080/xmltv.php?username=bob&password=other-pass"]
    assert window.settings_controller.get_setting("last_epg_xtream_identity", "") == other.source_identity


def test_manual_guide_url_disables_xtream_auto_load(qapp, xtream_window):
    window = xtream_window
    window.settings_controller.save_setting("epg_url", "http://guide.example/epg.xml")
    window._auto_load_provider_guide()
    qapp.processEvents()
    assert window.requested_epg_urls == []


def test_refresh_and_empty_guide_field_fall_back_to_xtream_guide(qapp, xtream_window):
    window = xtream_window
    window._refresh_epg()
    qapp.processEvents()
    window.menu_bar.epg_url_input.clear()
    window._load_epg_url()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 2
    assert all("/xmltv.php?" in url for url in window.requested_epg_urls)


class _HoldPool:
    """Keeps background loads pending until the test runs them."""

    def __init__(self):
        self.workers = []

    def start(self, worker) -> None:
        self.workers.append(worker)

    def run_next(self) -> None:
        self.workers.pop(0).run()


def _file_source(path: Path) -> PlaylistReference:
    return PlaylistReference(name=path.name, path=str(path), source_type=PlaylistSourceType.FILE)


def _playlist_state_text(window: MainWindow) -> str:
    stacked, state = window.left_panel._collection_views[window.left_panel.channel_list]
    if stacked.currentWidget() is window.left_panel.channel_list:
        return ""
    return " | ".join(label.text() for label in state.findChildren(QLabel))


@pytest.fixture
def held(loaded_window) -> _HoldPool:
    pool = _HoldPool()
    loaded_window.playlist_controller._thread_pool = pool
    loaded_window.epg_controller._thread_pool = _HoldPool()
    return pool


@pytest.fixture
def stops(loaded_window, monkeypatch) -> list[bool]:
    stopped: list[bool] = []
    monkeypatch.setattr(loaded_window.right_panel.player_widget, "stop", lambda: stopped.append(True))
    return stopped


@pytest.fixture
def other_playlist_file(tmp_path) -> Path:
    path = tmp_path / "other.m3u"
    path.write_text("#EXTM3U\n#EXTINF:-1,Elsewhere\nhttp://streams.example/elsewhere\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("source", ["guide", "favorites", "history"])
def test_unrelated_errors_leave_the_playlist_load_alone(loaded_window, held, other_playlist_file, source):
    window = loaded_window
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    controller = {
        "guide": window.epg_controller,
        "favorites": window.favorites_controller,
        "history": window.history_controller,
    }[source]

    controller.error_occurred.emit("Something else broke")

    assert not window.loading_overlay.isHidden()
    assert not window.left_panel.isEnabled()


def test_playback_goes_on_until_a_different_source_has_loaded(qapp, loaded_window, held, stops, other_playlist_file):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    window.right_panel.player_widget.current_url = channel.url

    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    assert stops == []
    assert window._current_channel == channel

    held.run_next()
    _pump_until(qapp, window.left_panel.isEnabled)

    assert stops == [True]
    assert window._current_channel is None
    assert window.right_panel.player_widget.current_url is None
    assert window.right_panel.current_stream_url == ""
    assert not window.right_panel.favorite_button.isEnabled()
    assert window.right_panel.channel_title_label.full_text() == "Ready to play"


def test_reloading_the_same_source_keeps_playing(qapp, loaded_window, held, stops, playlist_file):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)

    window.playlist_controller.load_playlist(_file_source(playlist_file))
    held.run_next()
    _pump_until(qapp, window.left_panel.isEnabled)

    assert stops == []
    assert window._current_channel.url == channel.url
    assert window.right_panel.current_stream_url == channel.url
    assert window.right_panel.favorite_button.isEnabled()


@pytest.mark.parametrize("change", ["https upgrade", "password change"])
def test_a_provider_address_or_password_change_is_the_same_source(qapp, loaded_window, stops, change):
    window = loaded_window
    old = PlaylistReference(
        name="Provider",
        source_type=PlaylistSourceType.XTREAM,
        xtream=XtreamCredentials("http://host.example", "ann", "pw"),
    )
    credentials = (
        XtreamCredentials("https://host.example", "ann", "pw")
        if change == "https upgrade"
        else XtreamCredentials("http://host.example", "ann", "new")
    )
    new = PlaylistReference(name="Provider", source_type=PlaylistSourceType.XTREAM, xtream=credentials)
    service = window.playlist_controller.service
    service.set_current_playlist(Playlist(source_path=old.source_identity, source_reference=old))
    window._active_playlist_path = old.source_identity
    window._play_channel(
        Channel(name="One", url="http://host.example/live/ann/pw/1.ts", playlist_path=old.source_identity)
    )
    window.playlist_controller.loading_started.emit()
    playlist = Playlist(
        source_path=new.source_identity,
        source_reference=new,
        replaced_reference=old if change == "https upgrade" else None,
        channels=[
            Channel(
                name="One",
                url=f"{credentials.server_url}/live/ann/{credentials.password}/1.ts",
                playlist_path=new.source_identity,
            )
        ],
    )
    service.set_current_playlist(playlist)

    window.playlist_controller.playlist_loaded.emit(playlist)
    _pump_until(qapp, window.left_panel.isEnabled)

    assert stops == []
    assert window._current_channel == playlist.channels[0]


@pytest.mark.parametrize("end", ["failed", "cancelled"])
def test_abandoned_load_restores_the_previous_list_and_records_the_error(
    qapp, loaded_window, held, stops, tmp_path, end
):
    window = loaded_window
    chip = window.playlist_status_label.toolTip()
    broken = _file_source(tmp_path / "gone.m3u")
    window.playlist_controller.save_playlist_reference(broken)

    window.playlist_controller.load_playlist(broken)
    if end == "failed":
        held.run_next()
    else:
        window.loading_overlay.cancel_button.click()

    assert stops == []
    assert window.loading_overlay.isHidden()
    assert window.left_panel.isEnabled()
    assert window.playlist_status_label.toolTip() == chip
    assert _playlist_state_text(window) == ""
    assert window.left_panel.channel_list.channel_model.rowCount() == 2
    saved = window.playlist_controller.get_saved_playlist_by_identity(broken.source_identity)
    assert saved.last_status == "error"
    assert saved.last_error


def test_failed_first_load_shows_the_reason_and_the_playlist_manager(make_window, db_path, tmp_path):
    window = make_window(db_path)

    window.playlist_controller.load_playlist(_file_source(tmp_path / "gone.m3u"))

    text = _playlist_state_text(window)
    assert "Could not load playlist" in text
    assert "gone.m3u" in text
    _, state = window.left_panel._collection_views[window.left_panel.channel_list]
    assert any(button.text() == "Open Playlist Manager" for button in state.findChildren(QPushButton))
    assert window.left_panel.isEnabled()


def _guide(*entries: tuple[str, int, int]) -> dict[str, list[Program]]:
    """Guide programmes as (title, start, end) in minutes from _NOON."""
    return {
        "news.one": [
            Program(title, _NOON + timedelta(minutes=start), _NOON + timedelta(minutes=end))
            for title, start, end in entries
        ]
    }


_NOON = datetime(2026, 1, 1, 12, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch) -> list[datetime]:
    now = [_NOON]
    monkeypatch.setattr(EPGService, "_normalize_time", staticmethod(lambda _time: now[0]))
    return now


def _up_next(window: MainWindow) -> list[str]:
    widget = window.right_panel.epg_widget.upcoming_list
    return [widget.item(row).toolTip() for row in range(widget.count())]


@pytest.mark.parametrize("end", ["failed", "cancelled"])
def test_abandoned_guide_load_restores_chip_and_up_next(qapp, loaded_window, clock, end):
    window = loaded_window
    EPGRepository(SQLiteConnection(db_path=window.settings_controller.service.repository.db.db_path)).save_all(
        _guide(("Now", -10, 10), ("Later", 10, 20))
    )
    window.settings_controller.save_setting("last_epg_loaded_at", "2026-01-01 11:00")
    _activate_first_channel(qapp, window)
    window._update_epg_status_label()
    chip = window.epg_status_label.toolTip()
    pool = window.epg_controller._thread_pool = _HoldPool()

    window.epg_controller.load_epg_file("/nonexistent/guide.xml")
    if end == "failed":
        pool.run_next()
    else:
        window.epg_controller.cancel_loading(emit_signal=True)

    assert window.epg_status_label.toolTip() == chip
    assert _up_next(window) == ["Later"]


def test_timer_advances_now_and_next_without_resetting_the_lists(qapp, loaded_window, clock):
    window = loaded_window
    EPGRepository(SQLiteConnection(db_path=window.settings_controller.service.repository.db.db_path)).save_all(
        _guide(("First", -10, 10), ("Second", 10, 20))
    )
    window._refresh_channel_list()
    channel = _activate_first_channel(qapp, window)
    window.favorites_controller.add_favorite(channel)
    lists = (window.left_panel.channel_list, window.left_panel.favorites_list, window.left_panel.recent_list)

    def subtitles() -> list[str]:
        """The news row of each list, opening its tab as a user would."""
        texts = []
        for tab, view in enumerate(lists):
            window.left_panel.tabs.setCurrentIndex(tab)
            model = view.channel_model
            texts += [
                model.data(model.index(row), model.SubtitleRole)
                for row in range(model.rowCount())
                if model.channel_at(row).url == NEWS_URL
            ]
        window.left_panel.tabs.setCurrentIndex(0)
        return texts

    window._now_next_timer.timeout.emit()
    assert subtitles() == ["First"] * 3
    resets: list[bool] = []
    for view in lists:
        view.channel_model.modelReset.connect(lambda: resets.append(True))

    clock[0] = _NOON + timedelta(minutes=15)
    window._now_next_timer.timeout.emit()

    assert subtitles() == ["Second"] * 3
    assert window.right_panel.program_title_label.full_text().startswith("Second")
    assert _up_next(window) == []

    clock[0] = _NOON + timedelta(minutes=25)
    window._now_next_timer.timeout.emit()

    assert subtitles() == ["News"] * 3
    assert window.right_panel.program_title_label.full_text() == "No current program in the guide"
    assert resets == []
    assert window._now_next_timer.interval() == 30_000


def test_timer_does_nothing_while_a_playlist_loads(loaded_window, held, other_playlist_file, monkeypatch):
    window = loaded_window
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    looked_up: list[str] = []
    monkeypatch.setattr(window.epg_controller, "get_current_program", looked_up.append)

    window._now_next_timer.timeout.emit()

    assert looked_up == []


@pytest.mark.parametrize("maximized", [False, True])
def test_window_geometry_survives_a_restart(qapp, make_window, db_path, maximized):
    window = make_window(db_path)
    window.show()
    window.resize(1024, 750)
    if maximized:
        window.showMaximized()
    qapp.processEvents()
    window.close()

    restarted = make_window(db_path)

    assert _reload_settings(db_path).settings.window_geometry
    assert restarted.isMaximized() is maximized
    if not maximized:
        # No position: Qt fits this window into the 800x800 offscreen screen.
        assert (restarted.width(), restarted.height()) == (1024, 750)


def test_off_screen_window_position_is_brought_back(qapp, make_window, db_path):
    window = make_window(db_path)
    window.show()
    window.move(6000, 5000)
    qapp.processEvents()
    window.close()

    restarted = make_window(db_path)

    screen = qapp.primaryScreen().availableGeometry()
    assert screen.contains(restarted.x(), restarted.y())


def test_saved_size_is_used_without_saved_geometry(make_window, db_path):
    SettingsRepository(SQLiteConnection(db_path=db_path)).save_settings(
        {"window_width": "1150", "window_height": "760", "window_geometry": "not base64 geometry"}
    )

    window = make_window(db_path)

    assert (window.width(), window.height()) == (1150, 760)


def test_collapsed_splitter_sizes_are_never_saved(qapp, loaded_window, db_path):
    window = loaded_window
    window.settings_controller.save_setting("splitter_sizes", (400, 800))
    window.show()
    window.menu_bar.show_library_panel_action.setChecked(False)
    qapp.processEvents()

    window._on_splitter_moved()
    window.close()

    repository = SettingsRepository(SQLiteConnection(db_path=db_path))
    assert repository.get_setting("splitter_sizes") == "400,800"


def _press(window: MainWindow, key: Qt.Key, *, repeat: bool = False) -> None:
    QApplication.sendEvent(window, QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier, "", repeat))


def test_shortcuts_are_ignored_while_loading_and_on_auto_repeat(
    qapp, loaded_window, held, played_urls, other_playlist_file
):
    window = loaded_window
    _activate_first_channel(qapp, window)
    played_urls.clear()
    muted = window.right_panel.player_widget.is_muted()

    _press(window, Qt.Key.Key_Space, repeat=True)
    _press(window, Qt.Key.Key_M, repeat=True)
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    _press(window, Qt.Key.Key_Space)
    _press(window, Qt.Key.Key_M)

    assert played_urls == []
    assert window.right_panel.player_widget.is_muted() is muted
    assert not window.menu_bar.playlist_manager_action.isEnabled()
    assert not window.menu_bar.refresh_epg_action.isEnabled()


ADVERTISED_GUIDE = "http://guide.example/secret-token/epg.xml"


@pytest.fixture
def requested_guides(monkeypatch) -> list[str]:
    requested: list[str] = []
    monkeypatch.setattr(EPGService, "load_epg_from_url", lambda self, url, **_kwargs: requested.append(url))
    return requested


def _load_advertising(qapp, window: MainWindow, path: Path, guide: str) -> None:
    path.write_text(f'#EXTM3U url-tvg="{guide}"\n#EXTINF:-1,A\nhttp://streams.example/a\n', encoding="utf-8")
    window.epg_controller._thread_pool = _SyncPool()
    window.playlist_controller.load_playlist(str(path))
    _wait_for_render(qapp, window)


def test_advertised_guide_is_loaded_for_its_source_only(
    qapp, make_window, db_path, tmp_path, requested_guides, other_playlist_file, caplog
):
    window = make_window(db_path)
    with caplog.at_level(logging.DEBUG):
        _load_advertising(qapp, window, tmp_path / "tvg.m3u", ADVERTISED_GUIDE)
        _load_advertising(qapp, window, tmp_path / "tvg.m3u", ADVERTISED_GUIDE)

    assert requested_guides == [ADVERTISED_GUIDE]
    assert "secret-token" not in caplog.text
    settings = _reload_settings(db_path).settings
    assert settings.last_epg_url == ""
    assert window.menu_bar.epg_url_input.text() == ""
    assert settings.last_epg_xtream_identity == _file_source(tmp_path / "tvg.m3u").source_identity
    assert window.epg_status_label.toolTip().startswith("EPG: updated")

    window.playlist_controller.load_playlist(str(other_playlist_file))
    _wait_for_render(qapp, window)

    assert window.epg_status_label.toolTip().startswith("EPG: from another source")


@pytest.mark.parametrize("case", ["manual guide", "local file address"])
def test_advertised_guide_is_not_loaded(qapp, make_window, db_path, tmp_path, requested_guides, case):
    window = make_window(db_path)
    if case == "manual guide":
        window.settings_controller.save_setting("epg_url", "http://mine.example/g.xml")

    _load_advertising(
        qapp,
        window,
        tmp_path / "tvg.m3u",
        ADVERTISED_GUIDE if case == "manual guide" else "file:///etc/passwd",
    )

    assert requested_guides == []


def _lists(window: MainWindow):
    return (window.left_panel.channel_list, window.left_panel.favorites_list, window.left_panel.recent_list)


def _badges(view) -> dict[str, list[str]]:
    model = view.channel_model
    return {
        model.channel_at(row).name: [text for text, _tone in model.data(model.index(row), model.BadgesRole)]
        for row in range(model.rowCount())
    }


def _count_resets(window: MainWindow) -> list[bool]:
    resets: list[bool] = []
    for view in _lists(window):
        view.channel_model.modelReset.connect(lambda: resets.append(True))
    return resets


def test_playing_and_favorite_badges_update_without_resetting_a_list(qapp, loaded_window):
    window = loaded_window
    channels, favorites, recent = _lists(window)
    resets = _count_resets(window)

    _activate_first_channel(qapp, window)
    playing = window._current_channel.name
    other = next(name for name in _badges(channels) if name != playing)

    assert _badges(channels) == {playing: ["PLAYING"], other: []}
    assert _badges(recent) == {playing: ["PLAYING"]}

    window._on_toggle_favorite()
    assert _badges(channels)[playing] == ["PLAYING", "FAV"]
    assert _badges(favorites) == {playing: ["PLAYING", "FAV"]}
    assert _badges(recent) == {playing: ["PLAYING", "FAV"]}

    window._play_channel(channels.channel_model.channel_at(1))
    assert _badges(channels) == {playing: ["FAV"], other: ["PLAYING"]}
    assert _badges(favorites) == {playing: ["FAV"]}
    assert _badges(recent) == {other: ["PLAYING"], playing: ["FAV"]}

    window._play_channel(channels.channel_model.channel_at(0))
    window._on_toggle_favorite()
    assert _badges(favorites) == {}
    assert resets == []


def test_guide_load_and_now_playing_toggle_do_not_reset_a_list(qapp, loaded_window, clock):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    window.favorites_controller.add_favorite(channel)
    EPGRepository(SQLiteConnection(db_path=window.settings_controller.service.repository.db.db_path)).save_all(
        _guide(("First", -10, 10))
    )
    resets = _count_resets(window)

    def subtitles() -> list[str]:
        return [
            view.channel_model.data(view.channel_model.index(row), view.channel_model.SubtitleRole)
            for view in _lists(window)
            for row in range(view.channel_model.rowCount())
            if view.channel_model.channel_at(row).url == NEWS_URL
        ]

    window._on_epg_loaded()
    assert subtitles() == ["First"] * 3

    window.menu_bar.show_now_playing_action.setChecked(False)
    assert subtitles() == ["News"] * 3

    window.menu_bar.show_now_playing_action.setChecked(True)
    assert subtitles() == ["First"] * 3
    assert resets == []


def test_group_named_all_is_distinct_and_the_chosen_category_survives_a_restart(qapp, make_window, db_path, tmp_path):
    path = tmp_path / "all.m3u"
    path.write_text(M3U.replace('group-title="Sports"', 'group-title="All"'), encoding="utf-8")
    window = make_window(db_path)
    window.playlist_controller.load_playlist(str(path))
    _wait_for_render(qapp, window)
    combo = window.left_panel.category_combo

    def names(shown: MainWindow) -> list[str]:
        model = shown.left_panel.channel_list.channel_model
        return [model.channel_at(row).name for row in range(model.rowCount())]

    assert [combo.itemText(i) for i in range(combo.count())] == ["All", "All (group)", "News"]
    _activate_first_channel(qapp, window)  # a news channel is the last one played

    for choice, expected in (("All (group)", ["Sport One"]), ("All", ["News One", "Sport One"])):
        combo = window.left_panel.category_combo
        combo.setCurrentText(choice)
        assert names(window) == expected
        window.close()

        window = make_window(db_path)
        _wait_for_render(qapp, window)

        assert window.left_panel.category_combo.currentText() == choice
        assert names(window) == expected


def test_provider_markup_is_shown_literally(qapp, make_window, db_path, tmp_path, monkeypatch):
    name = '<b>x</b><img src="file:///nope.png">'
    path = tmp_path / "markup.m3u"
    path.write_text(f'#EXTM3U\n#EXTINF:-1 group-title="<i>g</i>",{name}\nhttp://streams.example/a\n', "utf-8")
    window = make_window(db_path)
    window.playlist_controller.load_playlist(str(path))
    _wait_for_render(qapp, window)
    _activate_first_channel(qapp, window)
    boxes: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: boxes.append(args[2]))
    window.show_notification(name, NotificationType.ERROR)
    window._on_channel_info()

    labels = [label for label in window.findChildren(QLabel) if "<b>x" in label.text() or "<i>g" in label.text()]
    assert window.notification in labels
    assert {label.textFormat() for label in labels} == {Qt.TextFormat.PlainText}
    # Tooltips and message boxes guess the format, so markup must arrive escaped.
    tooltips = [widget.toolTip() for widget in window.findChildren(QWidget) if "nope.png" in widget.toolTip()]
    assert tooltips
    for shown in (*tooltips, *boxes):
        assert "&lt;b&gt;x" in shown
        assert "<b>x" not in shown


def test_error_toasts_stay_longer_and_close_on_click(qapp, make_window, db_path):
    window = make_window(db_path)
    toast = window.notification

    window.show_notification("Broken", NotificationType.ERROR)
    assert toast.timer.interval() == 8000
    QTest.mouseClick(toast, Qt.MouseButton.LeftButton)
    assert toast.isHidden()

    window.show_notification("Fine", NotificationType.SUCCESS)
    assert toast.timer.interval() == 3000


# Longer than any one message in the code, as a download error with its reason can be.
_LONG_TOAST = (
    "Failed to download the guide this playlist offers: the connection to the server timed out. "
    "The server redirected to an unsupported address. Try again later or ask your provider."
)


@pytest.mark.parametrize("point_size", [10, 15])
@pytest.mark.parametrize(("width", "height"), [(1024, 720), (1366, 768)])
def test_long_toast_sits_top_right_above_the_video(qapp, make_window, db_path, width, height, point_size):
    original = QApplication.font()
    font = QFont(original)
    try:
        font.setPointSizeF(point_size)
        QApplication.setFont(font)
        window = make_window(db_path)
        window.resize(width, height)
        window.show()
        qapp.processEvents()
        toast = window.notification
        window.show_notification(_LONG_TOAST, NotificationType.ERROR)

        def check() -> None:
            qapp.processEvents()
            area = toast.geometry()
            assert window.rect().contains(area)
            assert area.right() + 1 == window.width() - 12
            assert area.bottom() <= window.toolbar.geometry().bottom()
            video_top = window.right_panel.player_widget.mapTo(window, QPoint(0, 0)).y()
            assert area.bottom() < video_top
            # The stylesheet's padding and border: 16px and 10px plus 1px on each side.
            text = toast.fontMetrics().boundingRect(
                0, 0, area.width() - 34, 1000, Qt.TextFlag.TextWordWrap, _LONG_TOAST
            )
            assert text.height() <= area.height() - 22
            assert text.width() <= area.width() - 34

        check()
        window.resize(width + 200, height)
        check()
        window.resize(width, height)
        window.left_panel.setVisible(False)
        check()
    finally:
        QApplication.setFont(original)


# Keyboard, row menu, result count.

ZAP_URLS = [f"http://streams.example/{name}" for name in ("a", "b", "c", "d")]


@pytest.fixture
def zap_window(qapp, make_window, db_path, tmp_path):
    path = tmp_path / "zap.m3u"
    path.write_text(
        "#EXTM3U\n" + "".join(f"#EXTINF:-1,{url[-1].upper()}\n{url}\n" for url in ZAP_URLS), encoding="utf-8"
    )
    window = make_window(db_path)
    window.playlist_controller.load_playlist(str(path))
    _wait_for_render(qapp, window)
    window.show()
    qapp.processEvents()
    return window


@pytest.fixture
def mutes(monkeypatch) -> list[bool]:
    """VLC is disabled in tests, so record the mute requests instead."""
    calls: list[bool] = []

    def toggle(_self) -> bool:
        calls.append(True)
        return False

    monkeypatch.setattr(PlayerWidget, "toggle_mute", toggle)
    return calls


def _select(view, row: int) -> None:
    view.setCurrentIndex(view.channel_model.index(row))


def _key(widget, key: Qt.Key, mods=Qt.KeyboardModifier.NoModifier) -> None:
    widget.setFocus()
    QTest.keyClick(widget, key, mods)


@pytest.mark.parametrize("tab", [0, 1, 2])
def test_enter_plays_the_selected_row_in_every_list(qapp, zap_window, played_urls, tab):
    window = zap_window
    for channel in window.playlist_controller.get_current_playlist().channels[:2]:
        window.favorites_controller.add_favorite(channel)
        window.history_controller.record_channel(channel, window._active_playlist_path)
    window.left_panel.tabs.setCurrentIndex(tab)
    view = [window.left_panel.channel_list, window.left_panel.favorites_list, window.left_panel.recent_list][tab]
    _select(view, 1)

    _key(view, Qt.Key.Key_Return)

    assert played_urls == [view.channel_model.channel_at(view.currentIndex().row()).url]


def test_space_plays_the_highlighted_row_when_nothing_is_playing(zap_window, played_urls):
    view = zap_window.left_panel.channel_list
    _select(view, 2)

    _key(view, Qt.Key.Key_Space)

    assert played_urls == [ZAP_URLS[2]]


def test_single_key_shortcuts_reach_past_lists_but_not_text_fields_or_buttons(zap_window, played_urls, mutes):
    panel = zap_window.left_panel
    _select(panel.channel_list, 0)

    _key(panel.channel_list, Qt.Key.Key_M)
    assert len(mutes) == 1

    _key(panel.search_bar, Qt.Key.Key_M)
    _key(panel.search_bar, Qt.Key.Key_Space)
    _key(panel.search_bar, Qt.Key.Key_Backspace)
    _key(panel.search_current_group_checkbox, Qt.Key.Key_Space)
    assert len(mutes) == 1
    assert played_urls == []
    assert not panel.search_current_group_checkbox.isChecked()

    _key(panel.sort_combo, Qt.Key.Key_M)
    assert len(mutes) == 2
    _key(panel.channel_list, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    assert panel.tabs.currentIndex() == 0


def test_keys_forwarded_from_fullscreen_ignore_what_holds_focus_behind_it(zap_window, played_urls):
    window = zap_window
    window.left_panel.search_bar.setFocus()
    window.right_panel.player_widget.is_fullscreen = True

    _press(window, Qt.Key.Key_PageDown)

    window.right_panel.player_widget.is_fullscreen = False
    assert played_urls == [ZAP_URLS[0]]


def test_down_from_search_reaches_the_list_and_escape_clears_it(zap_window):
    panel = zap_window.left_panel
    panel.search_bar.setFocus()
    panel.search_bar.setText("b")  # not a letter of "Uncategorized"

    _key(panel.search_bar, Qt.Key.Key_Down)

    assert panel.channel_list.hasFocus()
    assert panel.channel_list.channel_model.rowCount() == 1  # the pending search ran first
    assert panel.channel_list.currentIndex().row() == 0

    _key(panel.search_bar, Qt.Key.Key_Escape)
    assert panel.search_bar.text() == ""


def test_escape_cancels_a_load(qapp, loaded_window, held, other_playlist_file):
    window = loaded_window
    window.show()
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))

    _key(window.loading_overlay, Qt.Key.Key_Escape)

    assert window._load is None
    assert window.loading_overlay.isHidden()


def test_page_keys_step_through_the_open_list_and_stop_at_the_ends(zap_window, played_urls):
    window = zap_window
    view = window.left_panel.channel_list
    badge = view.channel_model.BadgesRole
    search = window.left_panel.search_bar

    _key(window, Qt.Key.Key_PageDown)
    for _ in range(5):
        _key(window, Qt.Key.Key_PageDown)

    assert played_urls == ZAP_URLS
    assert view.currentIndex().row() == 3
    assert ("PLAYING", "live") in view.channel_model.index(3).data(badge)

    played_urls.clear()
    _key(window, Qt.Key.Key_PageUp)
    _press(window, Qt.Key.Key_PageUp, repeat=True)
    _key(view, Qt.Key.Key_PageUp)  # the focused list scrolls instead
    _key(search, Qt.Key.Key_PageUp)
    assert played_urls == [ZAP_URLS[2]]


def test_zapping_the_recent_tab_visits_every_channel(zap_window, played_urls):
    window = zap_window
    panel = window.left_panel
    for row in range(4):
        _select(panel.channel_list, row)
        _key(panel.channel_list, Qt.Key.Key_Return)
    panel.tabs.setCurrentIndex(2)
    model = panel.recent_list.channel_model
    order = [model.channel_at(row).url for row in range(model.rowCount())]
    start = order.index(ZAP_URLS[3])
    played_urls.clear()

    for _ in range(4):
        _key(window, Qt.Key.Key_PageDown)

    assert played_urls == order[start + 1 :]
    assert panel.recent_list.currentIndex().data(model.ChannelRole).url == order[-1]


def test_backspace_toggles_between_the_two_last_channels(zap_window, played_urls):
    window = zap_window
    view = window.left_panel.channel_list
    for row in (0, 2):
        _select(view, row)
        _key(view, Qt.Key.Key_Return)
    played_urls.clear()

    _key(view, Qt.Key.Key_Backspace)
    _key(view, Qt.Key.Key_Backspace)

    assert played_urls == [ZAP_URLS[0], ZAP_URLS[2]]


def test_volume_keys_and_wheel_save_like_the_slider(zap_window, db_path):
    window = zap_window
    slider = window.right_panel.volume_slider
    slider.setValue(50)
    view = window.left_panel.channel_list

    _key(view, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier)
    _key(view, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier)
    _key(view, Qt.Key.Key_Down, Qt.KeyboardModifier.ControlModifier)
    assert slider.value() == 55

    point = QPointF(5, 5)
    for delta in (60, 60, -240):
        wheel = QWheelEvent(
            point,
            point,
            QPoint(),
            QPoint(0, delta),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(window.right_panel.player_widget.video_surface, wheel)

    assert slider.value() == 50
    assert _reload_settings(db_path).get_setting("volume", 100) == 50


def _row_menu(view, row: int) -> QMenu:
    """Press the Menu key on a row."""
    _select(view, row)
    QApplication.sendEvent(view, QContextMenuEvent(QContextMenuEvent.Reason.Keyboard, QPoint(5, 5)))
    menu = QApplication.activePopupWidget()
    assert isinstance(menu, QMenu)
    menu.close()
    return menu


def _actions(menu: QMenu) -> dict:
    return {action.text(): action for action in menu.actions() if not action.isSeparator()}


def test_row_menu_plays_and_toggles_favorites(zap_window, played_urls):
    panel = zap_window.left_panel
    view = panel.channel_list

    _actions(_row_menu(view, 1))["Play"].trigger()
    _actions(_row_menu(view, 2))["Add to favorites"].trigger()

    assert played_urls == [ZAP_URLS[1]]
    assert [channel.url for channel in zap_window.favorites_controller.get_favorites()] == [ZAP_URLS[2]]
    panel.tabs.setCurrentIndex(1)
    assert list(_actions(_row_menu(panel.favorites_list, 0))) == ["Play", "Remove from favorites", "Copy stream URL"]


def test_right_click_opens_the_menu_of_the_row_under_the_mouse(zap_window, played_urls):
    view = zap_window.left_panel.channel_list
    position = view.visualRect(view.channel_model.index(2)).center()

    QApplication.sendEvent(view.viewport(), QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position))
    menu = QApplication.activePopupWidget()
    menu.close()
    _actions(menu)["Play"].trigger()

    assert played_urls == [ZAP_URLS[2]]


def test_favorite_of_a_removed_source_can_be_removed(zap_window):
    window = zap_window
    gone = Channel(name="Gone", url="http://gone.example/1", playlist_path="file::/nowhere.m3u")
    window.favorites_controller.add_favorite(gone)
    window.left_panel.tabs.setCurrentIndex(1)

    _actions(_row_menu(window.left_panel.favorites_list, 0))["Remove from favorites"].trigger()

    assert window.favorites_controller.get_favorites() == []


def test_copying_an_xtream_stream_url_warns_and_never_shows_it(qapp, xtream_window, caplog):
    window = xtream_window
    view = window.left_panel.channel_list
    url = f"http://provider.example:8080/live/user/{XTREAM_PASSWORD}/1.ts"
    view.set_channels([Channel(name="One", url=url, playlist_path=window.xtream_identity)])

    actions = _actions(_row_menu(view, 0))
    with caplog.at_level(logging.DEBUG):
        actions["Copy stream URL (contains your login)"].trigger()

    assert QApplication.clipboard().text() == url
    assert url not in caplog.text
    assert window.notification.text() == "Stream URL copied (contains your login)"


@pytest.mark.parametrize("answer", [QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes])
def test_clear_history_asks_first_and_defaults_to_cancel(zap_window, monkeypatch, answer):
    window = zap_window
    view = window.left_panel.channel_list
    _actions(_row_menu(view, 0))["Play"].trigger()
    window.left_panel.tabs.setCurrentIndex(2)
    defaults = []

    def ask(_parent, _title, _text, _buttons, default):
        defaults.append(default)
        return answer

    monkeypatch.setattr(QMessageBox, "question", ask)
    _actions(_row_menu(window.left_panel.recent_list, 0))["Clear history"].trigger()

    assert defaults == [QMessageBox.StandardButton.Cancel]
    remaining = len(window.history_controller.get_recent_channels())
    assert remaining == (1 if answer == QMessageBox.StandardButton.Cancel else 0)
    assert window.left_panel.recent_list.channel_model.rowCount() == remaining


def test_clear_history_forgets_the_previous_channel_and_zapping(zap_window, monkeypatch):
    window = zap_window
    view = window.left_panel.channel_list
    _actions(_row_menu(view, 0))["Play"].trigger()
    window._step_channel(1)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)

    window._clear_history()

    assert window._previous_channel is None
    assert window._zap_key is None


def test_result_count_and_clear_filters(zap_window):
    window = zap_window
    panel = window.left_panel
    assert panel.count_label.text() == "4 channels"
    assert panel.count_label.accessibleName() == "4 channels"

    panel.search_bar.setText("zzz")
    window._refresh_channel_list()
    assert panel.count_label.text() == "0 channels"
    button = next(b for b in panel.findChildren(QPushButton) if b.text() == "Clear filters")
    assert button.focusPolicy() & Qt.FocusPolicy.TabFocus

    button.click()

    assert panel.search_bar.text() == ""
    assert panel.category_combo.currentIndex() == 0
    assert panel.channel_list.channel_model.rowCount() == 4
    assert panel.count_label.text() == "4 channels"


# --- load endings, changed sources and messages ---------------------------------------------


def _fail_read(*_args, **_kwargs):
    raise RepositoryError("disk I/O error")


@pytest.fixture
def toasts(monkeypatch) -> list[str]:
    shown: list[str] = []
    monkeypatch.setattr(MainWindow, "show_notification", lambda self, message, *_a, **_k: shown.append(message))
    return shown


@pytest.mark.parametrize("broken", ["get_favorites", "is_favorite"])
def test_a_broken_favorites_read_still_shows_the_channels(
    qapp, make_window, db_path, playlist_file, monkeypatch, toasts, broken
):
    window = make_window(db_path)
    monkeypatch.setattr(window.favorites_controller.service, broken, _fail_read)

    window.playlist_controller.load_playlist(str(playlist_file))
    _pump_until(qapp, lambda: window._load is None)
    _activate_first_channel(qapp, window)

    assert window.left_panel.isEnabled()
    assert window.loading_overlay.isHidden()
    assert window.left_panel.channel_list.channel_model.rowCount() == 2
    assert any("favorites" in message for message in toasts)


def test_a_load_ends_when_its_state_cannot_be_read(qapp, make_window, db_path, playlist_file, monkeypatch, toasts):
    window = make_window(db_path)
    monkeypatch.setattr(window.playlist_controller.service, "get_saved_playlist_by_identity", _fail_read)

    window.playlist_controller.load_playlist(str(playlist_file))
    _pump_until(qapp, window.left_panel.isEnabled)

    assert window._load is None
    assert window.loading_overlay.isHidden()
    assert window.playlist_status_label.text().endswith("2 ch")
    assert any("could not" in message.lower() for message in toasts)


def test_cancel_ends_a_load_that_is_rendering(qapp, loaded_window, held, other_playlist_file):
    window = loaded_window
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    held.run_next()
    assert window._load is not None
    assert window._load.rendering

    window._on_loading_cancel_requested()

    assert window._load is None
    assert window.left_panel.isEnabled()
    assert window.loading_overlay.isHidden()


def test_a_channel_its_source_no_longer_lists_is_reported(qapp, loaded_window, other_playlist_file, toasts):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    _pump_until(qapp, lambda: window._load is None)
    toasts.clear()

    gone = replace(channel, name="Gone", url="http://streams.example/gone")  # no namesake to follow either
    window.left_panel.recent_list.channel_activated.emit(gone)
    _pump_until(qapp, lambda: window._load is None)

    assert any("no longer listed" in message for message in toasts)


def test_closing_with_no_playlist_keeps_the_saved_category(make_window, db_path):
    SettingsRepository(SQLiteConnection(db_path=db_path)).save_setting("selected_category", "group::Sports")
    window = make_window(db_path)

    window.close()

    assert _reload_settings(db_path).settings.selected_category == "group::Sports"


def test_a_failed_refresh_after_saving_the_library_still_counts_as_saved(loaded_window, monkeypatch, toasts):
    window = loaded_window
    monkeypatch.setattr(window.favorites_controller.service, "get_favorites", _fail_read)
    library = window.playlist_controller.get_saved_playlists()

    assert window._save_playlists_from_dialog(library, {}) is True


def test_favorites_of_a_url_source_show_its_name_not_its_address(loaded_window):
    window = loaded_window
    url = "http://lists.example/get.php?username=ann&password=hunter2"
    window.playlist_controller.save_playlist_reference(
        PlaylistReference(name="My provider", path=url, source_type=PlaylistSourceType.URL)
    )
    for identity in (f"url::{url}", f"url::{url}x"):
        window.favorites_controller.add_favorite(Channel(name=identity, url=NEWS_URL, playlist_path=identity))

    model = window.left_panel.favorites_list.channel_model
    texts = " ".join(str(model.index(row).data(model.MetaRole)) for row in range(model.rowCount()))

    assert "Source My provider" in texts
    assert "hunter2" not in texts


def test_each_of_two_entries_sharing_a_url_is_played_with_its_own_headers(loaded_window, monkeypatch):
    window = loaded_window
    sent: list[str] = []
    monkeypatch.setattr(PlayerWidget, "play", lambda self, url, **kwargs: sent.append(kwargs["user_agent"]))
    playlist = window.playlist_controller.get_current_playlist()
    path = playlist.source_path
    plain = Channel(name="Plain", url="http://streams.example/x", playlist_path=path)
    agent = Channel(name="Agent", url=plain.url, playlist_path=path, http_user_agent="UA/1")
    twins = Playlist(source_path=path, channels=[plain, agent])
    window.playlist_controller.service.set_current_playlist(twins)

    window._start_player(plain)
    window._start_player(replace(agent, http_user_agent=""))  # a favorite has no headers

    assert sent == ["", "UA/1"]


def _manage(monkeypatch, window: MainWindow, act) -> None:
    """Run ``act`` on the Playlist Manager instead of showing it, then close it."""

    def exec_(dialog):
        act(dialog)
        if dialog.result() == 0 and not dialog.playlist_list.signalsBlocked():
            dialog.done(1)
        return 1

    monkeypatch.setattr(main_window_module.PlaylistManagerDialog, "exec", exec_)
    window._open_playlist_manager()


def _item(dialog, identity: str):
    items = (dialog.playlist_list.item(row) for row in range(dialog.playlist_list.count()))
    return next(i for i in items if i.data(Qt.ItemDataRole.UserRole).source_identity == identity)


def _repoint(dialog, identity: str, path: Path) -> None:
    item = _item(dialog, identity)
    dialog._apply_edit(item, replace(item.data(Qt.ItemDataRole.UserRole), path=str(path)))


def _library_holds_all_saved_data(window: MainWindow, db_path: Path) -> None:
    db = SQLiteConnection(db_path=db_path)
    library = {r.source_identity for r in PlaylistRepository(db).get_playlists()}
    saved = FavoritesRepository(db).get_favorites() + HistoryRepository(db).get_recent_channels(limit=50)
    assert {channel.playlist_path for channel in saved} <= library


@pytest.fixture
def moved_file(tmp_path) -> Path:
    path = tmp_path / "moved.m3u"
    path.write_text(M3U, encoding="utf-8")
    return path


def test_the_active_source_can_be_moved_and_is_reloaded(qapp, loaded_window, moved_file, db_path, monkeypatch):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    window._toggle_favorite(channel)
    old = window._active_playlist_path

    _manage(monkeypatch, window, lambda dialog: _repoint(dialog, old, moved_file))
    _pump_until(qapp, lambda: window._load is None)

    moved = _file_source(moved_file).source_identity
    assert window._active_playlist_path == moved
    assert window.playlist_controller.get_current_playlist().source_path == moved
    assert window._current_channel.playlist_path == moved
    assert window.favorites_controller.is_favorite(window._current_channel)
    _library_holds_all_saved_data(window, db_path)


@pytest.mark.parametrize("ending", ["fails", "is cancelled", "another source fails"])
def test_a_list_that_no_longer_matches_its_source_is_dropped(
    qapp, loaded_window, moved_file, db_path, tmp_path, monkeypatch, ending
):
    window = loaded_window
    channel = _activate_first_channel(qapp, window)
    window._toggle_favorite(channel)
    other = tmp_path / "broken.m3u"
    other.write_text("#EXTM3U\n#EXTINF:-1,X\nhttp://streams.example/x\n", encoding="utf-8")
    window.playlist_controller.save_playlist_reference(_file_source(other))
    old = window._active_playlist_path
    pool = _HoldPool()
    window.playlist_controller._thread_pool = pool

    def act(dialog):
        _repoint(dialog, old, moved_file)
        if ending == "another source fails":
            dialog.playlist_list.setCurrentItem(_item(dialog, _file_source(other).source_identity))
            dialog._select_playlist()

    _manage(monkeypatch, window, act)
    if ending == "is cancelled":
        window._on_loading_cancel_requested()
    else:
        (other if ending == "another source fails" else moved_file).unlink()
    pool.run_next()
    _pump_until(qapp, lambda: window._load is None)

    assert window.playlist_controller.get_current_playlist() is None
    assert window.left_panel.channel_list.channel_model.rowCount() == 0
    assert window._current_channel is None
    assert window._previous_channel is None
    assert "Playlist" in _playlist_state_text(window)
    assert not window.right_panel.favorite_button.isEnabled()
    _library_holds_all_saved_data(window, db_path)


def test_a_new_password_reaches_later_attempts_of_the_running_stream(qapp, make_window, db_path, monkeypatch):
    def reference(password):
        return PlaylistReference(
            name="Provider",
            source_type=PlaylistSourceType.XTREAM,
            xtream=XtreamCredentials("http://host.example", "ann", password),
        )

    monkeypatch.setattr(XtreamClient, "validate_credentials", lambda self, c, **_kwargs: XtreamAuth(c, {}))
    monkeypatch.setattr(
        XtreamClient,
        "fetch_live_channels",
        lambda self, c, **_kwargs: [Channel(name="One", url=f"{c.stream_url_prefix()}7.ts")],
    )
    monkeypatch.setattr(EPGService, "load_epg_from_url", lambda self, url, **_kwargs: None)
    window = make_window(db_path)
    window.epg_controller._thread_pool = _SyncPool()
    window.playlist_controller.save_playlist_reference(reference("old-pw"))
    window.playlist_controller.load_playlist(reference("old-pw"))
    _wait_for_render(qapp, window)
    channel = _activate_first_channel(qapp, window)
    player = window.right_panel.player_widget
    player.current_url = channel.url

    def change_password(dialog):
        item = _item(dialog, reference("old-pw").source_identity)
        dialog._apply_edit(item, reference("new-pw"))

    _manage(monkeypatch, window, change_password)
    _pump_until(qapp, lambda: window._load is None)

    assert player.current_url == "http://host.example/live/ann/new-pw/7.ts"


def test_the_video_is_covered_exactly_while_a_load_runs(loaded_window, held, other_playlist_file, monkeypatch):
    window = loaded_window
    covered: list[bool] = []
    monkeypatch.setattr(window.right_panel.player_widget, "set_video_covered", covered.append)

    window.playlist_controller.load_playlist(_file_source(other_playlist_file))
    assert covered == [True]
    window._on_loading_cancel_requested()

    assert covered == [True, False]


def test_nothing_beside_the_video_gets_a_native_window(qapp):
    """A native sibling of the video surface would take the clicks meant for the loading card."""
    attribute = Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings
    before = QApplication.testAttribute(attribute)
    QApplication.setAttribute(attribute, False)
    try:
        window = app_main.create_window()
        window.show()
        qapp.processEvents()
        player = window.right_panel.player_widget
        player.video_surface.winId()

        assert not player.message_surface.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        window.close()
    finally:
        QApplication.setAttribute(attribute, before)


def test_choosing_a_theme_applies_live_and_is_saved(qapp, loaded_window, db_path):
    window = loaded_window
    actions = window.menu_bar.theme_actions
    assert actions["dark"].isChecked()
    view = window.left_panel.channel_list
    dark_list = view.viewport().grab().toImage()

    actions["light"].trigger()

    assert actions["light"].isChecked() and not actions["dark"].isChecked()
    assert Themes.color("light", "panel").name().upper() in window.styleSheet()
    assert view.viewport().grab().toImage() != dark_list
    assert _reload_settings(db_path).settings.theme == "light"
    window._set_main_interaction_enabled(False)
    assert window.menu_bar.theme_menu.isEnabled()  # a theme switch is harmless during a load


def test_window_follows_a_change_of_the_system_font(qapp, loaded_window):
    window = loaded_window
    view = window.left_panel.channel_list
    original = QApplication.font()
    font = QFont(original)
    try:
        font.setPointSizeF(10)
        QApplication.setFont(font)
        qapp.processEvents()
        assert view.sizeHintForRow(0) == 70
        assert "font-size: 13px" in window.styleSheet()
        chip = window.playlist_status_label
        assert chip.height() == window.sources_button.sizeHint().height()

        font.setPointSizeF(15)
        QApplication.setFont(font)
        qapp.processEvents()
        assert view.sizeHintForRow(0) > 100
        assert "font-size: 13px" not in window.styleSheet()
        assert chip.height() == window.sources_button.sizeHint().height()
        assert chip.toolTip()
    finally:
        QApplication.setFont(original)


def test_copy_button_warns_that_an_xtream_address_contains_the_login(qapp, xtream_window, monkeypatch):
    window = xtream_window
    button = window.right_panel.copy_url_button
    messages: list[str] = []
    monkeypatch.setattr(window.notification, "show_message", lambda message, *_a, **_k: messages.append(message))
    url = f"http://provider.example:8080/live/user/{XTREAM_PASSWORD}/101.ts"

    window._play_channel(Channel(name="Provider One", url=url, playlist_path=window.xtream_identity))

    wording = "Copy stream URL (contains your login)"
    assert button.toolTip() == button.accessibleName() == wording
    messages.clear()
    button.click()
    assert messages == ["Stream URL copied (contains your login)"]

    window._play_channel(Channel(name="Plain", url=NEWS_URL, playlist_path="file::/x.m3u"))
    assert button.toolTip() == button.accessibleName() == "Copy stream URL"
