"""M3U URL loading (success, retries, temp-file cleanup) and channel ordering.

Kills M6 (download retries reduced to one attempt) and M7 (default sort reversed).
"""

import tempfile
from concurrent.futures import CancelledError

import pytest
import requests
from _http import FakeResponse

from core.errors import NetworkError
from core.models import Channel, Playlist
from core.services.playlist_service import PlaylistService

PLAYLIST_URL = "https://example.com/get/list.m3u"
M3U_BODY = (
    b"#EXTM3U\n"
    b'#EXTINF:-1 tvg-id="news.one" group-title="News",News One\n'
    b"http://example.com/stream/one\n"
    b'#EXTINF:-1 group-title="Sports",Sports Two\n'
    b"http://example.com/stream/two\n"
)


class _NoRepository:
    """URL loading and querying never touch the repository."""


@pytest.fixture
def service() -> PlaylistService:
    return PlaylistService(_NoRepository())  # type: ignore[arg-type]


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    """Route tempfile output into an empty directory so leftovers are detectable."""
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def _install_get(monkeypatch, responses):
    """Replace requests.get with a scripted sequence; returns the recorded calls."""
    calls: list[str] = []
    queue = list(responses)

    def fake_get(url, **kwargs):
        calls.append(url)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("core.bounded_download.requests.get", fake_get)
    return calls


def test_load_url_playlist_parses_channels_tags_source_and_removes_temp_file(service, temp_dir, monkeypatch):
    calls = _install_get(monkeypatch, [FakeResponse(M3U_BODY)])

    playlist = service.load_playlist(PLAYLIST_URL, is_url=True)

    assert calls == [PLAYLIST_URL]
    assert [channel.name for channel in playlist.channels] == ["News One", "Sports Two"]
    assert playlist.source_path == f"url::{PLAYLIST_URL}"
    assert {channel.playlist_path for channel in playlist.channels} == {f"url::{PLAYLIST_URL}"}
    assert service.current_playlist is playlist
    assert list(temp_dir.iterdir()) == []


def test_load_url_playlist_removes_temp_file_when_parsing_is_cancelled(service, temp_dir, monkeypatch):
    _install_get(monkeypatch, [FakeResponse(M3U_BODY)])
    states = iter([False, True])  # not cancelled before download, cancelled after parsing

    # Cancellation must surface as CancelledError: a ParsingError would show the user an error toast.
    with pytest.raises(CancelledError):
        service.load_playlist(PLAYLIST_URL, is_url=True, cancel_callback=lambda: next(states, True))

    assert list(temp_dir.iterdir()) == []


def test_download_failure_attempts_three_times_then_raises(service, temp_dir, monkeypatch):
    calls = _install_get(monkeypatch, [requests.ConnectionError("down")] * 3)

    with pytest.raises(NetworkError):
        service.load_playlist(PLAYLIST_URL, is_url=True)

    assert len(calls) == 3
    assert list(temp_dir.iterdir()) == []


def test_download_http_error_attempts_three_times(service, temp_dir, monkeypatch):
    failing = FakeResponse(error=requests.HTTPError("503"))
    calls = _install_get(monkeypatch, [failing, failing, failing])

    with pytest.raises(NetworkError):
        service.load_playlist(PLAYLIST_URL, is_url=True)

    assert len(calls) == 3
    assert failing.closed


def test_transient_failure_then_success_returns_content(service, temp_dir, monkeypatch):
    calls = _install_get(monkeypatch, [requests.Timeout("slow"), FakeResponse(M3U_BODY)])

    playlist = service.load_playlist(PLAYLIST_URL, is_url=True)

    assert len(calls) == 2
    assert [channel.name for channel in playlist.channels] == ["News One", "Sports Two"]
    assert list(temp_dir.iterdir()) == []


# Mixed case, mixed groups; within each group the channel-number order disagrees
# with the name order, so dropping channel_number from the group sort would fail.
def _sort_fixture() -> tuple[Playlist, PlaylistService]:
    playlist = Playlist(
        channels=[
            Channel(name="bravo", url="http://x/bravo", group="News", channel_number=2),
            Channel(name="Alpha", url="http://x/alpha", group="news", channel_number=3),
            Channel(name="delta", url="http://x/delta", group="Movies", channel_number=5),
            Channel(name="Charlie", url="http://x/charlie", group="movies", channel_number=7),
        ]
    )
    return playlist, PlaylistService(_NoRepository())  # type: ignore[arg-type]


