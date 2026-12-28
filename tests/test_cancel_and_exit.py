"""Cancelling a load stops the work, and closing the app mid-load exits promptly and cleanly."""

import http.server
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path

import pytest
from _http import FakeResponse, json_response
from PyQt6.QtWidgets import QApplication

from app import main as app_main
from core.bounded_download import read_bounded
from core.models import XtreamCredentials
from core.services.epg_service import EPGService
from core.services.favorites_service import FavoritesService
from core.services.history_service import HistoryService
from core.services.playlist_service import PlaylistService
from core.services.settings_service import SettingsService
from infra.db.epg_repository import EPGRepository
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.settings_repository import SettingsRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.parsers.epg_parser import EPGParser
from infra.parsers.m3u_parser import M3UParser
from infra.playback.vlc_backend import VLCBackend
from infra.providers.xtream_client import XtreamClient
from ui.controllers.background_tasks import BackgroundTask, create_task_pool
from ui.controllers.epg_controller import EPGController
from ui.controllers.favorites_controller import FavoritesController
from ui.controllers.history_controller import HistoryController
from ui.controllers.main_controller import MainController
from ui.controllers.playlist_controller import PlaylistController
from ui.controllers.settings_controller import SettingsController
from ui.windows.main_window import MainWindow

REPO_ROOT = Path(__file__).resolve().parent.parent


def _flag_after(calls: int):
    """A cancel callback that reports cancellation after ``calls`` checks."""
    seen = []

    def callback() -> bool:
        seen.append(None)
        return len(seen) > calls

    return callback


def test_read_bounded_stops_between_chunks_and_closes_the_response():
    response = FakeResponse(b"x" * 30, chunk_size=10)
    received = bytearray()

    class _Sink:
        def write(self, data):
            received.extend(data)

    with pytest.raises(CancelledError):
        read_bounded(
            response,
            max_bytes=100,
            deadline_seconds=10,
            description="Test",
            sink=_Sink(),
            cancel_callback=_flag_after(1),
        )

    assert received == b"x" * 10
    assert response.closed


def test_url_loads_stop_mid_download(monkeypatch, tmp_path):
    body = b"#EXTM3U\n" + b"x" * 100
    monkeypatch.setattr("core.bounded_download.requests.get", lambda url, **_kwargs: FakeResponse(body, chunk_size=10))
    playlists = PlaylistService(PlaylistRepository(SQLiteConnection(db_path=tmp_path / "p.sqlite")))
    guides = EPGService(EPGRepository(SQLiteConnection(db_path=tmp_path / "e.sqlite")))

    with pytest.raises(CancelledError):
        playlists._download_with_retries("http://example.com/l.m3u", cancel_callback=_flag_after(2))
    with pytest.raises(CancelledError):
        guides.load_epg_from_url("http://example.com/g.xml", cancel_callback=_flag_after(2))


def test_xtream_stops_between_requests(monkeypatch):
    client = XtreamClient()
    requested: list[str] = []

    def fake_get(url, **_kwargs):
        requested.append(url)
        return json_response([])

    monkeypatch.setattr(client.session, "get", fake_get)
    credentials = XtreamCredentials(server_url="https://provider.example", username="alice", password="secret")

    with pytest.raises(CancelledError):
        client.fetch_live_channels(credentials, cancel_callback=lambda: bool(requested))

    assert len(requested) == 1  # categories only, never the stream list


def test_parsers_stop_when_cancelled(tmp_path):
    playlist = tmp_path / "big.m3u"
    playlist.write_text("#EXTM3U\n" + "#EXTINF:-1,One\nhttp://example.com/one\n" * 5000)
    guide = tmp_path / "big.xml"
    programme = '<programme channel="c" start="20260401000000" stop="20260401010000"><title>X</title></programme>'
    guide.write_text("<tv>" + programme * 5000 + "</tv>")

    with pytest.raises(CancelledError):
        M3UParser.parse(playlist, cancel_callback=_flag_after(1))
    with pytest.raises(CancelledError):
        EPGParser.parse(str(guide), cancel_callback=_flag_after(1))
    with pytest.raises(CancelledError):
        PlaylistService(PlaylistRepository(SQLiteConnection(db_path=tmp_path / "p.sqlite"))).load_playlist(
            str(playlist), cancel_callback=_flag_after(2)
        )


def test_background_task_survives_deleted_signals(qapp):
    from PyQt6 import sip

    def work(*, progress_callback):
        progress_callback("working")
        return 1

    def fail(*, progress_callback):
        raise ValueError("boom")

    for fn in (work, fail):
        task = BackgroundTask(1, fn)
        sip.delete(task.signals)
        task.run()  # must not raise


def test_cancelled_task_is_not_reported_as_a_failure(qapp, caplog):
    def work(*, progress_callback):
        raise CancelledError("stop")

    failures: list[str] = []
    finished: list[int] = []
    task = BackgroundTask(3, work)
    task.signals.failed.connect(lambda _task_id, message: failures.append(message))
    task.signals.finished.connect(finished.append)

    with caplog.at_level(logging.INFO, logger="ui.controllers.background_tasks"):
        task.run()

    assert failures == []
    assert finished == [3]
    (record,) = caplog.records
    assert record.levelno == logging.INFO
    assert record.exc_info is None


