"""find_missing_tracks persists IncompleteAlbum rows (MB fetch mocked)."""
from pathlib import Path

import pytest
from sqlmodel import select

from dragontag.app.db import session
from dragontag.app.library import actions
from dragontag.app.models import IncompleteAlbum, LibraryFolder, Track


@pytest.fixture()
def folder(tmp_path):
    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="inc-test")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
    yield fid, tmp_path
    with session() as s:
        for model in (Track, IncompleteAlbum):
            for row in s.exec(select(model).where(model.library_folder_id == fid)).all():
                s.delete(row)
        row = s.get(LibraryFolder, fid)
        if row:
            s.delete(row)
        s.commit()


def _add_track(fid: int, path: Path, **kw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00")
    with session() as s:
        s.add(Track(library_folder_id=fid, path=str(path), **kw))
        s.commit()


def _fake_release(track_count: int):
    return {
        "medium-list": [{
            "position": "1",
            "track-count": track_count,
            "track-list": [
                {
                    "id": f"rt-{i}",
                    "position": str(i),
                    "number": str(i),
                    "recording": {"id": f"rec-{i}", "title": f"Track {i}"},
                }
                for i in range(1, track_count + 1)
            ],
        }]
    }


def _slot_rows(fid):
    with session() as s:
        row = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid
        )).first()
        return row.release_tracks_json if row else []


def test_incomplete_album_rows_written_and_replaced(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Half Album", artist="A",
               mb_album_id="rel-1", track_num=1, disc_num=1)
    events = []

    class Context:
        def phase(self, message, **_kwargs):
            events.append(("phase", message))

        def progress(self, *_args, **_kwargs):
            pass

        def check_cancelled(self):
            pass

        def log(self, _line):
            pass

    def fetch_release(_release_id):
        events.append("provider")
        return _fake_release(3)

    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        fetch_release,
    )
    out = actions.find_missing_tracks(fid, Context())
    assert events.index(("phase", "Refreshing MusicBrainz release inventories")) < events.index(
        "provider"
    )
    assert out["count"] == 1

    with session() as s:
        rows = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.local_count == 1 and row.expected_count == 3
        assert "1-02. Track 2" in row.missing_titles_json

    # Album becomes complete → rerun wipes the stale row.
    _add_track(fid, root / "A" / "02.flac", album="Half Album", artist="A",
               mb_album_id="rel-1", track_num=2, disc_num=1)
    _add_track(fid, root / "A" / "03.flac", album="Half Album", artist="A",
               mb_album_id="rel-1", track_num=3, disc_num=1)
    out = actions.find_missing_tracks(fid)
    assert out["count"] == 0
    with session() as s:
        assert not s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid)).all()


