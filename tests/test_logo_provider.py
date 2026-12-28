"""Logo scheduling, failure expiry, decoding limits and the address rule (no real network)."""

from __future__ import annotations

import contextlib
import ctypes
import gzip
import io
import os
import socket
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PureWindowsPath

import pytest
import requests
from PyQt6 import sip
from PyQt6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice, QObject, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest
from PyQt6.QtTest import QTest
from requests.adapters import HTTPAdapter
from urllib3 import HTTPResponse

from core import address_rule, bounded_download
from core.address_rule import BLOCKED_GUIDE_MESSAGE, check_address, is_public, readable_file
from core.errors import NetworkError
from core.models import Channel
from core.services.epg_service import EPGService
from tests._http import FakeResponse
from ui.controllers.epg_controller import EPGController
from ui.widgets import logo_provider as logo_module
from ui.widgets.channel_list_view import ChannelListModel, ChannelListView
from ui.widgets.logo_provider import ChannelLogoProvider

FILE_SOURCE = "file::/tmp/list.m3u"
PUBLIC_SOURCE = "url::http://public.example/list.m3u"
_STATUS = QNetworkRequest.Attribute.HttpStatusCodeAttribute
_TARGET = QNetworkRequest.Attribute.RedirectionTargetAttribute

ADDRESSES = {
    "public.example": ["93.184.215.14"],
    "cdn.example": ["93.184.215.15", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"],
    "router.example": ["192.168.1.1"],
    "mixed.example": ["93.184.215.14", "10.0.0.5"],
    "nas.lan": ["192.168.1.20"],
}


class FakeReply(QObject):
    downloadProgress = pyqtSignal(int, int)

    def __init__(self, request: QNetworkRequest, manager_finished):
        super().__init__()
        self.request = request
        self.aborted = False
        self._finished = manager_finished
        self._error = QNetworkReply.NetworkError.NoError
        self._attributes: dict = {}
        self._payload = b""

    def url(self) -> QUrl:
        return self.request.url()

    def error(self):
        return self._error

    def attribute(self, name):
        return self._attributes.get(name)

    def readAll(self) -> QByteArray:
        return QByteArray(self._payload)

    def abort(self) -> None:
        self.aborted = True
        self.finish(error=QNetworkReply.NetworkError.OperationCanceledError)

    def finish(self, payload=b"", *, error=QNetworkReply.NetworkError.NoError, status=200, target=None) -> None:
        self._payload, self._error = payload, error
        self._attributes = {_STATUS: status, _TARGET: QUrl(target) if target else None}
        self._finished(self)


def _png_bytes(width: int = 8, height: int = 8, color: str = "red") -> bytes:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    return bytes(data.data())


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(logo_module.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def provider(qapp, monkeypatch):
    provider = ChannelLogoProvider()
    provider.requests = []
    provider.lookups = []

    def fake_get(request):
        reply = FakeReply(request, provider._on_reply_finished)
        provider.requests.append(reply)
        return reply

    def fake_lookup(host):
        provider.lookups.append(host)

    monkeypatch.setattr(provider._manager, "get", fake_get)
    monkeypatch.setattr(provider, "_lookup_host", fake_lookup)
    yield provider
    provider.deleteLater()


def _urls(replies) -> list[str]:
    return [reply.url().toString() for reply in replies]


def _want(provider, *sources, identity=FILE_SOURCE, view="view"):
    provider.set_wanted(view, [(source, identity) for source in sources], 1.0)


def _logos(count: int) -> list[str]:
    return [f"http://public.example/{n}.png" for n in range(count)]


# --- scheduling ---------------------------------------------------------------------------


def test_painting_a_row_does_not_request_its_logo(provider):
    model = ChannelListModel(provider)
    model.set_channels([Channel("A", "http://s/1", logo="http://public.example/a.png")])

    assert not model.data(model.index(0), ChannelListModel.LogoPixmapRole).isNull()
    assert provider.requests == []


def test_only_rows_visible_after_scrolling_settles_are_requested(provider):
    view = ChannelListView(provider)
    view.resize(400, 350)
    view.set_channels(
        [
            Channel(f"C{n}", f"http://s/{n}", logo=f"http://public.example/{n}.png", playlist_path=FILE_SOURCE)
            for n in range(500)
        ]
    )
    view.show()
    bar = view.verticalScrollBar()
    for row in range(0, 300, 20):
        bar.setValue(row * 70)
        QCoreApplication.processEvents()
    assert provider.requests == []

    QTest.qWait(250)

    numbers = [int(url.rsplit("/", 1)[1].split(".")[0]) for url in _urls(provider.requests)]
    assert numbers
    assert min(numbers) >= 280
    assert len(numbers) <= 8

    view.hide()
    assert all(reply.aborted for reply in provider.requests)
    view.deleteLater()


def test_at_most_eight_requests_run_and_newest_wanted_go_first(provider):
    old = _logos(20)
    _want(provider, *old)
    assert _urls(provider.requests) == old[:8]

    _want(provider, "http://public.example/new.png", old[0], view="other")
    provider.requests[1].finish(_png_bytes())

    assert _urls(provider.requests)[8] == "http://public.example/new.png"


def test_off_screen_requests_are_dropped_and_aborted(provider):
    _want(provider, *_logos(20))
    first = list(provider.requests)

    _want(provider, "http://public.example/19.png")

    assert all(reply.aborted for reply in first)
    assert _urls(provider.requests[8:]) == ["http://public.example/19.png"]
    provider.requests[8].finish(_png_bytes())
    assert len(provider.requests) == 9


# --- failures -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "status", "seconds"),
    [
        (QNetworkReply.NetworkError.OperationCanceledError, None, 60),  # transfer timeout
        (QNetworkReply.NetworkError.ContentNotFoundError, 404, 600),
    ],
)
def test_failures_expire_and_are_retried_when_visible_again(provider, clock, error, status, seconds):
    source = "http://public.example/a.png"
    _want(provider, source)
    provider.requests[0].finish(error=error, status=status)

    clock[0] += seconds - 1
    _want(provider, source)
    assert len(provider.requests) == 1

    clock[0] += 2
    _want(provider, source)
    assert len(provider.requests) == 2


def test_oversized_reply_is_aborted_and_uses_the_fallback(provider):
    _want(provider, "http://public.example/a.png")
    reply = provider.requests[0]

    reply.downloadProgress.emit(2 * 1024 * 1024 + 1, -1)

    assert reply.aborted
    assert len(provider._cache) == 0


def test_requests_set_a_timeout_and_follow_redirects_themselves(provider):
    _want(provider, "http://public.example/a", "http://public.example/a")

    assert len(provider.requests) == 1
    request = provider.requests[0].request
    assert request.transferTimeout() > 0
    policy = request.attribute(QNetworkRequest.Attribute.RedirectPolicyAttribute)
    assert policy == QNetworkRequest.RedirectPolicy.ManualRedirectPolicy


# --- decoding -----------------------------------------------------------------------------


def test_huge_image_is_refused_and_large_one_is_scaled(provider):
    huge, wide = "http://public.example/huge.png", "http://public.example/wide.png"
    _want(provider, huge, wide)
    provider.requests[0].finish(_png_bytes(7000, 7000))
    provider.requests[1].finish(_png_bytes(1200, 300))

    assert huge not in provider._cache
    logo = provider._cache[wide]
    assert logo.width() == logo_module.LOGO_SIDE  # fitted, keeping its 4:1 shape
    assert logo.height() <= logo_module.LOGO_SIDE // 3


def test_pixmaps_follow_the_device_pixel_ratio(provider):
    source = "http://public.example/a.png"
    provider.set_wanted("view", [(source, FILE_SOURCE)], 2.0)
    provider.requests[0].finish(_png_bytes(200, 200))

    logo = provider.pixmap(source, "A")
    fallback = provider.pixmap("", "A")
    assert (logo.devicePixelRatio(), logo.width()) == (2.0, 2 * logo_module.LOGO_SIDE)
    assert (fallback.devicePixelRatio(), fallback.width()) == (2.0, 2 * logo_module.FALLBACK_SIDE)


@pytest.mark.parametrize("source", ["~nosuchuser/logo.png", "/dev/zero", "http://[bad", "\0"])
def test_invalid_local_paths_never_raise(provider, source):
    _want(provider, source)

    assert not provider.pixmap(source, "A").isNull()
    assert provider.requests == []


def test_local_logo_file_is_loaded(provider, tmp_path):
    path = tmp_path / "logo.png"
    path.write_bytes(_png_bytes())
    loaded: list[str] = []
    provider.logo_loaded.connect(lambda source, _pixmap: loaded.append(source))

    _want(provider, str(path))

    assert loaded == [str(path)]


@pytest.mark.parametrize("identity", [PUBLIC_SOURCE, "url::http://192.168.1.9/l.m3u", ""])
def test_only_a_local_playlist_may_name_a_local_file(provider, tmp_path, monkeypatch, identity):
    path = tmp_path / "logo.png"
    path.write_bytes(_png_bytes())
    touched: list[str] = []
    monkeypatch.setattr(address_rule.Path, "is_file", lambda self: touched.append(str(self)) or True)

    _want(provider, str(path), identity=identity)

    assert touched == []
    assert str(path) not in provider._cache


@pytest.mark.parametrize(
    "source",
    [
        r"\\host\share\x.png",
        "//host/share/x.png",
        r"\/host\x.png",
        r"\\?\UNC\h\x.png",
        r"\??\UNC\host\share\x.png",
        "/??/UNC/host/share/x.png",
        "~/x.png",  # with a home on a network share
    ],
)
def test_network_paths_are_refused_even_for_local_playlists(provider, monkeypatch, source):
    monkeypatch.setenv("HOME", "//host/share")
    assert readable_file(source, FILE_SOURCE) is None
    touched: list[str] = []
    monkeypatch.setattr(address_rule.Path, "is_file", lambda self: touched.append(str(self)) or False)

    _want(provider, source)

    assert touched == []


class _WindowsPath(PureWindowsPath):
    def expanduser(self):
        return self


@pytest.mark.parametrize(
    "source",
    [
        r"\.\??\UNC\host\share\x.png",
        "/.//??/UNC/host/share/x.png",
        r"C:\logos\??\x.png",
        r"\\host\share\x.png",
    ],
)
def test_windows_paths_are_judged_as_they_are_opened(monkeypatch, source):
    monkeypatch.setattr(address_rule, "Path", _WindowsPath)

    assert readable_file(source, FILE_SOURCE) is None


def test_a_local_logo_path_is_returned_as_it_is_opened(monkeypatch):
    monkeypatch.setattr(address_rule, "Path", _WindowsPath)

    assert readable_file("C:/logos/./x.png", FILE_SOURCE) == _WindowsPath(r"C:\logos\x.png")


def test_cache_is_bounded_least_recently_used(provider, monkeypatch):
    monkeypatch.setattr(logo_module, "_CACHE_MAX_ENTRIES", 3)
    sources = _logos(4)
    _want(provider, *sources[:3])
    for reply in list(provider.requests):
        reply.finish(_png_bytes())
    provider.pixmap(sources[0], "a")  # touch: 1 is now the oldest

    _want(provider, sources[3])
    provider.requests[3].finish(_png_bytes())

    assert list(provider._cache) == [sources[2], sources[0], sources[3]]


def test_fallback_letters_reach_text_contrast():
    def luminance(color: QColor) -> float:
        channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in color.getRgbF()[:3]]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    for hue in range(360):
        assert 1.05 / (luminance(logo_module.fallback_color(hue)) + 0.05) >= 4.5


