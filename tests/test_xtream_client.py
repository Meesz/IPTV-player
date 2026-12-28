"""Xtream client behaviour: per-load state, transport retries, payload tolerance and error messages."""

import threading
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from _http import FakeResponse, json_response
from urllib3.exceptions import ReadTimeoutError

from core.errors import NetworkError, ParsingError, ValidationError
from core.models import PlaylistReference, PlaylistSourceType, XtreamCredentials
from core.services.playlist_service import PlaylistService
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.providers.xtream_client import XtreamClient

_AUTH = {"user_info": {"auth": 1, "status": "Active"}}
_STREAM = {"stream_id": 1, "name": "A", "category_id": "1"}
_CATEGORIES = [{"category_id": "1", "category_name": "News"}]


def _credentials(server="https://provider.example", user="alice") -> XtreamCredentials:
    return XtreamCredentials(server, user, "s3cret")


def _reference(credentials: XtreamCredentials) -> PlaylistReference:
    return PlaylistReference("Provider", source_type=PlaylistSourceType.XTREAM, xtream=credentials)


def _action(url: str) -> str:
    return parse_qs(urlparse(url).query).get("action", ["auth"])[0]


def _serve(monkeypatch, *, auth=_AUTH, categories=_CATEGORIES, streams=(_STREAM,)):
    """Patch Session.get for every thread; a payload that is an exception or response is used as is."""
    replies = {"auth": auth, "get_live_categories": categories, "get_live_streams": streams}

    def get(_session, url, **_kwargs):
        reply = replies[_action(url)]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, FakeResponse) else json_response(reply)

    monkeypatch.setattr(requests.Session, "get", get)


def _load(credentials=None):
    service = PlaylistService(None)  # type: ignore[arg-type]
    return service.load_playlist(_reference(credentials or _credentials()), update_current=False)


def test_overlapping_loads_keep_their_own_credentials(monkeypatch):
    first_mapping, second_done = threading.Event(), threading.Event()
    sessions: dict[str, set[int]] = {}
    to_int = XtreamClient._to_int

    def get(session, url, **_kwargs):
        user = parse_qs(urlparse(url).query)["username"][0]
        sessions.setdefault(user, set()).add(id(session))
        replies = {"auth": _AUTH, "get_live_categories": [], "get_live_streams": [_STREAM]}
        return json_response(replies[_action(url)])

    def pause_first_load_while_mapping(value):
        if threading.current_thread().name == "alice":
            first_mapping.set()
            assert second_done.wait(5)
        return to_int(value)

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(XtreamClient, "_to_int", staticmethod(pause_first_load_while_mapping))
    service = PlaylistService(None)  # type: ignore[arg-type]
    results = {}

    def load(user, host):
        reference = _reference(_credentials(f"https://{host}", user))
        results[user] = service.load_playlist(reference, update_current=False)

    first = threading.Thread(target=load, args=("alice", "a.example"), name="alice")
    first.start()
    assert first_mapping.wait(5)
    load("bob", "b.example")
    second_done.set()
    first.join(5)

    for user, host in (("alice", "a.example"), ("bob", "b.example")):
        playlist = results[user]
        assert playlist.channels[0].url == f"https://{host}/live/{user}/s3cret/1.ts"
        assert playlist.source_path == f"xtream::https://{host}::{user}::ts"
    assert not sessions["alice"] & sessions["bob"]


@pytest.mark.parametrize("failing_action", ["get_live_categories", "get_live_streams"])
def test_connection_error_after_authentication_retries_on_the_same_scheme(monkeypatch, failing_action):
    calls: list[tuple[str, str]] = []

    def get(_session, url, **_kwargs):
        action = _action(url)
        calls.append((urlparse(url).scheme, action))
        if action == failing_action and calls.count(("http", action)) == 1:
            raise requests.exceptions.ConnectionError("reset")
        replies = {"auth": _AUTH, "get_live_categories": _CATEGORIES, "get_live_streams": [_STREAM]}
        return json_response(replies[action])

    monkeypatch.setattr(requests.Session, "get", get)
    playlist = _load(_credentials("http://provider.example"))

    assert {scheme for scheme, _ in calls} == {"http"}
    assert calls.count(("http", failing_action)) == 2
    assert playlist.channels[0].url.startswith("http://")


