"""Real-world XMLTV quirks: damage, missing stops, ID spelling, overlaps (tmp_path only)."""

import gzip
import logging
from datetime import UTC, datetime, timedelta

import pytest

from core.errors import ParsingError
from core.services.epg_service import EPGService
from infra.db.epg_repository import EPGRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.parsers.epg_parser import EPGParser

NOW = datetime(2026, 4, 1, 12, 30, tzinfo=UTC)


def _at(hour: int) -> str:
    return f"20260401{hour:02d}0000 +0000"


def _programme(start: str, stop: str = "", channel: str = "a", body: str = "<title>T</title>") -> str:
    stop_attribute = f' stop="{stop}"' if stop else ""
    return f'<programme channel="{channel}" start="{start}"{stop_attribute}>{body}</programme>'


def _tv(*programmes: str) -> bytes:
    return f'<?xml version="1.0" encoding="UTF-8"?><tv>{"".join(programmes)}</tv>'.encode()


def _service(tmp_path) -> EPGService:
    return EPGService(EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite")))


def _write(tmp_path, data: bytes, name: str = "guide.xml") -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _load(tmp_path, data: bytes) -> tuple[EPGService, EPGService]:
    """The service that parsed ``data`` and a restarted one that only has the cache."""
    service = _service(tmp_path)
    service.load_epg_from_path(_write(tmp_path, data))
    return service, _service(tmp_path)


@pytest.mark.parametrize("prefix", [b"\n\n  ", b"\xef\xbb\xbf\r\n", b"\n\xef\xbb\xbf"])
@pytest.mark.parametrize("compress", [False, True])
def test_whitespace_and_bom_before_the_declaration_are_tolerated(tmp_path, prefix, compress):
    data = prefix + _tv(_programme(_at(12), _at(13)))

    parsed = EPGParser.parse(_write(tmp_path, gzip.compress(data) if compress else data))

    assert list(parsed) == ["a"]


@pytest.mark.parametrize(
    "data",
    [
        _tv(_programme(_at(12), _at(13)), _programme(_at(13), _at(14), body="<title>Tom & Jerry</title>")),
        _tv(_programme(_at(12), _at(13)), _programme(_at(13), _at(14)))[:-30],
        gzip.compress(_tv(_programme(_at(12), _at(13))).replace(b"</tv>", b" " * 100_000 + b"</tv>"))[:-12],
    ],
    ids=["bad-markup", "truncated", "truncated-gzip"],
)
def test_damage_after_programmes_keeps_them_with_one_warning(tmp_path, data):
    service, restarted = _load(tmp_path, data)

    assert [w.message for w in service.last_warnings] == [
        "The guide is damaged after 1 programmes; the rest was skipped"
    ]
    assert restarted.get_program_for_channel("a", NOW) is not None


def test_damage_before_any_programme_is_an_error(tmp_path):
    with pytest.raises(ParsingError, match="Malformed XML"):
        _service(tmp_path).load_epg_from_path(_write(tmp_path, b"<tv><broken"))


def test_missing_stop_ends_at_the_next_start_or_after_an_hour(tmp_path, caplog):
    # Document order differs from time order.
    data = _tv(_programme(_at(15)), _programme(_at(12)), _programme(_at(10), _at(11), channel="b"))

    with caplog.at_level(logging.INFO):
        programs = EPGParser.parse(_write(tmp_path, data))["a"].programs

    assert [(p.start_time.hour, p.end_time.hour) for p in programs] == [(15, 16), (12, 15)]
    assert [r.message for r in caplog.records if "stop time" in r.message] == [
        "Inferred the end of 2 programme(s) without a stop time"
    ]


def test_invalid_programmes_give_one_log_line_and_one_warning(tmp_path, caplog):
    bad = [_programme("nonsense", _at(13)) for _ in range(500)]
    nameless = [_programme(_at(12), _at(13), channel=" ") for _ in range(500)]

    with caplog.at_level(logging.DEBUG, logger="infra.parsers.epg_parser"):
        _, warnings = EPGParser.parse_with_warnings(
            _write(tmp_path, _tv(_programme(_at(12), _at(13)), *bad, *nameless))
        )

    assert [w.message for w in warnings] == ["Skipped 500 programme(s) with an invalid date"]
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2


@pytest.mark.parametrize(
    ("start", "stop"),
    [(_at(14), "99991231235959 -0500"), ("00010101000000 +0100", _at(14)), ("99991231235959 +0000", "")],
)
def test_extreme_dates_skip_only_that_programme(tmp_path, start, stop):
    parsed, warnings = EPGParser.parse_with_warnings(
        _write(tmp_path, _tv(_programme(_at(12), _at(13)), _programme(start, stop, channel="b")))
    )

    assert list(parsed) == ["a"]
    assert [w.code for w in warnings] == ["invalid_program_date"]


def test_guide_ids_match_ignoring_case_and_whitespace(tmp_path):
    services = _load(tmp_path, _tv(_programme(_at(12), _at(14), channel=" BBC1.uk "), _programme(_at(14), _at(15))))

    for service in services:
        assert service.get_program_for_channel("bbc1.UK ", NOW) is not None
        assert service.get_upcoming_programs("A", current_time=NOW) != []


def test_ids_cached_by_an_older_version_are_still_found(tmp_path):
    database = SQLiteConnection(db_path=tmp_path / "epg.sqlite")
    start = int(NOW.timestamp())
    rows = [
        ("BBC1.uk", start - 60, start + 60, "Now"),
        ("BBC1.uk", start + 60, start + 120, "Next"),
        ("bbc1.uk", start + 60, start + 120, "Next"),
        ("bbc1.uk", start + 120, start + 180, "Later"),
    ]
    insert = "INSERT INTO epg_data (channel_id, start_time, end_time, title, description) VALUES (?, ?, ?, ?, '')"
    with database.get_connection() as conn:
        conn.executemany(insert, rows)
    service = EPGService(EPGRepository(database))

    current = service.get_program_for_channel("BBC1.uk", NOW)
    assert current is not None and current.title == "Now"
    upcoming = service.get_upcoming_programs("BBC1.uk", limit=2, current_time=NOW)
    assert [p.title for p in upcoming] == ["Next", "Later"]
    with database.get_connection() as conn:
        stored = conn.execute("SELECT channel_id, start_time, end_time, title FROM epg_data ORDER BY rowid").fetchall()
    assert [tuple(row) for row in stored] == rows


def test_first_non_empty_title_and_description_are_used(tmp_path):
    body = '<title lang="ar"/><title lang="en">EN</title><desc> </desc><desc>Text</desc>'

    program = EPGParser.parse(_write(tmp_path, _tv(_programme(_at(12), _at(13), body=body))))["a"].programs[0]

    assert (program.title, program.description) == ("EN", "Text")


@pytest.mark.parametrize("placeholder_first", [True, False])
def test_overlapping_programmes_prefer_the_latest_start(tmp_path, placeholder_first):
    placeholder = _programme(_at(0), _at(23), body="<title>Placeholder</title>")
    real = _programme(_at(12), _at(13), body="<title>Real</title>")

    services = _load(tmp_path, _tv(*((placeholder, real) if placeholder_first else (real, placeholder))))

    for service in services:
        program = service.get_program_for_channel("a", NOW)
        assert program is not None and program.title == "Real"
        later = service.get_program_for_channel("a", NOW + timedelta(hours=2))
        assert later is not None and later.title == "Placeholder"
