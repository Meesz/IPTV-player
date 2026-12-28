"""Downloading with retries and bounded reading of streamed ``requests`` responses."""

from __future__ import annotations

import logging
import os
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import requests
from requests.exceptions import ConnectionError as RequestConnectionError
from requests.exceptions import HTTPError, RequestException, SSLError, Timeout, TooManyRedirects
from urllib3.exceptions import ReadTimeoutError

from core.address_rule import GuardedAdapter
from core.errors import DownloadLimitError, NetworkError, ValidationError
from core.limits import DOWNLOAD_CHUNK_BYTES
from core.redaction import redact_url

logger = logging.getLogger(__name__)

# Some providers reject the default python-requests User-Agent with 403.
USER_AGENT = "SimpleIPTVPlayer/1.0"

DOWNLOAD_ATTEMPTS = 3
# Delay before retry n is BASE * FACTOR ** (n - 1): 0.5 s, then 1 s with three attempts.
RETRY_BACKOFF_BASE_SECONDS = 0.5
RETRY_BACKOFF_FACTOR = 2
# Client errors that may clear up on their own: Request Timeout and Too Many Requests.
_TRANSIENT_CLIENT_ERRORS = frozenset({408, 429})
# Module-level hook so tests can avoid real delays.
_sleep = time.sleep

# Tracked so a forced process exit can still delete files that blocked workers own.
_temporary_downloads: set[Path] = set()


@contextmanager
def temporary_download(suffix: str) -> Iterator[Path]:
    """Yield the path of a new empty temporary file and delete it afterwards."""
    handle, name = tempfile.mkstemp(suffix=suffix)
    os.close(handle)
    path = Path(name)
    _temporary_downloads.add(path)
    try:
        yield path
    finally:
        _remove_temporary(path)


def remove_temporary_downloads() -> None:
    for path in list(_temporary_downloads):
        _remove_temporary(path)


def _remove_temporary(path: Path) -> None:
    _temporary_downloads.discard(path)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove temporary download file %s: %s", path, exc)


@dataclass(frozen=True)
class Download:
    content: bytes  # empty when the body was written to a file
    final_url: str  # where the body was served from, after redirects


def is_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def download(
    url: str,
    *,
    what: str,
    max_bytes: int,
    deadline_seconds: float,
    path: Path | None = None,
    cancel_callback: Callable[[], bool] | None = None,
    source_identity: str | None = None,
) -> Download:
    """Download ``url`` into memory, or into ``path``, retrying failures that may clear up.

    ``source_identity`` marks an address offered by that source rather than typed by the
    user; it and every redirect are then held to ``core.address_rule``.

    ``what`` names the thing for messages ("playlist", "guide"). Raises
    ``ValidationError`` for an unusable address, ``NetworkError`` when the download
    fails and ``CancelledError`` once ``cancel_callback`` returns true. Messages and
    log lines name only the scheme and host.
    """
    source = redact_url(url)
    invalid = f"Invalid {what} URL: {source}. Use an address that starts with http:// or https://."
    if not is_http_url(url):
        raise ValidationError(invalid)

    reason = ""
    status: int | None = None
    timed_out = False
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            response = _get(url, source_identity)
            try:
                response.raise_for_status()
            except BaseException:
                response.close()
                raise
            final_url = getattr(response, "url", "") or url
            if final_url != url:
                logger.info("The %s download was redirected to %s", what, redact_url(final_url))

            def read(sink: _ByteSink | None, response: Any = response) -> bytes:
                return read_bounded(
                    response,
                    max_bytes=max_bytes,
                    deadline_seconds=deadline_seconds,
                    description=f"{what.capitalize()} download",
                    sink=sink,
                    cancel_callback=cancel_callback,
                )

            if path is None:
                return Download(read(None), final_url)
            with path.open("wb") as sink:  # reopened per attempt, dropping a partial body
                read(sink)
            return Download(b"", final_url)
        except (RequestException, ValueError) as exc:
            if isinstance(exc, ValueError):  # requests' InvalidURL and friends
                if failed_while_redirecting(exc):
                    raise NetworkError(
                        f"Failed to download {what}: {source}. The server redirected to an unsupported address. "
                        "Try again later or ask your provider."
                    ) from None
                if isinstance(exc, RequestException):
                    raise ValidationError(invalid) from None
                raise
            timed_out = is_timeout(exc)
            status = getattr(exc.response, "status_code", None) if isinstance(exc, HTTPError) else None
            reason = _failure_reason(exc, status)
            logger.warning(
                "The %s download failed (%s/%s) for %s: %s", what, attempt, DOWNLOAD_ATTEMPTS, source, reason
            )
            if status is not None and 400 <= status < 500 and status not in _TRANSIENT_CLIENT_ERRORS:
                break
        if attempt < DOWNLOAD_ATTEMPTS:
            _ensure_not_cancelled(cancel_callback, what)
            _sleep(RETRY_BACKOFF_BASE_SECONDS * RETRY_BACKOFF_FACTOR ** (attempt - 1))
            _ensure_not_cancelled(cancel_callback, what)

    # "from None": the requests exception text holds the full URL and would reach logged tracebacks.
    if timed_out:
        raise NetworkError(
            f"Timed out while downloading {what}: {source}. Check your connection and try again."
        ) from None
    advice = (
        "Check the address and that the account is still active."
        if status in {401, 403}
        else "Check the address and try again."
    )
    raise NetworkError(f"Failed to download {what}: {source} ({reason}). {advice}") from None


