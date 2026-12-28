"""EPG cache correctness (Qt-free).

1. EPGRepository.get_upcoming_programs must exclude the currently-airing
   program so it matches the in-memory EPGChannel path and is not duplicated
   with the now-playing view after a restart (DB-cache path).
2. A second guide load must replace the SQLite guide cache, and a load cancelled
   after parsing must leave the previous cache intact.
3. Entity-expansion bombs and external entities must be rejected (expat's own
   amplification limits; no defusedxml), and parsing must refuse an expat older
   than 2.4.1, which lacks those limits.
"""

import re
import sqlite3
import threading
import time
from concurrent.futures import CancelledError
from datetime import UTC, datetime

import pytest

from core.errors import ParsingError, RepositoryError
from core.models import Channel, EPGChannel, PlaylistReference, Program, Settings
from core.services.epg_service import EPGService
from core.services.settings_service import SettingsService
from infra.db.epg_repository import EPGRepository
from infra.db.favorites_repository import FavoritesRepository
from infra.db.history_repository import HistoryRepository
from infra.db.playlist_repository import PlaylistRepository
from infra.db.settings_repository import SettingsRepository
from infra.db.sqlite_connection import SQLiteConnection
from ui.controllers.settings_controller import SettingsController

_NOW = datetime(2026, 4, 1, 10, 30, tzinfo=UTC)
_AIRING = Program(
    title="Now Airing",
    start_time=datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
    end_time=datetime(2026, 4, 1, 11, 0, tzinfo=UTC),
)
_FUTURE = Program(
    title="Later",
    start_time=datetime(2026, 4, 1, 11, 0, tzinfo=UTC),
    end_time=datetime(2026, 4, 1, 12, 0, tzinfo=UTC),
)


def test_db_upcoming_excludes_currently_airing_and_matches_memory(tmp_path):
    connection = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    repository = EPGRepository(connection)
    repository.save_all({"news.us": [_AIRING, _FUTURE]})

    db_upcoming = [p.title for p in repository.get_upcoming_programs("news.us", limit=5, current_time=_NOW)]
    memory_upcoming = [
        p.title
        for p in EPGChannel(channel_id="news.us", programs=[_AIRING, _FUTURE]).get_upcoming_programs(
            current_time=_NOW, limit=5
        )
    ]

    assert db_upcoming == ["Later"]
    assert db_upcoming == memory_upcoming


def _epg_service(tmp_path):
    return EPGService(EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite")))


def test_save_all_same_key_programs_keeps_later(tmp_path):
    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    start = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    end = datetime(2026, 4, 1, 11, 0, tzinfo=UTC)

    repository.save_all(
        {
            "news.us": [
                Program(title="First", start_time=start, end_time=end),
                Program(title="Second", start_time=start, end_time=end),
            ]
        }
    )

    current = repository.get_current_program("news.us", current_time=_NOW)
    assert current is not None
    assert current.title == "Second"


def test_load_epg_with_duplicate_programmes_succeeds_and_warns(tmp_path):
    xml_path = tmp_path / "guide.xml"
    xml_path.write_text(
        '<tv><programme start="20260401100000 +0000" stop="20260401110000 +0000" channel="a">'
        "<title>First</title></programme>"
        '<programme start="20260401110000 +0000" stop="20260401120000 +0000" channel="a">'
        "<title>Middle</title></programme>"
        '<programme start="20260401100000 +0000" stop="20260401110000 +0000" channel="a">'
        "<title>Second</title></programme></tv>",
        encoding="utf-8",
    )
    service = _epg_service(tmp_path)

    service.load_epg_from_path(str(xml_path))

    current = service.get_program_for_channel("a", current_time=_NOW)
    assert current is not None
    assert current.title == "Second"
    assert [p.title for p in service._channels["a"].programs] == ["Second", "Middle"]
    duplicate_warnings = [w for w in service.last_warnings if w.code == "duplicate_programme"]
    assert len(duplicate_warnings) == 1
    assert "Replaced 1 duplicate" in duplicate_warnings[0].message


def test_load_epg_malformed_xml_raises_parsing_error(tmp_path):
    xml_path = tmp_path / "broken.xml"
    xml_path.write_text("<tv><programme channel='a'></tv>", encoding="utf-8")

    with pytest.raises(ParsingError) as exc_info:
        _epg_service(tmp_path).load_epg_from_path(str(xml_path))

    assert re.search(r"line \d+, column \d+", str(exc_info.value.__cause__))


def _guide_with_dtd(dtd: str, title_entity: str) -> str:
    return (
        f'<?xml version="1.0"?><!DOCTYPE tv [{dtd}]><tv><channel id="c"/>'
        '<programme start="20260401100000 +0000" stop="20260401110000 +0000" channel="c">'
        f"<title>&{title_entity};</title></programme></tv>"
    )


_BILLION_LAUGHS = _guide_with_dtd(
    '<!ENTITY l0 "lollollollollollollollollollol">'
    + "".join(f'<!ENTITY l{i} "{f"&l{i - 1};" * 10}">' for i in range(1, 10)),
    "l9",
)
_QUADRATIC_BLOWUP = _guide_with_dtd(f'<!ENTITY a "{"A" * 100_000}">', "a" + ";&a" * 3000)
_EXTERNAL_ENTITY = _guide_with_dtd('<!ENTITY x SYSTEM "file:///etc/hostname">', "x")


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_BILLION_LAUGHS, "amplification"),
        (_QUADRATIC_BLOWUP, "amplification"),
        (_EXTERNAL_ENTITY, "undefined entity"),
    ],
    ids=["billion-laughs", "quadratic-blowup", "external-entity"],
)
def test_load_epg_rejects_entity_attacks(tmp_path, payload, reason):
    xml_path = tmp_path / "attack.xml"
    xml_path.write_text(payload, encoding="utf-8")

    with pytest.raises(ParsingError) as exc_info:
        _epg_service(tmp_path).load_epg_from_path(str(xml_path))

    assert reason in str(exc_info.value.__cause__)


