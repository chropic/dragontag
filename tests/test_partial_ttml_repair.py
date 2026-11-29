import hashlib
import os
import wave
from pathlib import Path

import pytest

from dragontag.app.tagging import partial
from dragontag.app.tagging.lyrics_format import repair_ttml_paragraph_starts
from dragontag.app.tagging.writers import _atomic


def _make_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 100)


def _make_flac(path: Path) -> None:
    magic = b"fLaC"
    header = bytes([0x80]) + (34).to_bytes(3, "big")
    packed = (44100 << 44) | (1 << 41) | (15 << 36)
    streaminfo = (
        (4096).to_bytes(2, "big") * 2
        + b"\x00" * 6
        + packed.to_bytes(8, "big")
        + b"\x00" * 16
    )
    path.write_bytes(magic + header + streaminfo)


def _broken_ttml(prefix: str = "line") -> str:
    return (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:00.000" end="00:00:01.500">'
        f'<span begin="00:00:01.000" end="00:00:01.500">{prefix} one</span></p>'
        '<p begin="00:00:00.000" end="00:00:03.500">'
        f'<span begin="00:00:03.000" end="00:00:03.500">{prefix} two</span></p>'
        '<p begin="00:00:00.000" end="00:00:05.500">'
        f'<span begin="00:00:05.000" end="00:00:05.500">{prefix} three</span></p>'
        "</div></body></tt>"
    )


def _normal_ttml() -> str:
    return (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">already timed</p>'
        "</div></body></tt>"
    )


@pytest.fixture
def repairable_ttml():
    value = _broken_ttml()
    repaired = repair_ttml_paragraph_starts(value)
    assert repaired != value
    return value, repaired


def test_flac_repairs_only_ttml_values(tmp_path, repairable_ttml):
    from mutagen.flac import FLAC

    first, fixed = repairable_ttml
    second = _broken_ttml("other")
    fixed_second = repair_ttml_paragraph_starts(second)
    assert fixed_second != second

    path = tmp_path / "timed.flac"
    _make_flac(path)
    audio = FLAC(str(path))
    audio["LYRICS_TTML"] = [first, "not TTML", second]
    audio["LYRICS"] = ["plain lyrics", first]
    audio["UNSYNCEDLYRICS"] = [second]
    audio["ITUNESADVISORY"] = ["1"]
    audio.save()

    assert partial.repair_embedded_ttml(path) == 4

    tags = FLAC(str(path))
    assert tags["LYRICS_TTML"] == [fixed, "not TTML", fixed_second]
    assert tags["LYRICS"] == ["plain lyrics", fixed]
    assert tags["UNSYNCEDLYRICS"] == [fixed_second]
    assert tags["ITUNESADVISORY"] == ["1"]


def test_wav_repairs_multiple_id3_payloads_and_preserves_frames(
    tmp_path, repairable_ttml
):
    from mutagen.id3 import APIC, SYLT, TXXX, USLT
    from mutagen.wave import WAVE

    first, fixed = repairable_ttml
    path = tmp_path / "timed.wav"
    _make_wav(path)
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(
        TXXX(encoding=3, desc="lyrics_ttml", text=[first, "plain", first])
    )
    audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[first]))
    audio.tags.add(USLT(encoding=3, lang="eng", desc="legacy", text=first))
    audio.tags.add(USLT(encoding=3, lang="fra", desc="plain", text="plain"))
    audio.tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text=["1"]))
    audio.tags.add(TXXX(encoding=3, desc="OTHER", text=["keep"]))
    audio.tags.add(
        APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=b"cover")
    )
    sylt = SYLT(
        encoding=3, lang="eng", format=2, type=1, text=[("keep", 1000)]
    )
    audio.tags.add(sylt)
    audio.save(str(path), v2_version=4)
    before_mtime = path.stat().st_mtime_ns

    assert partial.repair_embedded_ttml(path) == 4

    result = WAVE(str(path))
    tags = result.tags
    assert tags.version[:2] == (2, 4)
    ttml = tags.getall("TXXX:lyrics_ttml")[0]
    assert ttml.text == [fixed, "plain", fixed]
    assert ttml.desc == "lyrics_ttml"
    assert tags.getall("TXXX:LYRICS_TTML")[0].text == [fixed]
    legacy = tags.getall("USLT:legacy")[0]
    assert (legacy.lang, legacy.desc, legacy.text) == ("eng", "legacy", fixed)
    assert tags.getall("USLT:plain")[0].text == "plain"
    assert tags.getall("TXXX:ITUNESADVISORY")[0].text == ["1"]
    assert tags.getall("TXXX:OTHER")[0].text == ["keep"]
    assert tags.getall("SYLT")[0].text == [("keep", 1000)]
    assert tags.getall("APIC")[0].data == b"cover"
    assert path.stat().st_mtime_ns > before_mtime


