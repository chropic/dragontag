"""A scan must prune Track rows whose file no longer exists — phantom rows
inflate the dashboard counters and produce spurious organizer errors.
"""
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import select

from dragontag.app.db import session
from dragontag.app.library import scanner
from dragontag.app.library.scanner import scan_folder
from dragontag.app.models import Job, JobStatus, LibraryFolder, Track


@pytest.fixture()
def folder(tmp_path):
    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="test")
        s.add(f)
        s.commit()
        s.refresh(f)
        fid = f.id
    yield fid, tmp_path
    with session() as s:
        for t in s.exec(select(Track).where(Track.library_folder_id == fid)).all():
            s.delete(t)
        row = s.get(LibraryFolder, fid)
        if row:
            s.delete(row)
        s.commit()


def _make_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 100)


def test_scan_prunes_rows_for_deleted_files(folder):
    fid, root = folder
    kept = root / "keep.wav"
    gone = root / "gone.wav"
    _make_wav(kept)
    _make_wav(gone)

    scan_folder(root, fid)
    with session() as s:
        assert len(s.exec(select(Track).where(Track.library_folder_id == fid)).all()) == 2

    gone.unlink()
    scan_folder(root, fid)

    with session() as s:
        rows = s.exec(select(Track).where(Track.library_folder_id == fid)).all()
        assert [Path(r.path).name for r in rows] == ["keep.wav"]


def test_filename_filter_does_not_prune_matching_directory(folder, monkeypatch):
    fid, root = folder
    path = root / "Live" / "track.wav"
    _make_wav(path)
    _make_wav(root / "Live" / "Live recording.wav")
    (root / "directory.wav").symlink_to(path.parent, target_is_directory=True)
    monkeypatch.setattr(
        scanner,
        "settings",
        lambda: SimpleNamespace(
            scan_filter_patterns=["^Live"],
            scan_exclude_dirs=[],
            scan_exclude_files=[],
        ),
    )
    monkeypatch.setattr(
        scanner, "read_existing", lambda p: {"title": Path(p).stem}
    )

    assert scan_folder(root, fid) == 1
    with session() as s:
        rows = s.exec(select(Track).where(Track.library_folder_id == fid)).all()
    assert [row.path for row in rows] == [str(path)]


@pytest.mark.skipif(not hasattr(scanner.os, "mkfifo"), reason="requires POSIX FIFOs")
def test_scan_skips_audio_named_fifo(folder, monkeypatch):
    fid, root = folder
    fifo = root / "stream.wav"
    scanner.os.mkfifo(fifo)
    monkeypatch.setattr(scanner, "read_existing", lambda p: {"title": p.stem})

    assert scan_folder(root, fid) == 0


@pytest.mark.parametrize("root_exists", [False, True])
def test_unavailable_or_empty_mount_preserves_tracks_and_job_links(tmp_path, root_exists):
    root = tmp_path / "mount"
    root.mkdir()
    with session() as s:
        folder = LibraryFolder(path=str(root), label="mount")
        track = Track(path=str(root / "protected.wav"), library_folder_id=None, protected=True)
        s.add(folder)
        s.commit()
        s.refresh(folder)
        track.library_folder_id = folder.id
        s.add(track)
        s.commit()
        s.refresh(track)
        job = Job(
            source_path=track.path,
            original_name="protected.wav",
            status=JobStatus.done,
            track_id=track.id,
        )
        s.add(job)
        s.commit()
        folder_id, track_id, job_id = folder.id, track.id, job.id

    if not root_exists:
        root.rmdir()
    with pytest.raises(OSError):
        scan_folder(root, folder_id)

    with session() as s:
        track = s.get(Track, track_id)
        assert track is not None and track.protected
        assert s.get(Job, job_id).track_id == track_id
        s.delete(s.get(Job, job_id))
        s.delete(track)
        s.delete(s.get(LibraryFolder, folder_id))
        s.commit()


def test_scan_refuses_mass_prune_and_preserves_job_links(folder, monkeypatch):
    fid, root = folder
    keep = root / "keep.wav"
    _make_wav(keep)
    monkeypatch.setattr(
        scanner, "read_existing",
        lambda path: {"title": Path(path).stem, "artist": "Test"},
    )
    with session() as s:
        tracks = [
            Track(path=str(path), library_folder_id=fid, protected=(index == 1))
            for index, path in enumerate(
                [keep, root / "gone-1.wav", root / "gone-2.wav", root / "gone-3.wav"]
            )
        ]
        s.add_all(tracks)
        s.commit()
        for track in tracks:
            s.refresh(track)
        job = Job(
            source_path=tracks[1].path,
            original_name="gone-1.wav",
            status=JobStatus.done,
            track_id=tracks[1].id,
        )
        s.add(job)
        s.commit()
        track_ids = [track.id for track in tracks]
        job_id = job.id

    with pytest.raises(OSError, match="refusing suspicious mass pruning"):
        scan_folder(root, fid)

    with session() as s:
        assert all(s.get(Track, track_id) for track_id in track_ids)
        assert s.get(Job, job_id).track_id == track_ids[1]
        s.delete(s.get(Job, job_id))
        s.commit()