# --- address rule -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "fe80::1%eth0",
        "fd00::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
        "not an address",
        "64:ff9b::7f00:1",  # NAT64
        "64:ff9b::c0a8:101",
        "64:ff9b:1::a00:1",
        "64:ff9b:1::5db8:d70e",  # locally used NAT64: where the IPv4 address sits is not fixed
        "64:ff9b:1:a00:1:0:5db8:d70e",
        "2002:c0a8:101::1",  # 6to4
        "::7f00:1",  # IPv4-compatible
        "::c0a8:101",
        "::",
        "fec0::1",  # site-local
    ],
)
def test_non_public_addresses(address):
    assert not is_public(address)


@pytest.mark.parametrize("address", ["64:ff9b::5db8:d70e", "2002:5db8:d70e::1", "2606:4700::1"])
def test_ipv6_forms_of_public_addresses_stay_allowed(address):
    assert is_public(address)


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "2130706433",
        "0x7f000001",
        "127.1",
        "0177.0.0.1",
        "0",
        "::1",
        "[::ffff:10.0.0.1]",
        "localhost",
        "LocalHost.",
        "router.example",
        "mixed.example",
    ],
)
def test_public_source_may_not_reach_private_hosts(host):
    assert check_address(host, PUBLIC_SOURCE, lambda name: ADDRESSES.get(name, [])) is False


