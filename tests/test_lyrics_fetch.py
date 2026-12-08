"""Lyrics provider selection and timing conversion stay conservative/offline."""
import xml.etree.ElementTree as ET

import pytest

from dragontag.app.config import UserSettings
from dragontag.app.db import session
from dragontag.app.ingest import pipeline
from dragontag.app.ingest.pipeline import _preserve_embedded_lyrics, _should_fetch_lyrics
from dragontag.app.models import Job, JobStatus
from dragontag.app.tagging import lyrics_fetcher
from dragontag.app.tagging.lyrics_fetcher import _hit_matches, _parse
from dragontag.app.tagging.lyrics_format import (
    repair_ttml_paragraph_starts,
    timed_items_to_ttml,
    timed_lines_to_ttml,
    ttml_to_id3_items,
    ttml_to_line_ttml,
    ttml_to_plain_text,
    ttml_timing_level,
)
from dragontag.app.tagging.schema import TrackTags

_TTML_NS = "http://www.w3.org/ns/ttml"


def _clock(ms):
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _synthetic_word_ttml(
    *,
    strong=3,
    other_word=0,
    line_only=0,
    earliest=2_000,
    paragraph_end=None,
    prefix="",
    repaired=False,
    broad_before_bogus=False,
):
    q = prefix
    paragraphs = []
    for index in range(strong + other_word):
        is_strong = index < strong
        is_broad = broad_before_bogus and index == strong
        line_earliest = 5 if is_broad else earliest
        latest_end = line_earliest + 2_000
        line_end = latest_end if paragraph_end is None else paragraph_end
        paragraph_start = 9 if is_strong or is_broad else 10
        if repaired and is_strong:
            paragraph_start = earliest
        elif repaired and is_broad:
            paragraph_start = line_earliest
        paragraphs.append(
            f'<{q}p x:keep="a&amp;b" begin = \'{_clock(paragraph_start)}\' '
            f'end="{_clock(line_end)}">'
            f'<{q}span begin="{_clock(line_earliest)}" '
            f'end="{_clock(line_earliest + 500)}">alpha</{q}span>'
            f'&amp; &#x200B; '
            f'<{q}span begin="{_clock(line_earliest + 1_000)}" '
            f'end="{_clock(latest_end)}">omega</{q}span>'
            f'</{q}p>'
        )
    paragraphs.extend(
        f'<{q}p begin="00:00:10.000" end="00:00:11.000">line {index}</{q}p>'
        for index in range(line_only)
    )
    namespace = (
        f'xmlns:{prefix[:-1]}="{_TTML_NS}" '
        if prefix
        else f'xmlns="{_TTML_NS}" '
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<{q}tt {namespace}xmlns:x="urn:keep" xml:lang="und">'
        '<head><!-- preserve café and comments --></head>'
        f'<{q}body><{q}div x:space="preserve">'
        + "\n".join(paragraphs)
        + f'</{q}div></{q}body></{q}tt>'
    )


def test_enhanced_lrc_is_preserved_verbatim():
    lyrics = "[00:18.85]<00:18.85>Tryna <00:19.31>put<00:19.51>"

    assert _parse({"syncedLyrics": lyrics}) == lyrics


def test_exact_match_accepted():
    assert lyrics_fetcher._hit_matches(
        {"trackName": "Song", "artistName": "Artist"}, "Artist", "Song"
    )


def test_match_is_case_and_whitespace_insensitive():
    assert lyrics_fetcher._hit_matches(
        {"trackName": "  song ", "artistName": "ARTIST"}, "artist", "Song"
    )


def test_wrong_track_rejected():
    assert not lyrics_fetcher._hit_matches(
        {"trackName": "Other", "artistName": "Artist"}, "Artist", "Song"
    )


def test_wrong_artist_rejected():
    assert not lyrics_fetcher._hit_matches(
        {"trackName": "Song", "artistName": "Nope"}, "Artist", "Song"
    )


def test_missing_fields_rejected():
    assert not lyrics_fetcher._hit_matches({}, "Artist", "Song")