def test_duplicate_local_copy_does_not_hide_missing_slot(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    _add_track(fid, root / "A" / "01-copy.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    slots = _slot_rows(fid)
    assert [(slot["track_position"], slot["status"]) for slot in slots] == [
        (1, "occupied"), (2, "missing"),
    ]


def test_disc_position_and_repeated_recording_are_distinct_slots(folder, monkeypatch):
    fid, root = folder
    release = {
        "medium-list": [
            {"position": "1", "track-count": 1, "track-list": [{
                "id": "rt-1", "position": "1", "number": "1",
                "recording": {"id": "same-rec", "title": "Repeated"},
            }]},
            {"position": "2", "track-count": 1, "track-list": [{
                "id": "rt-2", "position": "1", "number": "1",
                "recording": {"id": "same-rec", "title": "Repeated"},
            }]},
        ]
    }
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="same-rec")
    _add_track(fid, root / "A" / "01-copy.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="same-rec")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release", lambda rid: release,
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    slots = _slot_rows(fid)
    assert [(slot["medium_position"], slot["track_position"], slot["status"])
            for slot in slots] == [(1, 1, "occupied"), (2, 1, "missing")]


def test_release_track_id_places_an_unnumbered_local_file(folder, monkeypatch):
    fid, root = folder
    _add_track(
        fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
        mb_release_track_id="rt-1",
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    assert [slot["status"] for slot in _slot_rows(fid)] == ["occupied", "missing"]


def test_scanner_indexes_release_track_id(folder, monkeypatch):
    from dragontag.app.library import scanner

    fid, root = folder
    path = root / "A" / "01.flac"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"audio")
    monkeypatch.setattr(
        scanner, "read_existing", lambda _path: {"mb_release_track_id": "rt-1"},
    )

    with session() as s:
        track = scanner._upsert_from_disk(s, path, fid)
        s.commit()
        assert track.mb_release_track_id == "rt-1"


def test_release_track_id_conflicting_with_numbering_is_uncertain(folder, monkeypatch):
    fid, root = folder
    _add_track(
        fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
        mb_release_track_id="rt-1", track_num=2, disc_num=1, mb_track_id="rec-1",
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    assert [slot["status"] for slot in _slot_rows(fid)] == ["uncertain", "uncertain"]


def test_indexed_file_outside_its_library_folder_is_uncertain(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root.parent / "outside.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    assert [slot["status"] for slot in _slot_rows(fid)] == ["uncertain", "uncertain"]


def test_structured_snapshot_keeps_printed_number_separate(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "A1.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    release = {
        "medium-list": [{
            "position": "1", "track-count": 2,
            "track-list": [
                {
                    "id": "rt-1", "position": "1", "number": "A1", "length": "123000",
                    "artist-credit": [{"artist": {"name": "Artist"}}],
                    "recording": {"id": "rec-1", "title": "Side A"},
                },
                {
                    "id": "rt-2", "position": "2", "number": "A2",
                    "recording": {"id": "rec-2", "title": "Side B"},
                },
            ],
        }]
    }
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release", lambda rid: release,
    )

    actions.find_missing_tracks(fid)
    first = _slot_rows(fid)[0]
    assert first == {
        "release_mbid": "rel-1",
        "medium_position": 1,
        "track_position": 1,
        "printed_track_number": "A1",
        "release_title": None,
        "release_track_mbid": "rt-1",
        "recording_mbid": "rec-1",
        "title": "Side A",
        "credited_artists": ["Artist"],
        "duration_ms": 123000,
        "status": "occupied",
        "reason": "indexed_slot_match",
    }


def test_conflicting_recording_and_unnumbered_file_are_uncertain(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="wrong-rec")
    _add_track(fid, root / "A" / "unknown.flac", album="Album", mb_album_id="rel-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    slots = _slot_rows(fid)
    assert [slot["status"] for slot in slots] == ["uncertain", "uncertain"]


def test_incomplete_musicbrainz_track_list_is_not_actionable(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    partial = _fake_release(2)
    partial["medium-list"][0]["track-list"].pop()
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release", lambda rid: partial,
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    slots = _slot_rows(fid)
    assert [(slot["track_position"], slot["status"]) for slot in slots] == [
        (1, "occupied"), (2, "uncertain"),
    ]


def test_missing_musicbrainz_medium_is_not_actionable(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    partial = _fake_release(1)
    partial["medium-count"] = "2"
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release", lambda rid: partial,
    )

    assert actions.find_missing_tracks(fid)["count"] == 1
    with session() as s:
        row = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid
        )).one()
        assert row.inventory_complete is False
        assert row.release_tracks_json[0]["status"] == "occupied"


def test_failed_refresh_preserves_last_good_snapshot_as_stale(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )
    actions.find_missing_tracks(fid)
    before = _slot_rows(fid)

    def fail(_release_id):
        raise OSError("MusicBrainz unavailable")

    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release", fail,
    )
    actions.find_missing_tracks(fid)

    with session() as s:
        row = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid
        )).one()
        assert row.release_tracks_json == before
        assert row.stale is True


def test_unavailable_library_mount_preserves_snapshot_as_stale(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )
    actions.find_missing_tracks(fid)
    before = _slot_rows(fid)
    root.rename(root.with_name("unmounted"))

    out = actions.find_missing_tracks(fid)

    assert out["stale"] == 1
    with session() as s:
        row = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid
        )).one()
        assert row.release_tracks_json == before
        assert row.stale is True


def test_cancelled_refresh_does_not_leave_old_snapshot_current(folder, monkeypatch):
    fid, root = folder
    _add_track(fid, root / "A" / "01.flac", album="Album", mb_album_id="rel-1",
               track_num=1, disc_num=1, mb_track_id="rec-1")
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release",
        lambda rid: _fake_release(2),
    )
    actions.find_missing_tracks(fid)

    class Cancelled:
        def phase(self, *_args, **_kwargs):
            pass

        def progress(self, *_args, **_kwargs):
            pass

        def check_cancelled(self):
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        actions.find_missing_tracks(fid, Cancelled())
    with session() as s:
        row = s.exec(select(IncompleteAlbum).where(
            IncompleteAlbum.library_folder_id == fid
        )).one()
        assert row.stale is True
