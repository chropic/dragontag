"""Per-track edit menu: manual tag edit, protect-from-overwrite toggle,
MB/AcoustID apply-match, and single-track LRCLIB lyrics fetch."""
import types
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from dragontag.app.config import settings, store
from dragontag.app.db import session
from dragontag.app.identify import musicbrainz as mbq
from dragontag.app.main import _existing_albums, app, require_auth
from dragontag.app.models import LibraryFolder, Track


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


@pytest.fixture()
def track(tmp_path):
    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="test")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
    p = tmp_path / "song.flac"
    p.write_bytes(b"\x00audio")
    with session() as s:
        t = Track(
            library_folder_id=fid, path=str(p),
            title="Old Title", artist="Old Artist", album="Old Album",
        )
        s.add(t)
        s.commit()
        s.refresh(t)
        tid = t.id
    yield tid, p
    with session() as s:
        row = s.get(Track, tid)
        if row:
            s.delete(row)
        folder_row = s.get(LibraryFolder, fid)
        if folder_row:
            s.delete(folder_row)
        s.commit()


def test_edit_partial_renders_inspector_with_postable_album_choice(client, track):
    tid, _ = track
    with session() as s:
        folder_id = s.get(Track, tid).library_folder_id
    resp = client.get(
        f"/library/tracks/{tid}/edit",
        params={
            "folder_id": str(folder_id), "q": "Old Artist", "page": "2",
            "page_size": "25", "sort": "title", "dir": "desc",
        },
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert b"track inspector" in resp.content
    assert b'<dialog' not in resp.content
    assert b'name="album_index"' in resp.content
    assert b'name="mb_album_id"' in resp.content
    assert b'name="album"' in resp.content
    assert b'name="album_artist"' in resp.content
    assert f'name="folder_id" value="{folder_id}"'.encode() in resp.content
    assert b'name="q" value="Old Artist"' in resp.content
    assert b'name="page" value="2"' in resp.content
    assert b'name="page_size" value="25"' in resp.content
    assert b'name="sort" value="title"' in resp.content
    assert b'name="dir" value="desc"' in resp.content


def test_library_browse_and_inspector_preserve_list_context(client, track):
    tid, _ = track
    with session() as s:
        row = s.get(Track, tid)
        folder_id = row.library_folder_id

    params = {
        "folder_id": str(folder_id), "q": "Old Artist", "page": "1",
        "page_size": "25", "sort": "title", "dir": "desc",
    }
    response = client.get("/library", params=params)
    assert response.status_code == 200
    assert 'href="/library/tools?folder_id=' in response.text
    assert 'hx-get="/library/tracks/' in response.text
    assert "q=Old%20Artist" in response.text or "q=Old+Artist" in response.text

    detail = client.get("/library", params={**params, "track_id": str(tid)})
    assert detail.status_code == 200
    assert "Back to tracks" in detail.text
    assert "Old Album" in {album["album"] for album in detail.context["albums"]}
    assert 'name="sort" value="title"' in detail.text
    assert 'name="dir" value="desc"' in detail.text


def test_edit_error_keeps_form_values_and_list_context(client, track, monkeypatch):
    tid, _ = track
    with session() as s:
        folder_id = s.get(Track, tid).library_folder_id

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_basic_tags",
        fail_write,
    )

    response = client.post(
        f"/library/tracks/{tid}/edit",
        data={
            "title": "Unsaved title", "artist": "Artist", "album": "Album",
            "folder_id": str(folder_id), "q": "Old Artist", "page": "2",
            "page_size": "25", "sort": "title", "dir": "desc",
        },
    )

    assert response.status_code == 422
    assert "tag write failed: disk full" in response.text
    assert 'name="title" value="Unsaved title"' in response.text
    assert 'name="q" value="Old Artist"' in response.text
    assert 'name="page" value="2"' in response.text
    assert 'name="sort" value="title"' in response.text


