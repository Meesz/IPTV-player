"""Headless MainWindow wiring: the real app.main.create_window on a tmp_path SQLite file, VLC disabled.

Covers load -> settings/library, channel activation -> play/last channel/history,
favourite toggle, close -> UI state persisted and restart restore (docs/archive/TEST_AUDIT.md F6).
"""

import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent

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
from ui.widgets.player_widget import PlayerWidget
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
            and not window._playlist_render_active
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
    _pump_until(qapp, lambda: not window._playlist_render_active)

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
    window._auto_load_xtream_epg()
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
    window._auto_load_xtream_epg()
    qapp.processEvents()
    window._auto_load_xtream_epg()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 1

    window.settings_controller.save_setting("last_epg_loaded_at", "2000-01-01 00:00")
    window._auto_load_xtream_epg()
    qapp.processEvents()
    assert len(window.requested_epg_urls) == 2


def test_switching_xtream_provider_loads_new_guide_despite_fresh_cache(qapp, xtream_window):
    window = xtream_window
    window._auto_load_xtream_epg()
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
    window._auto_load_xtream_epg()
    qapp.processEvents()

    assert window.requested_epg_urls[1:] == ["http://other.example:8080/xmltv.php?username=bob&password=other-pass"]
    assert window.settings_controller.get_setting("last_epg_xtream_identity", "") == other.source_identity


def test_manual_guide_url_disables_xtream_auto_load(qapp, xtream_window):
    window = xtream_window
    window.settings_controller.save_setting("epg_url", "http://guide.example/epg.xml")
    window._auto_load_xtream_epg()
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