def test_persistent_connection_error_after_authentication_never_switches_scheme(monkeypatch):
    _serve(monkeypatch, streams=requests.exceptions.ConnectionError("reset"))

    with pytest.raises(NetworkError, match="Could not connect") as excinfo:
        _load(_credentials("http://provider.example"))

    assert "HTTPS" not in str(excinfo.value)


def test_null_fields_never_become_the_text_none(monkeypatch):
    streams = [
        {"stream_id": 1, "name": None},
        {"stream_id": None, "name": "No id"},
        {
            "stream_id": 2,
            "name": "B",
            "category_id": None,
            "category_name": None,
            "stream_icon": None,
            "epg_channel_id": None,
            "num": None,
            "stream_type": None,
        },
    ]
    _serve(monkeypatch, categories=[{"category_id": "1", "category_name": None}], streams=streams)

    (channel,) = _load().channels

    assert (channel.name, channel.group, channel.logo, channel.epg_id, channel.channel_number) == ("B", "", "", "", 0)


def test_live_stream_types_are_accepted_and_others_skipped(monkeypatch):
    types = ["live", "created_live", "radio_streams", None, "movie"]
    _serve(
        monkeypatch, streams=[{"stream_id": i, "name": str(kind), "stream_type": kind} for i, kind in enumerate(types)]
    )

    assert [channel.name for channel in _load().channels] == ["live", "created_live", "radio_streams", "None"]


def test_lists_delivered_as_objects_are_accepted(monkeypatch):
    _serve(monkeypatch, categories={"0": _CATEGORIES[0], "1": "junk"}, streams={"5": _STREAM, "9": None})

    assert [(c.name, c.group) for c in _load().channels] == [("A", "News")]


@pytest.mark.parametrize(
    "categories",
    [
        None,
        False,
        {"error": "x"},
        _AUTH,  # a login object where the category list belongs
        {"error": {"code": 1, "message": "no"}},
        FakeResponse(b"<html></html>"),
        FakeResponse(status_code=500, error=requests.exceptions.HTTPError("500")),
    ],
)
def test_broken_categories_reply_loads_channels_with_one_warning(monkeypatch, categories):
    _serve(monkeypatch, categories=categories, streams=[_STREAM, {**_STREAM, "stream_id": 2, "category_name": "Own"}])
    service = PlaylistService(None)  # type: ignore[arg-type]

    playlist = service.load_playlist(_reference(_credentials()), update_current=False)

    assert [channel.group for channel in playlist.channels] == ["", "Own"]
    assert [warning.code for warning in playlist.parse_warnings] == ["xtream_categories_unavailable"]
    assert service.probe_playlist_reference(_reference(_credentials())).last_status == "warning"


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (401, r"refused the login \(HTTP 401\)"),
        (403, r"refused the login \(HTTP 403\)"),
        (404, r"HTTP 404"),
        (429, r"limiting requests \(HTTP 429\)"),
        (502, r"server error \(HTTP 502\)"),
    ],
)
def test_http_status_is_reported(monkeypatch, status_code, message):
    error = requests.exceptions.HTTPError("for url: https://provider.example/?password=s3cret")
    _serve(monkeypatch, auth=FakeResponse(status_code=status_code, error=error))
    error.response = requests.Response()
    error.response.status_code = status_code

    with pytest.raises(NetworkError, match=message) as excinfo:
        _load()

    assert "s3cret" not in str(excinfo.value)


@pytest.mark.parametrize("auth", [0, 1])
@pytest.mark.parametrize("status", ["Expired", "Banned", "Disabled"])
def test_inactive_account_reports_status_and_expiry_date(monkeypatch, auth, status):
    _serve(monkeypatch, auth={"user_info": {"auth": auth, "status": status, "exp_date": "1500000000"}})
    expiry = datetime.fromtimestamp(1500000000).date().isoformat()

    with pytest.raises(ValidationError, match=f"account is {status.lower()}.*{expiry}"):
        _load()