def test_edit_save_updates_partial_tags_only(client, track, monkeypatch):
    tid, p = track
    calls = {}

    def fake_write_basic_tags(path, **fields):
        calls["path"] = path
        calls["fields"] = fields

    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_basic_tags", fake_write_basic_tags
    )
    resp = client.post(
        f"/library/tracks/{tid}/edit",
        data={"title": "New Title", "artist": "New Artist", "album": "", "track_num": "3"},
    )
    assert resp.status_code == 303
    assert calls["path"] == p
    assert calls["fields"]["title"] == "New Title"
    assert calls["fields"]["artist"] == "New Artist"
    assert calls["fields"]["album"] is None
    assert calls["fields"]["track"] == 3

    with session() as s:
        row = s.get(Track, tid)
        assert row.title == "New Title"
        assert row.artist == "New Artist"
        assert row.album is None
        assert row.track_num == 3


def test_protect_toggle_sets_flag_and_exclude_list(client, track):
    tid, p = track
    resp = client.post(f"/library/tracks/{tid}/protect")
    assert resp.status_code == 303
    with session() as s:
        row = s.get(Track, tid)
        assert row.protected is True
    assert str(p) in settings().scan_exclude_files

    resp = client.post(f"/library/tracks/{tid}/protect")
    assert resp.status_code == 303
    with session() as s:
        row = s.get(Track, tid)
        assert row.protected is False
    assert str(p) not in settings().scan_exclude_files


def test_apply_match_writes_full_tags_and_upserts_track(client, track, monkeypatch):
    tid, p = track

    # A real TrackTags: the route now runs prepare_tags (RELEASETYPE inference
    # etc.) and _tags_to_dict over it, which need the full field set.
    from dragontag.app.tagging.schema import TrackTags
    fake_tags = TrackTags(title="MB Title", artist_display="MB Artist")

    def fake_assemble_tags(*, release_id, recording_id):
        assert recording_id == "rec1"
        assert release_id == "rel1"
        return fake_tags

    written = {}

    def fake_write_tags(path, tags):
        written["path"] = path
        written["tags"] = tags

    upserted = {}

    def fake_upsert(s, dest, tags, lib_root):
        upserted["dest"] = dest
        upserted["tags"] = tags

    monkeypatch.setattr(mbq, "assemble_tags", fake_assemble_tags)
    monkeypatch.setattr("dragontag.app.tagging.writers.write_tags", fake_write_tags)
    monkeypatch.setattr("dragontag.app.ingest.pipeline._upsert_track", fake_upsert)
    monkeypatch.setattr(
        "dragontag.app.tagging.snapshot.capture",
        lambda _path: {"format": "flac", "tags": {}},
    )

    resp = client.post(f"/library/tracks/{tid}/apply-match", data={"pick": "rec1|rel1"})
    assert resp.status_code == 303
    assert written["path"] == p
    assert written["tags"] is fake_tags
    assert upserted["dest"] == p


def test_apply_match_without_pick_is_error_toast(client, track):
    tid, _ = track
    resp = client.post(f"/library/tracks/{tid}/apply-match", data={})
    assert resp.status_code == 303
    assert "error" in resp.headers["HX-Trigger"]


def test_link_album_copies_fields_from_existing_album(client, track, monkeypatch):
    tid, p = track
    with session() as s:
        f = LibraryFolder(path=str(p.parent), label="other")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
        rep_path = p.parent / "other.flac"
        rep_path.write_bytes(b"\x00audio")
        rep = Track(
            library_folder_id=fid, path=str(rep_path),
            title="Rep Title", artist="Rep Artist",
            album="Shared Album", album_artist="Shared Artist",
            disc_total=2, track_total=10,
            mb_album_id="album-mbid", mb_release_group_id="rg-mbid",
        )
        s.add(rep)
        s.commit()
        s.refresh(rep)
        rep_id = rep.id

    written = {}
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_album_link_tags",
        lambda path, **fields: written.update(path=path, fields=fields),
    )

    album_index = next(
        i for i, album in enumerate(_existing_albums())
        if album["mb_album_id"] == "album-mbid"
    )
    resp = client.post(
        f"/library/tracks/{tid}/link-album",
        data={"album_index": str(album_index)},
    )
    assert resp.status_code == 303
    assert written["path"] == p
    assert written["fields"]["album"] == "Shared Album"
    assert written["fields"]["album_artist"] == "Shared Artist"
    assert written["fields"]["disc_total"] == 2
    assert written["fields"]["track_total"] == 10
    assert written["fields"]["mb_album_id"] == "album-mbid"
    assert written["fields"]["mb_release_group_id"] == "rg-mbid"

    with session() as s:
        row = s.get(Track, tid)
        assert row.album == "Shared Album"
        assert row.album_artist == "Shared Artist"
        assert row.title == "Old Title"  # title/artist/track# untouched

    with session() as s:
        s.delete(s.get(Track, rep_id))
        s.delete(s.get(LibraryFolder, fid))
        s.commit()


