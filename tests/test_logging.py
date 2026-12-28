"""Diagnostic logging: handled failures and playback events reach the log without stream URLs."""

import logging
import os
import sqlite3
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QtMsgType

from app import main as app_main
from core.errors import NetworkError, RepositoryError
from core.models import Channel
from core.redaction import RedactingFormatter
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.playback.vlc_backend import VLCBackend
from ui.controllers.background_tasks import BackgroundTask
from ui.controllers.favorites_controller import FavoritesController
from ui.widgets.player_widget import PlayerWidget

SECRET_STREAM_URL = "http://provider.example/live/alice/SECRETTOKEN/101.ts"


class _FailingFavoritesService:
    def add_favorite(self, channel):
        raise RuntimeError("database is locked")


@pytest.fixture
def player(qapp, monkeypatch):
    """A PlayerWidget wired to mock VLC objects, so no libvlc is needed."""
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (True, "")))
    monkeypatch.setattr(VLCBackend, "get_vlc", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(VLCBackend, "get_instance", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(VLCBackend, "create_player", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(VLCBackend, "bind_video_output", classmethod(lambda cls, *_args: (True, None)))
    widget = PlayerWidget()
    yield widget
    widget.reconnect_timer.stop()
    widget.deleteLater()


def test_background_task_failure_is_logged_with_traceback(qapp, caplog):
    def explode(*, progress_callback):
        raise RuntimeError("boom")

    failures: list[str] = []
    task = BackgroundTask(7, explode)
    task.signals.failed.connect(lambda _task_id, message: failures.append(message))

    with caplog.at_level(logging.ERROR, logger="ui.controllers.background_tasks"):
        task.run()

    assert failures == ["boom"]
    (record,) = caplog.records
    assert "Background task 7 (explode) failed" in record.getMessage()
    assert record.exc_info is not None


def test_controller_error_shown_to_user_is_also_logged(qapp, caplog):
    controller = FavoritesController(_FailingFavoritesService())  # type: ignore[arg-type]
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)
    channel = Channel(name="News One", url=SECRET_STREAM_URL, group="News")

    with caplog.at_level(logging.ERROR, logger="ui.controllers.favorites_controller"):
        assert controller.add_favorite(channel) is False

    assert errors == ["Could not add this channel to your favorites. Try again in a moment."]
    (record,) = caplog.records
    assert "News One" in record.getMessage()
    assert record.exc_info is not None
    assert "SECRETTOKEN" not in caplog.text


def test_player_logs_state_transitions_once(player, caplog):
    with caplog.at_level(logging.INFO, logger="ui.widgets.player_widget"):
        player._set_state("buffering", "Buffering 10%")
        player._set_state("buffering", "Buffering 50%")
        player._set_state("playing", "Stream is live")

    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "Playback state idle -> buffering (Buffering 10%)",
        "Playback state buffering -> playing (Stream is live)",
    ]


def test_player_logs_reconnects_and_final_error_without_stream_url(player, caplog):
    player.current_url = SECRET_STREAM_URL
    player.max_reconnect_attempts = 1

    with caplog.at_level(logging.INFO, logger="ui.widgets.player_widget"):
        player._handle_playback_error("Media playback failed")
        player._handle_playback_error("Media playback failed")

    assert "reconnect attempt 1/1 in 2s" in caplog.text
    assert "giving up after 1 reconnect attempts" in caplog.text
    assert "SECRETTOKEN" not in caplog.text


def test_player_reconnects_with_backoff_until_cap_then_gives_up(player):
    media_new = player.instance.media_new
    player.play(SECRET_STREAM_URL)
    delays: list[int] = []

    for _ in range(player.max_reconnect_attempts):
        player._handle_playback_error("Media playback failed")
        assert player.reconnect_timer.isActive()
        delays.append(player.reconnect_timer.interval())
        player.reconnect_timer.timeout.emit()

    assert player.max_reconnect_attempts == 5
    assert delays == [2000, 4000, 8000, 16000, 30000]
    assert media_new.call_count == 1 + player.max_reconnect_attempts

    player._handle_playback_error("Media playback failed")

    assert player.current_state == "error"
    assert not player.reconnect_timer.isActive()
    assert media_new.call_count == 1 + player.max_reconnect_attempts


def test_player_reconnect_budget_resets_once_stream_stays_up(player):
    player.play(SECRET_STREAM_URL)
    player._handle_playback_error("Media playback failed")
    player.reconnect_timer.timeout.emit()
    assert player.reconnect_attempts == 1

    player._on_media_playing()
    player.player.get_time.side_effect = range(10)
    for _ in range(10):
        player.watchdog_timer.timeout.emit()
    player._handle_playback_error("Media playback failed")

    assert player.reconnect_attempts == 1
    assert player.reconnect_timer.interval() == 2000


def test_player_stop_cancels_pending_reconnect(player):
    player.play(SECRET_STREAM_URL)
    player._handle_playback_error("Media playback failed")
    assert player.reconnect_timer.isActive()

    player.stop()

    assert not player.reconnect_timer.isActive()
    assert player.reconnect_attempts == 0
    assert player.current_state == "idle"
    assert player.instance.media_new.call_count == 1


def test_player_toggle_mute_sets_and_returns_new_state(player):
    player.player.audio_get_mute.return_value = 0

    assert player.toggle_mute() is True
    player.player.audio_set_mute.assert_called_once_with(True)


def test_player_start_failure_logs_without_stream_url(player, caplog):
    # VLC exception text can echo the stream URL, whose path carries the Xtream password.
    player.instance.media_new.side_effect = RuntimeError(f"cannot open {SECRET_STREAM_URL}")

    with caplog.at_level(logging.DEBUG):
        player.play(SECRET_STREAM_URL)

    assert "VLC failed to start stream: RuntimeError" in caplog.text
    assert player.current_state == "reconnecting"
    assert "SECRETTOKEN" not in caplog.text


class _BrokenDb:
    def get_connection(self):
        raise sqlite3.OperationalError("database is locked")


def test_repository_write_failures_do_not_log_channel_urls(caplog):
    channel = Channel(name="News One", url=SECRET_STREAM_URL, playlist_path="list.m3u")
    favorites = FavoritesRepository(_BrokenDb())
    history = HistoryRepository(_BrokenDb())

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RepositoryError):
            favorites.add_favorite(channel)
        with pytest.raises(RepositoryError):
            favorites.remove_favorite(channel)
        with pytest.raises(RepositoryError):
            favorites.is_favorite(channel)
        with pytest.raises(RepositoryError):
            history.record_channel(channel, "list.m3u", 1)

    assert "News One" in caplog.text
    assert "SECRETTOKEN" not in caplog.text