@pytest.mark.parametrize(
    ("host", "identity", "allowed"),
    [
        ("cdn.example", PUBLIC_SOURCE, True),
        ("unresolvable.example", PUBLIC_SOURCE, True),  # a proxy may be able to resolve it
        ("192.168.1.1", FILE_SOURCE, True),
        ("192.168.1.1", "url::http://192.168.1.9:8000/list.m3u", True),
        ("router.example", "xtream::http://nas.lan:8080::user::ts", True),
        ("nas.lan", "url::http://nas.lan/list.m3u", True),
        ("router.example", "url::http://mixed.example/list.m3u", False),
        ("router.example", "url::http://gone.example/list.m3u", False),
        ("192.168.1.1", "", False),  # unknown source
        ("192.168.1.1", "/old/style/path.m3u", False),
        ("::1", "xtream::http://[::1]:8080::user::ts", True),
    ],
)
def test_address_rule_by_source(host, identity, allowed):
    assert check_address(host, identity, lambda name: ADDRESSES.get(name, [])) is allowed


def test_logo_of_a_public_source_is_not_fetched_from_the_local_network(provider):
    sources = ["http://192.168.1.1/reboot", "http://localhost:8080/x", "http://router.example/a.png"]
    _want(provider, *sources, identity=PUBLIC_SOURCE)
    for host in ("public.example", "router.example"):  # the source's own host, then the target
        assert host in provider.lookups
        provider._resolved(host, ADDRESSES[host])

    assert provider.requests == []
    assert [source for source, _identity in provider._failed] == sources