def test_epg_parse_refuses_expat_without_amplification_limits(tmp_path, monkeypatch):
    from infra.parsers import epg_parser

    monkeypatch.setattr(epg_parser.expat, "version_info", (2, 4, 0))
    xml_path = tmp_path / "guide.xml"
    _write_guide(xml_path, "c", "Safe")

    with pytest.raises(ValueError, match=r"expat 2\.4\.1 or newer"):
        epg_parser.EPGParser.parse(str(xml_path))


def _write_guide(path, channel_id: str, title: str):
    path.write_text(
        f'<tv><programme start="20260401100000 +0000" stop="20260401110000 +0000" channel="{channel_id}">'
        f"<title>{title}</title></programme></tv>",
        encoding="utf-8",
    )
    return str(path)


def test_second_guide_load_replaces_cached_guide(tmp_path):
    guide_a = _write_guide(tmp_path / "a.xml", "a", "Guide A")
    guide_b = _write_guide(tmp_path / "b.xml", "b", "Guide B")
    service = _epg_service(tmp_path)

    service.load_epg_from_path(guide_a)
    service.load_epg_from_path(guide_b)

    # A fresh repository reads only what was persisted, as after a restart.
    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    assert repository.get_current_program("a", current_time=_NOW) is None
    current_b = repository.get_current_program("b", current_time=_NOW)
    assert current_b is not None
    assert current_b.title == "Guide B"


def test_guide_load_cancelled_after_parse_keeps_previous_cache(tmp_path):
    guide_a = _write_guide(tmp_path / "a.xml", "a", "Guide A")
    guide_b = _write_guide(tmp_path / "b.xml", "b", "Guide B")
    service = _epg_service(tmp_path)
    service.load_epg_from_path(guide_a)

    # Cancelled once parsing is under way, i.e. superseded before the cache save.
    progress: list[str] = []
    with pytest.raises(CancelledError):
        service.load_epg_from_path(
            guide_b,
            progress_callback=progress.append,
            cancel_callback=lambda: "Parsing EPG data" in progress,
        )

    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    current_a = repository.get_current_program("a", current_time=_NOW)
    assert current_a is not None
    assert current_a.title == "Guide A"
    assert repository.get_current_program("b", current_time=_NOW) is None
    assert service.get_program_for_channel("a", current_time=_NOW) is not None


def test_guide_load_cancelled_during_cache_save_keeps_previous_cache(tmp_path):
    guide_a = _write_guide(tmp_path / "a.xml", "a", "Guide A")
    guide_b = _write_guide(tmp_path / "b.xml", "b", "Guide B")
    service = _epg_service(tmp_path)
    service.load_epg_from_path(guide_a)

    # Superseded after the pre-save check passed: the save must roll back, not commit.
    progress: list[str] = []
    with pytest.raises(CancelledError):
        service.load_epg_from_path(
            guide_b,
            progress_callback=progress.append,
            cancel_callback=lambda: "Saving EPG cache" in progress,
        )

    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    current_a = repository.get_current_program("a", current_time=_NOW)
    assert current_a is not None
    assert current_a.title == "Guide A"
    assert repository.get_current_program("b", current_time=_NOW) is None


