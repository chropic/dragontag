"""New library actions: prune, normalize filenames, validate tags, duplicates."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.library.actions import (
    find_duplicates,
    prune_library,
    validate_tags,
)
from dragontag.app.models import LibraryFolder, Track


@pytest.fixture()
def folder(tmp_path):
    """A LibraryFolder row pointing at tmp_path; deleted (with its tracks) after."""
    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="test")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
    yield fid, tmp_path
    with session() as s:
        from sqlmodel import select
        for t in s.exec(select(Track).where(Track.library_folder_id == fid)).all():
            s.delete(t)
        row = s.get(LibraryFolder, fid)
        if row:
            s.delete(row)
        s.commit()


def _add_track(fid: int, path: Path, **kw) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00audio")
    with session() as s:
        t = Track(library_folder_id=fid, path=str(path), **kw)
        s.add(t)
        s.commit()
        s.refresh(t)
        return t.id


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def test_prune_removes_junk_and_empty_dirs_only(folder):
    fid, root = folder
    album = root / "Artist" / "Album"
    _add_track(fid, album / "01. Song.flac")
    (album / "Thumbs.db").write_bytes(b"junk")
    (album / "leftover.tmp").write_bytes(b"junk")
    empty = root / "Empty" / "Deeper"
    empty.mkdir(parents=True)

    out = prune_library(fid)

    assert out["junk_removed"] == 2
    assert not (album / "Thumbs.db").exists()
    assert not (album / "leftover.tmp").exists()
    assert (album / "01. Song.flac").exists()      # audio untouched
    assert not (root / "Empty").exists()           # empty tree pruned
    assert album.exists()


def test_prune_preserves_audio_bearing_orphan_disc_and_existing_quarantine(folder):
    fid, root = folder
    disc = root / "Artist" / "Album" / "Disc 2"
    audio = disc / "02. Song.flac"
    _add_track(fid, audio)
    notes = disc / "notes.nfo"
    notes.write_bytes(b"user file")
    nested_art = disc / "Booklet" / "front.jpg"
    nested_art.parent.mkdir()
    nested_art.write_bytes(b"nested user art")
    (disc / "Thumbs.db").write_bytes(b"recognized junk")
    (disc / "Empty").mkdir()
    quarantined_junk = root / ".dragontag-trash" / "old" / "Thumbs.db"
    quarantined_junk.parent.mkdir(parents=True)
    quarantined_junk.write_bytes(b"keep quarantine intact")

    out = prune_library(fid)

    assert out["junk_removed"] == 1
    assert out["quarantined"] == 0
    assert out["dead_reported"] == 1
    assert audio.exists()
    assert notes.read_bytes() == b"user file"
    assert nested_art.read_bytes() == b"nested user art"
    assert not (disc / "Thumbs.db").exists()
    assert not (disc / "Empty").exists()
    assert quarantined_junk.read_bytes() == b"keep quarantine intact"


def test_prune_quarantines_non_audio_dead_folder_leftovers(folder):
    fid, root = folder
    dead = root / "Artist" / "Album" / "Disc 2"
    cover = dead / "cover.jpg"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(b"non-audio leftover")

    out = prune_library(fid)

    assert out["quarantined"] == 1
    assert out["dead_reported"] == 0
    assert not dead.exists()
    moved = list((root / ".dragontag-trash").rglob("cover.jpg"))
    assert len(moved) == 1
    assert moved[0].read_bytes() == b"non-audio leftover"


def test_validate_tags_reports_problems(folder):
    fid, root = folder
    _add_track(fid, root / "a.flac", title="Ok", artist="A", album_artist="A",
               track_num=5, track_total=4)        # impossible track number
    _add_track(fid, root / "b.flac", artist="B", album_artist="B")  # missing title

    out = validate_tags(fid)
    assert out["checked"] == 2
    assert out["problems"] >= 2


def test_find_duplicates_groups_by_mbid_and_tags(folder):
    fid, root = folder
    _add_track(fid, root / "x1.flac", mb_track_id="mb-1", title="Song", artist="A", duration=200)
    _add_track(fid, root / "x2.flac", mb_track_id="mb-1", title="Song", artist="A", duration=200)
    _add_track(fid, root / "y1.flac", title="Other", artist="B", duration=100)
    _add_track(fid, root / "y2.flac", title="other", artist="b", duration=101)
    _add_track(fid, root / "z.flac", title="Unique", artist="C", duration=50)

    out = find_duplicates(fid)
    assert out["groups"] == 2
    assert out["files"] == 4


def test_library_tools_separate_reports_cleanup_and_pruning(client, folder):
    fid, _root = folder

    response = client.get("/library/tools", params={"folder_id": fid})

    assert response.status_code == 200
    assert "Reports · read-only" in response.text
    assert "Apply cleanup" in response.text
    assert "Prune junk and dead folders" in response.text
    assert 'name="action_keys" value="prune"' in response.text
    assert 'action="/library/cleanup"' in response.text
    assert 'action="/library/scan"' in response.text
    assert 'name="return_to" value="/library/tools"' in response.text
    helpers = response.text.split('aria-labelledby="helpers-heading"', 1)[1].split("</section>", 1)[0]
    assert 'action="/library/repair-ttml"' in helpers
    assert "Repair TTML in all libraries" in helpers
    assert "Audio is never moved or deleted." in response.text