def test_word_timing_becomes_ttml_without_losing_milliseconds_or_punctuation():
    ttml = timed_lines_to_ttml(
        [{
            "text": "Hello, & world!",
            "start": 1100,
            "end": 2500,
            "words": [
                {"text": "Hello,", "start": 1200, "end": 1750},
                {"text": "&", "start": 1700, "end": 1750},
                {"text": "world!", "start": 1750, "end": 2500},
            ],
        }],
        word_timing=True,
    )
    assert ttml is not None
    paragraph = ET.fromstring(ttml).find(f".//{{{_TTML_NS}}}p")
    assert paragraph is not None
    spans = paragraph.findall(f"{{{_TTML_NS}}}span")
    assert paragraph.attrib == {"begin": "00:00:01.100", "end": "00:00:02.500"}
    assert [span.attrib for span in spans] == [
        {"begin": "00:00:01.200", "end": "00:00:01.750"},
        {"begin": "00:00:01.700", "end": "00:00:01.750"},
        {"begin": "00:00:01.750", "end": "00:00:02.500"},
    ]
    assert "&amp;" in ttml
    assert ttml_to_plain_text(ttml) == "Hello, & world!"
    assert ttml_to_id3_items(ttml) == [("Hello,", 1200), ("&", 1700), ("world!", 1750)]
    assert ttml_timing_level(ttml) == "word"


def test_alignment_failure_after_one_token_keeps_line_timestamp_and_plain_fallback():
    ttml = timed_lines_to_ttml(
        [{
            "text": "known token",
            "start": 12_345,
            "end": 14_000,
            "words": [
                {"text": "known", "start": 12_345, "end": 13_000},
                {"text": "missing", "start": 13_000, "end": 14_000},
            ],
        }],
        word_timing=True,
    )
    assert ttml is not None
    paragraph = ET.fromstring(ttml).find(f".//{{{_TTML_NS}}}p")
    assert paragraph is not None
    assert paragraph.attrib == {"begin": "00:00:12.345", "end": "00:00:14.000"}
    assert not paragraph.findall(f"{{{_TTML_NS}}}span")
    assert "".join(paragraph.itertext()) == "known token"


def test_timed_items_to_ttml_still_uses_each_provider_timestamp():
    ttml = timed_items_to_ttml([("first", 1_234), ("second", 2_345)])
    assert ttml is not None
    paragraphs = ET.fromstring(ttml).findall(f".//{{{_TTML_NS}}}p")
    assert [paragraph.attrib["begin"] for paragraph in paragraphs] == [
        "00:00:01.234",
        "00:00:02.345",
    ]


def test_repair_edits_only_strong_word_paragraph_begins_and_preserves_xml():
    source = _synthetic_word_ttml(strong=3, line_only=8, prefix="t:")
    expected = _synthetic_word_ttml(
        strong=3, line_only=8, prefix="t:", repaired=True
    )

    repaired = repair_ttml_paragraph_starts(source)

    assert repaired == expected
    assert repair_ttml_paragraph_starts(repaired) == repaired
    root = ET.fromstring(repaired)
    paragraphs = root.findall(f".//{{{_TTML_NS}}}p")
    word_paragraphs = paragraphs[:3]
    assert [paragraph.attrib["begin"] for paragraph in word_paragraphs] == [
        "00:00:02.000",
    ] * 3
    assert [span.attrib["begin"] for span in word_paragraphs[0]] == [
        "00:00:02.000",
        "00:00:03.000",
    ]
    assert [paragraph.attrib["begin"] for paragraph in paragraphs[3:]] == [
        "00:00:10.000",
    ] * 8


def test_repair_handles_zero_start_long_span_and_line_only_paragraph():
    source = _synthetic_word_ttml(strong=3, line_only=1)
    first_line = (
        '<p begin="00:00:00.005" end="00:00:12.000">'
        '<span begin="00:00:00.000" end="00:00:10.000">long</span> '
        '<span begin="00:00:11.000" end="00:00:12.000">end</span>'
        '</p>'
    )
    repaired_first_line = first_line.replace(
        'begin="00:00:00.005"',
        'begin="00:00:00.000"',
        1,
    )
    source = source.replace(
        '<div x:space="preserve">',
        '<div x:space="preserve">' + first_line,
        1,
    )
    expected = _synthetic_word_ttml(strong=3, line_only=1, repaired=True).replace(
        '<div x:space="preserve">',
        '<div x:space="preserve">' + repaired_first_line,
        1,
    )

    repaired = repair_ttml_paragraph_starts(source)

    assert repaired == expected
    before = ET.fromstring(source).findall(f".//{{{_TTML_NS}}}p")
    after = ET.fromstring(repaired).findall(f".//{{{_TTML_NS}}}p")
    assert before[0][0].attrib["begin"] == "00:00:00.000"
    assert before[0][0].attrib["end"] == after[0][0].attrib["end"] == "00:00:10.000"
    assert before[0].attrib["end"] == after[0].attrib["end"] == "00:00:12.000"
    assert [span.attrib for p in before for span in p] == [
        span.attrib for p in after for span in p
    ]
    assert not after[-1].findall(f"{{{_TTML_NS}}}span")


