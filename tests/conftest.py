"""Shared pytest fixtures.

PyQt6 is imported lazily inside the fixture so Qt-free test files stay Qt-free.
"""

import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Point Path.home() at a temp dir so no test can touch the real ~/.simple_iptv."""
    fake_home = tmp_path / "isolated_home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


@pytest.fixture(autouse=True)
def no_retry_backoff_sleep(monkeypatch):
    """Download retries back off; never actually wait in tests."""
    monkeypatch.setattr("core.bounded_download._sleep", lambda _seconds: None)


@pytest.fixture
def redirecting_server():
    """``serve(location)`` starts a loopback server redirecting every GET there; returns its URL."""
    servers: list[ThreadingHTTPServer] = []

    def serve(location: str) -> str:
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def close_leaked_widgets():
    """Close and delete top-level widgets a test left behind, so later tests start clean."""
    yield
    qt_widgets = sys.modules.get("PyQt6.QtWidgets")
    app = qt_widgets.QApplication.instance() if qt_widgets else None
    if app is None:
        return
    from PyQt6.QtCore import QEvent

    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.fixture(scope="session")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app