def test_each_favorite_is_judged_by_its_own_source(provider):
    provider.set_wanted(
        "view",
        [("http://192.168.1.1/a.png", PUBLIC_SOURCE), ("http://192.168.1.1/b.png", FILE_SOURCE)],
        1.0,
    )

    assert _urls(provider.requests) == ["http://192.168.1.1/b.png"]


def test_redirect_to_a_private_address_is_not_followed(provider):
    _want(provider, "http://cdn.example/a.png", identity=PUBLIC_SOURCE)
    provider._resolved("cdn.example", ADDRESSES["cdn.example"])
    provider.requests[0].finish(status=302, target="/b.png")
    assert _urls(provider.requests)[1:] == ["http://cdn.example/b.png"]

    provider.requests[1].finish(status=302, target="http://127.0.0.1/admin")
    provider._resolved("public.example", ADDRESSES["public.example"])

    assert len(provider.requests) == 2
    assert not provider._running
    assert ("http://cdn.example/a.png", PUBLIC_SOURCE) in provider._failed


def test_name_lookups_are_cached_and_bounded(provider, clock):
    sources = [f"http://h{n}.example/a.png" for n in range(100)]
    _want(provider, *sources, identity=PUBLIC_SOURCE)
    assert len(provider.lookups) == 8

    provider._resolved("h0.example", ADDRESSES["public.example"])
    _want(provider, "http://h0.example/b.png", identity=PUBLIC_SOURCE)
    assert provider.lookups.count("h0.example") == 1
    clock[0] += 3600
    _want(provider, "http://h0.example/c.png", identity=PUBLIC_SOURCE)
    for host in [name for name in provider.lookups if name != "h0.example"]:
        provider._resolved(host, [])
    assert provider.lookups.count("h0.example") == 2


def test_destroying_a_provider_with_work_in_flight_is_safe(qapp):
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    provider = ChannelLogoProvider()
    provider.set_wanted(
        "view",
        [(f"http://127.0.0.1:{server.server_port}/a.png", FILE_SOURCE)],
        1.0,
    )
    provider._lookup_host("localhost")

    sip.delete(provider)
    QTest.qWait(200)
    server.server_close()


