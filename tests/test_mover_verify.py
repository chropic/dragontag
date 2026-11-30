"""Mover hardening — samefile TOCTOU, verified copies, no-clobber publish."""
import os
from errno import EXDEV
from pathlib import Path

import pytest

from dragontag.app.library import mover
from dragontag.app.library.mover import move, write_cover_jpg


@pytest.mark.parametrize(("overwrite", "operation"), [(False, "link"), (True, "rename")])
def test_move_falls_back_when_equal_device_ids_hide_a_mount_boundary(
    tmp_path, monkeypatch, overwrite, operation,
):
    source = tmp_path / "incoming.flac"
    destination = tmp_path / "out" / "song.flac"
    source.write_bytes(b"incoming")
    original = getattr(os, operation)

    def cross_mount(src, dst, *args, **kwargs):
        if Path(src) == source:
            raise OSError(EXDEV, "separate bind mounts")
        return original(src, dst, *args, **kwargs)

    monkeypatch.setattr(mover.os, operation, cross_mount)

    assert move(source, destination, overwrite=overwrite).moved
    assert destination.read_bytes() == b"incoming"
    assert not source.exists()


def test_verified_copy_does_not_unlink_a_replacement_source(tmp_path, monkeypatch):
    source = tmp_path / "incoming.flac"
    destination = tmp_path / "out" / "song.flac"
    replacement = tmp_path / "replacement"
    source.write_bytes(b"incoming")
    replacement.write_bytes(b"new file")
    copy = mover.shutil.copy2

    def copy_and_replace(src, dst):
        copy(src, dst)
        replacement.replace(source)

    monkeypatch.setattr(mover, "_same_filesystem", lambda *_: False)
    monkeypatch.setattr(mover.shutil, "copy2", copy_and_replace)
    with pytest.raises(OSError, match="Move source changed"):
        move(source, destination)
    assert source.read_bytes() == b"new file"
    assert destination.read_bytes() == b"incoming"


def test_samefile_does_not_raise_when_source_vanishes(tmp_path: Path, monkeypatch):
    # destination exists, and os.path.samefile blows up as if the source was
    # deleted between the exists() check and the samefile() call. move() must
    # not propagate that — it treats the paths as different files.
    dest = tmp_path / "d.flac"
    dest.write_bytes(b"existing")
    src = tmp_path / "s.flac"
    src.write_bytes(b"incoming")

    def boom(a, b):
        raise FileNotFoundError("source vanished")

    monkeypatch.setattr(os.path, "samefile", boom)
    # Different file already at dest, overwrite defaults to False → conflict,
    # but crucially no exception escapes.
    result = move(src, dest)
    assert result.conflict is True
    assert src.exists()


@pytest.mark.parametrize("overwrite", [False, True])
def test_cross_volume_size_mismatch_preserves_source_and_destination(
    tmp_path: Path, monkeypatch, overwrite: bool
):
    src = tmp_path / "a.flac"
    src.write_bytes(b"x" * 100)
    dest = tmp_path / "out" / "a.flac"
    if overwrite:
        dest.parent.mkdir()
        dest.write_bytes(b"old-content")

    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)

    def fake_copy(s, d):
        Path(d).write_bytes(b"x" * 40)  # Simulate a truncated cross-FS copy.

    monkeypatch.setattr(mover.shutil, "copy2", fake_copy)
    with pytest.raises(OSError, match="verification failed"):
        move(src, dest, overwrite=overwrite)

    assert src.read_bytes() == b"x" * 100
    if overwrite:
        assert dest.read_bytes() == b"old-content"
    else:
        assert not dest.exists()
    assert not list(dest.parent.glob(".dgmove-*"))


@pytest.mark.parametrize("overwrite", [False, True])
def test_cross_volume_move_verifies_copy_before_removing_source(
    tmp_path: Path, monkeypatch, overwrite: bool
):
    src = tmp_path / "incoming.flac"
    src.write_bytes(b"incoming-content")
    dest = tmp_path / "out" / "song.flac"
    if overwrite:
        dest.parent.mkdir()
        dest.write_bytes(b"old-content")
    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)

    copy2 = mover.shutil.copy2

    def assert_source_survives_copy(s, d):
        assert Path(s).read_bytes() == b"incoming-content"
        result = copy2(s, d)
        assert Path(s).read_bytes() == b"incoming-content"
        return result

    monkeypatch.setattr(mover.shutil, "copy2", assert_source_survives_copy)

    result = move(src, dest, overwrite=overwrite)

    assert result.moved is True
    assert dest.read_bytes() == b"incoming-content"
    assert not src.exists()
    assert not list(dest.parent.glob(".dgmove-*"))


def test_cross_volume_no_overwrite_publish_does_not_clobber_racing_destination(
    tmp_path: Path, monkeypatch
):
    src = tmp_path / "incoming.flac"
    src.write_bytes(b"incoming-content")
    dest = tmp_path / "out" / "song.flac"
    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)
    link = os.link

    def create_racing_destination(source, destination, *args, **kwargs):
        Path(destination).write_bytes(b"racing-content")
        return link(source, destination, *args, **kwargs)

    monkeypatch.setattr(mover.os, "link", create_racing_destination)

    result = move(src, dest)

    assert result.moved is False
    assert result.conflict is True
    assert src.read_bytes() == b"incoming-content"
    assert dest.read_bytes() == b"racing-content"
    assert not list(dest.parent.glob(".dgmove-*"))