def test_link_album_without_selection_is_error_toast(client, track):
    tid, _ = track
    resp = client.post(f"/library/tracks/{tid}/link-album", data={})
    assert resp.status_code == 303
    assert "error" in resp.headers["HX-Trigger"]


def test_fetch_lyrics_writes_and_updates_track(client, track, monkeypatch):
    tid, p = track

    from dragontag.app.tagging.lyrics_fetcher import LyricsResult

    submitted = {}

    def run_task(kind, name, fn):
        submitted.update(kind=kind, name=name)
        fn(types.SimpleNamespace(
            phase=lambda *_args, **_kwargs: None,
            check_cancelled=lambda: None,
            log=lambda *_args, **_kwargs: None,
        ))
        return 321

    monkeypatch.setattr("dragontag.app.main.tasks.run_task", run_task)
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **kwargs: LyricsResult(
            text="la la la",
            provider="apple_music_liriqo",
            sync_level="word",
            ttml="<tt>timing</tt>",
        ),
    )
    monkeypatch.setattr("dragontag.app.tagging.advisory.is_explicit", lambda text: False)
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda path: (None, None),
    )
    written = {}

    @contextmanager
    def check_cache_before_unlock(_path):
        yield
        if written:
            with session() as s:
                row = s.get(Track, tid)
                assert row.has_lyrics is True
                assert row.advisory == 0

    monkeypatch.setattr(
        "dragontag.app.library.filelock.path_lock", check_cache_before_unlock
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda path, lyrics, advisory, lyrics_ttml=None: written.update(
            path=path, lyrics=lyrics, advisory=advisory, lyrics_ttml=lyrics_ttml
        ),
    )

    resp = client.post(f"/library/tracks/{tid}/fetch-lyrics")
    assert resp.status_code == 303
    assert submitted["kind"] == "fetch_lyrics"
    assert f"dt_job=321" in resp.headers["location"]
    assert written["path"] == p
    assert written["lyrics"] == "la la la"
    assert written["lyrics_ttml"] == "<tt>timing</tt>"
    assert written["advisory"] == 0


def test_fetch_lyrics_does_not_write_protected_track(track, monkeypatch):
    from dragontag.app.library.actions import fetch_lyrics_for_track

    tid, _ = track
    with session() as s:
        row = s.get(Track, tid)
        row.protected = True
        s.add(row)
        s.commit()

    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **kwargs: pytest.fail("protected tracks must not trigger a provider lookup"),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *args, **kwargs: pytest.fail("protected tracks must not be mutated"),
    )

    assert fetch_lyrics_for_track(tid) == "protected"


def test_health_lyrics_fix_never_overwrites_existing_lyrics(track, monkeypatch):
    from types import SimpleNamespace
    from dragontag.app.library.actions import fetch_lyrics_for_track

    tid, _ = track
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=False,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: ("existing lyrics", None),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **_kwargs: pytest.fail("existing lyrics must not be overwritten"),
    )

    assert fetch_lyrics_for_track(tid, only_missing=True) == "already_present"


def test_folder_lyrics_fetch_counts_upgrades(track, monkeypatch):
    from types import SimpleNamespace

    from dragontag.app.library import actions

    tid, _ = track
    with session() as s:
        folder_id = s.get(Track, tid).library_folder_id
    messages = []
    ctx = SimpleNamespace(
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        check_cancelled=lambda: None,
        log=messages.append,
    )
    monkeypatch.setattr(
        actions, "fetch_lyrics_for_track", lambda *_args, **_kwargs: "upgraded"
    )

    result = actions.fetch_lyrics_for_folder(folder_id, ctx=ctx)

    assert result == {
        "processed": 1, "fetched": 0, "upgraded": 1, "skipped_existing": 0,
    }
    assert any("1 upgraded" in line for line in messages)


