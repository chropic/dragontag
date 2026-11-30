from pathlib import Path

import pytest
from sqlmodel import select

from dragontag.app.db import session
from dragontag.app.library import rebuild
from dragontag.app.models import (
    HealthItem,
    IncompleteAlbum,
    Job,
    JobStatus,
    LibraryFolder,
    Track,
)


@pytest.fixture()
def library(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    with session() as s:
        folder = LibraryFolder(path=str(root), label="rebuild test")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        folder_id = folder.id
    yield folder_id, root
    with session() as s:
        prefix = str(root) + "/"
        for job in s.exec(select(Job)).all():
            if (
                job.source_path.startswith(prefix)
                or (job.destination_path or "").startswith(prefix)
            ):
                s.delete(job)
        for item in s.exec(select(HealthItem)).all():
            if item.path == str(root) or item.path.startswith(prefix):
                s.delete(item)
        for job in s.exec(select(Job).where(Job.track_id.in_(
            select(Track.id).where(Track.library_folder_id == folder_id)
        ))).all():
            job.track_id = None
            s.add(job)
        for model in (HealthItem, IncompleteAlbum, Track):
            for row in s.exec(
                select(model).where(model.library_folder_id == folder_id)
            ).all():
                s.delete(row)
        folder = s.get(LibraryFolder, folder_id)
        if folder:
            s.delete(folder)
        s.commit()


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio bytes stay unchanged")


def _tags(path: Path) -> dict:
    return {
        "title": f"new {path.stem}",
        "artist": "Artist",
        "album": "Album",
        "album_artist": "Album Artist",
        "track": "03/12",
        "disc": "2/3",
        "duration": 123.5,
        "mb_track_id": "recording-id",
        "mb_album_id": "release-id",
        "mb_release_track_id": "release-track-id",
        "mb_release_group_id": "release-group-id",
        "mb_album_artist_id": "artist-id",
        "advisory": 1,
        "has_lyrics": True,
    }


def test_rebuild_updates_by_path_and_prunes_with_references(library, monkeypatch):
    folder_id, root = library
    keep_path = root / "keep.flac"
    new_path = root / "new.flac"
    missing_path = root / "missing.flac"
    _touch(keep_path)
    _touch(new_path)

    with session() as s:
        keep = Track(
            path=str(keep_path), library_folder_id=folder_id, title="old",
            protected=True,
        )
        missing = Track(
            path=str(missing_path), library_folder_id=folder_id, protected=True,
        )
        s.add_all([keep, missing])
        s.commit()
        s.refresh(keep)
        s.refresh(missing)
        keep_id, missing_id = keep.id, missing.id
        indexed_at = keep.indexed_at
        keep_job = Job(
            source_path=str(keep_path), original_name=keep_path.name,
            status=JobStatus.done, track_id=keep_id,
        )
        missing_job = Job(
            source_path=str(missing_path), original_name=missing_path.name,
            status=JobStatus.done, track_id=missing_id,
        )
        dangling_health = HealthItem(
            category="legacy", track_id=missing_id, path=str(missing_path),
        )
        unscoped_health = HealthItem(
            category="legacy", track_id=keep_id, path=str(keep_path),
        )
        folder_health = HealthItem(
            category="missing_cover", library_folder_id=folder_id,
            track_id=keep_id, path=str(keep_path),
        )
        snapshot = IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release-id",
            release_tracks_json=[{"title": "last good"}],
            inventory_complete=True, stale=False,
        )
        s.add_all([
            keep_job, missing_job, dangling_health, unscoped_health,
            folder_health, snapshot,
        ])
        s.commit()
        keep_job_id, missing_job_id = keep_job.id, missing_job.id
        dangling_health_id, unscoped_health_id = dangling_health.id, unscoped_health.id
        snapshot_id = snapshot.id

    monkeypatch.setattr(rebuild, "read_existing", _tags)
    before_bytes = keep_path.read_bytes()
    result = rebuild.rebuild_library_index()

    # The rebuild intentionally covers every configured root; other tests may
    # leave unrelated library rows in the session-wide test database.
    assert result["scanned"] >= 2
    assert result["created"] >= 1
    assert result["updated"] >= 1
    assert result["pruned"] >= 1
    assert result["health_invalidated"] >= 3
    assert result["incomplete_marked_stale"] >= 1
    assert keep_path.read_bytes() == before_bytes
    assert new_path.read_bytes() == before_bytes
    with session() as s:
        keep = s.get(Track, keep_id)
        new = s.exec(select(Track).where(Track.path == str(new_path))).one()
        assert keep is not None and keep.id == keep_id and keep.protected
        assert keep.title == "new keep"
        assert keep.track_num == 3 and keep.track_total == 12
        assert keep.disc_num == 2 and keep.disc_total == 3
        assert keep.indexed_at == indexed_at
        assert new.library_folder_id == folder_id and not new.protected
        assert s.get(Track, missing_id) is None
        assert s.get(Job, keep_job_id).track_id == keep_id
        assert s.get(Job, missing_job_id).track_id is None
        assert s.get(HealthItem, dangling_health_id) is None
        assert s.get(HealthItem, unscoped_health_id) is None
        assert not s.exec(
            select(HealthItem).where(HealthItem.library_folder_id == folder_id)
        ).all()
        snapshot = s.get(IncompleteAlbum, snapshot_id)
        assert snapshot.stale is True
        assert snapshot.release_tracks_json == [{"title": "last good"}]


