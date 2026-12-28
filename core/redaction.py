"""Credential redaction helpers shared by services that log or raise source URLs."""

import logging
import re
from urllib.parse import urlparse

# The short names need a non-letter before them so that e.g. "monkey=" is left alone.
_QUERY_SECRET_RE = re.compile(r"(?i)(password|passwd|pass|pwd|token|api_?key|(?<![a-z])(?:auth|key))=[^&\s]+")
# Anchored on "://": matching the scheme too would rescan long dotted text from every word.
_USERINFO_SECRET_RE = re.compile(r"(://[^/\s:@]*:)[^@/\s]+(@)")
# Xtream stream and playlist URLs carry the username and password as path segments.
_XTREAM_PATH_RE = re.compile(r"(?i)(/(?:live|movie|series|playlist)/)[^/\s]+/[^/\s]+/")
# urllib3 logs each request line at DEBUG, redirect targets included; the path may hold credentials.
_REQUEST_LINE_RE = re.compile(r'"([A-Z]+) /\S+ (HTTP/[\d.]+)"')


def redact_url(url: str) -> str:
    """Reduce a source URL to scheme and host, with "/…" standing for anything else.

    Paths, queries and userinfo can all carry credentials. Text that is not a URL
    only has recognisable secrets masked.
    """
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return redact_text(url)
        _ = parsed.port  # raises for a bad port, e.g. a "/" inside a userinfo password
    except ValueError:
        return "***"
    host = parsed.netloc.rpartition("@")[2]
    bare = f"{parsed.scheme}://{host}"
    return url if url in (bare, f"{bare}/") else f"{bare}/…"


def redact_identity(identity: str) -> str:
    """Mask the URL part of a ``url::<url>`` source identity; other identities pass through."""
    prefix = "url::"
    if identity.startswith(prefix):
        return prefix + redact_url(identity[len(prefix) :])
    return identity


def redact_text(text: str) -> str:
    """Mask secrets embedded in free text such as ``requests`` exception strings."""
    masked = _REQUEST_LINE_RE.sub(r'"\1 /… \2"', str(text))
    masked = _QUERY_SECRET_RE.sub(r"\1=***", masked)
    masked = _XTREAM_PATH_RE.sub(r"\1***/***/", masked)
    return _USERINFO_SECRET_RE.sub(r"\1***\2", masked)


class RedactingFormatter(logging.Formatter):
    """Formatter that masks secrets in the whole record, including chained tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))