FAVORITES = {("http://x/bravo", ""), ("http://x/delta", "")}


@pytest.mark.parametrize(
    ("sort_mode", "expected"),
    [
        ("name_asc", ["Alpha", "bravo", "Charlie", "delta"]),
        ("name_desc", ["delta", "Charlie", "bravo", "Alpha"]),
        # group (case-insensitive), then channel number, then name
        ("group", ["delta", "Charlie", "bravo", "Alpha"]),
        # favourites first, then group, then name
        ("favorites_first", ["delta", "bravo", "Charlie", "Alpha"]),
        # unknown modes fall back to the default ascending name order
        ("no_such_mode", ["Alpha", "bravo", "Charlie", "delta"]),
    ],
)
def test_sort_modes_produce_full_expected_order(sort_mode, expected):
    playlist, service = _sort_fixture()

    results = service.search_channels("", playlist=playlist, sort_mode=sort_mode, favorite_keys=FAVORITES)

    assert [channel.name for channel in results] == expected


def test_default_sort_is_ascending_by_name_when_mode_is_omitted():
    playlist, service = _sort_fixture()

    results = service.search_channels("", playlist=playlist)

    assert [channel.name for channel in results] == ["Alpha", "bravo", "Charlie", "delta"]


def test_search_matches_group_case_insensitively():
    playlist, service = _sort_fixture()

    by_group = service.search_channels("NEWS", playlist=playlist)
    by_name = service.search_channels("char", playlist=playlist)

    # Neither "bravo" nor "Alpha" has "news" in its name; only the group matches.
    assert [channel.name for channel in by_group] == ["Alpha", "bravo"]
    assert [channel.name for channel in by_name] == ["Charlie"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("rtl4", ["NL | RTL 4 HD", "RTL4"]),
        ("rtl 4", ["NL | RTL 4 HD", "RTL4"]),
        ("RTL-4", ["NL | RTL 4 HD", "RTL4"]),
        ("hd  rtl", ["NL | RTL 4 HD"]),
        ("dutch rtl", ["NL | RTL 4 HD"]),
        ("tele foot", ["Télé Foot"]),
        ("uncategorized tele", ["Télé Foot"]),
        ("24", []),  # "2 4ever" is not "24": only a letter and a number are joined
    ],
)
def test_search_matches_every_word_ignoring_accents_case_and_spacing(query, expected):
    playlist = Playlist(
        channels=[
            Channel(name="NL | RTL 4 HD", url="http://e/1", group="Dutch"),
            Channel(name="RTL4", url="http://e/2", group="Other"),
            Channel(name="Télé Foot", url="http://e/3"),
            Channel(name="2 4ever", url="http://e/4", group="Music"),
        ]
    )

    results = PlaylistService(_NoRepository()).search_channels(query, playlist=playlist)

    assert [channel.name for channel in results] == expected


_AWKWARD_NAMES = [
    "NPO 1 - Extra",
    "NL - RTL 4",
    "H.265 - 1",
    "24/7: Friends",
    "- - -",
    "_ . Sport . _",
    "A .5",
    "5. A",
    "1 . 2",
    "RTL-4 -",
]


@pytest.mark.parametrize("name", _AWKWARD_NAMES)
def test_every_channel_is_found_by_its_own_name(name):
    playlist = Playlist(channels=[Channel(name=n, url=f"http://e/{i}") for i, n in enumerate(_AWKWARD_NAMES)])

    results = PlaylistService(_NoRepository()).search_channels(name, playlist=playlist)

    assert name in [channel.name for channel in results]


@pytest.mark.parametrize("query", ["rtl-", "rtl -", ". rtl _"])
def test_a_half_typed_name_with_a_separator_still_matches(query):
    playlist = Playlist(channels=[Channel(name="RTL-4", url="http://e/1"), Channel(name="NPO", url="http://e/2")])

    results = PlaylistService(_NoRepository()).search_channels(query, playlist=playlist)

    assert [channel.name for channel in results] == ["RTL-4"]


def test_a_query_of_only_separators_does_not_filter():
    playlist, service = _sort_fixture()

    assert len(service.search_channels(" - _ . ", playlist=playlist)) == 4