@pytest.fixture
def hook(monkeypatch):
    dialogs: list[str] = []
    monkeypatch.setattr(sys, "excepthook", lambda *_args: None)
    monkeypatch.setattr(app_main, "_show_critical_dialog", lambda _title, message: dialogs.append(message))
    app_main._install_exception_hook()
    return sys.excepthook, dialogs


def test_exception_hook_opens_no_dialog_off_the_gui_thread(qapp, hook, caplog):
    handle, dialogs = hook
    error = ValueError("boom")
    thread = threading.Thread(target=handle, args=(ValueError, error, None))
    thread.start()
    thread.join()

    assert dialogs == []
    assert "Unhandled application error" in caplog.text

    handle(ValueError, error, None)
    assert len(dialogs) == 1


def test_exception_hook_never_stacks_dialogs(qapp, hook, monkeypatch, caplog):
    handle, _dialogs = hook
    opened: list[str] = []

    def dialog(_title, message):
        opened.append(message)
        handle(ValueError, ValueError("again"), None)  # raised while the dialog's event loop runs

    monkeypatch.setattr(app_main, "_show_critical_dialog", dialog)
    handle(ValueError, ValueError("first"), None)
    handle(ValueError, ValueError("later"), None)

    assert len(opened) == 2
    assert caplog.text.count("Unhandled application error") == 4


def test_close_with_failing_settings_save_still_cancels_and_closes(qapp, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(VLCBackend, "initialize", classmethod(lambda cls: (False, "no vlc")))
    connection = SQLiteConnection(db_path=tmp_path / "app.sqlite")
    playlists = PlaylistController(PlaylistService(PlaylistRepository(connection)))
    guides = EPGController(EPGService(EPGRepository(connection)))
    settings = SettingsController(SettingsService(SettingsRepository(connection)))
    window = MainWindow(
        MainController(playlists, settings),
        playlists,
        guides,
        settings,
        FavoritesController(FavoritesService(FavoritesRepository(connection))),
        HistoryController(HistoryService(HistoryRepository(connection))),
    )
    for controller in (playlists, guides):
        monkeypatch.setattr(controller._thread_pool, "start", lambda worker: None)
    playlists.load_playlist("http://example.com/list.m3u", is_url=True)
    guides.load_epg_url("http://example.com/guide.xml")

    def failing_save(_values, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(settings, "save_settings", failing_save)
    window.show()

    assert window.close()
    assert playlists._active_task_id is None
    assert guides._active_task_id is None
    assert "Could not save settings while closing" in caplog.text
    assert QApplication.instance() is qapp


def test_playlist_and_guide_loads_use_separate_pools(qapp, tmp_path):
    connection = SQLiteConnection(db_path=tmp_path / "app.sqlite")
    playlists = PlaylistController(PlaylistService(PlaylistRepository(connection)))
    guides = EPGController(EPGService(EPGRepository(connection)))

    assert playlists._thread_pool is not guides._thread_pool
    assert playlists._thread_pool.maxThreadCount() == 4
    assert guides._thread_pool.maxThreadCount() == 4


def test_loads_stuck_on_dead_servers_do_not_hold_up_the_next_one(qapp):
    release, ran = threading.Event(), threading.Event()
    pool = create_task_pool()
    for task_id in range(3):
        pool.start(BackgroundTask(task_id, lambda progress_callback: release.wait(5)))
    pool.start(BackgroundTask(3, lambda progress_callback: ran.set()))

    started = ran.wait(2)
    release.set()
    pool.waitForDone(5000)

    assert started


def test_unhandled_error_dialog_and_traceback_hide_secrets(qapp, hook, capsys):
    handle, dialogs = hook
    try:
        raise ValueError("no answer from http://h/player_api.php?username=a&password=S3cret")
    except ValueError as exc:
        handle(ValueError, exc, exc.__traceback__)

    stderr = capsys.readouterr().err
    assert "ValueError: no answer" in stderr and "Traceback" in stderr
    assert "S3cret" not in stderr + dialogs[0]


class _TricklingGuide(http.server.BaseHTTPRequestHandler):
    """Sends a few bytes at a time, so the client stays blocked inside one chunk read."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        try:
            for _ in range(300):
                self.wfile.write(b" " * 100)
                self.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass

    def log_message(self, *_args):
        pass


_CLOSE_MID_DOWNLOAD = """
import sys
sys.modules["vlc"] = None
from PyQt6.QtCore import QTimer
from app import main as app_main

app_main._show_critical_dialog = lambda *_args: None
create_window = app_main.create_window

def create_loading_window():
    window = create_window()
    window.epg_controller.load_epg_url(sys.argv[1])

    def close():
        print("closing", flush=True)
        window.close()

    QTimer.singleShot(700, close)
    return window

app_main.create_window = create_loading_window
sys.exit(app_main.main())
"""


def test_closing_during_a_stalled_download_exits_cleanly(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TricklingGuide)
    server.daemon_threads = True
    server.block_on_close = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home, scratch = tmp_path / "home", tmp_path / "scratch"
    home.mkdir()
    scratch.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(scratch),
        "PYTHONPATH": str(REPO_ROOT),
        "QT_QPA_PLATFORM": "offscreen",
        "NO_PROXY": "127.0.0.1",
    }
    try:
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-c", _CLOSE_MID_DOWNLOAD, f"http://127.0.0.1:{server.server_port}/guide.xml"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()

    assert result.returncode == 0, result.stderr
    assert "closing" in result.stdout
    assert elapsed < 6
    assert "exiting without waiting" in result.stderr
    assert list(scratch.glob("*.xml")) == []
