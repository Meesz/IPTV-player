"""Regression tests for the M3U parser (and the playlist service's URL loading).

These tests intentionally avoid importing PyQt6 so they run even when the Qt
runtime is unavailable (e.g. on Python versions without PyQt6 wheels).
"""

import pytest
from _http import FakeResponse

from core.errors import ParsingError
from core.models import PlaylistReference, PlaylistSourceType
from core.services.playlist_service import PlaylistService
from infra.db.playlist_repository import PlaylistRepository
from infra.db.sqlite_connection import SQLiteConnection
from infra.parsers.m3u_parser import M3UParser

STREAM = "http://example.com/a"


def _write_playlist(tmp_path, lines):
    playlist_path = tmp_path / "sample.m3u"
    playlist_path.write_text("\n".join(lines), encoding="utf-8")
    return playlist_path


def test_parses_non_negative_one_durations(tmp_path):
    """Channels with real/zero/float durations must not be dropped."""
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            '#EXTINF:120 tvg-id="a" group-title="VOD",Movie A',
            "http://example.com/a",
            "#EXTINF:0,Channel B",
            "http://example.com/b",
            '#EXTINF:-1 tvg-id="c" group-title="Live",Channel C',
            "http://example.com/c",
            "#EXTINF:7200.5,Long Show",
            "http://example.com/d",
            "#EXTINF:-1.0,Also Live",
            "http://example.com/e",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert [channel.name for channel in parsed.channels] == [
        "Movie A",
        "Channel B",
        "Channel C",
        "Long Show",
        "Also Live",
    ]
    assert parsed.channels[0].group == "VOD"
    # None of these well-formed entries should be reported as malformed.
    assert not any(warning.code == "invalid_extinf" for warning in parsed.parse_warnings)


def test_tolerates_whitespace_after_colon(tmp_path):
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            '#EXTINF: -1 tvg-id="a",Spaced Live',
            "http://example.com/a",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert len(parsed.channels) == 1
    assert parsed.channels[0].name == "Spaced Live"


def test_still_warns_on_missing_duration(tmp_path):
    """A genuinely malformed EXTINF (no numeric duration) is still skipped."""
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            "#EXTINF:,No Duration",
            "http://example.com/bad",
            "#EXTINF:-1,Good Channel",
            "http://example.com/good",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert [channel.name for channel in parsed.channels] == ["Good Channel"]
    codes = {warning.code for warning in parsed.parse_warnings}
    assert "invalid_extinf" in codes
    assert "orphan_stream_url" in codes


def test_comma_inside_quoted_attribute_does_not_corrupt_name(tmp_path):
    """A comma inside group-title="News, World" must not bleed into the name."""
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            '#EXTINF:-1 tvg-id="cnn" group-title="News, World",CNN International',
            "http://example.com/cnn",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert len(parsed.channels) == 1
    assert parsed.channels[0].name == "CNN International"
    assert parsed.channels[0].group == "News, World"
    assert parsed.channels[0].epg_id == "cnn"
    assert not any(warning.code == "invalid_extinf" for warning in parsed.parse_warnings)


def test_title_may_contain_commas(tmp_path):
    """Only the first unquoted comma separates attrs from the title."""
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            "#EXTINF:-1 group-title='Sports',ESPN, HD",
            "http://example.com/espn",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert len(parsed.channels) == 1
    assert parsed.channels[0].name == "ESPN, HD"
    assert parsed.channels[0].group == "Sports"


def _write_bytes(tmp_path, payload: bytes):
    playlist_path = tmp_path / "sample.m3u"
    playlist_path.write_bytes(payload)
    return playlist_path


def test_cp1252_playlist_parses_regardless_of_byte_length_parity(tmp_path):
    """BOM-less single-byte text must not be mis-decoded as UTF-16 when even length."""
    # The euro sign (0x80) only decodes correctly as cp1252 (latin-1 gives a control char).
    base = "#EXTM3U\n#EXTINF:-1,Café € TV\nhttp://example.com/a"
    payloads = [text.encode("cp1252") for text in (base, base + "\n")]
    assert {len(payload) % 2 for payload in payloads} == {0, 1}
    for payload in payloads:
        parsed = M3UParser.parse(str(_write_bytes(tmp_path, payload)))
        assert [channel.name for channel in parsed.channels] == ["Café € TV"]