class _LogoHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/logo.png")
            self.end_headers()
            return
        body = _png_bytes() if self.path == "/logo.png" else b"x" * 3_000_000
        self.send_response(200)
        if self.path == "/logo.png":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):  # the client gave up on the oversized body
            self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_qt_network_follows_redirects_and_stops_at_the_size_limit(qapp):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LogoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    provider = ChannelLogoProvider()
    try:
        provider.set_wanted("view", [(f"{base}/redirect", FILE_SOURCE), (f"{base}/big", FILE_SOURCE)], 1.0)
        for _ in range(100):
            QTest.qWait(50)
            if not provider._running:
                break

        assert list(provider._cache) == [f"{base}/redirect"]
        assert f"{base}/big" in {source for source, _identity in provider._failed}
    finally:
        provider.deleteLater()
        server.shutdown()
        server.server_close()


# --- raster formats only ------------------------------------------------------------------


class _OpenWatch:
    """Reports whether a file was opened, through Linux inotify."""

    def __init__(self, path):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK)
        assert libc.inotify_add_watch(self.fd, os.fsencode(path), 0x20) >= 0  # IN_OPEN

    def opened(self) -> bool:
        try:
            return bool(os.read(self.fd, 4096))
        except BlockingIOError:
            return False

    def close(self) -> None:
        os.close(self.fd)


def _svg_naming(path) -> bytes:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="8" height="8">'
        f'<image width="8" height="8" xlink:href="{path}"/></svg>'
    ).encode()


_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 10 10]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF"
)


@pytest.mark.skipif(sys.platform != "linux", reason="watches file opens with inotify")
@pytest.mark.parametrize("kind", ["svg", "svgz", "pdf"])
@pytest.mark.parametrize("origin", ["network", "file"])
def test_vector_formats_are_refused_and_open_nothing(provider, tmp_path, kind, origin):
    secret = tmp_path / "secret.png"
    secret.write_bytes(_png_bytes())
    svg = _svg_naming(secret)
    payload = {"svg": svg, "svgz": gzip.compress(svg), "pdf": _PDF}[kind]
    if origin == "file":
        source = str(tmp_path / "logo.png")  # the name says nothing about the content
        (tmp_path / "logo.png").write_bytes(payload)
    else:
        source = "http://public.example/logo.png"
    watch = _OpenWatch(secret)
    try:
        _want(provider, source)
        if origin == "network":
            provider.requests[0].finish(payload)

        assert not watch.opened()
        assert source not in provider._cache
        assert (source, FILE_SOURCE) in provider._failed
    finally:
        watch.close()


def _animated_gif() -> bytes:
    header = b"GIF89a" + struct.pack("<HH", 1, 1) + b"\x80\x00\x00" + b"\xff\x00\x00\x00\x00\xff"
    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
    control = b"\x21\xf9\x04\x00\x0a\x00\x00\x00"
    frame = b"\x2c" + struct.pack("<HHHH", 0, 0, 1, 1) + b"\x00\x02\x02"
    red, blue = control + frame + b"\x44\x01\x00", control + frame + b"\x4c\x01\x00"
    return header + loop + red + blue + b"\x3b"


def _encoded(fmt: str, color: str = "red") -> bytes:
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, fmt, 80)  # Qt cannot read the 36-byte lossless WebP it writes at 100
    return bytes(data.data())


def _animated_webp() -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return tag + struct.pack("<I", len(body)) + body + b"\0" * (len(body) % 2)

    def u24(value: int) -> bytes:
        return value.to_bytes(3, "little")

    body = chunk(b"VP8X", b"\x02\0\0\0" + u24(15) + u24(15)) + chunk(b"ANIM", bytes(6))
    for color in ("red", "blue"):
        still = _encoded("WEBP", color)
        offset = 12
        while still[offset : offset + 4] not in (b"VP8 ", b"VP8L"):
            offset += 8 + int.from_bytes(still[offset + 4 : offset + 8], "little")
        body += chunk(b"ANMF", u24(0) + u24(0) + u24(15) + u24(15) + u24(100) + b"\x02" + still[offset:])
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


@pytest.mark.parametrize(
    "make",
    [
        _animated_gif,
        _animated_webp,
        lambda: _encoded("ICO"),
        lambda: _encoded("JPEG"),
        lambda: _encoded("BMP"),
        lambda: _encoded("WEBP"),
        _png_bytes,
    ],
    ids=["gif", "animated-webp", "ico", "jpeg", "bmp", "webp", "png"],
)
def test_raster_formats_give_their_first_picture(provider, make):
    source = "http://public.example/logo"
    _want(provider, source)

    provider.requests[0].finish(make())

    color = provider._cache[source].toImage().pixelColor(15, 15)
    assert color.red() > 200
    assert color.blue() < 60


