"""Untrusted playlists, guides and log text: no quadratic scans, no unbounded or unusable values."""

import time
from datetime import UTC, datetime, timedelta

import pytest

from core.redaction import redact_text
from core.services.epg_service import EPGService
from infra.db.epg_repository import EPGRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.parsers.epg_parser import EPGParser
from infra.parsers.m3u_parser import M3UParser
from ui.utils.time_format import format_display_time
from ui.widgets.player_widget import _mask_urls

_MEGABYTE = 1_000_000


@pytest.mark.parametrize(
    ("scan", "unit"),
    [
        (M3UParser._parse_attributes, "a"),
        (M3UParser._parse_attributes, "a-"),
        (M3UParser._parse_attributes, "-"),
        (redact_text, "a."),
        (redact_text, "x://u:"),
        (redact_text, "://:"),
        (redact_text, "/live/a"),
        (redact_text, '"GET /'),
        (redact_text, "pass="),
        (_mask_urls, "a."),
        (_mask_urls, "1."),
    ],
)
def test_text_scans_stay_linear(scan, unit):
    # The small size fails fast on a quadratic pattern; the large one proves the megabyte case.
    for size, limit in ((40_000, 1.0), (_MEGABYTE, 5.0)):
        text = unit * (size // len(unit))
        started = time.perf_counter()
        scan(text)
        assert time.perf_counter() - started < limit


def test_hostile_values_are_truncated_in_warnings(tmp_path):
    long = "9" * 100_000
    playlist = tmp_path / "list.m3u"
    playlist.write_text(f'#EXTM3U\n#EXTINF:-1 tvg-chno="x{long}",{long}\nhttp://h/a\n', encoding="utf-8")
    guide = tmp_path / "guide.xml"
    guide.write_text(
        f'<tv><programme channel="{long}" start="x{long}"/><programme channel="a" start="20260101000000"/></tv>',
        encoding="utf-8",
    )

    warnings = M3UParser.parse(playlist).parse_warnings + EPGParser.parse_with_warnings(str(guide))[1]

    assert len(warnings) == 2
    assert all(len(f"{warning.message}{warning.context}") < 400 for warning in warnings)


@pytest.fixture(params=["Europe/Amsterdam", "Asia/Kolkata", "America/Los_Angeles"])
def timezone_name(request, monkeypatch):
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield request.param
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    "value",
    ["99991231235959 +0000", "99991231235959 -2300", "00010101000000 +0000", "00010101120000 +0100"],
)
def test_guide_dates_at_the_edge_of_time_can_be_displayed(timezone_name, value):
    try:
        parsed = EPGParser.parse_date(value)
    except (ValueError, OverflowError):
        return  # skipped by the parser
    assert datetime(1, 1, 2, tzinfo=UTC) < parsed < datetime(9999, 12, 30, tzinfo=UTC)
    format_display_time(parsed + timedelta(hours=1))


@pytest.mark.parametrize("value", [datetime(9999, 12, 31, 23, 59, tzinfo=UTC), datetime(1, 1, 1, tzinfo=UTC)])
def test_cached_edge_dates_do_not_break_the_display(timezone_name, value):
    assert len(format_display_time(value)) == 5


@pytest.mark.parametrize("offset", ["+0000", "-0500", "+0100"])
def test_no_end_placeholder_stop_keeps_the_programme_on_air(tmp_path, timezone_name, offset):
    guide = tmp_path / "guide.xml"
    guide.write_text(
        f'<tv><programme channel="a" start="20260401000000 +0000" stop="99991231235959 {offset}">'
        "<title>On air</title></programme></tv>",
        encoding="utf-8",
    )
    repository = EPGRepository(SQLiteConnection(db_path=tmp_path / "epg.sqlite"))
    service = EPGService(repository)

    service.load_epg_from_path(str(guide))

    assert service.last_warnings == []
    for reader in (service, EPGService(repository)):  # just loaded, and from the cache after a restart
        program = reader.get_program_for_channel("a")
        assert program is not None and program.title == "On air"
        assert program.end_time == datetime(9998, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert len(format_display_time(program.end_time)) == 5


@pytest.mark.parametrize(
    "lines",
    [
        [f"#EXTINF:-1,Channel {i}\nhttp://h/{i}" for i in range(5)] + ["#EXT-X-TARGETDURATION:10"],
        ["#EXT-X-STREAM-INF:BANDWIDTH=1"] + [f'#EXTINF:-1 tvg-id="{i}",Channel {i}\n{i}.ts' for i in range(5)],
    ],
    ids=["tag-after-entries", "tag-before-attributes"],
)
def test_stray_hls_tag_does_not_turn_a_channel_list_into_one_stream(tmp_path, lines):
    playlist = tmp_path / "list.m3u"
    playlist.write_text("\n".join(["#EXTM3U", *lines]), encoding="utf-8")

    assert len(M3UParser.parse(playlist).channels) == 5


@pytest.mark.parametrize(
    "body",
    [
        "#EXT-X-TARGETDURATION:10\n#EXTINF:9.009,\nhttp://cdn.example/1.ts\n#EXTINF:9.009,\nhttp://cdn.example/2.ts",
        "#EXT-X-STREAM-INF:BANDWIDTH=1\nhttp://cdn.example/low.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2\nhigh.m3u8",
    ],
    ids=["media", "master"],
)
def test_hls_playlist_is_one_channel(tmp_path, body):
    playlist = tmp_path / "stream.m3u8"
    playlist.write_text(f"#EXTM3U\n{body}\n", encoding="utf-8")

    parsed = M3UParser.parse(playlist, source_url="http://h/stream.m3u8", source_name="Live")

    assert [(c.name, c.url) for c in parsed.channels] == [("Live", "http://h/stream.m3u8")]
    assert parsed.parse_warnings == []


@pytest.mark.parametrize("separator", [" |", "\t| ", " | "])
def test_space_before_the_options_suffix_is_not_part_of_the_url(tmp_path, separator):
    playlist = tmp_path / "list.m3u"
    playlist.write_text(f"#EXTM3U\n#EXTINF:-1,A\nhttp://h/a.ts{separator}User-Agent=x\n", encoding="utf-8")

    (channel,) = M3UParser.parse(playlist).channels

    assert (channel.url, channel.http_user_agent) == ("http://h/a.ts", "x")


def test_attributes_are_still_read_after_leading_hyphens():
    assert M3UParser._parse_attributes(' -tvg-id=a x--y="b" z=c') == {"tvg-id": "a", "x--y": "b", "z": "c"}