def test_cross_volume_overwrite_replaces_destination_created_mid_move(
    tmp_path: Path, monkeypatch
):
    src = tmp_path / "incoming.flac"
    src.write_bytes(b"incoming-content")
    dest = tmp_path / "out" / "song.flac"
    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)
    replace = os.replace

    def create_racing_destination(source, destination):
        Path(destination).write_bytes(b"racing-content")
        return replace(source, destination)

    monkeypatch.setattr(mover.os, "replace", create_racing_destination)

    result = move(src, dest, overwrite=True)

    assert result.moved is True
    assert dest.read_bytes() == b"incoming-content"
    assert not src.exists()
    assert not list(dest.parent.glob(".dgmove-*"))


@pytest.mark.parametrize("overwrite", [False, True])
def test_cross_volume_source_unlink_failure_keeps_incoming_file(
    tmp_path: Path, monkeypatch, overwrite: bool
):
    src = tmp_path / "incoming.flac"
    src.write_bytes(b"incoming-content")
    dest = tmp_path / "out" / "song.flac"
    if overwrite:
        dest.parent.mkdir()
        dest.write_bytes(b"old-content")
    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)

    unlink = Path.unlink

    def fail_source_unlink(path, *args, **kwargs):
        if path == src:
            raise PermissionError("simulated source cleanup failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_source_unlink)
    with pytest.raises(PermissionError, match="source cleanup failure"):
        move(src, dest, overwrite=overwrite)

    assert src.read_bytes() == b"incoming-content"
    if overwrite:
        # The staged replace already committed; keep both incoming copies.
        assert dest.read_bytes() == b"incoming-content"
    else:
        # No-overwrite rolls back its publish when source removal fails.
        assert not dest.exists()
    assert not list(dest.parent.glob(".dgmove-*"))


def test_overwrite_failure_does_not_destroy_existing_destination(tmp_path: Path, monkeypatch):
    """A failed staged overwrite must keep the existing destination."""
    dest = tmp_path / "b.flac"
    dest.write_bytes(b"old-content")
    src = tmp_path / "a.flac"
    src.write_bytes(b"new-content")
    monkeypatch.setattr(mover, "_same_filesystem", lambda source, destination: False)

    def boom(s, d):
        raise OSError("simulated final replace failure")

    monkeypatch.setattr(mover.os, "replace", boom)

    with pytest.raises(OSError, match="simulated final replace failure"):
        move(src, dest, overwrite=True)

    assert dest.read_bytes() == b"old-content"
    assert src.exists()
    assert not list(tmp_path.glob(".dgmove-*"))


def test_overwrite_replaces_destination_on_success(tmp_path: Path):
    dest = tmp_path / "b.flac"
    dest.write_bytes(b"old-content")
    src = tmp_path / "a.flac"
    src.write_bytes(b"new-content")

    result = move(src, dest, overwrite=True)

    assert result.moved is True
    assert dest.read_bytes() == b"new-content"
    assert not src.exists()
    assert not list(tmp_path.glob(".dgmove-*"))


def test_lyric_sidecar_reports_no_move_when_destination_races(tmp_path: Path, monkeypatch):
    audio = tmp_path / "song.flac"
    audio.write_bytes(b"audio")
    source = audio.with_suffix(".lrc")
    destination = (tmp_path / "renamed.flac").with_suffix(".lrc")
    source.write_text("lyrics", encoding="utf-8")

    def race(_source, dest, **_kwargs):
        Path(dest).write_text("other lyrics", encoding="utf-8")
        return mover.MoveResult(moved=False, destination=dest, conflict=True)

    monkeypatch.setattr(
        mover, "move", race,
    )

    assert mover.move_lyric_sidecar(audio, tmp_path / "renamed.flac") is False
    assert source.read_text(encoding="utf-8") == "lyrics"
    assert destination.read_text(encoding="utf-8") == "other lyrics"


def test_write_cover_jpg_is_atomic_and_leaves_no_temp(tmp_path: Path):
    folder = tmp_path / "Album"
    out = write_cover_jpg(folder, b"\xff\xd8jpegdata", min_overwrite_pixels=0, new_width=500)
    assert out == folder / "cover.jpg"
    assert out.read_bytes() == b"\xff\xd8jpegdata"
    assert not list(folder.glob(".dgcover-*"))


def test_write_cover_jpg_respects_min_overwrite(tmp_path: Path):
    folder = tmp_path / "Album"
    folder.mkdir()
    (folder / "cover.jpg").write_bytes(b"hi-res")
    # New image narrower than the threshold → keep the curated one.
    out = write_cover_jpg(folder, b"small", min_overwrite_pixels=1000, new_width=300)
    assert out is None
    assert (folder / "cover.jpg").read_bytes() == b"hi-res"