def test_repair_also_updates_broad_match_with_earlier_span_start():
    source = _synthetic_word_ttml(
        strong=3, other_word=1, broad_before_bogus=True
    )
    expected = _synthetic_word_ttml(
        strong=3,
        other_word=1,
        broad_before_bogus=True,
        repaired=True,
    )

    repaired = repair_ttml_paragraph_starts(source)

    assert repaired == expected
    before = ET.fromstring(source).findall(f".//{{{_TTML_NS}}}p")
    after = ET.fromstring(repaired).findall(f".//{{{_TTML_NS}}}p")
    assert [p.attrib["begin"] for p in after] == [
        "00:00:02.000",
        "00:00:02.000",
        "00:00:02.000",
        "00:00:00.005",
    ]
    assert [span.attrib for p in before for span in p] == [
        span.attrib for p in after for span in p
    ]
    assert before[3].attrib["begin"] == "00:00:00.009"
    assert before[3][0].attrib["begin"] == "00:00:00.005"
    assert after[3].attrib["begin"] == "00:00:00.005"
    assert after[3][0].attrib["begin"] == "00:00:00.005"


def test_repair_handles_syllables_entities_overlap_and_later_single_span():
    source = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<tt xmlns="{_TTML_NS}"><head><!-- keep --></head><body><div>'
        '<p begin="00:00:00.009" end="00:00:05.010">  '
        '<span begin="00:00:02.000" end="00:00:02.500">sy</span>'
        '<span begin="00:00:02.500" end="00:00:03.000">lla</span>'
        '&amp;&#x200B;'
        '<span begin="00:00:03.000" end="00:00:05.010">ble!</span>'
        '</p>'
        '<p begin="00:00:00.004" end="00:00:07.000">'
        '<span begin="00:00:05.000" end="00:00:06.000">over</span>'
        '<span begin="00:00:06.000" end="00:00:07.000">lap</span>'
        '</p>'
        '<p begin="00:00:00.006" end="00:00:10.000">'
        '<span begin="00:00:08.000" end="00:00:09.000">alpha</span> '
        '<span begin="00:00:09.000" end="00:00:10.000">omega</span>'
        '</p>'
        '<p begin="00:00:00.001" end="00:00:03.000">'
        '<span begin="00:00:00.000" end="00:00:00.500">a</span>'
        '<span begin="00:00:02.000" end="00:00:03.000">b</span>'
        '</p>'
        '<p begin="00:00:00.000" end="00:00:04.000">'
        '<span begin="00:00:03.000" end="00:00:04.000">single</span>'
        '</p>'
        '</div></body></tt>'
    )
    expected = source
    for old, new, end in (
        ("00:00:00.009", "00:00:02.000", "00:00:05.010"),
        ("00:00:00.004", "00:00:05.000", "00:00:07.000"),
        ("00:00:00.006", "00:00:08.000", "00:00:10.000"),
        ("00:00:00.001", "00:00:00.000", "00:00:03.000"),
        ("00:00:00.000", "00:00:03.000", "00:00:04.000"),
    ):
        expected = expected.replace(
            f'<p begin="{old}" end="{end}">',
            f'<p begin="{new}" end="{end}">',
            1,
        )

    repaired = repair_ttml_paragraph_starts(source)

    assert repaired == expected
    before = ET.fromstring(source).findall(f".//{{{_TTML_NS}}}p")
    after = ET.fromstring(repaired).findall(f".//{{{_TTML_NS}}}p")
    assert [p.attrib["begin"] for p in after] == [
        "00:00:02.000",
        "00:00:05.000",
        "00:00:08.000",
        "00:00:00.000",
        "00:00:03.000",
    ]
    assert [span.attrib for p in before for span in p] == [
        span.attrib for p in after for span in p
    ]
    assert before[3].attrib["begin"] == "00:00:00.001"
    assert before[3][0].attrib["begin"] == "00:00:00.000"
    assert before[4].attrib["begin"] == "00:00:00.000"
    assert before[0][0].attrib["end"] == "00:00:02.500"
    assert before[0][1].attrib["begin"] == "00:00:02.500"
    assert before[0][-1].attrib["end"] == "00:00:05.010"
    assert before[1][0].attrib["begin"] == "00:00:05.000"
    assert after[3].attrib["begin"] == "00:00:00.000"
    assert after[4].attrib["begin"] == "00:00:03.000"