def test_mp3_repairs_frames_and_preserves_id3v24(monkeypatch, tmp_path, repairable_ttml):
    from mutagen.id3 import TXXX, USLT

    first, fixed = repairable_ttml
    txxx = TXXX(encoding=3, desc="lyrics_ttml", text=[first, "plain"])
    uslt = USLT(encoding=3, lang="jpn", desc="legacy", text=first)
    other = TXXX(encoding=3, desc="OTHER", text=["keep"])

    class _Tags:
        version = (2, 4, 0)

        def getall(self, frame_id):
            return [f for f in frames if f.FrameID == frame_id]

    class _MP3:
        def __init__(self, _path, *, translate):
            assert not translate
            self.tags = tags

        def save(self, _path, **kwargs):
            saved_versions.append(kwargs["v2_version"])

    frames = [txxx, uslt, other]
    tags = _Tags()
    saved_versions = []
    monkeypatch.setattr("mutagen.mp3.MP3", _MP3)
    path = tmp_path / "fake.mp3"
    path.write_bytes(b"mp3 fixture")

    assert partial.repair_embedded_ttml(path) == 2
    assert txxx.text == [fixed, "plain"]
    assert (uslt.lang, uslt.desc, uslt.text) == ("jpn", "legacy", fixed)
    assert other.text == ["keep"]
    assert saved_versions == [4]


def test_wav_preserves_id3v23(tmp_path, repairable_ttml):
    from mutagen.id3 import RVAD, TDAT, TXXX, TYER
    from mutagen.wave import WAVE

    first, fixed = repairable_ttml
    path = tmp_path / "v23.wav"
    _make_wav(path)
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[first, "keep"]))
    audio.tags.add(TYER(encoding=3, text="2024"))
    audio.tags.add(TDAT(encoding=3, text="2911"))
    audio.tags.add(RVAD(adjustments=[1, -2]))
    audio.save(str(path), v2_version=3, v23_sep=None)

    assert partial.repair_embedded_ttml(path) == 1
    raw_tags = WAVE(str(path), translate=False).tags
    assert raw_tags.version[:2] == (2, 3)
    assert raw_tags.getall("TXXX:LYRICS_TTML")[0].text == [fixed, "keep"]
    assert raw_tags.getall("TYER")[0].text == ["2024"]
    assert raw_tags.getall("TDAT")[0].text == ["2911"]
    assert raw_tags.getall("RVAD")[0].adjustments == [1, -2]
    assert not raw_tags.getall("TDRC")


def test_mp4_repairs_freeforms_and_legacy_lyrics_preserving_metadata(
    monkeypatch, tmp_path, repairable_ttml
):
    from mutagen.mp4 import MP4FreeForm

    first, fixed = repairable_ttml
    dedicated = MP4FreeForm(first.encode(), dataformat=1)
    plain = MP4FreeForm(b"plain", dataformat=2)
    store = {
        "----:com.apple.iTunes:LYRICS_TTML": [dedicated, plain],
        "\xa9lyr": ["plain lyrics", first],
        "rtng": [2],
        "covr": [b"cover"],
    }

    class _MP4:
        def __init__(self, _path):
            self.tags = store

        def save(self):
            pass

    monkeypatch.setattr("mutagen.mp4.MP4", _MP4)
    path = tmp_path / "fake.m4a"
    path.write_bytes(b"mp4 fixture")

    assert partial.repair_embedded_ttml(path) == 2
    result = store["----:com.apple.iTunes:LYRICS_TTML"]
    assert bytes(result[0]) == fixed.encode()
    assert result[0].dataformat == dedicated.dataformat
    assert bytes(result[1]) == b"plain"
    assert result[1].dataformat == plain.dataformat
    assert store["\xa9lyr"] == ["plain lyrics", fixed]
    assert store["rtng"] == [2]
    assert store["covr"] == [b"cover"]