def test_save_all_stops_inserting_once_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr("infra.db.epg_repository.SAVE_CHUNK_ROWS", 2)
    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    repository.save_all({"a": [_AIRING]})
    stale = {f"ch{i}": [_AIRING] for i in range(10)}
    checks = 0

    def cancelled() -> bool:
        nonlocal checks
        checks += 1
        return checks > 2

    # A stale save holds the SQLite write lock, so it must give it up early.
    with pytest.raises(CancelledError):
        repository.save_all(stale, cancel_callback=cancelled)

    assert checks == 3
    assert repository.get_current_program("a", current_time=_NOW) is not None
    assert repository.get_current_program("ch0", current_time=_NOW) is None


def _guide(title: str, *channels: str) -> dict[str, list[Program]]:
    program = Program(title=title, start_time=_AIRING.start_time, end_time=_AIRING.end_time)
    return {channel: [program] for channel in channels}


def _titles(db: SQLiteConnection, *channels: str) -> list[str | None]:
    repository = EPGRepository(db)
    found = (repository.get_current_program(channel, current_time=_NOW) for channel in channels)
    return [program.title if program else None for program in found]


def _staging_tables(db: SQLiteConnection) -> list[str]:
    with db.get_connection() as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'epg_staging_*' AND type = 'table'")
        return [row[0] for row in rows]


def _saved_guide(tmp_path, monkeypatch) -> tuple[SQLiteConnection, EPGRepository]:
    monkeypatch.setattr("infra.db.epg_repository.SAVE_CHUNK_ROWS", 1)
    db = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    repository = EPGRepository(db)
    repository.save_all(_guide("Old", "a", "b", "c"))
    return db, repository


@pytest.mark.parametrize(
    "denied",
    [sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE],
)
def test_save_failing_at_any_stage_keeps_the_old_guide(tmp_path, monkeypatch, denied):
    db, repository = _saved_guide(tmp_path, monkeypatch)
    original = SQLiteConnection._apply_connection_pragmas

    def deny(action, first, *_details):
        # Dropping the staging table afterwards must still work, so only epg_data is protected.
        blocked = action == denied and (action != sqlite3.SQLITE_DROP_TABLE or first == "epg_data")
        return sqlite3.SQLITE_DENY if blocked else sqlite3.SQLITE_OK

    def pragmas(conn):
        original(conn)
        conn.set_authorizer(deny)

    with monkeypatch.context() as patched:
        patched.setattr(SQLiteConnection, "_apply_connection_pragmas", staticmethod(pragmas))
        with pytest.raises(RepositoryError):
            repository.save_all(_guide("New", "a", "b", "c"))

    assert _titles(db, "a", "b", "c") == ["Old"] * 3
    assert _staging_tables(db) == []


@pytest.mark.parametrize("check", [1, 2, 3, 4])  # before each of three chunks, then at the swap
def test_cancelling_at_any_stage_keeps_the_old_guide(tmp_path, monkeypatch, caplog, check):
    db, repository = _saved_guide(tmp_path, monkeypatch)
    seen: list[list[str | None]] = []

    def cancelled() -> bool:
        if len(seen) + 1 < 4:  # the swap holds the write lock; reading is exercised before it
            seen.append(_titles(db, "a", "b", "c"))
        else:
            seen.append([])
        return len(seen) == check

    with pytest.raises(CancelledError):
        repository.save_all(_guide("New", "a", "b", "c"), cancel_callback=cancelled)

    assert all(titles in ([], ["Old"] * 3) for titles in seen)
    assert _titles(db, "a", "b", "c") == ["Old"] * 3
    assert _staging_tables(db) == []
    assert "Database error" not in caplog.text


