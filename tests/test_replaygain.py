from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlmodel import select

from dragontag.app import db
from dragontag.app.library import actions
from dragontag.app.models import LibraryFolder, Track


@pytest.fixture()
def folder(tmp_path):
    album = tmp_path / "Artist" / "Album"
    album.mkdir(parents=True)
    paths = [album / "01.wav", album / "Disc 2" / "02.wav"]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio")
    with db.session() as s:
        row = LibraryFolder(path=str(tmp_path), label="test")
        s.add(row)
        s.commit()
        s.refresh(row)
        folder_id = row.id
        s.add_all([
            Track(path=str(paths[0]), library_folder_id=folder_id),
            Track(path=str(paths[1]), library_folder_id=folder_id, protected=True),
        ])
        s.commit()
    yield folder_id
    with db.session() as s:
        for track in s.exec(
            select(Track).where(Track.library_folder_id == folder_id)
        ).all():
            s.delete(track)
        row = s.get(LibraryFolder, folder_id)
        if row:
            s.delete(row)
        s.commit()


def test_replaygain_skips_album_with_any_protected_track(folder, monkeypatch):
    called = []
    monkeypatch.setattr(actions, "_find_replaygain_tool", lambda: "/usr/bin/rsgain")
    monkeypatch.setattr(
        actions,
        "subprocess",
        SimpleNamespace(run=lambda *args, **kwargs: called.append(args)),
    )

    assert actions.recompute_replaygain(folder) == {
        "ok": True,
        "albums": 2,
        "failed": 0,
        "skipped_protected": 2,
    }
    assert called == []


def test_replaygain_passes_only_locked_indexed_files(folder, tmp_path, monkeypatch):
    album = tmp_path / "Other" / "Album"
    audio = album / "01.wav"
    alias = album / "alias.wav"
    album.mkdir(parents=True)
    audio.write_bytes(b"audio")
    alias.symlink_to(audio)
    (album / "unindexed.wav").write_bytes(b"audio")
    with db.session() as s:
        s.add_all([
            Track(path=str(audio), library_folder_id=folder),
            Track(path=str(alias), library_folder_id=folder),
        ])
        s.commit()

    lock_paths = []
    called = []
    events = []

    @contextmanager
    def fake_path_lock(key):
        lock_paths.append(key)
        yield

    monkeypatch.setattr(actions.filelock, "_lock_for_key", fake_path_lock)
    monkeypatch.setattr(actions, "_find_replaygain_tool", lambda: "/usr/bin/rsgain")
    monkeypatch.setattr(
        actions,
        "subprocess",
        SimpleNamespace(
            run=lambda *args, **kwargs: (
                called.append(args)
                or events.append("subprocess")
                or SimpleNamespace(returncode=0, stderr="")
            ),
        ),
    )
    ctx = SimpleNamespace(
        phase=lambda message, **_kwargs: events.append(("phase", message)),
        progress=lambda *_args, **_kwargs: None,
        check_cancelled=lambda: None,
        log=lambda _line: None,
    )

    result = actions.recompute_replaygain(folder, ctx)

    assert result["failed"] == 0
    assert called == [(["/usr/bin/rsgain", "custom", "-a", "-s", "i", "-c", "p", str(audio.resolve())],)]
    assert lock_paths == [actions.filelock._key(audio)]
    assert events.index(("phase", "Computing ReplayGain by album folder")) < events.index(
        "subprocess"
    )