def test_repair_requires_three_strong_matches_and_a_strict_majority():
    singleton = _synthetic_word_ttml(strong=1)
    tied = _synthetic_word_ttml(strong=3, other_word=3)
    assert repair_ttml_paragraph_starts(singleton) == singleton
    assert repair_ttml_paragraph_starts(tied) == tied


def test_repair_rejects_unsafe_or_ambiguous_ttml_without_changing_it():
    source = _synthetic_word_ttml(line_only=1)
    unsafe = [
        source[:-6],
        source.replace("<tt ", "<!DOCTYPE tt><tt ", 1),
        source.replace('begin="00:00:02.000"', 'begin="2s"', 1),
        source.replace("<div ", '<div begin="00:00:00.000" ', 1),
        source.replace("<div ", '<div timeContainer="seq" ', 1),
        source.replace(
            "</div></body>",
            '<div><p begin="00:00:00.000" end="00:00:02.000">'
            '<span begin="00:00:01.000" end="00:00:02.000">nested</span>'
            "</p></div></div></body>",
            1,
        ),
        source.replace(
            '<p begin="00:00:10.000" end="00:00:11.000">line 0</p>',
            "<p>line 0</p>",
            1,
        ),
        source.replace(
            '<span begin="00:00:02.000" end="00:00:02.500">alpha</span>',
            '<span begin="00:00:02.000" end="00:00:02.500">'
            '<span begin="00:00:02.000" end="00:00:02.500">alpha</span></span>',
            1,
        ),
        _synthetic_word_ttml(earliest=1_000),
        _synthetic_word_ttml(paragraph_end=4_001),
    ]
    for index, item in enumerate(unsafe):
        assert repair_ttml_paragraph_starts(item) == item, f"unsafe case {index}"


def test_fast_primary_word_timing_does_not_request_full_provider_set(monkeypatch):
    cfg = UserSettings()
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    calls = []

    def fake_request(url, params):
        calls.append(params)
        return {
            "videoId": None,
            "primary": {
                "provider": "apple_music_liriqo",
                "syncLevel": "word",
                "title": "Song",
                "artist": "Artist",
                "plain": "Hello world",
                "timed": [{
                    "text": "Hello world",
                    "start": 100,
                    "end": 1000,
                    "words": [
                        {"text": "Hello", "start": 100, "end": 500},
                        {"text": "world", "start": 500, "end": 1000},
                    ],
                }],
            },
        }

    monkeypatch.setattr(lyrics_fetcher, "_request_json", fake_request)
    result = lyrics_fetcher.fetch_result("Artist", "Song")

    assert result is not None
    assert result.provider == "apple_music_liriqo"
    assert result.sync_level == "word"
    assert ttml_timing_level(result.ttml) == "word"
    assert len(calls) == 1
    assert "full" not in calls[0]


def test_primary_plain_result_does_not_block_enabled_timed_fallback(monkeypatch):
    cfg = UserSettings(lyrics_fallback_providers=["kuwo"])
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    calls = []

    def fake_request(url, params):
        calls.append(params)
        if params.get("full"):
            return {
                "tracks": [{
                    "provider": "kuwo",
                    "title": "Song",
                    "artist": "Artist",
                    "syncLevel": "word",
                    "plain": "Timed lyrics",
                    "timed": [{
                        "text": "Timed lyrics",
                        "start": 0,
                        "end": 1000,
                        "words": [{"text": "Timed", "start": 0, "end": 500}],
                    }],
                }],
            }
        return {
            "primary": {
                "provider": "apple_music_liriqo",
                "title": "Song",
                "artist": "Artist",
                "syncLevel": "plain",
                "plain": "Plain lyrics",
            },
        }

    monkeypatch.setattr(lyrics_fetcher, "_request_json", fake_request)
    result = lyrics_fetcher.fetch_result("Artist", "Song")

    assert result is not None
    assert result.provider == "kuwo"
    assert result.sync_level == "word"
    assert len(calls) == 2
    assert calls[1]["full"] == 1


