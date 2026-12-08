"""Multi-value fields must be written as native multiple values, not a single
joined string — otherwise Navidrome/Picard read e.g. ARTIST as one artist.

A WAV file is used because the stdlib ``wave`` module can synthesize a valid
one without an external encoder, and mutagen writes the same ID3 frames into
WAV as it does for MP3 (both go through ``populate_id3``).
"""
import wave
from pathlib import Path

from dragontag.app.config import Separators
from dragontag.app.tagging.schema import TrackTags
from dragontag.app.tagging.writers.wav import write


def _make_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 100)


def test_wav_id3_round_trip_writes_multiple_values(tmp_path):
    from mutagen.wave import WAVE

    p = tmp_path / "t.wav"
    _make_wav(p)
    tags = TrackTags(
        title="x",
        artists=["A", "B", "C"],
        album_artist_display="A & B",
        album_artists=["A", "B"],
        genres=["Rock", "Pop"],
    )
    write(p, tags, Separators())

    audio = WAVE(str(p))
    assert audio.tags.getall("TPE1")[0].text == ["A", "B", "C"]   # artist
    assert audio.tags.getall("TPE2")[0].text == ["A", "B"]        # album artist
    assert audio.tags.getall("TCON")[0].text == ["Rock", "Pop"]   # genre
    assert audio.tags.getall("TXXX:ARTISTS")[0].text == ["A", "B", "C"]


def test_wav_embeds_plain_lyrics_ttml_and_native_sylt_timing(tmp_path):
    from mutagen.wave import WAVE
    from dragontag.app.tagging.partial import read_lyrics_bundle

    p = tmp_path / "timed.wav"
    _make_wav(p)
    ttml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:01.400">hello</span> '
        '<span begin="00:00:01.400" end="00:00:02.000">world</span>'
        '</p></div></body></tt>'
    )
    write(
        p,
        TrackTags(lyrics="hello world", lyrics_ttml=ttml),
        Separators(),
    )

    audio = WAVE(str(p))
    assert audio.tags.getall("USLT")[0].text == "hello world"
    assert audio.tags.getall("TXXX:LYRICS_TTML")[0].text == [ttml]
    assert audio.tags.getall("SYLT")[0].text == [("hello", 1000), ("world", 1400)]
    assert read_lyrics_bundle(p) == ("hello world", ttml)


def test_reading_legacy_uslt_and_sylt_preserves_timing_for_full_retag(tmp_path):
    from mutagen.id3 import SYLT, USLT
    from mutagen.wave import WAVE
    from dragontag.app.tagging.lyrics_format import ttml_to_id3_items
    from dragontag.app.tagging.partial import (
        has_ambiguous_sylt_timing,
        read_lyrics_bundle,
    )

    p = tmp_path / "legacy-timed.wav"
    _make_wav(p)
    audio = WAVE(str(p))
    if audio.tags is None:
        audio.add_tags()
    audio.tags.add(USLT(encoding=3, lang="eng", desc="", text="hello world"))
    audio.tags.add(
        SYLT(
            encoding=3,
            lang="eng",
            format=2,
            type=1,
            text=[("hello", 1000), ("world", 1600)],
        )
    )
    audio.save()

    lyrics, ttml = read_lyrics_bundle(p)
    assert lyrics == "hello world"
    assert ttml is not None
    assert has_ambiguous_sylt_timing(p)
    assert ttml_to_id3_items(ttml) == [("hello", 1000), ("world", 1600)]