# --- one name for check and connection ----------------------------------------------------

IDN_SOURCE = "url::http://faß.example/list.m3u"


@pytest.mark.parametrize(
    "url",
    [
        "http://faß.evil.com/a.png",
        "http://xn--fa-hia.evil.com/a.png",
        "http://fa%C3%9F.evil.com/a.png",
        "http://user@faß.evil.com./a.png",
    ],
)
def test_the_name_looked_up_is_the_one_qt_connects_to(provider, url):
    _want(provider, url, identity=PUBLIC_SOURCE)

    assert [host.rstrip(".") for host in provider.lookups] == ["xn--fa-hia.evil.com"]


def test_a_redirect_hop_is_checked_under_the_name_qt_connects_to(provider):
    _want(provider, "http://cdn.example/a.png", identity=PUBLIC_SOURCE)
    provider._resolved("cdn.example", ADDRESSES["cdn.example"])

    provider.requests[0].finish(status=302, target="http://faß.evil.com/b.png")

    assert provider.lookups[-1] == "xn--fa-hia.evil.com"


@pytest.mark.parametrize("url", ["http://a b/x.png", "http://fa\u00ad\u200ds.example/x.png", "http://a..b/x.png"])
def test_a_host_qt_cannot_encode_fails_without_a_lookup(provider, url):
    _want(provider, url, identity=PUBLIC_SOURCE)

    assert provider.lookups == []
    assert provider.requests == []
    assert (url, PUBLIC_SOURCE) in provider._failed


@pytest.mark.parametrize(
    "url",
    [
        "http://%31%32%37.0.0.1/",
        "http://\uff11\uff12\uff17.0.0.1/",  # full-width digits
        "http://127\u30020\u30020\u30021./",  # ideographic full stops
        "http://\u24dbocalhost/",  # circled letter
        "http://public.example\\@127.0.0.1/",
    ],
)
def test_other_spellings_of_a_local_address_are_blocked(provider, url):
    _want(provider, url, identity=PUBLIC_SOURCE)
    provider._resolved("public.example", ADDRESSES["public.example"])  # the own host is looked up too

    assert provider.requests == []
    assert (url, PUBLIC_SOURCE) in provider._failed


@pytest.mark.parametrize("host", ["faß.example", "xn--fa-hia.example", "FAẞ.example."])
def test_own_international_host_matches_in_both_spellings(host):
    assert check_address(host, IDN_SOURCE, lambda _name: ["10.0.0.1"]) is True


@pytest.mark.parametrize(
    ("host", "identity"),
    [
        ("xn--fa-hia.example", IDN_SOURCE),
        ("a_b.xn--fa-hia.example", "url::http://a_b.faß.example/list.m3u"),
    ],
)
def test_own_host_with_international_name_needs_no_lookup(host, identity):
    assert check_address(host, identity, lambda _name: ["10.0.0.1"]) is True


def test_a_lookalike_of_the_own_international_host_is_not_the_own_host():
    lookup = {"fass.example": ["10.0.0.1"], "xn--fa-hia.example": ["93.184.215.14"]}.get

    assert check_address("fass.example", IDN_SOURCE, lookup) is False


# --- queue limit and deadline -------------------------------------------------------------


def test_jobs_waiting_for_one_host_keep_the_limit_and_order(provider):
    sources = [f"http://cdn.example/{n}.png" for n in range(20)]
    _want(provider, *sources, identity=PUBLIC_SOURCE)

    provider._resolved("cdn.example", ADDRESSES["cdn.example"])

    assert _urls(provider.requests) == sources[:8]
    provider.requests[0].finish(_png_bytes())
    assert _urls(provider.requests)[8:] == sources[8:9]


def test_a_job_dropped_while_its_lookup_runs_is_not_started(provider):
    sources = [f"http://cdn.example/{n}.png" for n in range(3)]
    _want(provider, *sources, identity=PUBLIC_SOURCE)
    _want(provider, sources[2], identity=PUBLIC_SOURCE)

    provider._resolved("cdn.example", ADDRESSES["cdn.example"])

    assert _urls(provider.requests) == sources[2:]