def test_native_only_lookup_skips_lower_tiers_and_keeps_searching(monkeypatch):
    cfg = UserSettings(lyrics_fallback_providers=["lrclib", "kuwo"])
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    calls = []

    def fake_request(_url, params):
        calls.append(params)
        if params.get("full"):
            return {
                "tracks": [
                    {
                        "provider": "lrclib",
                        "title": "Song",
                        "artist": "Artist",
                        "syncLevel": "line",
                        "plain": "Hello world",
                        "timed": [{"text": "Hello world", "start": 0, "end": 1000}],
                    },
                    {
                        "provider": "kuwo",
                        "title": "Song",
                        "artist": "Artist",
                        "syncLevel": "word",
                        "plain": "Hello world",
                        "timed": [{
                            "text": "Hello world",
                            "start": 0,
                            "end": 1000,
                            "words": [
                                {"text": "Hello", "start": 0, "end": 500},
                                {"text": "world", "start": 500, "end": 1000},
                            ],
                        }],
                    },
                ],
            }
        return {
            "primary": {
                "provider": "apple_music_liriqo",
                "title": "Song",
                "artist": "Artist",
                "syncLevel": "plain",
                "plain": "Hello world",
            },
        }

    monkeypatch.setattr(lyrics_fetcher, "_request_json", fake_request)
    monkeypatch.setattr(
        lyrics_fetcher,
        "_fetch_lrclib",
        lambda *_args: pytest.fail("native-only lookup must not use LRCLIB text fallback"),
    )

    result = lyrics_fetcher.fetch_result("Artist", "Song", native_only=True)

    assert result is not None
    assert result.provider == "kuwo"
    assert result.sync_level == "word"
    assert ttml_timing_level(result.ttml) == "word"
    assert len(calls) == 2


def test_native_only_lookup_rejects_invalid_structured_timing():
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "kuwo",
            "syncLevel": "word",
            "plain": "Hello",
            "timed": [{
                "text": "Hello",
                "start": 0,
                "end": 1000,
                "words": [{"text": "Hello", "start": 500, "end": 400}],
            }],
        },
        UserSettings(),
        native_only=True,
    )

    assert result is None


def test_native_only_lookup_rejects_single_span_raw_ttml_as_ambiguous():
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "apple_music_liriqo",
            "plain": "A whole line",
            "ttml": (
                '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
                '<p begin="00:00:01.000" end="00:00:02.000">'
                '<span begin="00:00:01.000" end="00:00:02.000">'
                'A whole line</span></p></div></body></tt>'
            ),
        },
        UserSettings(),
        native_only=True,
    )

    assert result is None


def test_native_only_lookup_rejects_wrong_match_and_provider_errors(monkeypatch):
    cfg = UserSettings(lyrics_fallback_providers=["kuwo"])
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    wrong_match = {
        "provider": "kuwo",
        "title": "Different song",
        "artist": "Artist",
        "syncLevel": "word",
        "plain": "Wrong words",
        "timed": [{
            "text": "Wrong words",
            "start": 0,
            "end": 1000,
            "words": [{"text": "Wrong", "start": 0, "end": 400}],
        }],
    }
    responses = iter([
        {"primary": wrong_match},
        {"tracks": [wrong_match]},
    ])
    monkeypatch.setattr(lyrics_fetcher, "_request_json", lambda *_args: next(responses))
    monkeypatch.setattr(
        lyrics_fetcher,
        "_fetch_lrclib",
        lambda *_args: pytest.fail("native-only lookup must not use LRCLIB fallback"),
    )
    assert lyrics_fetcher.fetch_result("Artist", "Song", native_only=True) is None

    monkeypatch.setattr(
        lyrics_fetcher,
        "_request_json",
        lambda *_args: (_ for _ in ()).throw(OSError("provider unavailable")),
    )
    assert lyrics_fetcher.fetch_result("Artist", "Song", native_only=True) is None


