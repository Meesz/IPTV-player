"""Channel logos: fetched for the rows on screen only, decoded small, failures retried later."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Hashable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QImageReader, QPainter, QPainterPath, QPixmap
from PyQt6.QtNetwork import QHostInfo, QNetworkAccessManager, QNetworkReply, QNetworkRequest

from core.address_rule import check_address, may_read_file
from core.bounded_download import is_http_url

LOGO_SIDE = 30  # logical pixels of a logo inside its tile
FALLBACK_SIDE = 36
_MAX_ACTIVE = 8  # downloads plus name lookups
_TRANSFER_TIMEOUT_MS = 10_000
_MAX_BYTES = 2 * 1024 * 1024
_MAX_PIXELS = 3072 * 3072  # Qt decodes a PNG in full before scaling it
_MAX_REDIRECTS = 5
_DEADLINE_SECONDS = 30.0  # for all hops of one logo; the transfer timeout restarts with every byte
# Raster formats only: an SVG may name local files or network shares, which Qt then opens.
_RASTER_FORMATS = frozenset({b"png", b"jpeg", b"gif", b"webp", b"bmp", b"ico"})
_RETRY_SECONDS = 60.0
_LASTING_RETRY_SECONDS = 600.0  # 404 and blocked addresses
_CACHE_MAX_ENTRIES = 500
_MAX_FAILURES = 2000
_HOST_TTL_SECONDS = 60.0
_HOST_CACHE_MAX_ENTRIES = 256

_Key = tuple[str, str]  # logo address, identity of the source that named it


@dataclass
class _Job:
    key: _Key
    url: str  # the current redirect hop
    redirects: int = 0
    deadline: float | None = None  # set by the first request


def fallback_color(hue: int) -> QColor:
    """The letter tile's background: dark enough for white text to reach 4.5:1."""
    color = QColor.fromHsl(hue, 130, 108)
    while _relative_luminance(color) > 1.05 / 4.5 - 0.05:
        color = color.darker(108)
    return color


