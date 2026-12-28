"""Library persistence: saved data follows its source, and every rewrite or delete is all or nothing."""

import logging
import sqlite3
from pathlib import Path

import pytest

from core.errors import RepositoryError, ValidationError
from core.models import Channel, PlaylistReference, PlaylistSourceType, XtreamCredentials
from core.services.playlist_service import PlaylistService
from core.services.settings_service import SettingsService
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.settings_repository import SettingsRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.providers.xtream_client import XtreamAuth, XtreamClient
from ui.controllers.playlist_controller import PlaylistController

PASSWORD = "old p@ss/w"
NEW_PASSWORD = "new#secret"


class _Client(XtreamClient):
    """Real stream URL building, canned provider answers, optional upgrade to HTTPS."""

    https = False

    def validate_credentials(self, credentials, *, cancel_callback=None):
        creds = credentials.normalized()
        if self.https:
            creds = XtreamCredentials(
                creds.server_url.replace("http://", "https://"), creds.username, creds.password, creds.output
            )
        return XtreamAuth(creds, {})

    def _request_json(self, credentials, params, cancel_callback=None):
        if params["action"] == "get_live_categories":
            return []
        return [{"stream_id": number, "name": f"Channel {number}"} for number in (1, 2)]


class _Library:
    def __init__(self, path: Path):
        self.db = SQLiteConnection(db_path=path)
        self.client = _Client()
        self.playlists = PlaylistService(PlaylistRepository(self.db), xtream_client=self.client)
        self.favorites = FavoritesRepository(self.db)
        self.history = HistoryRepository(self.db)
        self.settings = SettingsRepository(self.db)

    def add(self, reference: PlaylistReference, *, star: bool = True) -> list[Channel]:
        """Save a source, star its channels, play them and make the first the restart target."""
        self.playlists.save_playlist_reference(reference)
        channels = self.playlists.load_playlist(reference).channels
        for played_at, channel in enumerate(channels, start=1):
            if star:
                self.favorites.add_favorite(channel)
            self.history.record_channel(channel, channel.playlist_path, played_at)
        return channels

    def activate(self, reference: PlaylistReference, channel: Channel) -> None:
        self.settings.save_setting("last_playlist_identity", reference.source_identity)
        self.settings.save_setting("last_epg_xtream_identity", reference.source_identity)
        self.settings.save_setting("last_channel_url", channel.url)

    def urls(self, identity: str) -> tuple[list[str], list[str]]:
        return (
            sorted(c.url for c in self.favorites.get_favorites() if c.playlist_path == identity),
            sorted(c.url for c in self.history.get_recent_channels(limit=500) if c.playlist_path == identity),
        )

    def dump(self) -> list[str]:
        conn = sqlite3.connect(self.db.db_path)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    def break_on(self, event: str) -> None:
        """Make the next statement of this kind fail, to stop a transaction halfway."""
        conn = sqlite3.connect(self.db.db_path)
        conn.execute(f"CREATE TRIGGER broken BEFORE {event} BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
        conn.close()


def _xtream(password=PASSWORD, server="http://host.example", user="ann", output="ts", name="Provider"):
    return PlaylistReference(
        name=name,
        source_type=PlaylistSourceType.XTREAM,
        xtream=XtreamCredentials(server, user, password, output),
    )


def _url(reference: PlaylistReference, number: int) -> str:
    return f"{reference.normalized_xtream().stream_url_prefix()}{number}.{reference.normalized_xtream().output}"


def _urls(reference: PlaylistReference) -> list[str]:
    return [_url(reference, 1), _url(reference, 2)]


@pytest.fixture
def library(tmp_path) -> _Library:
    return _Library(tmp_path / "library.sqlite")


def _file_reference(path: Path, name: str = "Local") -> PlaylistReference:
    path.write_text("#EXTM3U\n#EXTINF:-1,One\nhttp://streams.example/one\n", encoding="utf-8")
    return PlaylistReference(name=name, path=str(path))


def test_missing_file_blocks_loading_but_not_saving_or_removing(library, tmp_path):
    reference = _file_reference(tmp_path / "usb.m3u")
    library.playlists.save_playlist_reference(reference)
    (tmp_path / "usb.m3u").unlink()
    other = PlaylistReference("Remote", "http://list.example/tv.m3u", PlaylistSourceType.URL)

    library.playlists.import_playlists([*library.playlists.get_saved_playlists(), other])
    assert {item.name for item in library.playlists.get_saved_playlists()} == {"Local", "Remote"}

    for check in (library.playlists.load_playlist, library.playlists.validate_playlist_reference):
        with pytest.raises(ValidationError, match="Playlist file not found"):
            check(reference)

    library.playlists.import_playlists([other], previous_identities={})
    assert [item.name for item in library.playlists.get_saved_playlists()] == ["Remote"]


def test_password_change_rewrites_only_that_source(library):
    old, new = _xtream(), _xtream(NEW_PASSWORD)
    neighbours = [_xtream(output="m3u8"), _xtream(user="ann2"), _xtream(user="an")]
    for reference in neighbours:
        library.add(reference)
    library.activate(old, library.add(old)[0])
    # An M3U source holding the very same stream URL is a different source.
    library.favorites.add_favorite(Channel("Copy", _url(old, 1), playlist_path="url::http://list.example/a"))
    untouched = {item.source_identity: library.urls(item.source_identity) for item in neighbours}

    library.playlists.import_playlists([*neighbours, new], active_playlist_path=old.source_identity)

    assert library.urls(new.source_identity) == (_urls(new), _urls(new))
    assert library.settings.get_setting("last_channel_url") == _url(new, 1)
    assert {key: library.urls(key) for key in untouched} == untouched
    assert library.urls("url::http://list.example/a")[0] == [_url(old, 1)]


def test_channel_of_another_source_is_not_rewritten_as_the_last_channel(library):
    old, other = _xtream(), _xtream(output="m3u8")
    library.add(old)
    library.activate(other, library.add(other)[0])

    library.playlists.rebind_source(old, _xtream(NEW_PASSWORD))

    assert library.settings.get_setting("last_channel_url") == _url(other, 1)
    assert library.settings.get_setting("last_playlist_identity") == other.source_identity


def test_rebind_to_an_existing_entry_merges_and_keeps_one_row(library):
    old = _xtream()
    new = _xtream(NEW_PASSWORD, server="https://other.example", output="m3u8", name="Kept")
    library.activate(old, library.add(old)[0])
    library.add(new)
    library.history.record_channel(Channel("Newest", _url(old, 2)), old.source_identity, 100)

    library.playlists.rebind_source(old, new)

    assert [item.name for item in library.playlists.get_saved_playlists()] == ["Kept"]
    assert library.urls(new.source_identity) == (_urls(new), _urls(new))
    assert library.urls(old.source_identity) == ([], [])
    assert library.history.get_recent_channels()[0].name == "Newest"
    assert library.settings.get_setting("last_playlist_identity") == new.source_identity
    assert library.settings.get_setting("last_epg_xtream_identity") == new.source_identity
    assert library.settings.get_setting("last_channel_url") == _url(new, 1)


@pytest.mark.parametrize(
    "event",
    ["UPDATE ON playlists", "INSERT ON recent_channels", "INSERT ON settings"],
)
def test_failed_rebind_changes_nothing_and_leaks_nothing(library, caplog, event):
    old = _xtream()
    new = _xtream(NEW_PASSWORD, server="http://new.example")
    library.activate(old, library.add(old)[0])
    library.break_on(event)
    before = library.dump()
    caplog.clear()

    with caplog.at_level(logging.DEBUG), pytest.raises(RepositoryError) as raised:
        library.playlists.rebind_source(old, new)

    assert library.dump() == before
    for secret in (PASSWORD, NEW_PASSWORD, "old%20p", "/live/", old.source_identity, new.source_identity):
        assert secret not in caplog.text + str(raised.value)


def test_import_moves_edited_sources_and_returns_the_new_active_identity(library, tmp_path):
    first = _file_reference(tmp_path / "first.m3u", "First")
    second = _file_reference(tmp_path / "second.m3u", "Second")
    library.activate(first, library.add(first)[0])
    library.add(second)
    renamed = _file_reference(tmp_path / "renamed.m3u", "First")

    active = library.playlists.import_playlists(
        [renamed, second],
        active_playlist_path=first.source_identity,
        previous_identities={first.source_identity: renamed.source_identity},
    )

    assert active == renamed.source_identity
    assert library.urls(active) == (["http://streams.example/one"], ["http://streams.example/one"])
    assert library.urls(first.source_identity) == ([], [])
    assert library.settings.get_setting("last_playlist_path") == renamed.path
    assert library.settings.get_setting("last_playlist_identity") == active


def test_import_handles_sources_that_swap_identities(library):
    one, two = _xtream(user="one", name="A"), _xtream(user="two", name="B")
    library.add(one)
    library.add(two)
    one_edited, two_edited = _xtream(user="two", name="A"), _xtream(user="one", name="B")

    library.playlists.import_playlists(
        [one_edited, two_edited],
        previous_identities={
            one.source_identity: one_edited.source_identity,
            two.source_identity: two_edited.source_identity,
        },
    )

    assert library.urls(one.source_identity) == (_urls(two_edited), _urls(two_edited))
    assert library.urls(two.source_identity) == (_urls(one_edited), _urls(one_edited))


def test_removal_deletes_saved_data_of_that_source_only(library):
    doomed, kept, imported_out = _xtream(), _xtream(user="bob"), _xtream(user="cat")
    for reference in (doomed, kept, imported_out):
        library.add(reference)
    assert library.playlists.source_data_counts(doomed) == (2, 2)

    library.playlists.import_playlists([kept, imported_out], previous_identities={})
    # Without a mapping an import cannot tell a removal from an edit, so it deletes nothing.
    library.playlists.import_playlists([kept])
    assert library.playlists.source_data_counts(imported_out) == (2, 2)
    library.playlists.import_playlists([kept, imported_out])
    library.playlists.import_playlists([kept], previous_identities={})

    assert library.urls(doomed.source_identity) == ([], [])
    assert library.urls(imported_out.source_identity) == ([], [])
    assert library.playlists.source_data_counts(kept) == (2, 2)


@pytest.mark.parametrize(
    ("event", "action"),
    [
        ("DELETE ON playlists", "remove"),
        ("DELETE ON recent_channels", "remove"),
        ("INSERT ON playlists", "import"),
        ("DELETE ON playlists", "import"),
    ],
)
def test_failed_removal_or_import_changes_nothing(library, event, action):
    doomed, edited, edited_to = _xtream(), _xtream(user="bob"), _xtream(user="bobby")
    library.add(doomed)
    library.activate(edited, library.add(edited)[0])
    library.break_on(event)
    before = library.dump()

    with pytest.raises(RepositoryError):
        if action == "remove":
            library.playlists.import_playlists([edited], previous_identities={})
        else:
            library.playlists.import_playlists(
                [edited_to], previous_identities={edited.source_identity: edited_to.source_identity}
            )

    assert library.dump() == before


def _load_through_controller(library, reference) -> list:
    controller = PlaylistController(library.playlists)
    loaded, errors = [], []
    controller.playlist_loaded.connect(loaded.append)
    controller.error_occurred.connect(errors.append)
    controller._active_task_id = 1
    controller._on_task_succeeded(1, library.playlists.load_playlist(reference, update_current=False))
    assert errors == []
    return loaded


def test_https_upgrade_rebinds_the_saved_entry(qapp, library):
    old = _xtream()
    library.activate(old, library.add(old)[0])
    library.client.https = True
    new = _xtream(server="https://host.example")

    loaded = _load_through_controller(library, old)

    assert loaded[0].replaced_reference.source_identity == old.source_identity
    assert [item.source_identity for item in library.playlists.get_saved_playlists()] == [new.source_identity]
    assert library.urls(new.source_identity) == (_urls(new), _urls(new))
    assert library.settings.get_setting("last_channel_url") == _url(new, 1)


def test_probing_a_source_rebinds_nothing(library):
    old = _xtream()
    library.add(old)
    library.client.https = True
    before = library.dump()

    library.playlists.probe_playlist_reference(old)

    assert library.dump() == before


def test_loading_with_a_new_password_updates_saved_urls(qapp, library):
    library.add(_xtream())
    new = _xtream(NEW_PASSWORD)

    _load_through_controller(library, new)

    assert library.urls(new.source_identity) == (_urls(new), _urls(new))
    assert library.playlists.get_saved_playlists()[0].xtream.password == NEW_PASSWORD


def test_rebind_and_relink_in_one_load_keep_every_saved_row(qapp, library):
    old, new = _xtream(), _xtream(NEW_PASSWORD)
    group = library.add(old)[0].group
    gone = Channel("Channel 1", _url(old, 9), group, playlist_path=old.source_identity)
    library.favorites.add_favorite(gone)

    _load_through_controller(library, new)

    # The Xtream rebinder moves the accounts; nothing is matched by name on top of it.
    assert library.urls(new.source_identity) == (sorted([*_urls(new), _url(new, 9)]), _urls(new))


def test_settings_reload_sees_a_rebind(library):
    old, new = _xtream(), _xtream(NEW_PASSWORD)
    library.activate(old, library.add(old)[0])
    settings = SettingsService(library.settings)

    library.playlists.rebind_source(old, new)
    settings.reload()

    assert settings.settings.last_channel_url == _url(new, 1)


def test_entry_of_unknown_type_is_skipped_and_preserved(library, caplog):
    with library.db.get_connection() as conn:
        conn.execute("INSERT INTO playlists (name, source_type, source_identity) VALUES ('z', 'stalker', 'stalker::x')")
    library.favorites.add_favorite(Channel("Z", "http://z.example/1", playlist_path="stalker::x"))
    reference = _xtream()

    assert library.playlists.get_saved_playlists() == []
    assert library.playlists.get_saved_playlist_by_identity("stalker::x") is None
    library.playlists.import_playlists([reference], previous_identities={})

    assert "unknown type" in caplog.text
    with library.db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM playlists WHERE source_type = 'stalker'").fetchone()[0] == 1
    assert len(library.favorites.get_favorites()) == 1


def test_null_text_columns_read_as_empty(library):
    with library.db.get_connection() as conn:
        conn.execute("INSERT INTO favorites (name, url) VALUES ('F', 'http://f.example/1')")
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('theme', NULL)")

    favorite = library.favorites.get_favorites()[0]

    assert (favorite.group, favorite.logo, favorite.epg_id) == ("", "", "")
    assert library.settings.get_setting("theme", "dark") == "dark"
