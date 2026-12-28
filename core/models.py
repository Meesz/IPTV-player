import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from urllib.parse import quote, urlencode, urlparse, urlunparse

from core.errors import ValidationError

# A server address typed without a scheme: host or [IPv6], optional port, then nothing, a path or a query.
_BARE_HOST_RE = re.compile(r"(\[[0-9a-fA-F:.%]+\]|[^\s/:?#\[\]]+)(:\d+)?([/?#]|$)")


# The name the M3U parser gives an entry without one; it does not say which channel an entry is.
UNTITLED_CHANNEL_NAME = "Unknown Channel"

# What separates a word from a number ("RTL 4", "RTL-4"). Two numbers stay apart: "2 4" is not "24".
_LETTER_DIGIT_GAP = re.compile(r"(?<=[^\W\d_])[\s._-]+(?=\d)|(?<=\d)[\s._-]+(?=[^\W\d_])")
# Letters NFKD does not take apart, as people type them without that keyboard.
_PLAIN_LETTERS = str.maketrans(
    {
        "ł": "l",
        "ø": "o",
        "đ": "d",
        "ð": "d",
        "ħ": "h",
        "ŧ": "t",
        "ŋ": "n",
        "ı": "i",  # noqa: RUF001  (the dotless i is meant)
        "æ": "ae",
        "œ": "oe",
        "þ": "th",
    }
)
_UNDECOMPOSED = re.compile(f"[{''.join(map(chr, _PLAIN_LETTERS))}]")


def fold_text(text: str) -> str:
    """``text`` as search compares it: without accents, case, or a gap between a word and its number."""
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = text.casefold()
    if _UNDECOMPOSED.search(text):
        text = text.translate(_PLAIN_LETTERS)
    return _LETTER_DIGIT_GAP.sub("", text)


# The category filter value for "every channel"; also what settings have always stored for it.
ALL_CATEGORIES = "All"
# A provider group may be called "All" too; its value must not collide with the one above.
_GROUP_NAMED_ALL = "\x1fAll"


def category_value(group: str) -> str:
    """The category filter and settings value for a channel group."""
    return _GROUP_NAMED_ALL if group == ALL_CATEGORIES else group


def category_group(value: str) -> str:
    """The channel group a category value other than ``ALL_CATEGORIES`` stands for."""
    return ALL_CATEGORIES if value == _GROUP_NAMED_ALL else value


class PlaylistSourceType(str, Enum):
    FILE = "file"
    URL = "url"
    XTREAM = "xtream"


@dataclass(frozen=True)
class XtreamCredentials:
    """Credentials required for an Xtream-compatible live TV source."""

    server_url: str
    username: str
    password: str
    output: str = "ts"

    @staticmethod
    def normalize_server_url(value: str) -> str:
        raw = value.strip()
        if not raw:
            return ""

        # urlparse reads "host:8080" as scheme "host", so add the scheme before parsing.
        if "://" not in raw and _BARE_HOST_RE.match(raw):
            raw = f"http://{raw}"
        try:
            parsed = urlparse(raw)
        except ValueError:
            raise ValidationError(
                "The Xtream server URL could not be read. Check it, for example http://example.com:8080."
            ) from None
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        path = parsed.path.rstrip("/")
        for endpoint in ("/player_api.php", "/get.php", "/xmltv.php"):
            if path.endswith(endpoint):
                path = path[: -len(endpoint)]
                break
        return urlunparse((scheme, netloc, path, "", "", "")).rstrip("/")

    def normalized(self) -> "XtreamCredentials":
        return XtreamCredentials(
            server_url=self.normalize_server_url(self.server_url),
            username=self.username.strip(),
            password=self.password.strip(),
            output=self.output.strip().lower() or "ts",
        )

    def stream_url_prefix(self) -> str:
        """Start of every live stream URL of this account; it carries the password."""
        creds = self.normalized()
        return f"{creds.server_url}/live/{quote(creds.username, safe='')}/{quote(creds.password, safe='')}/"

    def epg_url(self) -> str:
        """Return the provider's XMLTV guide endpoint; the URL carries the password."""
        creds = self.normalized()
        query = urlencode({"username": creds.username, "password": creds.password})
        return f"{creds.server_url}/xmltv.php?{query}"

    def redacted_summary(self) -> str:
        try:
            host = urlparse(self.normalize_server_url(self.server_url)).netloc or self.server_url.strip()
        except ValidationError:
            host = "(invalid server address)"
        host = host.rpartition("@")[2]  # never show a password typed into the address
        return f"{host} / {self.username.strip()} / {self.output.strip().lower() or 'ts'}"