def _relative_luminance(color: QColor) -> float:
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in color.getRgbF()[:3]]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _bounded_put(cache: OrderedDict, key, value, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


class ChannelLogoProvider(QObject):
    logo_loaded = pyqtSignal(str, object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._manager = QNetworkAccessManager(self)
        self._manager.finished.connect(self._on_reply_finished)
        self._ratio = 1.0
        self._cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._fallbacks: OrderedDict[tuple[str, int], QPixmap] = OrderedDict()
        self._failed: OrderedDict[_Key, float] = OrderedDict()  # when each may be tried again
        self._hosts: OrderedDict[str, tuple[float, list[str]]] = OrderedDict()
        self._views: dict[Hashable, Sequence[_Key]] = {}  # latest report last
        self._queue: list[_Job] = []
        self._waiting: dict[str, list[_Job]] = {}  # by the host being looked up
        self._running: dict[QNetworkReply, _Job] = {}

    def pixmap(self, source: str, name: str) -> QPixmap:
        """What to paint now; never starts a request."""
        cached = self._cache.get(source)
        if cached is None:
            return self._fallback(name)
        self._cache.move_to_end(source)
        return cached

    def set_wanted(self, view: Hashable, logos: Sequence[_Key], device_pixel_ratio: float) -> None:
        """``view`` now shows ``(logo, source identity)`` rows; fetch what is on screen, drop the rest."""
        if logos and device_pixel_ratio != self._ratio:
            self._ratio = device_pixel_ratio
            self._cache.clear()
            self._fallbacks.clear()
        self._views.pop(view, None)
        if logos:
            self._views[view] = logos

        now = time.monotonic()
        wanted: dict[_Key, None] = {}
        for shown in reversed(list(self._views.values())):
            for key in shown:
                source = key[0]
                if not source or source in self._cache or self._failed.get(key, 0) > now:
                    continue
                if is_http_url(source):
                    wanted[key] = None
                else:
                    self._load_file(key)

        for reply, job in list(self._running.items()):
            if job.key not in wanted:
                del self._running[reply]  # first, so that abort() finds no job
                reply.abort()
        for jobs in self._waiting.values():
            jobs[:] = [job for job in jobs if job.key in wanted]
        busy = {job.key for job in self._active_jobs()}
        queued = {job.key: job for job in self._queue}  # may be part way through its redirects
        self._queue = [queued.get(key) or _Job(key, key[0]) for key in wanted if key not in busy]
        self._pump()

    def _active_jobs(self) -> list[_Job]:
        return [*self._running.values(), *(job for jobs in self._waiting.values() for job in jobs)]

    def _pump(self) -> None:
        # A lookup holds its slot until it answers, which bounds how many a fast scroll can queue.
        while self._queue and len(self._running) + len(self._waiting) < _MAX_ACTIVE:
            job = self._queue.pop(0)
            source = job.key[0]
            if source not in self._cache and all(other.key[0] != source for other in self._running.values()):
                self._start(job)

    def _start(self, job: _Job) -> None:
        # The name as Qt puts it on the wire; empty when Qt cannot encode it.
        host = QUrl(job.url).host(QUrl.ComponentFormattingOption.EncodeUnicode)
        verdict = check_address(host, job.key[1], self._known_addresses) if host else False
        if verdict is False:
            self._fail(job.key, _LASTING_RETRY_SECONDS)
        elif verdict is not True:
            jobs = self._waiting.get(verdict)
            if jobs is not None:
                jobs.append(job)
            else:
                self._waiting[verdict] = [job]
                self._lookup_host(verdict)
        else:
            self._get(job)

    def _known_addresses(self, host: str) -> list[str] | None:
        entry = self._hosts.get(host)
        if entry is None or entry[0] <= time.monotonic():
            return None
        return entry[1]

    def _lookup_host(self, host: str) -> None:
        # A bound method of this object: Qt drops the answer if the provider is gone by then.
        QHostInfo.lookupHost(host, self._on_host_info)

    def _on_host_info(self, info: QHostInfo) -> None:
        self._resolved(info.hostName(), [address.toString() for address in info.addresses()])

    def _resolved(self, host: str, addresses: list[str]) -> None:
        expires = time.monotonic() + _HOST_TTL_SECONDS
        _bounded_put(self._hosts, host, (expires, addresses), _HOST_CACHE_MAX_ENTRIES)
        # All of them held one slot together, so _pump starts them as slots allow.
        self._queue[:0] = self._waiting.pop(host, [])
        self._pump()

    def _get(self, job: _Job) -> None:
        request = QNetworkRequest(QUrl(job.url))
        request.setTransferTimeout(_TRANSFER_TIMEOUT_MS)
        # Every hop is checked against the address rule, so Qt must not follow redirects itself.
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        # Images are compressed already, and without this Qt would inflate a reply past the limit.
        request.setRawHeader(b"Accept-Encoding", b"identity")
        reply = self._manager.get(request)
        assert reply is not None  # QNetworkAccessManager.get always returns a reply
        self._running[reply] = job
        reply.downloadProgress.connect(partial(self._on_progress, reply))
        now = time.monotonic()
        if job.deadline is None:
            job.deadline = now + _DEADLINE_SECONDS
        timer = QTimer(reply)  # goes when the reply does
        timer.setSingleShot(True)
        timer.timeout.connect(reply.abort)
        timer.start(max(0, round((job.deadline - now) * 1000)))

    def _on_progress(self, reply: QNetworkReply, received: int, total: int) -> None:
        if max(received, total) > _MAX_BYTES and reply in self._running:
            reply.abort()

    def _on_reply_finished(self, reply: QNetworkReply) -> None:
        job = self._running.pop(reply, None)
        reply.deleteLater()
        if job is None:  # aborted because its row left the screen
            return
        if reply.error() != QNetworkReply.NetworkError.NoError:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            self._fail(job.key, _LASTING_RETRY_SECONDS if status == 404 else _RETRY_SECONDS)
        elif (target := reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)) and not target.isEmpty():
            self._follow(job, target)
        else:
            payload = reply.readAll()
            pixmap = self._decode_bytes(payload) if payload.size() <= _MAX_BYTES else None
            self._store(job.key, pixmap)
        self._pump()

    def _follow(self, job: _Job, target: QUrl) -> None:
        current = QUrl(job.url)
        url = current.resolved(target)
        downgrade = current.scheme() == "https" and url.scheme() != "https"
        if job.redirects >= _MAX_REDIRECTS or url.scheme() not in {"http", "https"} or downgrade:
            self._fail(job.key, _RETRY_SECONDS)
            return
        self._start(_Job(job.key, url.toString(), job.redirects + 1, job.deadline))

    def _load_file(self, key: _Key) -> None:
        if not may_read_file(*key):
            self._fail(key, _LASTING_RETRY_SECONDS)
            return
        try:
            path = Path(key[0]).expanduser()
            # Only regular files: reading a device or a pipe would block the UI.
            found = path.is_file()
        except (OSError, RuntimeError, ValueError):  # "~nosuchuser", embedded NUL
            found = False
        self._store(key, self._decode(QImageReader(str(path))) if found else None)

    def _decode_bytes(self, payload: QByteArray) -> QPixmap | None:
        buffer = QBuffer(payload)
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        return self._decode(QImageReader(buffer))

    def _decode(self, reader: QImageReader) -> QPixmap | None:
        reader.setDecideFormatFromContent(True)
        # Asked before size() or read(): those already parse the picture.
        if reader.format().data() not in _RASTER_FORMATS:
            return None
        size = reader.size()
        if not size.isValid() or size.width() * size.height() > _MAX_PIXELS:
            return None
        side = round(LOGO_SIDE * self._ratio)
        fitted = size.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio).expandedTo(QSize(1, 1))
        reader.setScaledSize(fitted)
        image = reader.read()
        if image.isNull():
            return None
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(self._ratio)
        return pixmap

    def _store(self, key: _Key, pixmap: QPixmap | None) -> None:
        if pixmap is None:
            self._fail(key, _RETRY_SECONDS)
            return
        self._failed.pop(key, None)
        _bounded_put(self._cache, key[0], pixmap, _CACHE_MAX_ENTRIES)
        self.logo_loaded.emit(key[0], pixmap)

    def _fail(self, key: _Key, seconds: float) -> None:
        _bounded_put(self._failed, key, time.monotonic() + seconds, _MAX_FAILURES)

    def _fallback(self, name: str) -> QPixmap:
        letter = next((char for char in name if char.isalnum()), "?").upper()[:1]
        hue = sum(map(ord, name)) % 360
        cached = self._fallbacks.get((letter, hue))
        if cached is not None:
            return cached

        side = round(FALLBACK_SIDE * self._ratio)
        pixmap = QPixmap(side, side)
        pixmap.setDevicePixelRatio(self._ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, FALLBACK_SIDE, FALLBACK_SIDE, 8, 8)
        painter.fillPath(path, fallback_color(hue))
        painter.setPen(QColor("white"))
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(17)
        painter.setFont(font)
        painter.drawText(0, 0, FALLBACK_SIDE, FALLBACK_SIDE, Qt.AlignmentFlag.AlignCenter, letter)
        painter.end()
        _bounded_put(self._fallbacks, (letter, hue), pixmap, _CACHE_MAX_ENTRIES)
        return pixmap