@pytest.mark.parametrize("suffix", [".flac", ".mp3", ".wav", ".m4a", ".mp4"])
def test_fetch_lyrics_upgrades_matching_existing_text_and_keeps_advisory(
    track, monkeypatch, suffix
):
    from types import SimpleNamespace

    from dragontag.app.library.actions import fetch_lyrics_for_track
    from dragontag.app.tagging.lyrics_fetcher import LyricsResult

    tid, original_path = track
    path = original_path.with_suffix(suffix)
    if path != original_path:
        path.write_bytes(b"\x00audio")
    line_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">Keep this text</p>'
        '</div></body></tt>'
    )
    word_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:01.400">Keep</span> '
        '<span begin="00:00:01.400" end="00:00:02.000">this text</span>'
        '</p></div></body></tt>'
    )
    with session() as s:
        row = s.get(Track, tid)
        row.path = str(path)
        row.advisory = 1
        s.add(row)
        s.commit()

    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=True,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: ("Keep this text", line_ttml),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.has_ambiguous_sylt_timing",
        lambda _path, _ttml=None: False,
    )
    lookup = {}

    def fetch_result(**kwargs):
        lookup.update(kwargs)
        return LyricsResult("Keep this text", "test", "word", word_ttml)

    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result", fetch_result
    )
    writes = []
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *args: writes.append(args),
    )

    assert fetch_lyrics_for_track(tid) == "upgraded"
    assert lookup["native_only"] is True
    assert writes == [(path, "Keep this text", None, word_ttml)]
    with session() as s:
        row = s.get(Track, tid)
        assert row.advisory == 1


@pytest.mark.parametrize(
    "current_ttml",
    [
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p '
        'begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:02.000">native</span>'
        '</p></div></body></tt>',
        "not valid TTML",
    ],
)
def test_fetch_lyrics_preserves_native_or_ambiguous_existing_timing(
    track, monkeypatch, current_ttml
):
    from types import SimpleNamespace

    from dragontag.app.library.actions import fetch_lyrics_for_track

    tid, _ = track
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=False,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: ("Keep this text", current_ttml),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **_kwargs: pytest.fail("native or ambiguous lyrics must not be replaced"),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *_args: pytest.fail("native or ambiguous lyrics must not be rewritten"),
    )

    assert fetch_lyrics_for_track(tid) == "already_present"


@pytest.mark.parametrize("result_kind", ["miss", "wrong-text", "invalid-timing"])
def test_failed_upgrade_preserves_existing_lyrics_and_advisory(
    track, monkeypatch, result_kind
):
    from types import SimpleNamespace

    from dragontag.app.library.actions import fetch_lyrics_for_track
    from dragontag.app.tagging.lyrics_fetcher import LyricsResult

    tid, _ = track
    with session() as s:
        row = s.get(Track, tid)
        row.advisory = 1
        s.add(row)
        s.commit()
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=True,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: ("Keep this text", None),
    )
    bad_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:02.000" end="00:00:01.000">Keep this text</span>'
        '</p></div></body></tt>'
    )
    result = {
        "miss": None,
        "wrong-text": LyricsResult("Other text", "test", "word", bad_ttml),
        "invalid-timing": LyricsResult("Keep this text", "test", "word", bad_ttml),
    }[result_kind]
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **_kwargs: result,
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *_args: pytest.fail("failed upgrade must not write"),
    )

    assert fetch_lyrics_for_track(tid) == "already_present"
    with session() as s:
        assert s.get(Track, tid).advisory == 1