def test_utf16_playlist_with_bom_parses(tmp_path):
    text = "#EXTM3U\n#EXTINF:-1,Café TV\nhttp://example.com/a\n"
    for encoding in ("utf-16", "utf-16-be"):
        payload = text.encode(encoding)
        if encoding == "utf-16-be":
            payload = b"\xfe\xff" + payload
        parsed = M3UParser.parse(str(_write_bytes(tmp_path, payload)))
        assert [channel.name for channel in parsed.channels] == ["Café TV"]


def test_unquoted_attribute_value_ends_at_title_comma(tmp_path):
    playlist_path = _write_playlist(
        tmp_path,
        [
            "#EXTM3U",
            '#EXTINF:-1 group-title="News, World" tvg-id=foo,Name',
            "http://example.com/a",
        ],
    )

    parsed = M3UParser.parse(str(playlist_path))

    assert len(parsed.channels) == 1
    assert parsed.channels[0].epg_id == "foo"
    assert parsed.channels[0].name == "Name"
    assert parsed.channels[0].group == "News, World"


def _parse_text(tmp_path, text: str):
    return M3UParser.parse(_write_bytes(tmp_path, text.encode("utf-8")))


def test_one_bad_byte_does_not_garble_other_lines(tmp_path):
    good = '\ufeff#EXTM3U\r\n#EXTINF:-1 group-title="Türkiye",Şöw Türk\r\nhttp://example.com/a\r\n'
    good += "#EXTINF:-1,Наука\r\nhttp://example.com/b\r\n"
    payload = good.encode("utf-8") + b"#EXTINF:-1,Caf\xe9 \x81\r\nhttp://example.com/c\r\n"

    parsed = M3UParser.parse(_write_bytes(tmp_path, payload))

    assert [channel.name for channel in parsed.channels][:2] == ["Şöw Türk", "Наука"]
    assert parsed.channels[0].group == "Türkiye"
    assert parsed.channels[2].name.startswith("Café")


def test_mostly_invalid_utf8_is_read_as_cp1252(tmp_path):
    # "Ã©" in cp1252 happens to be valid UTF-8; the rest of the file shows it is not UTF-8.
    text = "#EXTM3U\n" + "".join(f"#EXTINF:-1,{name}\n{STREAM}\n" for name in ("Ã©", "Café", "Télé"))

    parsed = M3UParser.parse(_write_bytes(tmp_path, text.encode("cp1252")))

    assert [channel.name for channel in parsed.channels] == ["Ã©", "Café", "Télé"]


def test_unicode_line_separators_stay_inside_the_name(tmp_path):
    parsed = _parse_text(tmp_path, f"#EXTM3U\r#EXTINF:-1,Foo\u2028Bar\x85Baz\r{STREAM}\r")

    assert [channel.name for channel in parsed.channels] == ["Foo\u2028Bar\x85Baz"]
    assert parsed.parse_warnings == []


def test_extgrp_applies_to_its_own_entry_and_yields_to_group_title(tmp_path):
    parsed = _parse_text(
        tmp_path,
        f"#EXTM3U\n#EXTINF:-1,A\n#EXTGRP:News\n{STREAM}\n"
        f'#EXTINF:-1 group-title="Sport",B\n#EXTGRP:News\n{STREAM}\n#EXTINF:-1,C\n{STREAM}\n',
    )

    assert [channel.group for channel in parsed.channels] == ["News", "Sport", "Uncategorized"]


def test_vlc_options_and_url_suffix_become_channel_headers(tmp_path):
    parsed = _parse_text(
        tmp_path,
        "#EXTM3U\n"
        f"#EXTINF:-1,A\n#EXTVLCOPT:http-user-agent=Foo/1.0 (x=y)\n#EXTVLCOPT:http-referrer=http://r/\n{STREAM}\n"
        f"#EXTINF:-1,B\n{STREAM}|User-Agent=Bar%2F2&Referer=http://s/?a=1\n"
        f"#EXTINF:-1,C\n{STREAM}?ids=1|2\n",
    )

    a, b, c = parsed.channels
    assert (a.url, a.http_user_agent, a.http_referrer) == (STREAM, "Foo/1.0 (x=y)", "http://r/")
    assert (b.url, b.http_user_agent, b.http_referrer) == (STREAM, "Bar/2", "http://s/?a=1")
    assert (c.url, c.http_user_agent, c.http_referrer) == (f"{STREAM}?ids=1|2", "", "")