def test_character_level_timing_is_kept_as_native_spans():
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "apple_music_liriqo",
            "syncLevel": "character",
            "plain": "go",
            "timed": [{
                "text": "go",
                "start": 100,
                "end": 700,
                "words": [
                    {"text": "g", "start": 100, "end": 400},
                    {"text": "o", "start": 400, "end": 700},
                ],
            }],
        },
        UserSettings(),
    )
    assert result is not None
    assert result.sync_level == "character"
    assert ttml_timing_level(result.ttml) == "word"
    assert ttml_to_id3_items(result.ttml) == [("g", 100), ("o", 400)]


def test_raw_ttml_word_timing_is_accepted_and_used_as_plain_source():
    cfg = UserSettings(
        lyrics_fetch_native=True,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=False,
    )
    upstream = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:01.500">Hello</span> '
        '<span begin="00:00:01.500" end="00:00:02.000">world</span>'
        '</p></div></body></tt>'
    )
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "apple_music_liriqo",
            "ttml": upstream,
        },
        cfg,
    )
    assert result is not None
    assert result.text == "Hello world"
    assert result.ttml == upstream
    assert result.sync_level == "word"
    assert repair_ttml_paragraph_starts(upstream) == upstream


def test_candidate_ttml_is_repaired_before_timing_classification(monkeypatch):
    source = _synthetic_word_ttml()
    cfg = UserSettings(
        lyrics_fetch_native=True,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=False,
    )
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    monkeypatch.setattr(
        lyrics_fetcher,
        "_request_json",
        lambda _url, _params: {
            "primary": {
                "provider": "apple_music_liriqo",
                "title": "Song",
                "artist": "Artist",
                "ttml": source,
            },
        },
    )
    result = lyrics_fetcher.fetch_result("Artist", "Song")

    assert result is not None
    assert result.sync_level == "word"
    assert result.text == "alpha& \u200b omega\n" * 2 + "alpha& \u200b omega"
    paragraphs = ET.fromstring(result.ttml).findall(f".//{{{_TTML_NS}}}p")
    assert [paragraph.attrib["begin"] for paragraph in paragraphs] == [
        "00:00:02.000",
    ] * 3


def test_fetched_raw_ttml_is_repaired_before_timing_classification(monkeypatch):
    from types import SimpleNamespace

    cfg = UserSettings(
        lyrics_fetch_native=True,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=False,
    )
    source = _synthetic_word_ttml()
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    monkeypatch.setattr(
        lyrics_fetcher,
        "_request_json",
        lambda _url, _params: {
            "videoId": "video-id",
            "primary": {
                "provider": "apple_music_liriqo",
                "title": "Song",
                "artist": "Artist",
            },
        },
    )
    calls = []

    def fake_fetch_bytes(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200), source.encode("utf-8")

    monkeypatch.setattr("dragontag.app.net.fetch_bytes", fake_fetch_bytes)
    result = lyrics_fetcher.fetch_result("Artist", "Song")

    assert result is not None
    assert result.sync_level == "word"
    assert result.text == "alpha& \u200b omega\n" * 2 + "alpha& \u200b omega"
    assert len(calls) == 1
    assert calls[0][1]["params"] == {"v": "video-id"}
    paragraphs = ET.fromstring(result.ttml).findall(f".//{{{_TTML_NS}}}p")
    assert [paragraph.attrib["begin"] for paragraph in paragraphs] == [
        "00:00:02.000",
    ] * 3


def test_valid_upstream_ttml_is_unchanged_in_both_fetch_paths(monkeypatch):
    from types import SimpleNamespace

    cfg = UserSettings(
        lyrics_fetch_native=True,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=False,
    )
    upstream = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:01.500">Hello</span> '
        '<span begin="00:00:01.500" end="00:00:02.000">world</span>'
        '</p></div></body></tt>'
    )
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)

    for source_kind in ("candidate", "raw"):
        candidate = {
            "provider": "apple_music_liriqo",
            "title": "Song",
            "artist": "Artist",
        }
        response = {"videoId": "video-id", "primary": candidate}
        if source_kind == "candidate":
            candidate["ttml"] = upstream
        monkeypatch.setattr(
            lyrics_fetcher, "_request_json", lambda _url, _params: response
        )
        if source_kind == "raw":
            monkeypatch.setattr(
                "dragontag.app.net.fetch_bytes",
                lambda _url, **_kwargs: (
                    SimpleNamespace(status_code=200),
                    upstream.encode("utf-8"),
                ),
            )

        result = lyrics_fetcher.fetch_result("Artist", "Song")

        assert result is not None
        assert result.sync_level == "word"
        assert result.ttml == upstream