def stream_url_rebinder(old: XtreamCredentials, new: XtreamCredentials) -> Callable[[str], str]:
    """Return a function moving live stream URLs of account ``old`` to ``new``; other URLs pass through.

    Whatever password a URL carries is replaced, so one left over from an earlier change follows too.
    """
    account = old.normalized()
    user_prefix = f"{account.server_url}/live/{quote(account.username, safe='')}/"
    new_prefix, new_output = new.stream_url_prefix(), new.normalized().output

    def rebind(url: str) -> str:
        if not url.startswith(user_prefix):
            return url
        _password, separator, stream = url[len(user_prefix) :].partition("/")
        stream_id, dot, extension = stream.rpartition(".")
        if not separator or "/" in stream or not dot or extension not in {"ts", "m3u8"}:
            return url
        return f"{new_prefix}{stream_id}.{new_output}"

    return rebind


@dataclass
class Channel:
    """Represents a TV channel with its properties."""

    name: str
    url: str
    group: str = ""
    logo: str = ""
    epg_id: str = ""
    channel_number: int = 0
    time_shift: int = 0
    playlist_path: str = ""
    last_played_at: int | None = None
    id: int | None = None
    http_user_agent: str = ""
    http_referrer: str = ""

    def identity_key(self) -> tuple[str, str]:
        return (self.url, self.playlist_path or "")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Channel):
            return False
        return self.identity_key() == other.identity_key()

    def __hash__(self) -> int:
        return hash(self.identity_key())


@dataclass(frozen=True)
class PlaylistReference:
    """Reference metadata for a stored playlist entry."""

    name: str
    path: str = ""
    source_type: PlaylistSourceType = PlaylistSourceType.FILE
    xtream: XtreamCredentials | None = None
    channel_count: int = 0
    last_loaded_at: str = ""
    last_status: str = ""
    last_error: str = ""

    @property
    def is_url(self) -> bool:
        return self.source_type == PlaylistSourceType.URL

    @property
    def source_identity(self) -> str:
        if self.source_type == PlaylistSourceType.FILE:
            return f"file::{self.normalized_path()}"
        if self.source_type == PlaylistSourceType.URL:
            return f"url::{self.normalized_url()}"
        creds = self.normalized_xtream()
        return f"xtream::{creds.server_url}::{creds.username}::{creds.output}"

    def identity_key(self) -> tuple[str, ...]:
        if self.source_type == PlaylistSourceType.XTREAM:
            creds = self.normalized_xtream()
            return (self.source_type.value, creds.server_url, creds.username, creds.output)
        if self.source_type == PlaylistSourceType.URL:
            return (self.source_type.value, self.normalized_url())
        return (self.source_type.value, self.normalized_path())

    def normalized_path(self) -> str:
        raw = self.path.strip()
        if not raw:
            return ""
        return os.path.abspath(raw)

    def normalized_url(self) -> str:
        return self.path.strip()

    def normalized_xtream(self) -> XtreamCredentials:
        return (self.xtream or XtreamCredentials("", "", "", "ts")).normalized()

    def display_label(self) -> str:
        name = self.name.strip() or "Playlist"
        if self.source_type == PlaylistSourceType.XTREAM:
            return name
        if self.source_type == PlaylistSourceType.URL:
            return name
        normalized_path = self.normalized_path() if self.path.strip() else ""
        return name or os.path.basename(normalized_path) or "Playlist"

    def source_summary(self) -> str:
        if self.source_type == PlaylistSourceType.FILE:
            return self.normalized_path()
        if self.source_type == PlaylistSourceType.URL:
            return self.normalized_url()
        return self.normalized_xtream().redacted_summary()


