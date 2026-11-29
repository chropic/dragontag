"""Lyrics provider selection and timing conversion stay conservative/offline."""
from dragontag.app.config import UserSettings
from dragontag.app.db import session
from dragontag.app.ingest import pipeline
from dragontag.app.ingest.pipeline import _preserve_embedded_lyrics, _should_fetch_lyrics
from dragontag.app.models import Job, JobStatus
from dragontag.app.tagging import lyrics_fetcher
from dragontag.app.tagging.lyrics_fetcher import _hit_matches, _parse
from dragontag.app.tagging.lyrics_format import (
    timed_lines_to_ttml,
    ttml_to_id3_items,
    ttml_to_line_ttml,
    ttml_to_plain_text,
    ttml_timing_level,
)
from dragontag.app.tagging.schema import TrackTags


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
            "start": 1200,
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
    assert 'begin="00:00:01.200"' in ttml
    assert 'end="00:00:01.750">Hello,</span>' in ttml
    assert "&amp;" in ttml
    assert ttml_to_plain_text(ttml) == "Hello, & world!"
    assert ttml_to_id3_items(ttml) == [("Hello,", 1200), ("&", 1700), ("world!", 1750)]
    assert ttml_timing_level(ttml) == "word"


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