def test_rebuild_uses_separate_total_for_bare_track_number(library, monkeypatch):
    folder_id, root = library
    path = root / "bare-track-number.flac"
    _touch(path)
    monkeypatch.setattr(
        rebuild,
        "read_existing",
        lambda _path: {"title": "Bare track number", "track": "03", "track_total": "12"},
    )

    rebuild.rebuild_library_index()

    with session() as s:
        track = s.exec(select(Track).where(Track.path == str(path))).one()
    assert track.track_num == 3
    assert track.track_total == 12
    assert track.library_folder_id == folder_id


def test_unreadable_inventory_leaves_index_and_snapshots_unchanged(
    library, monkeypatch
):
    folder_id, root = library
    paths = [root / "a.flac", root / "b.flac"]
    for path in paths:
        _touch(path)
    with session() as s:
        tracks = [
            Track(path=str(path), library_folder_id=folder_id, title="old")
            for path in paths
        ]
        s.add_all(tracks)
        s.commit()
        for track in tracks:
            s.refresh(track)
        ids = [track.id for track in tracks]
        job = Job(
            source_path=str(paths[0]), original_name=paths[0].name,
            status=JobStatus.done, track_id=ids[0],
        )
        health = HealthItem(
            category="missing_cover", library_folder_id=folder_id,
            track_id=ids[0], path=str(paths[0]),
        )
        album = IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release-id", stale=False,
        )
        s.add_all([job, health, album])
        s.commit()
        job_id, health_id, album_id = job.id, health.id, album.id

    def unreadable(path):
        if Path(path).name == "b.flac":
            raise PermissionError("unreadable")
        return _tags(path)

    monkeypatch.setattr(rebuild, "read_existing", unreadable)
    with pytest.raises(OSError, match="Could not read audio metadata"):
        rebuild.rebuild_library_index()

    with session() as s:
        assert [s.get(Track, track_id).title for track_id in ids] == ["old", "old"]
        assert s.get(Job, job_id).track_id == ids[0]
        assert s.get(HealthItem, health_id) is not None
        assert s.get(IncompleteAlbum, album_id).stale is False


def test_unreadable_subdirectory_fails_before_pruning(library, monkeypatch):
    folder_id, root = library
    subdir = root / "Album"
    subdir.mkdir()
    _touch(subdir / "track.flac")
    with session() as s:
        track = Track(
            path=str(root / "gone.flac"), library_folder_id=folder_id,
        )
        s.add(track)
        s.commit()
        s.refresh(track)
        track_id = track.id

    real_scandir = rebuild.os.scandir

    def fail_subdir(path):
        if Path(path) == subdir:
            raise PermissionError("unreadable directory")
        return real_scandir(path)

    monkeypatch.setattr(rebuild.os, "scandir", fail_subdir)
    with pytest.raises(OSError, match="Could not completely scan"):
        rebuild.rebuild_library_index()

    with session() as s:
        assert s.get(Track, track_id) is not None


def test_suspicious_mass_prune_keeps_everything(library, monkeypatch):
    folder_id, root = library
    present = root / "present.flac"
    _touch(present)
    with session() as s:
        tracks = [
            Track(
                path=str(root / f"gone-{index}.flac"),
                library_folder_id=folder_id,
            )
            for index in range(3)
        ]
        tracks.append(Track(path=str(present), library_folder_id=folder_id))
        s.add_all(tracks)
        s.commit()
        for track in tracks:
            s.refresh(track)
        track_ids = [track.id for track in tracks]
        job = Job(
            source_path=tracks[0].path, original_name="gone.flac",
            status=JobStatus.done, track_id=tracks[0].id,
        )
        s.add(job)
        s.commit()
        job_id = job.id

    monkeypatch.setattr(rebuild, "read_existing", _tags)
    with pytest.raises(OSError, match="refusing suspicious mass pruning"):
        rebuild.rebuild_library_index()

    with session() as s:
        assert all(s.get(Track, track_id) is not None for track_id in track_ids)
        assert s.get(Job, job_id).track_id == track_ids[0]


def test_symlink_library_root_is_rejected(library, tmp_path):
    _folder_id, root = library
    link = tmp_path / "library-link"
    link.symlink_to(root, target_is_directory=True)
    with session() as s:
        folder = LibraryFolder(path=str(link), label="unsafe")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        unsafe_id = folder.id

    try:
        with pytest.raises(OSError, match="unsafe"):
            rebuild.rebuild_library_index()
    finally:
        with session() as s:
            folder = s.get(LibraryFolder, unsafe_id)
            if folder:
                s.delete(folder)
                s.commit()