def test_a_queued_redirect_hop_survives_a_new_report(provider):
    sources = [f"http://public.example/{n}.png" for n in range(10)]
    _want(provider, *sources, identity=PUBLIC_SOURCE)
    for number in (0, 1):
        provider.requests[number].finish(status=302, target=f"http://cdn.example/{number}.png")
    provider._resolved("cdn.example", ADDRESSES["cdn.example"])
    _want(provider, *sources, identity=PUBLIC_SOURCE)
    started = len(provider.requests)

    provider.requests[2].finish(_png_bytes())

    assert _urls(provider.requests[started:]) == ["http://cdn.example/1.png"]


def test_a_logo_that_takes_too_long_is_given_up(provider, monkeypatch):
    monkeypatch.setattr(logo_module, "_DEADLINE_SECONDS", 0.05, raising=False)
    source = "http://public.example/a.png"
    _want(provider, source)

    QTest.qWait(200)

    assert provider.requests[0].aborted
    assert (source, FILE_SOURCE) in provider._failed
    assert not provider._running


def test_redirects_share_one_deadline(provider, clock):
    _want(provider, "http://public.example/a.png")
    clock[0] += 29.95
    provider.requests[0].finish(status=302, target="/b.png")

    QTest.qWait(250)

    assert provider.requests[1].aborted


# --- guide download -------------------------------------------------------------------------


@pytest.fixture
def fake_network(monkeypatch):
    """Answers below requests' adapter, so the guard and redirect handling stay real."""
    sent: list[str] = []
    redirects: dict[str, str] = {}

    def send(self, request, **_kwargs):
        sent.append(request.url)
        response = requests.Response()
        response.url, response.request = request.url, request
        response.status_code, body = 200, b"<tv/>"
        if request.url in redirects:
            response.status_code, body = 302, b""
            response.headers["location"] = redirects[request.url]
        response.raw = HTTPResponse(body=io.BytesIO(body), preload_content=False)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *_args, **_kwargs: [(0, 0, 0, "", (a, 0)) for a in ADDRESSES.get(host, [host])],
    )
    return sent, redirects


def _fetch(url, identity):
    return bounded_download.download(url, what="guide", max_bytes=1000, deadline_seconds=5, source_identity=identity)


def test_offered_guide_is_judged_by_the_source_that_offers_it(qapp, fake_network):
    controller = EPGController(EPGService(None))  # the repository is never reached
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)

    controller.load_epg_provider("http://127.0.0.1/g.xml", PUBLIC_SOURCE)
    for _ in range(100):
        QTest.qWait(20)
        if errors:
            break

    assert errors == [BLOCKED_GUIDE_MESSAGE]
    assert fake_network[0] == []


@pytest.mark.parametrize("url", ["http://127.0.0.1/g.xml", "http://router.example/g.xml"])
def test_guide_offered_by_a_public_source_is_blocked_on_the_local_network(fake_network, url):
    with pytest.raises(NetworkError) as error:
        _fetch(url, PUBLIC_SOURCE)

    assert str(error.value) == BLOCKED_GUIDE_MESSAGE
    assert fake_network[0] == []


def test_guide_redirect_from_public_to_private_is_not_followed(fake_network):
    sent, redirects = fake_network
    redirects["http://cdn.example/g.xml"] = "http://169.254.169.254/latest"

    with pytest.raises(NetworkError, match="your own network"):
        _fetch("http://cdn.example/g.xml", PUBLIC_SOURCE)

    assert sent == ["http://cdn.example/g.xml"]


@pytest.mark.parametrize(
    ("url", "identity"),
    [
        ("http://nas.lan/g.xml", "url::http://nas.lan/list.m3u"),
        ("http://router.example/g.xml", FILE_SOURCE),
        ("http://router.example/g.xml", None),  # typed by the user
        ("http://public.example/xmltv.php?username=u&password=p", "xtream::http://public.example::u::ts"),
    ],
)
def test_allowed_guide_addresses(fake_network, monkeypatch, url, identity):
    if identity is None:
        monkeypatch.setattr(bounded_download.requests, "get", lambda url, **_kwargs: FakeResponse(b"<tv/>"))

    assert _fetch(url, identity).content == b"<tv/>"