@pytest.mark.parametrize("exp_date", [None, "", "never", "9" * 30])
def test_inactive_account_without_usable_expiry_date(monkeypatch, exp_date):
    _serve(monkeypatch, auth={"user_info": {"auth": 0, "status": "Expired", "exp_date": exp_date}})

    with pytest.raises(ValidationError, match=r"account is expired\. Contact"):
        _load()


def test_wrong_credentials_are_named(monkeypatch):
    _serve(monkeypatch, auth={"user_info": {"auth": 0}})

    with pytest.raises(ValidationError, match="rejected the username or password"):
        _load()


def test_html_page_instead_of_json_is_named(monkeypatch):
    _serve(monkeypatch, auth=FakeResponse(b"\n <!DOCTYPE html><html>blocked</html>"))

    with pytest.raises(ParsingError, match="HTML page"):
        _load()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("host:8080", "http://host:8080"),
        ("Example.com:8080/", "http://example.com:8080"),
        ("provider.example/panel", "http://provider.example/panel"),
        ("[::1]:8080", "http://[::1]:8080"),
        ("http://h/player_api.php?username=a&password=b", "http://h"),
        ("http://h:80/get.php?username=u&password=p", "http://h:80"),
        ("https://h/panel/xmltv.php?username=a&password=b", "https://h/panel"),
        ("host:8080/xmltv.php", "http://host:8080"),
        ("HTTP://H.com:80/c/", "http://h.com:80/c"),
        ("ftp://h", "ftp://h"),
    ],
)
def test_server_url_input_is_normalised(value, expected):
    assert XtreamCredentials.normalize_server_url(value) == expected


class _ReadTimesOut(FakeResponse):
    def iter_content(self, chunk_size: int = 1):
        yield b"["
        raise requests.ConnectionError(ReadTimeoutError(None, "/", "Read timed out."))  # type: ignore[arg-type]


def test_timeout_inside_a_body_is_a_timeout_and_tries_no_https(monkeypatch):
    urls: list[str] = []

    def get(_session, url, **_kwargs):
        urls.append(url)
        return _ReadTimesOut()

    monkeypatch.setattr(requests.Session, "get", get)

    with pytest.raises(NetworkError, match="timed out"):
        XtreamClient().validate_credentials(_credentials("http://provider.example"))

    assert [urlparse(url).scheme for url in urls] == ["http"]


@pytest.mark.parametrize(
    "first_failure",
    [requests.exceptions.SSLError("bad certificate"), requests.ConnectionError("refused")],
    ids=["after-redirect", "after-refused-http"],
)
def test_certificate_failure_on_https_says_the_secure_connection_failed(monkeypatch, first_failure):
    def get(_session, url, **_kwargs):
        if url.startswith("http://"):
            raise first_failure
        raise requests.exceptions.SSLError("certificate verify failed")

    monkeypatch.setattr(requests.Session, "get", get)

    with pytest.raises(NetworkError, match=r"secure \(HTTPS\) connection"):
        XtreamClient().validate_credentials(_credentials("http://provider.example"))


@pytest.mark.parametrize("location", ["http://[bad", "ftp://files.example/x", "http://:80/"])
def test_redirect_to_an_unusable_address_is_blamed_on_the_server(redirecting_server, location):
    server = redirecting_server(location)

    with pytest.raises(NetworkError, match="redirected to an unsupported address"):
        XtreamClient().validate_credentials(_credentials(server))


def test_unencodable_provider_text_can_still_be_saved(monkeypatch, tmp_path):
    _serve(monkeypatch, categories=[{"category_id": "1", "category_name": "News \ud800"}],
           streams=[{**_STREAM, "name": "A \udfff", "stream_id": "1\ud800"}])  # fmt: skip
    db = SQLiteConnection(db_path=tmp_path / "db.sqlite")

    channel = _load().channels[0]
    FavoritesRepository(db).add_favorite(channel)
    HistoryRepository(db).record_channel(channel, channel.playlist_path, 1)

    assert (channel.name, channel.group) == ("A ?", "News ?")


def test_credentials_passed_to_fetch_are_the_ones_used(monkeypatch):
    _serve(monkeypatch)
    client = XtreamClient()
    client.validate_credentials(_credentials("https://other.example", "bob"))

    channels = client.fetch_live_channels(_credentials())

    assert channels[0].url == "https://provider.example/live/alice/s3cret/1.ts"
