from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode, urlparse, urlunparse

import requests
from requests import Response
from requests.exceptions import ConnectionError, HTTPError, RequestException, SSLError, Timeout

from core import limits
from core.bounded_download import USER_AGENT, failed_while_redirecting, is_timeout, read_bounded
from core.errors import DownloadLimitError, NetworkError, ParsingError, ValidationError
from core.models import Channel, ParseWarning, XtreamCredentials, encodable_text
from core.redaction import redact_text, redact_url

logger = logging.getLogger(__name__)

_LIVE_STREAM_TYPES = frozenset({"", "live", "created_live", "radio_streams"})


@dataclass(frozen=True)
class XtreamAuth:
    """Result of authentication: the credentials (with final scheme) to use for the rest of the load."""

    credentials: XtreamCredentials
    payload: dict[str, Any]


class _ConnectionFailed(NetworkError):
    """The server could not be reached, so another attempt is worthwhile."""


class _SecureConnectionFailed(_ConnectionFailed):
    """The server was reached but the TLS connection could not be made."""


class XtreamClient:
    """Minimal Xtream-compatible client for live TV authentication and channel loading."""

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        self._local = threading.local()

    @property
    def session(self) -> requests.Session:
        """One Session per thread: ``requests.Session`` is not safe to share between overlapping loads."""
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
            session.headers.update(
                {
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json, text/plain, */*",
                    "Connection": "close",
                }
            )
        return session

    def validate_credentials(
        self,
        credentials: XtreamCredentials,
        *,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> XtreamAuth:
        """Authenticate; this is the only step that may upgrade a plain-HTTP server to HTTPS."""
        effective = credentials.normalized()
        logger.info(
            "Validating Xtream credentials for %s (timeout=%ss)",
            effective.redacted_summary(),
            self.timeout,
        )
        try:
            payload = self._request_json(effective, {}, cancel_callback)
        except _ConnectionFailed as exc:
            if urlparse(effective.server_url).scheme != "http":
                raise
            logger.info("Retrying Xtream authenticate request over HTTPS for %s", effective.redacted_summary())
            secure = replace(effective, server_url=self._force_https(effective.server_url))
            try:
                payload = self._request_json(secure, {}, cancel_callback)
            except _ConnectionFailed as retry_exc:
                logger.warning("Xtream HTTPS retry also failed for %s", secure.redacted_summary())
                # A bad certificate says more than "could not connect", whichever attempt met it.
                for failure in (retry_exc, exc):
                    if isinstance(failure, _SecureConnectionFailed):
                        raise NetworkError(str(failure)) from failure
                raise NetworkError(
                    "Could not connect to the Xtream source over HTTP or HTTPS. "
                    "Check the server URL and your network connection."
                ) from exc
            logger.info("Xtream source required HTTPS for %s", effective.redacted_summary())
            effective = secure
        self._ensure_authenticated(payload)
        logger.info("Xtream authentication succeeded for %s", effective.redacted_summary())
        return XtreamAuth(effective, payload)

    def fetch_live_categories(
        self,
        credentials: XtreamCredentials,
        *,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        logger.debug(
            "Fetching Xtream live categories for %s",
            credentials.normalized().redacted_summary(),
        )
        payload = self._request_json(credentials, {"action": "get_live_categories"}, cancel_callback)
        items = self._as_items(payload)
        categories: dict[str, str] = {}
        for item in items or []:
            if not isinstance(item, dict):
                continue
            category_id = self._text(item.get("category_id"))
            category_name = self._text(item.get("category_name"))
            if category_id and category_name:
                categories[category_id] = category_name
        # A login object also has dict values, so entries without one category are not a category list.
        if items is None or (items and not categories):
            logger.warning(
                "Xtream categories payload had unexpected content for %s: %s",
                credentials.normalized().redacted_summary(),
                type(payload).__name__,
            )
            raise ParsingError("Xtream categories response was invalid")
        logger.debug(
            "Fetched %s Xtream live categories for %s",
            len(categories),
            credentials.normalized().redacted_summary(),
        )
        return categories

    def fetch_live_channels(
        self,
        credentials: XtreamCredentials,
        *,
        cancel_callback: Callable[[], bool] | None = None,
        warnings: list[ParseWarning] | None = None,
    ) -> list[Channel]:
        """Fetch live channels with ``credentials`` as given; non-fatal problems are appended to ``warnings``."""
        logger.info(
            "Fetching Xtream live channels for %s",
            credentials.normalized().redacted_summary(),
        )
        try:
            categories = self.fetch_live_categories(credentials, cancel_callback=cancel_callback)
        except (NetworkError, ParsingError) as exc:
            logger.warning(
                "Continuing without Xtream categories for %s: %s",
                credentials.normalized().redacted_summary(),
                redact_text(str(exc)),
            )
            categories = {}
            if warnings is not None:
                warnings.append(
                    ParseWarning(
                        code="xtream_categories_unavailable",
                        message=(
                            "Channel categories could not be loaded from the provider, so some channels "
                            "may have no group. Reload the source to try again."
                        ),
                    )
                )
        payload = self._request_json(credentials, {"action": "get_live_streams"}, cancel_callback)
        items = self._as_items(payload)
        if items is None:
            logger.warning(
                "Xtream live streams payload had unexpected type for %s: %s",
                credentials.normalized().redacted_summary(),
                type(payload).__name__,
            )
            raise ParsingError("Xtream live streams response was invalid")

        channels: list[Channel] = []
        skipped_non_live = 0
        skipped_invalid = 0
        # Normalize credentials and build the invariant URL parts once per fetch.
        stream_credentials = credentials.normalized()
        url_prefix = stream_credentials.stream_url_prefix()
        url_suffix = f".{stream_credentials.output}"
        for item in items:
            if not isinstance(item, dict):
                skipped_invalid += 1
                continue
            if self._text(item.get("stream_type")).lower() not in _LIVE_STREAM_TYPES:
                skipped_non_live += 1
                continue

            stream_id = self._text(item.get("stream_id"))
            name = self._text(item.get("name"))
            if not stream_id or not name:
                skipped_invalid += 1
                continue

            category_id = self._text(item.get("category_id"))
            group_name = categories.get(category_id) or self._text(item.get("category_name"))
            channel_number = self._to_int(item.get("num"))
            encoded_stream_id = quote(stream_id, safe="")

            channels.append(
                Channel(
                    name=name,
                    url=f"{url_prefix}{encoded_stream_id}{url_suffix}",
                    group=group_name,
                    logo=self._text(item.get("stream_icon")),
                    epg_id=self._text(item.get("epg_channel_id") or item.get("epg_channel") or item.get("channel_id")),
                    channel_number=channel_number,
                )
            )

        logger.debug(
            "Xtream live stream mapping for %s: %s channels, %s non-live skipped, %s invalid skipped",
            credentials.normalized().redacted_summary(),
            len(channels),
            skipped_non_live,
            skipped_invalid,
        )
        if not channels:
            logger.warning(
                "Xtream source returned no usable live channels for %s",
                credentials.normalized().redacted_summary(),
            )
            raise ValidationError("Xtream source did not return any live channels")
        return channels

    def _request_json(
        self,
        credentials: XtreamCredentials,
        params: dict[str, str],
        cancel_callback: Callable[[], bool] | None = None,
    ) -> Any:
        """Request JSON, retrying once on the same scheme if the connection fails."""
        normalized = credentials.normalized()
        try:
            return self._send(normalized, params, cancel_callback)
        except _ConnectionFailed:
            logger.info(
                "Retrying Xtream %s request for %s",
                params.get("action", "authenticate"),
                normalized.redacted_summary(),
            )
            return self._send(normalized, params, cancel_callback)

    def _send(
        self,
        credentials: XtreamCredentials,
        params: dict[str, str],
        cancel_callback: Callable[[], bool] | None,
    ) -> Any:
        if cancel_callback is not None and cancel_callback():
            raise CancelledError("Xtream load cancelled")
        url = self._build_api_url(credentials, params)
        action = params.get("action", "authenticate")
        logger.debug(
            "Issuing Xtream %s request to %s",
            action,
            redact_url(url),
        )
        try:
            response = self.session.get(url, timeout=self.timeout, stream=True)
            try:
                response.raise_for_status()
            except BaseException:
                response.close()
                raise
            logger.debug(
                "Xtream %s response received from %s with status=%s content_type=%s",
                action,
                credentials.redacted_summary(),
                getattr(response, "status_code", "unknown"),
                getattr(getattr(response, "headers", {}), "get", lambda *_args, **_kwargs: "")("Content-Type", ""),
            )
            return self._parse_json(
                response,
                source=credentials.redacted_summary(),
                action=action,
                cancel_callback=cancel_callback,
            )
        except DownloadLimitError as exc:
            logger.warning(
                "Xtream %s response exceeded download limits for %s: %s",
                action,
                credentials.redacted_summary(),
                exc,
            )
            raise
        except Timeout as exc:
            raise self._timed_out(action, credentials) from exc
        except HTTPError as exc:
            logger.warning(
                "Xtream %s request returned HTTP error for %s: %s",
                action,
                credentials.redacted_summary(),
                redact_text(str(exc)),
            )
            status = getattr(exc.response, "status_code", None)
            raise NetworkError(self._http_error_message(status)) from exc
        except ConnectionError as exc:  # includes SSLError
            if is_timeout(exc):
                raise self._timed_out(action, credentials) from exc
            logger.warning(
                "Xtream %s request failed for %s: %s",
                action,
                credentials.redacted_summary(),
                redact_text(str(exc)),
            )
            if isinstance(exc, SSLError):
                raise _SecureConnectionFailed(
                    "The secure (HTTPS) connection to the Xtream source failed. Check the server URL."
                ) from exc
            raise _ConnectionFailed(
                "Could not connect to the Xtream source. Check the server URL and your network connection."
            ) from exc
        except (RequestException, ValueError) as exc:
            if isinstance(exc, ValueError) and failed_while_redirecting(exc):
                logger.warning("Xtream %s request was redirected to an unusable address", action)
                raise NetworkError(
                    "The server redirected to an unsupported address. Try again later or ask your provider."
                ) from None
            if not isinstance(exc, RequestException):
                raise
            logger.warning(
                "Xtream %s request failed for %s: %s",
                action,
                credentials.redacted_summary(),
                redact_text(str(exc)),
            )
            raise NetworkError("The request to the Xtream source failed. Check the server URL.") from exc

    @staticmethod
    def _timed_out(action: str, credentials: XtreamCredentials) -> NetworkError:
        logger.warning("Xtream %s request timed out for %s", action, credentials.redacted_summary())
        return NetworkError("Xtream request timed out. The provider did not answer; try again later.")

    @staticmethod
    def _build_api_url(credentials: XtreamCredentials, params: dict[str, str]) -> str:
        query = {
            "username": credentials.username,
            "password": credentials.password,
        }
        query.update(params)
        return f"{credentials.server_url}/player_api.php?{urlencode(query)}"

    @staticmethod
    def _parse_json(
        response: Response,
        *,
        source: str,
        action: str,
        cancel_callback: Callable[[], bool] | None = None,
    ) -> Any:
        body = read_bounded(
            response,
            cancel_callback=cancel_callback,
            max_bytes=limits.MAX_XTREAM_RESPONSE_BYTES,
            deadline_seconds=limits.XTREAM_DOWNLOAD_DEADLINE_SECONDS,
            description="Xtream response",
        )
        try:
            payload = XtreamClient._decode_json(body, response)
            if isinstance(payload, list):
                size_hint = len(payload)
            elif isinstance(payload, dict):
                size_hint = len(payload.keys())
            else:
                size_hint = 0
            logger.debug(
                "Parsed Xtream %s payload for %s: type=%s size_hint=%s",
                action,
                source,
                type(payload).__name__,
                size_hint,
            )
            return payload
        except ValueError as exc:
            logger.warning(
                "Xtream %s response contained invalid JSON for %s",
                action,
                source,
            )
            if body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
                raise ParsingError(
                    "The provider sent an HTML page instead of data (invalid JSON). "
                    "Check the server URL; the provider may also be blocking this app."
                ) from exc
            raise ParsingError("Xtream source returned invalid JSON. Check the server URL.") from exc

    @staticmethod
    def _decode_json(body: bytes, response: Response) -> Any:
        """Parse JSON honouring an explicit Content-Type charset, else UTF-8 with a latin-1 fallback."""
        headers = getattr(response, "headers", None) or {}
        match = re.search(r"charset=\s*[\"']?([^\s;\"']+)", str(headers.get("Content-Type", "")), re.IGNORECASE)
        if match:
            try:
                return json.loads(body.decode(match.group(1)).removeprefix("﻿"))
            except (LookupError, UnicodeDecodeError):
                pass  # unknown/wrong charset: fall through to auto-detection
        try:
            return json.loads(body)
        except UnicodeDecodeError:
            return json.loads(body.decode("latin-1"))

    @staticmethod
    def _ensure_authenticated(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ParsingError("Xtream authentication response was invalid")
        user_info = payload.get("user_info")
        if not isinstance(user_info, dict):
            raise ParsingError("Xtream authentication response was incomplete")
        auth_value = XtreamClient._text(user_info.get("auth")).lower()
        status_value = XtreamClient._text(user_info.get("status")).lower()
        logger.debug("Xtream auth payload summary: auth=%s status=%s", auth_value, status_value)
        if status_value in {"expired", "disabled", "banned"}:
            expiry = ""
            try:
                timestamp = int(XtreamClient._text(user_info.get("exp_date")))
                expiry = f" Its expiry date is {datetime.fromtimestamp(timestamp).date().isoformat()}."
            except (ValueError, OverflowError, OSError):
                pass  # no usable expiry date: report the status alone
            raise ValidationError(
                f"Xtream authentication failed: the account is {status_value}.{expiry} Contact your provider."
            )
        if auth_value not in {"1", "true"}:
            raise ValidationError(
                "Xtream authentication failed: the provider rejected the username or password. "
                "Check both and the server URL."
            )

    @staticmethod
    def _text(value: Any) -> str:
        return "" if value is None else encodable_text(str(value).strip())

    @staticmethod
    def _as_items(payload: Any) -> list[Any] | None:
        """Return the entries of a list payload, or of a PHP-style ``{"0": {...}}`` object."""
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict) and (not payload or any(isinstance(v, dict) for v in payload.values())):
            return list(payload.values())
        return None

    @staticmethod
    def _to_int(value: Any) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _http_error_message(status: Any) -> str:
        if not isinstance(status, int):
            return "The provider rejected the request. Try again later."
        if status in {401, 403}:
            return (
                f"The provider refused the login (HTTP {status}). "
                "Check the username and password, and that the account is still active."
            )
        if status == 404:
            return "No Xtream API was found at this address (HTTP 404). Check the server URL."
        if status == 429:
            return "The provider is limiting requests (HTTP 429). Wait a few minutes and try again."
        if status >= 500:
            return f"The provider reported a server error (HTTP {status}). Try again later."
        return f"The provider rejected the request (HTTP {status}). Check the server URL."

    @staticmethod
    def _force_https(url: str) -> str:
        parsed = urlparse(url)
        return urlunparse(parsed._replace(scheme="https"))