def test_fetch_lyrics_upgrade_rechecks_embedded_lyrics_after_lookup(track, monkeypatch):
    from types import SimpleNamespace

    from dragontag.app.library.actions import fetch_lyrics_for_track
    from dragontag.app.tagging.lyrics_fetcher import LyricsResult

    tid, _ = track
    line_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">Keep this text</p>'
        '</div></body></tt>'
    )
    word_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">'
        '<span begin="00:00:01.000" end="00:00:02.000">Keep this text</span>'
        '</p></div></body></tt>'
    )
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=True,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    reads = iter([("Keep this text", line_ttml), ("User edit", None)])
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: next(reads),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **_kwargs: LyricsResult("Keep this text", "test", "word", word_ttml),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *_args: pytest.fail("changed lyrics must not be overwritten"),
    )

    assert fetch_lyrics_for_track(tid) == "already_present"


def test_sylt_only_line_timing_is_ambiguous_for_upgrade(track, monkeypatch):
    import wave
    from types import SimpleNamespace

    from mutagen.id3 import SYLT
    from mutagen.wave import WAVE

    from dragontag.app.library.actions import fetch_lyrics_for_track
    from dragontag.app.tagging.lyrics_format import ttml_timing_level
    from dragontag.app.tagging.partial import read_lyrics_bundle

    tid, original_path = track
    path = original_path.with_suffix(".wav")
    with wave.open(str(path), "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(8000)
        audio_file.writeframes(b"\x00\x00" * 100)
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(
        SYLT(
            encoding=3,
            lang="eng",
            format=2,
            type=1,
            text=[("First line", 1000), ("Second line", 2000)],
        )
    )
    audio.save()
    with session() as s:
        row = s.get(Track, tid)
        row.path = str(path)
        row.advisory = 1
        s.add(row)
        s.commit()

    lyrics, synthesized_ttml = read_lyrics_bundle(path)
    assert lyrics == "First line Second line"
    assert ttml_timing_level(synthesized_ttml) == "word"
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            lyrics_skip_existing=True,
            lyrics_upgrade_native=True,
            lyrics_fetch_native=True,
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **_kwargs: pytest.fail("ambiguous SYLT must not trigger an upgrade"),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *_args: pytest.fail("ambiguous SYLT timing must not be rewritten"),
    )

    assert fetch_lyrics_for_track(tid) == "already_present"


@pytest.mark.parametrize(
    ("items", "ambiguous"),
    [
        ([("First line", 1000), ("Second line", 2000)], False),
        ([("First", 1000), ("line", 1500), ("Second line", 2000)], True),
    ],
)
def test_sylt_with_line_ttml_must_match_its_timing(track, items, ambiguous):
    import wave

    from mutagen.id3 import SYLT, TXXX
    from mutagen.wave import WAVE

    from dragontag.app.tagging.partial import has_ambiguous_sylt_timing

    _tid, original_path = track
    path = original_path.with_suffix(".wav")
    with wave.open(str(path), "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(8000)
        audio_file.writeframes(b"\x00\x00" * 100)
    line_ttml = (
        '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
        '<p begin="00:00:01.000" end="00:00:02.000">First line</p>'
        '<p begin="00:00:02.000" end="00:00:03.000">Second line</p>'
        '</div></body></tt>'
    )
    audio = WAVE(str(path))
    audio.add_tags()
    audio.tags.add(TXXX(encoding=3, desc="LYRICS_TTML", text=[line_ttml]))
    audio.tags.add(SYLT(
        encoding=3, lang="eng", format=2, type=1, text=items,
    ))
    audio.save()

    assert has_ambiguous_sylt_timing(path, line_ttml) is ambiguous


def test_cancelled_lyrics_lookup_does_not_write(track, monkeypatch):
    from dragontag.app.library.actions import fetch_lyrics_for_track
    from dragontag.app.tagging.lyrics_fetcher import LyricsResult
    from dragontag.app.tasks import TaskCancelled

    tid, _ = track

    class CancelAfterLookup:
        checks = 0

        def check_cancelled(self):
            self.checks += 1
            if self.checks == 3:
                raise TaskCancelled()

    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_fetcher.fetch_result",
        lambda **kwargs: LyricsResult(
            text="lyrics", provider="test", sync_level="none",
        ),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_lyrics_bundle",
        lambda _path: (None, None),
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_lyrics",
        lambda *args, **kwargs: pytest.fail("cancelled lookup must not write lyrics"),
    )

    with pytest.raises(TaskCancelled):
        fetch_lyrics_for_track(tid, ctx=CancelAfterLookup())