@pytest.mark.parametrize("first_is_cancelled", [False, True])
def test_overlapping_saves_never_mix_rows(tmp_path, monkeypatch, first_is_cancelled):
    db, repository = _saved_guide(tmp_path, monkeypatch)
    checks = 0

    def overlap() -> bool:
        nonlocal checks
        checks += 1
        if checks == 2:  # the first save is half-way through
            repository.save_all(_guide("Second", "a", "b", "x"))
            assert _titles(db, "a", "b", "c", "x") == ["Second", "Second", None, "Second"]
        return first_is_cancelled and checks > 2

    if first_is_cancelled:
        with pytest.raises(CancelledError):
            repository.save_all(_guide("First", "a", "b", "c"), cancel_callback=overlap)
        expected = ["Second", "Second", None, "Second"]
    else:
        repository.save_all(_guide("First", "a", "b", "c"), cancel_callback=overlap)
        expected = ["First", "First", "First", None]

    assert _titles(db, "a", "b", "c", "x") == expected
    assert _staging_tables(db) == []


def test_unfinished_save_is_removed_at_startup(tmp_path, monkeypatch):
    db, _repository = _saved_guide(tmp_path, monkeypatch)
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE epg_staging_crashed (channel_id TEXT)")

    restarted = SQLiteConnection(db_path=db.db_path)

    assert _staging_tables(restarted) == []
    assert _titles(restarted, "a") == ["Old"]


def test_settings_and_rebinds_are_written_while_a_guide_save_is_running(tmp_path, monkeypatch):
    monkeypatch.setattr("infra.db.sqlite_connection.BUSY_TIMEOUT_SECONDS", 0.05)
    db, repository = _saved_guide(tmp_path, monkeypatch)
    settings = SettingsRepository(db)
    writes = 0

    def write_between_chunks() -> bool:
        nonlocal writes
        if writes < 3:  # not at the swap, which holds the write lock itself
            writes += 1
            settings.save_setting("volume", str(writes))
            with db.transaction() as conn:  # what a source rebind takes
                conn.execute("DELETE FROM recent_channels")
        return False

    repository.save_all(_guide("New", "a", "b", "c"), cancel_callback=write_between_chunks)

    assert settings.get_setting("volume") == "3"
    assert _titles(db, "a") == ["New"]


def test_waiting_writer_goes_before_the_next_step_of_a_save(tmp_path):
    db = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    order: list[str] = []

    def write() -> None:
        with db.transaction():
            order.append("writer")

    writer = threading.Thread(target=write)
    with db.get_connection() as conn:
        with db.bulk_step(conn):
            writer.start()
            while not db._write_turns._waiting:
                time.sleep(0.001)
        with db.bulk_step(conn):
            order.append("save")
    writer.join()

    assert order == ["writer", "save"]


def test_has_programs_sees_a_cache_from_an_earlier_session(tmp_path, monkeypatch):
    db, _repository = _saved_guide(tmp_path, monkeypatch)

    assert EPGService(EPGRepository(db)).has_guide() is True
    assert EPGService(EPGRepository(SQLiteConnection(db_path=tmp_path / "none.sqlite"))).has_guide() is False


def _settings_parts(tmp_path) -> tuple[SQLiteConnection, SettingsRepository]:
    db = SQLiteConnection(db_path=tmp_path / "settings.sqlite")
    return db, SettingsRepository(db)


def _fail_writes(db: SQLiteConnection, key: str = "") -> None:
    condition = f"WHEN NEW.key = '{key}'" if key else ""
    with db.get_connection() as conn:
        conn.execute(
            f"CREATE TRIGGER fail_writes BEFORE INSERT ON settings {condition} BEGIN SELECT RAISE(ABORT, 'full'); END"
        )


def _allow_writes(db: SQLiteConnection) -> None:
    with db.get_connection() as conn:
        conn.execute("DROP TRIGGER fail_writes")


def test_failed_setting_write_is_kept_reported_once_and_retried(qapp, tmp_path):
    db, repository = _settings_parts(tmp_path)
    controller = SettingsController(SettingsService(repository))
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)
    _fail_writes(db, "theme")

    controller.save_settings({"volume": 30, "theme": "light"})
    controller.save_setting("search_text", "news")

    assert controller.get_setting("volume") == 30
    assert controller.get_setting("search_text") == "news"
    assert len(errors) == 1
    assert repository.get_setting("volume") == "100"  # one batch: nothing was written

    _allow_writes(db)
    controller.save_setting("is_muted", True)

    saved = [repository.get_setting(key) for key in ("volume", "theme", "search_text", "is_muted")]
    assert saved == ["30", "light", "news", "True"]

    _fail_writes(db)
    controller.save_setting("volume", 5)
    assert len(errors) == 2