def _chained_network_error_exc_info():
    try:
        try:
            raise ConnectionError("HTTPConnectionPool: /player_api.php?username=u&password=s3cret&action=x refused")
        except ConnectionError as cause:
            raise NetworkError("Could not reach provider") from cause
    except NetworkError:
        return sys.exc_info()


def test_redacting_formatter_masks_secrets_in_chained_tracebacks():
    record = logging.LogRecord(
        "test", logging.ERROR, __file__, 1, "Load failed", None, _chained_network_error_exc_info()
    )

    output = RedactingFormatter("%(levelname)s - %(message)s").format(record)

    assert "s3cret" not in output
    assert "password=***" in output
    assert "Could not reach provider" in output
    assert "ConnectionError" in output


@pytest.fixture
def umask022():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def configure(monkeypatch):
    """Call configure_logging without touching the root logger; close handlers afterwards."""
    captured: dict = {}
    created: list[logging.Handler] = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: captured.update(kwargs))

    def _configure(*args, **kwargs):
        handlers = app_main.configure_logging(*args, **kwargs)
        created.extend(handlers)
        return handlers

    _configure.captured = captured  # type: ignore[attr-defined]
    yield _configure
    for handler in created:
        handler.close()


def test_configure_logging_installs_redacting_formatter_on_all_handlers(configure, tmp_path):
    handlers = configure(tmp_path / "iptv_player.log")

    assert len(handlers) == 2
    assert configure.captured["handlers"] == handlers  # type: ignore[attr-defined]
    assert all(isinstance(h.formatter, RedactingFormatter) for h in handlers)


def test_default_log_path_is_in_app_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert app_main.default_log_path() == tmp_path / ".simple_iptv" / "iptv_player.log"