@dataclass(frozen=True)
class ParseWarning:
    """Represents a non-fatal parser warning."""

    code: str
    message: str
    context: str = ""


@dataclass(frozen=True)
class ChannelQuery:
    """Canonical channel filtering and sorting input."""

    category: str = ALL_CATEGORIES
    text: str = ""
    current_category_only: bool = True
    sort_mode: str = "name_asc"
    favorite_keys: set[tuple[str, str]] = field(default_factory=set)


@dataclass(frozen=True)
class Settings:
    """Application settings."""

    theme: str = "dark"
    volume: int = 100
    is_muted: bool = False
    last_playlist_path: str = ""
    last_playlist_source_type: str = PlaylistSourceType.FILE.value
    last_playlist_identity: str = ""
    last_channel_url: str = ""
    last_channel_group: str = ""
    last_epg_path: str = ""
    last_epg_url: str = ""
    last_epg_loaded_at: str = ""
    # Source whose own guide (Xtream or url-tvg) is cached; empty for a guide the user configured.
    last_epg_xtream_identity: str = ""
    window_width: int = 1280
    window_height: int = 720
    window_geometry: str = ""  # base64 of Qt's saveGeometry; width/height are the fallback
    play_on_single_click: bool = False
    show_now_playing_in_list: bool = True
    search_current_category_only: bool = True
    channel_sort_mode: str = "name_asc"
    splitter_sizes: tuple[int, int] = (390, 960)
    active_tab_index: int = 0
    selected_category: str = "All"
    search_text: str = ""
    left_panel_visible: bool = True

    @classmethod
    def defaults(cls) -> "Settings":
        return cls()

    def with_updates(self, **kwargs: object) -> "Settings":
        # Unknown keys are ignored (not a TypeError), as before.
        field_names = {f.name for f in fields(self)}
        known: dict[str, Any] = {key: value for key, value in kwargs.items() if key in field_names}
        if "last_epg_xtream_identity" in known:
            known["last_epg_xtream_identity"] = str(known["last_epg_xtream_identity"])
        return replace(self, **known)