def test_one_bad_setting_leaves_the_others_and_is_not_overwritten(tmp_path):
    _db, repository = _settings_parts(tmp_path)
    bad = {"window_width": "wide", "splitter_sizes": "a,b", "show_now_playing_in_list": "maybe", "active_tab_index": ""}
    repository.save_settings({**bad, "volume": None, "theme": "light", "window_height": "900"})  # type: ignore[dict-item]

    settings = SettingsService(repository).settings

    defaults = Settings.defaults()
    assert (settings.theme, settings.window_height) == ("light", 900)
    assert settings.volume == defaults.volume
    assert settings.window_width == defaults.window_width
    assert settings.splitter_sizes == defaults.splitter_sizes
    assert settings.show_now_playing_in_list is True
    assert settings.active_tab_index == 0
    assert {key: repository.get_setting(key) for key in bad} == bad


def test_defaults_are_not_written_back_after_a_failed_read(tmp_path, monkeypatch):
    _db, repository = _settings_parts(tmp_path)
    saved = {"theme": "light", "epg_url": "http://guide.example/g.xml", "search_text": "news"}
    repository.save_settings(saved)

    def unreadable():
        raise RepositoryError("unreadable")

    with monkeypatch.context() as patched:
        patched.setattr(repository, "get_all", unreadable)
        service = SettingsService(repository)
    # What closing the window writes from a UI that only ever saw defaults.
    service.save_settings({"theme": "dark", "search_text": "", "selected_category": "All", "volume": 40})

    assert {key: repository.get_setting(key) for key in saved} == saved
    assert repository.get_setting("volume") == "40"


def test_reload_keeps_unsaved_values_except_those_rewritten_elsewhere(tmp_path):
    db, repository = _settings_parts(tmp_path)
    service = SettingsService(repository)
    _fail_writes(db)
    with pytest.raises(RepositoryError):
        service.save_settings({"volume": 20, "last_channel_url": "http://host.example/old"})
    _allow_writes(db)
    repository.save_setting("last_channel_url", "http://host.example/rebound")  # a source rebind

    service.reload()

    assert service.settings.volume == 20
    assert service.settings.last_channel_url == "http://host.example/rebound"
    service.save_setting("search_text", "x")
    assert repository.get_setting("volume") == "20"
    assert repository.get_setting("last_channel_url") == "http://host.example/rebound"


@pytest.mark.parametrize(
    "write",
    [
        lambda db: HistoryRepository(db).record_channel(Channel("c", "http://h/1"), "p", 1),
        lambda db: FavoritesRepository(db).add_favorite(Channel("c", "http://h/1")),
        lambda db: FavoritesRepository(db).remove_favorite(Channel("c", "http://h/1")),
        lambda db: PlaylistRepository(db).upsert_playlist(PlaylistReference("n", "/tmp/x.m3u")),
        lambda db: PlaylistRepository(db).update_playlist_metadata(
            "file::/tmp/x.m3u", channel_count=1, last_loaded_at="now", last_status="ready"
        ),
    ],
    ids=["history", "add_favorite", "remove_favorite", "upsert", "metadata"],
)
def test_saved_data_writes_go_before_the_next_step_of_a_guide_save(tmp_path, write):
    db = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    writer = threading.Thread(target=write, args=(db,))

    with db.get_connection() as conn, db.bulk_step(conn):
        writer.start()
        deadline = time.monotonic() + 2
        while not db._write_turns._waiting and time.monotonic() < deadline:
            time.sleep(0.001)
        queued = db._write_turns._waiting
    writer.join()

    assert queued == 1


def _unreadable_service(repository, monkeypatch) -> SettingsService:
    def unreadable():
        raise RepositoryError("unreadable")

    with monkeypatch.context() as patched:
        patched.setattr(repository, "get_all", unreadable)
        return SettingsService(repository)


def test_reload_after_a_failed_first_read_keeps_unsaved_values(tmp_path, monkeypatch):
    db, repository = _settings_parts(tmp_path)
    repository.save_settings({"volume": "70", "last_channel_url": "http://host.example/saved"})

    def unreadable():
        raise RepositoryError("unreadable")

    with monkeypatch.context() as patched:
        patched.setattr(repository, "get_all", unreadable)
        service = SettingsService(repository)
        _fail_writes(db)
        with pytest.raises(RepositoryError):
            service.save_settings({"volume": 20, "last_channel_url": "http://host.example/played"})
    _allow_writes(db)

    service.reload()
    service.save_setting("search_text", "x")

    assert repository.get_setting("volume") == "20"
    assert repository.get_setting("last_channel_url") == "http://host.example/played"