def _get(url: str, source_identity: str | None) -> requests.Response:
    headers = {"User-Agent": USER_AGENT}
    if source_identity is None:
        return requests.get(url, timeout=20, stream=True, headers=headers)
    # Closing the session early leaves the streamed connection readable, as in requests.get.
    with requests.Session() as session:
        adapter = GuardedAdapter(source_identity)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session.get(url, timeout=20, stream=True, headers=headers)


def is_timeout(exc: BaseException) -> bool:
    """A read timeout in the middle of a body arrives as ``ConnectionError(ReadTimeoutError)``."""
    if isinstance(exc, Timeout):
        return True
    return isinstance(exc, RequestConnectionError) and any(isinstance(arg, ReadTimeoutError) for arg in exc.args)


def failed_while_redirecting(exc: BaseException) -> bool:
    """requests reports an unusable redirect target as if it were the address asked for."""
    return any(frame.f_code.co_name == "resolve_redirects" for frame, _line in traceback.walk_tb(exc.__traceback__))


def _failure_reason(exc: RequestException, status: int | None) -> str:
    if status is not None:
        phrase = next((item.phrase for item in HTTPStatus if item == status), "")
        return f"HTTP {status} {phrase}".rstrip()
    if is_timeout(exc):
        return "the server did not answer in time"
    if isinstance(exc, SSLError):
        return "the secure connection failed"
    if isinstance(exc, RequestConnectionError):
        return "could not connect to the server"
    if isinstance(exc, TooManyRedirects):
        return "too many redirects"
    return "the server sent an incomplete or unreadable answer"


def _ensure_not_cancelled(cancel_callback: Callable[[], bool] | None, what: str) -> None:
    if cancel_callback is not None and cancel_callback():
        raise CancelledError(f"{what.capitalize()} download cancelled")


class _ByteSink(Protocol):
    def write(self, data: bytes, /) -> Any: ...


def read_bounded(
    response: Any,
    *,
    max_bytes: int,
    deadline_seconds: float,
    description: str,
    sink: _ByteSink | None = None,
    cancel_callback: Callable[[], bool] | None = None,
) -> bytes:
    """Read a ``stream=True`` response within a byte budget and a wall-clock deadline.

    Returns the body as bytes, or ``b""`` after writing every chunk to ``sink`` when
    one is given. Raises ``DownloadLimitError`` (never containing the URL) when the
    declared or actual size exceeds ``max_bytes`` or the deadline passes, and
    ``CancelledError`` once ``cancel_callback`` returns true. The response is always
    closed.

    The deadline and cancellation are best-effort: they are only checked between reads. ``iter_content`` can
    block until a full chunk arrives, so a server trickling data may overrun it; each
    individual socket read is still bounded by the request timeout.
    """
    try:
        declared = _declared_length(response)
        if declared is not None and declared > max_bytes:
            raise DownloadLimitError(f"{description} is too large (limit {max_bytes} bytes)")
        deadline = time.monotonic() + deadline_seconds
        total = 0
        chunks: list[bytes] = []
        for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
            if cancel_callback is not None and cancel_callback():
                raise CancelledError(f"{description} cancelled")
            if time.monotonic() > deadline:
                raise DownloadLimitError(
                    f"{description} took too long to download (limit {deadline_seconds:g} seconds)"
                )
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise DownloadLimitError(f"{description} is too large (limit {max_bytes} bytes)")
            if sink is not None:
                sink.write(chunk)
            else:
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        response.close()


def _declared_length(response: Any) -> int | None:
    headers = getattr(response, "headers", None) or {}
    value = headers.get("Content-Length")
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None
