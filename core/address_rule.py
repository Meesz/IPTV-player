"""Which addresses named inside a playlist or provider reply may be fetched without a click.

A source loaded from a public host must not make the app reach into the user's own machine or
network, except on the source's own host. Local files and sources on a private address may.
Addresses the user typed are not checked at all. DNS rebinding is deliberately not covered.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from urllib3.util import parse_url

from core.errors import NetworkError

BLOCKED_GUIDE_MESSAGE = (
    "The guide this playlist offers points to a device on your own network, so it was not loaded. "
    "Add its address yourself if you trust it."
)
# What inet_aton accepts besides dotted quads: 2130706433, 0x7f000001, 127.1, 0177.0.0.1
_NUMERIC_HOST_RE = re.compile(r"(?:(?:0x[0-9a-f]+|[0-9]+)(?:\.|$))+")


def normalize_host(host: str) -> str:
    host = host.strip().strip("[]").rstrip(".").lower()
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def literal_addresses(host: str) -> list[str] | None:
    """The addresses ``host`` stands for without a name lookup, or ``None`` for a name."""
    if host == "localhost" or host.endswith(".localhost"):
        return ["127.0.0.1"]
    try:
        ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        pass
    else:
        return [host]
    if _NUMERIC_HOST_RE.fullmatch(host):
        try:
            return [socket.inet_ntoa(socket.inet_aton(host))]
        except OSError:
            pass
    return None


def resolve_host(host: str) -> list[str]:
    """Every address of ``host``; empty when it cannot be resolved. Blocks: not for the UI thread."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [str(entry[4][0]) for entry in found]


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def may_read_file(path: str, source_identity: str) -> bool:
    """Whether the source may make the app open the local ``path``; decided without touching the disk.

    Only local playlists may, and never a network path: opening \\\\host\\share signs in to that host.
    """
    return source_identity.startswith("file::") and not path.replace("\\", "/").startswith("//")


def _source_host(source_identity: str) -> str:
    """The host a ``url::`` or ``xtream::`` source was loaded from; "" for an unknown source."""
    kind, _, rest = source_identity.partition("::")
    if kind == "xtream":
        rest = rest.rsplit("::", 2)[0]
    elif kind != "url":
        return ""
    try:
        return normalize_host(urlparse(rest).hostname or "")
    except ValueError:
        return ""


def check_address(  # noqa: PLR0911  (one return per clause of the rule)
    host: str, source_identity: str, lookup: Callable[[str], list[str] | None]
) -> bool | str:
    """Whether the source may make the app contact ``host``.

    ``lookup`` returns a name's addresses (empty: unresolvable), or ``None`` when they are not
    known yet; then the name to resolve is returned and the caller asks again afterwards.
    """
    if source_identity.startswith("file::"):
        return True
    own = _source_host(source_identity)
    host = normalize_host(host)
    if own and host == own:
        return True
    addresses = literal_addresses(host)
    if addresses is None:
        addresses = lookup(host)
    if addresses is None:
        return host
    # A name that does not resolve here passes: behind a proxy only the proxy can resolve it.
    if all(is_public(address) for address in addresses):
        return True
    if not own:
        return False
    own_addresses = literal_addresses(own)
    if own_addresses is None:
        own_addresses = lookup(own)
    if own_addresses is None:
        return own
    return bool(own_addresses) and not any(is_public(address) for address in own_addresses)


class BlockedAddressError(NetworkError):
    """Raised when an address a source offered points somewhere it may not."""


class GuardedAdapter(HTTPAdapter):
    """Applies the rule to every request and redirect hop; use on worker threads only."""

    def __init__(self, source_identity: str):
        super().__init__()
        self._source_identity = source_identity

    def send(self, request: PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        url = request.url or ""
        # requests and urllib3 split URLs differently; neither reading may name a private host.
        hosts = {parse_url(url).host or "", urlparse(url).hostname or ""}
        if not all(check_address(host, self._source_identity, resolve_host) is True for host in hosts):
            raise BlockedAddressError(BLOCKED_GUIDE_MESSAGE)
        return super().send(request, *args, **kwargs)