@pytest.mark.parametrize(
    ("extinf", "name"),
    [
        ('tvg-name="TV 24" HD" group-title="G",TV 24 HD', "TV 24 HD"),
        ('tvg-id="a" tvg-name="19" TV" ,TV 19', "TV 19"),
        ("group-title=Kid's tvg-id=x,Kids TV", "Kids TV"),
        ('tvg-id="a" group-title="News,CNN', "CNN"),
    ],
)
def test_unbalanced_quotes_do_not_drop_the_channel(tmp_path, extinf, name):
    parsed = _parse_text(tmp_path, f"#EXTM3U\n#EXTINF:-1 {extinf}\n{STREAM}\n")

    assert [channel.name for channel in parsed.channels] == [name]


def test_relative_urls_resolve_against_the_playlist_directory(tmp_path):
    urls = ["live/1.ts", "../2.ts", "udp://@239.0.0.1:1234", "custom:thing", "/abs/3.ts"]
    parsed = _parse_text(tmp_path, "#EXTM3U\n" + "".join(f"#EXTINF:-1,x\n{url}\n" for url in urls))

    assert [channel.url for channel in parsed.channels] == [
        str(tmp_path / "live" / "1.ts"),
        str(tmp_path.parent / "2.ts"),
        "udp://@239.0.0.1:1234",
        "custom:thing",
        "/abs/3.ts",
    ]


def _url_load(monkeypatch, tmp_path, body: str, served_from: str):
    response = FakeResponse(body.encode())
    response.url = served_from  # type: ignore[attr-defined]
    monkeypatch.setattr("core.services.playlist_service.requests.get", lambda url, **_kwargs: response)
    service = PlaylistService(PlaylistRepository(SQLiteConnection(db_path=tmp_path / "p.sqlite")))
    reference = PlaylistReference(
        name="My Source", path="http://a.example/list.m3u", source_type=PlaylistSourceType.URL
    )
    return service.load_playlist(reference)


def test_url_playlist_resolves_relative_urls_after_redirects(monkeypatch, tmp_path):
    body = "#EXTM3U\n#EXTINF:-1,A\nlive/1.ts\n#EXTINF:-1,B\n/root.ts\n"

    playlist = _url_load(monkeypatch, tmp_path, body, "http://cdn.example/v2/list.m3u")

    assert [channel.url for channel in playlist.channels] == [
        "http://cdn.example/v2/live/1.ts",
        "http://cdn.example/root.ts",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXTINF:9.9,\nseg1.ts\n#EXTINF:9.9,\nseg2.ts\n",
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\n720p.m3u8\n",
    ],
)
def test_hls_source_is_a_single_channel(monkeypatch, tmp_path, body):
    playlist = _url_load(monkeypatch, tmp_path, body, "http://cdn.example/token/list.m3u")

    assert [(channel.name, channel.url) for channel in playlist.channels] == [
        ("My Source", "http://a.example/list.m3u")
    ]
    assert playlist.parse_warnings == []

    local = _parse_text(tmp_path, body)
    assert [(channel.name, channel.url) for channel in local.channels] == [("sample", str(tmp_path / "sample.m3u"))]


def test_leading_blank_lines_and_missing_header(tmp_path):
    assert _parse_text(tmp_path, f"\n\n#EXTM3U\n#EXTINF:-1,A\n{STREAM}\n").parse_warnings == []

    parsed = _parse_text(tmp_path, f"#EXTINF:-1,A\n{STREAM}\n")
    assert [channel.name for channel in parsed.channels] == ["A"]
    assert [warning.code for warning in parsed.parse_warnings] == ["missing_header"]

    with pytest.raises(ParsingError, match="Missing #EXTM3U header"):
        _parse_text(tmp_path, "<html><body>login</body></html>")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ('#EXTM3U url-tvg="http://h/epg.xml.gz" tvg-shift=2', "http://h/epg.xml.gz"),
        ('#EXTM3U x-tvg-url="file:///x.xml, https://h/b.xml,http://h/c.xml"', "https://h/b.xml"),
        ("#EXTM3U", ""),
    ],
)
def test_guide_url_is_read_from_the_header(tmp_path, header, expected):
    assert _parse_text(tmp_path, f"{header}\n#EXTINF:-1,A\n{STREAM}\n").epg_url == expected


def test_orphan_warning_does_not_carry_the_stream_url(tmp_path):
    parsed = _parse_text(tmp_path, f"#EXTM3U\n#EXTINF:-1,A\n{STREAM}\nhttp://h/live/user/S3cret/9.ts\n")

    assert [warning.context for warning in parsed.parse_warnings] == ["line 4"]
