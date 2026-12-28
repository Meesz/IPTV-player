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
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import idna  # requests depends on it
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
    """``host`` as Qt and requests send it: IDNA 2008, so that "faß" does not turn into "fass"."""
    host = host.strip().strip("[]").lower()
    if not host.isascii():
        try:
            # Label by label: a whole-name encode refuses the underscores some hosts have.
            labels = idna.uts46_remap(host, std3_rules=False).split(".")
            host = ".".join(label if label.isascii() else idna.alabel(label).decode() for label in labels)
        except idna.IDNAError:
            pass
    return host.rstrip(".")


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


# NAT64 (RFC 6052) and the old IPv4-compatible form: the IPv4 address is in the last 32 bits
_EMBEDDING_NETWORKS = tuple(map(ipaddress.IPv6Network, ("64:ff9b::/96", "::/96")))
# NAT64 for local use (RFC 8215): where the IPv4 address sits depends on the network, so it cannot be judged
_LOCAL_NAT64 = ipaddress.IPv6Network("64:ff9b:1::/48")


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped or ip.sixtofour:
        return ip.ipv4_mapped or ip.sixtofour
    if any(ip in network for network in _EMBEDDING_NETWORKS):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public(address: str) -> bool:
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local or ip in _LOCAL_NAT64:
            return False
        ip = _embedded_ipv4(ip) or ip
    return ip.is_global and not ip.is_multicast


def readable_file(path: str, source_identity: str) -> Path | None:
    """The local file the source may make the app open as ``path``, or None; decided without touching the disk.

    Only local playlists may, and never a network path: opening \\\\host\\share signs in to that host.
    Open only the returned object: it is what was judged.
    """
    if not source_identity.startswith("file::"):
        return None
    try:
        target = Path(path).expanduser()  # the home directory may itself be a share
    except (OSError, RuntimeError, ValueError):  # "~nosuchuser", "~" followed by a NUL
        return None
    # Path drops "." and repeated separators, which can turn a harmless-looking text into a share.
    for form in (path, str(target)):
        parts = form.replace("\\", "/")
        # "\??\UNC\host\share" is the NT spelling of "\\host\share"
        if parts.startswith("//") or "??" in parts.split("/"):
            return None
    return target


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