def test_native_ttml_can_downgrade_to_line_sync_when_native_tier_is_off():
    upstream = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:01.500">Hello</span> '
        '<span begin="00:00:01.500" end="00:00:02.000">world</span>'
        '</p></div></body></tt>'
    )
    line_ttml = ttml_to_line_ttml(upstream)
    assert line_ttml is not None
    assert ttml_timing_level(line_ttml) == "line"
    assert "<span " not in line_ttml

    result = lyrics_fetcher._candidate_result(
        {"provider": "apple_music_liriqo", "ttml": upstream},
        UserSettings(
            lyrics_fetch_native=False,
            lyrics_fetch_synced=True,
            lyrics_fetch_unsynced=False,
        ),
    )
    assert result is not None
    assert result.text == "Hello world"
    assert result.sync_level == "line"
    assert ttml_timing_level(result.ttml) == "line"


def test_liriqo_lrc_candidate_is_used_for_line_sync():
    cfg = UserSettings(
        lyrics_fetch_native=False,
        lyrics_fetch_synced=True,
        lyrics_fetch_unsynced=False,
    )
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "lrclib",
            "syncedLyrics": (
                "[ar:Artist]\n[ti:Song]\n"
                "[00:01.00]First line\n[00:03.50]Second line"
            ),
        },
        cfg,
    )
    assert result is not None
    assert result.text == "First line\nSecond line"
    assert result.sync_level == "line"
    assert ttml_timing_level(result.ttml) == "line"


def test_line_timing_can_be_accepted_without_word_spans():
    cfg = UserSettings(lyrics_fetch_native=False, lyrics_fetch_synced=True)
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "lrclib",
            "syncLevel": "line",
            "plain": "A line",
            "timed": [{"text": "A line", "start": 500, "end": 1500}],
        },
        cfg,
    )
    assert result is not None
    assert result.sync_level == "line"
    assert result.ttml is not None
    assert "<span " not in result.ttml


def test_plain_tier_is_independent_of_sync_tiers():
    cfg = UserSettings(
        lyrics_fetch_native=False,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=True,
    )
    result = lyrics_fetcher._candidate_result(
        {
            "provider": "apple_music_liriqo",
            "syncLevel": "line",
            "plain": "Just text",
            "timed": [{"text": "Just text", "start": 0, "end": 1000}],
        },
        cfg,
    )
    assert result is not None
    assert result.text == "Just text"
    assert result.ttml is None
    assert result.sync_level == "plain"


def test_disabling_every_tier_skips_network_lookup(monkeypatch):
    cfg = UserSettings(
        lyrics_fetch_native=False,
        lyrics_fetch_synced=False,
        lyrics_fetch_unsynced=False,
    )
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)

    def fail_request(*args, **kwargs):
        raise AssertionError("unexpected request")

    monkeypatch.setattr(lyrics_fetcher, "_request_json", fail_request)
    assert lyrics_fetcher.fetch_result("Artist", "Song") is None


def test_fallback_provider_order_is_respected(monkeypatch):
    cfg = UserSettings(
        lyrics_fallback_providers=["lrclib", "kuwo"],
        lyrics_fetch_unsynced=False,
    )
    monkeypatch.setattr(lyrics_fetcher, "settings", lambda: cfg)
    calls = []

    def fake_request(url, params):
        calls.append(params)
        if params.get("full"):
            return {
                "metadata": {"title": "Song", "artist": "Artist", "duration": 120},
                "tracks": [
                    {
                        "provider": "kuwo", "title": "Song", "artist": "Artist",
                        "duration": 120, "syncLevel": "word", "plain": "word",
                        "timed": [{
                            "text": "word", "start": 0, "end": 900,
                            "words": [{"text": "word", "start": 0, "end": 900}],
                        }],
                    },
                    {
                        "provider": "lrclib", "title": "Song", "artist": "Artist",
                        "duration": 120, "syncLevel": "line", "plain": "line",
                        "timed": [{"text": "line", "start": 0, "end": 900}],
                    },
                ],
            }
        return {
            "metadata": {"title": "Song", "artist": "Artist", "duration": 120},
            "primary": {
                "provider": "apple_music_liriqo", "title": "Song", "artist": "Artist",
                "syncLevel": "plain", "plain": "unacceptable",
            },
        }

    monkeypatch.setattr(lyrics_fetcher, "_request_json", fake_request)
    result = lyrics_fetcher.fetch_result("Artist", "Song", duration=120)
    assert result is not None
    assert result.provider == "lrclib"
    assert result.sync_level == "line"
    assert len(calls) == 2
    assert calls[1]["full"] == 1