def test_configure_logging_creates_missing_dir_and_writes_file(configure, tmp_path, umask022):
    log_path = tmp_path / "data" / "iptv_player.log"

    handlers = configure(log_path)
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello-log-file", None, None)
    for handler in handlers:
        handler.handle(record)
        handler.flush()

    assert "hello-log-file" in log_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700


def test_configure_logging_does_not_chmod_existing_dir(configure, tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX permissions only")
    existing = tmp_path / "existing"
    existing.mkdir()
    existing.chmod(0o755)

    configure(existing / "iptv_player.log")

    assert stat.S_IMODE(existing.stat().st_mode) == 0o755


def test_configure_logging_falls_back_to_redacting_console_when_log_dir_unusable(configure, tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        handlers = configure(blocker / "iptv_player.log")

    assert len(handlers) == 1
    assert isinstance(handlers[0].formatter, RedactingFormatter)
    assert configure.captured["handlers"] == handlers  # type: ignore[attr-defined]
    assert "File logging disabled" in caplog.text


def test_configure_logging_falls_back_when_home_directory_unknown(configure, monkeypatch, caplog):
    def _no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(app_main, "default_log_path", _no_home)

    with caplog.at_level(logging.WARNING):
        handlers = configure()

    assert len(handlers) == 1
    assert all(isinstance(h.formatter, RedactingFormatter) for h in handlers)
    assert "File logging disabled" in caplog.text


def test_player_without_vlc_initialises_and_ignores_controls(qapp, monkeypatch):
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (False, "VLC disabled in tests")))
    widget = PlayerWidget()
    try:
        assert widget.current_url is None
        widget.play(SECRET_STREAM_URL)
        widget.pause()
        widget.set_volume(50)
        assert widget.toggle_mute() is False
        assert widget.toggle_fullscreen() is False
        widget.stop()
        assert widget.retry_now() is False
        assert widget.current_state == "idle"
    finally:
        widget.reconnect_timer.stop()
        widget.deleteLater()


def test_qt_messages_are_forwarded_at_matching_level(caplog):
    with caplog.at_level(logging.DEBUG, logger="qt"):
        app_main._forward_qt_message(QtMsgType.QtWarningMsg, None, "Could not parse stylesheet")

    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "Could not parse stylesheet"


def test_player_masks_stream_url_echoed_in_error_message(player, caplog):
    player.current_url = SECRET_STREAM_URL
    player.max_reconnect_attempts = 0

    with caplog.at_level(logging.INFO, logger="ui.widgets.player_widget"):
        player._handle_playback_error(f"cannot open {SECRET_STREAM_URL}")

    assert "Playback error (cannot open <url>)" in caplog.text
    assert "SECRETTOKEN" not in caplog.text


def test_player_shutdown_releases_vlc_and_is_idempotent(player):
    mock_player = player.player
    player.play(SECRET_STREAM_URL)
    player.reconnect_timer.start(60_000)

    player.shutdown()

    mock_player.stop.assert_called_once()
    mock_player.release.assert_called_once()
    assert player.player is None
    assert player.current_url is None
    assert not player.reconnect_timer.isActive()

    player.shutdown()

    mock_player.release.assert_called_once()


def test_player_shutdown_exits_and_disposes_fullscreen_window(player):
    player.play(SECRET_STREAM_URL)
    player._enter_fullscreen()
    fullscreen_window = player.fullscreen_window
    assert fullscreen_window is not None and fullscreen_window.isVisible()

    player.shutdown()

    assert player.is_fullscreen is False
    assert player.fullscreen_window is None
    assert not fullscreen_window.isVisible()


def test_player_shutdown_survives_libvlc_errors_without_logging_urls(player, caplog):
    mock_player = player.player
    mock_player.stop.side_effect = RuntimeError(f"cannot stop {SECRET_STREAM_URL}")

    with caplog.at_level(logging.WARNING, logger="ui.widgets.player_widget"):
        player.shutdown()

    mock_player.release.assert_called_once()
    assert player.player is None
    assert "VLC stop failed during shutdown: RuntimeError" in caplog.text
    assert "SECRETTOKEN" not in caplog.text


def test_player_shutdown_without_vlc_does_not_raise(qapp, monkeypatch):
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (False, "VLC disabled in tests")))
    widget = PlayerWidget()

    widget.shutdown()
    widget.shutdown()

    assert widget.player is None
    widget.deleteLater()