def test_values_merely_displayed_after_a_failed_read_never_replace_saved_ones(tmp_path, monkeypatch):
    _db, repository = _settings_parts(tmp_path)
    saved = {"theme": "light", "search_text": "news", "play_on_single_click": "True"}
    repository.save_settings(saved)
    service = _unreadable_service(repository, monkeypatch)

    # The first write reads the database again; the defaults the UI echoes still stay out.
    service.save_settings({"theme": "dark", "search_text": "", "volume": 40})
    service.save_setting("play_on_single_click", False)

    assert {key: repository.get_setting(key) for key in saved} == saved
    assert service.settings.theme == "light"
    assert repository.get_setting("volume") == "40"
    service.save_setting("volume", 100)  # a real change back to the default
    assert repository.get_setting("volume") == "100"


def test_unencodable_text_does_not_block_other_settings(tmp_path):
    _db, repository = _settings_parts(tmp_path)
    service = SettingsService(repository)

    service.save_settings({"last_channel_group": "News \ud800", "volume": 30})

    assert repository.get_setting("volume") == "30"
    assert repository.get_setting("last_channel_group") == "News ?"


def test_only_old_staging_tables_are_removed_at_startup(tmp_path):
    db = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    recent = f"epg_staging_{int(time.time())}_{'a' * 32}"
    old = f"epg_staging_{int(time.time()) - 2 * 86_400}_{'b' * 32}"
    with db.get_connection() as conn:
        for name in (recent, old):
            conn.execute(f"CREATE TABLE {name} (channel_id TEXT)")

    restarted = SQLiteConnection(db_path=db.db_path)

    assert _staging_tables(restarted) == [recent]


def test_a_second_instance_leaves_a_running_guide_save_alone(tmp_path, monkeypatch):
    db, repository = _saved_guide(tmp_path, monkeypatch)

    started: list[SQLiteConnection] = []

    def start_second_instance() -> bool:
        if not started:  # once: the last check runs while the save holds the write lock
            started.append(SQLiteConnection(db_path=db.db_path))
        return False

    repository.save_all(_guide("New", "a", "b", "c"), cancel_callback=start_second_instance)

    assert _titles(db, "a", "b", "c") == ["New"] * 3


@pytest.mark.parametrize(
    ("current", "legacy", "field", "value"),
    [
        ("last_epg_url", "epg_url", "last_epg_url", "http://guide.example/g.xml"),
        ("last_epg_path", "last_epg_file", "last_epg_path", "/guides/g.xml"),
    ],
)
def test_legacy_guide_setting_is_used_when_the_current_one_is_empty(tmp_path, current, legacy, field, value):
    _db, repository = _settings_parts(tmp_path)  # startup seeds both keys empty
    repository.save_setting(legacy, value)

    service = SettingsService(repository)

    assert getattr(service.settings, field) == value
    assert repository.get_setting(legacy) == value
    assert repository.get_setting(current) == value


def test_a_guide_cancelled_too_late_is_still_labelled_with_its_source(tmp_path, monkeypatch):
    db = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    repository = EPGRepository(db)
    service = EPGService(repository)
    settings = SettingsRepository(db)
    settings.save_setting("last_epg_xtream_identity", "url::a")
    swapped: list[bool] = []
    swap = repository._swap

    def swap_then_cancel(*args):
        swap(*args)
        swapped.append(True)

    monkeypatch.setattr(repository, "_swap", swap_then_cancel)
    guide = tmp_path / "guide.xml"
    guide.write_text(
        '<tv><channel id="b"><display-name>B</display-name></channel>'
        '<programme channel="b" start="20260401100000 +0000" stop="20260401110000 +0000">'
        "<title>From B</title></programme></tv>",
        encoding="utf-8",
    )

    with pytest.raises(CancelledError):
        service._load(
            str(guide),
            "guide",
            progress_callback=None,
            cancel_callback=lambda: bool(swapped),
            owner="url::b",
        )

    assert settings.get_setting("last_epg_xtream_identity") == "url::b"
    assert settings.get_setting("last_epg_loaded_at")
    assert service.get_program_for_channel("b", _NOW).title == "From B"