def test_skip_existing_avoids_fetch_and_preserves_readable_and_timed_lyrics():
    assert not _should_fetch_lyrics(
        enabled=True, skip_existing=True, has_existing=True
    )
    assert _should_fetch_lyrics(
        enabled=True, skip_existing=False, has_existing=True
    )
    tags = TrackTags(
        lyrics="new text",
        lyrics_ttml="<tt>new timing</tt>",
    )
    replaced = _preserve_embedded_lyrics(
        tags,
        {"has_lyrics": True, "advisory": 0},
        "original text",
        "<tt>original timing</tt>",
        skip_existing=True,
        lyrics_replaced=True,
    )
    assert not replaced
    assert tags.lyrics == "original text"
    assert tags.lyrics_ttml == "<tt>original timing</tt>"
    assert tags.advisory == 0


def test_concurrent_existing_lyrics_restore_their_advisory_too():
    tags = TrackTags(
        lyrics="new text",
        lyrics_ttml="<tt>new timing</tt>",
        advisory=0,
    )
    replaced = _preserve_embedded_lyrics(
        tags,
        {"has_lyrics": True, "advisory": 1},
        "concurrent text",
        "<tt>concurrent timing</tt>",
        skip_existing=True,
        lyrics_replaced=True,
        advisory_replaced=True,
    )
    assert not replaced
    assert tags.lyrics == "concurrent text"
    assert tags.lyrics_ttml == "<tt>concurrent timing</tt>"
    assert tags.advisory == 1


def test_no_result_still_carries_existing_lyrics_and_advisory():
    tags = TrackTags()
    _preserve_embedded_lyrics(
        tags,
        {"advisory": 1},
        "existing text",
        "<tt>existing timing</tt>",
        skip_existing=False,
        lyrics_replaced=False,
    )
    assert tags.lyrics == "existing text"
    assert tags.lyrics_ttml == "<tt>existing timing</tt>"
    assert tags.advisory == 1


def test_final_locked_read_failure_keeps_previously_read_lyrics(tmp_path, monkeypatch):
    from dragontag.app.tagging import partial

    source = tmp_path / "known-lyrics.wav"
    source.write_bytes(b"not opened by patched writer")
    with session() as s:
        job = Job(
            source_path=str(source),
            original_name=source.name,
            status=JobStatus.needs_review,
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    cfg = UserSettings(lyrics_enabled=True, lyrics_skip_existing=True)
    monkeypatch.setattr(pipeline, "settings", lambda: cfg)
    monkeypatch.setattr(
        pipeline.existing_tags,
        "read",
        lambda path: {"duration": 20, "has_lyrics": True, "advisory": 1},
    )
    read_count = 0

    def read_bundle(path):
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            raise OSError("transient final read failure")
        return "known lyrics", "<tt>known timing</tt>"

    monkeypatch.setattr(partial, "read_lyrics_bundle", read_bundle)
    monkeypatch.setattr(pipeline.snapshot, "capture", lambda path: {})
    written = {}

    def fail_after_capture(path, tags):
        written["tags"] = tags
        raise OSError("stop after observing outgoing tags")

    monkeypatch.setattr(pipeline, "write_tags", fail_after_capture)
    tags = TrackTags(title="Song", artist_display="Artist")
    with session() as s:
        job = s.get(Job, job_id)
        pipeline._commit_tag_path(s, job, source, tags, score=0.9)

    assert written["tags"].lyrics == "known lyrics"
    assert written["tags"].lyrics_ttml == "<tt>known timing</tt>"
    assert written["tags"].advisory == 1