def test_mp4_noop_preserves_hash_and_mtime(monkeypatch, tmp_path):
    store = {"\xa9lyr": ["plain lyrics"]}

    class _MP4:
        def __init__(self, _path):
            self.tags = store

    monkeypatch.setattr("mutagen.mp4.MP4", _MP4)
    path = tmp_path / "untimed.m4a"
    path.write_bytes(b"mp4 fixture")
    before_hash = hashlib.sha256(path.read_bytes()).digest()
    old_mtime = 1_600_000_000_000_000_000
    os.utime(path, ns=(old_mtime, old_mtime))
    monkeypatch.setattr(
        partial,
        "atomic_inplace",
        lambda _path: (_ for _ in ()).throw(AssertionError("must not stage")),
    )

    assert partial.repair_embedded_ttml(path) == 0
    assert hashlib.sha256(path.read_bytes()).digest() == before_hash
    assert path.stat().st_mtime_ns == old_mtime


@pytest.mark.parametrize("suffix", [".wav", ".flac"])
def test_noop_does_not_stage_or_touch_file(monkeypatch, tmp_path, suffix):
    from mutagen.flac import FLAC
    from mutagen.id3 import TXXX
    from mutagen.wave import WAVE

    normal = _normal_ttml()
    if suffix == ".wav":
        path = tmp_path / f"untimed{suffix}"
        _make_wav(path)
        audio = WAVE(str(path))
        audio.add_tags()
        audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[normal]))
        audio.save()
    else:
        path = tmp_path / f"untimed{suffix}"
        _make_flac(path)
        audio = FLAC(str(path))
        audio["LYRICS_TTML"] = [normal]
        audio.save()
    before = hashlib.sha256(path.read_bytes()).digest()
    old_mtime = 1_600_000_000_000_000_000
    os.utime(path, ns=(old_mtime, old_mtime))

    def fail_if_staged(_path):
        raise AssertionError("no-op must not stage a replacement")

    monkeypatch.setattr(partial, "atomic_inplace", fail_if_staged)
    assert partial.repair_embedded_ttml(path) == 0
    assert hashlib.sha256(path.read_bytes()).digest() == before
    assert path.stat().st_mtime_ns == old_mtime


def test_failed_pre_replace_write_keeps_original(tmp_path, repairable_ttml, monkeypatch):
    from mutagen.id3 import TXXX
    from mutagen.wave import WAVE

    first, _fixed = repairable_ttml
    path = tmp_path / "failure.wav"
    _make_wav(path)
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[first]))
    audio.save()
    original = path.read_bytes()
    original_mtime = path.stat().st_mtime_ns

    def fail_replace(_src, _dst):
        raise OSError("simulated pre-replace failure")

    monkeypatch.setattr(_atomic.os, "replace", fail_replace)
    with pytest.raises(OSError, match="pre-replace"):
        partial.repair_embedded_ttml(path)

    assert path.read_bytes() == original
    assert path.stat().st_mtime_ns == original_mtime
    assert not list(tmp_path.glob(".dgtag-*"))


def test_post_replace_error_is_verified_by_readback(tmp_path, repairable_ttml, monkeypatch):
    from mutagen.id3 import TXXX
    from mutagen.wave import WAVE

    first, fixed = repairable_ttml
    path = tmp_path / "post-replace.wav"
    _make_wav(path)
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[first]))
    audio.save()

    def fail_dir_fsync(_path):
        raise OSError("simulated post-replace failure")

    monkeypatch.setattr(_atomic, "_fsync_dir", fail_dir_fsync)
    assert partial.repair_embedded_ttml(path) == 1
    result = WAVE(str(path)).tags.getall("TXXX:LYRICS_TTML")[0]
    assert result.text == [fixed]


def test_unsupported_id3v22_is_skipped_without_staging(
    monkeypatch, tmp_path, repairable_ttml
):
    from mutagen.id3 import TXXX

    first, _fixed = repairable_ttml
    frame = TXXX(encoding=3, desc="LYRICS_TTML", text=[first])

    class _Tags:
        version = (2, 2, 0)

        def getall(self, _frame_id):
            return [frame]

    class _MP3:
        def __init__(self, _path, *, translate):
            self.tags = _Tags()

    monkeypatch.setattr("mutagen.mp3.MP3", _MP3)
    monkeypatch.setattr(
        partial,
        "atomic_inplace",
        lambda _path: (_ for _ in ()).throw(AssertionError("must not stage")),
    )
    path = tmp_path / "v22.mp3"
    path.write_bytes(b"mp3 fixture")

    assert partial.repair_embedded_ttml(path) == 0