@dataclass
class Playlist:
    """Represents a collection of channels from an M3U/M3U8 playlist."""

    name: str = "Unnamed Playlist"
    source_path: str = ""
    source_reference: PlaylistReference | None = None
    source_hash: str = ""
    channels: list[Channel] = field(default_factory=list)
    parse_warnings: list[ParseWarning] = field(default_factory=list)
    last_updated: int | None = None
    epg_url: str = ""  # guide URL advertised by the playlist header
    # The reference that was loaded, when the load changed its identity (HTTP upgraded to HTTPS).
    replaced_reference: PlaylistReference | None = None
    # The reference that worked, when saved data could not be moved to it and the old one is kept.
    unmerged_reference: PlaylistReference | None = None

    # Internal indexes for faster lookups
    _categories: dict[str, list[Channel]] = field(default_factory=dict)
    _categories_set: set[str] = field(default_factory=set)
    _url_index: dict[str, Channel] = field(default_factory=dict)
    # Folded name and group per channel object, filled by the search; it goes when the playlist does.
    search_texts: dict[int, str] = field(default_factory=dict, repr=False, compare=False)
    # Old to new stream URL of the saved rows that were moved to it after this load.
    relinked_urls: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    # (name, group) to its one channel, or None when several URLs carry it; built when first needed,
    # together with every listed (url, name).
    _namesakes: dict[tuple[str, str], Channel | None] | None = field(default=None, repr=False, compare=False)
    _url_names: set[tuple[str, str]] = field(default_factory=set, repr=False, compare=False)

    def __post_init__(self):
        self._rebuild_indexes()

    def replace_channels(self, channels: list[Channel]) -> None:
        self.channels = channels
        self._rebuild_indexes()

    def add_channel(self, channel: Channel) -> None:
        self.channels.append(channel)
        self._update_indexes(channel)

    def _update_indexes(self, channel: Channel) -> None:
        category = channel.group or "Uncategorized"
        if category not in self._categories:
            self._categories[category] = []
        self._categories[category].append(channel)
        self._categories_set.add(category)

        self._url_index[channel.url] = channel
        self.search_texts.clear()
        self._namesakes = None

    def _rebuild_indexes(self) -> None:
        self.search_texts.clear()
        self._namesakes = None
        self._categories.clear()
        self._categories_set.clear()
        self._url_index.clear()
        for channel in self.channels:
            self._update_indexes(channel)

    @property
    def categories(self) -> list[str]:
        return sorted(self._categories_set)

    def get_channels_by_category(self, category: str) -> list[Channel]:
        return self._categories.get(category, [])

    def get_channel_by_url(self, url: str) -> Channel | None:
        return self._url_index.get(url)

    def find_channel(self, url: str, name: str, group: str) -> Channel | None:
        """The entry with ``url``; of several, by ``name``, then ``group``, else (or unnamed) the last."""
        last = self.get_channel_by_url(url)
        if last is None or not name:
            return last
        matches = (channel for channel in reversed(self.channels) if channel.url == url)
        return max(matches, key=lambda channel: (channel.name == name, channel.group == group))

    def find_namesake(self, name: str, group: str) -> Channel | None:
        """The channel called ``name`` in ``group``, only if there is no doubt which one it is."""
        if not name or name == UNTITLED_CHANNEL_NAME:
            return None
        return self._index_names().get((name, group))

    def lists(self, url: str, name: str) -> bool:
        """Whether an entry at ``url`` is called ``name``."""
        last = self.get_channel_by_url(url)
        if last is None or last.name == name:
            return last is not None
        self._index_names()
        return (url, name) in self._url_names

    def _index_names(self) -> dict[tuple[str, str], Channel | None]:
        if self._namesakes is None:
            index: dict[tuple[str, str], Channel | None] = {}
            for channel in self.channels:
                key = (channel.name, channel.group)
                first = index.setdefault(key, channel)
                if first is not None and first.url != channel.url:
                    index[key] = None
            self._url_names = {(channel.url, channel.name) for channel in self.channels}
            self._namesakes = index
        return self._namesakes

    def locate(self, url: str, name: str, group: str) -> Channel | None:
        """A remembered channel as this source lists it now, whose stream URL may have changed.

        A stream URL can be reused for another channel, so a name that is listed once elsewhere
        wins over it. Without a name the URL decides, and where its saved channel has gone.
        """
        if not name:
            return self.find_channel(self.relinked_urls.get(url, url), name, group)
        here = self.find_channel(url, name, group)
        if here is not None and here.name == name:
            return here
        return self.find_namesake(name, group) or here


@dataclass
class Program:
    """Represents a TV program with its details."""

    title: str
    start_time: datetime
    end_time: datetime
    description: str = ""
    category: str = ""


def encodable_text(value: str) -> str:
    """``value`` with lone surrogates (possible in provider JSON) replaced, so it can be stored."""
    return value if value.isascii() else value.encode("utf-8", "replace").decode("utf-8")


def normalize_guide_id(value: str) -> str:
    """The form guide channel IDs are stored and looked up in."""
    return value.strip().casefold()


@dataclass
class EPGChannel:
    """Holds EPG data for a specific channel."""

    channel_id: str
    programs: list[Program] = field(default_factory=list)

    def get_current_program(self, current_time: datetime | None = None) -> Program | None:
        if current_time is None:
            current_time = datetime.now(UTC)
        elif current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=UTC)
        # Overlaps (e.g. an all-day placeholder): the latest start wins, as in the cache query.
        airing = (p for p in self.programs if p.start_time <= current_time < p.end_time)
        return max(airing, key=lambda p: p.start_time, default=None)

    def get_upcoming_programs(self, current_time: datetime | None = None, limit: int = 5) -> list[Program]:
        if current_time is None:
            current_time = datetime.now(UTC)
        elif current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=UTC)
        upcoming = [p for p in self.programs if p.start_time > current_time]
        upcoming.sort(key=lambda p: p.start_time)
        return upcoming[:limit]
