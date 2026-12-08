from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlmodel import select

from dragontag.app.config import UserSettings
from dragontag.app.db import session
from dragontag.app.library import actions
from dragontag.app.models import LibraryFolder, Track
from dragontag.app.tasks import TaskCancelled


@pytest.fixture
def library_roots(tmp_path, monkeypatch):
    roots = [tmp_path / "first", tmp_path / "second"]
    for root in roots:
        root.mkdir()
    with session() as s:
        folders = [LibraryFolder(path=str(root), label=root.name) for root in roots]
        s.add_all(folders)
        s.commit()
        for folder in folders:
            s.refresh(folder)
        ids = [folder.id for folder in folders]

    real_session = actions.session

    class Rows:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

    class SessionProxy:
        def __init__(self, delegate):
            self.delegate = delegate

        def exec(self, statement):
            result = self.delegate.exec(statement)
            descriptions = getattr(statement, "column_descriptions", [])
            if descriptions and descriptions[0].get("entity") is LibraryFolder:
                return Rows([
                    row for row in result.all()
                    if any(Path(row.path).is_relative_to(root) for root in roots)
                ])
            return result

    @contextmanager
    def isolated_session():
        with real_session() as s:
            yield SessionProxy(s)

    # The DB is shared across the suite; keep this walk scoped to this fixture's
    # configured roots while leaving Track protection queries on the real DB.
    monkeypatch.setattr(actions, "session", isolated_session)
    yield roots, ids
    with session() as s:
        for track in s.exec(
            select(Track).where(Track.library_folder_id.in_(ids))
        ).all():
            s.delete(track)
        for folder_id in ids:
            folder = s.get(LibraryFolder, folder_id)
            if folder:
                s.delete(folder)
        s.commit()


def _add_track(folder_id: int, path: Path, *, protected=False) -> None:
    with session() as s:
        s.add(Track(
            library_folder_id=folder_id,
            path=str(path),
            protected=protected,
        ))
        s.commit()


def _repair_fakes(monkeypatch):
    audio_calls = []

    def repair_audio(path):
        audio_calls.append(path)
        data = path.read_bytes()
        if data.startswith(b"old"):
            path.write_bytes(data.replace(b"old", b"new", 1))
            return 1
        return 0

    monkeypatch.setattr(
        "dragontag.app.tagging.partial.repair_embedded_ttml", repair_audio
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_format.repair_ttml_paragraph_starts",
        lambda text: text.replace('begin="0"', 'begin="1"'),
    )
    return audio_calls


def _settings(monkeypatch, **values):
    cfg = UserSettings(**values)
    monkeypatch.setattr("dragontag.app.config.settings", lambda: cfg)
    return cfg


def test_repairs_all_roots_unindexed_audio_and_sidecars_once_on_overlapping_roots(
    library_roots, tmp_path, monkeypatch
):
    roots, ids = library_roots
    nested = roots[0] / "nested"
    nested.mkdir()
    with session() as s:
        folder = LibraryFolder(path=str(nested), label="nested")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        nested_id = folder.id
        ids.append(nested_id)

    first = roots[0] / "first.flac"
    second = nested / "second.FLAC"
    third = roots[1] / "third.mp3"
    sidecar = roots[1] / "third.TTML"
    for path in (first, second, third):
        path.write_bytes(b"old audio")
    sidecar.write_text('<p begin="0">words</p>', encoding="utf-8")
    calls = _repair_fakes(monkeypatch)
    _settings(monkeypatch)

    ctx = Mock()
    result = actions.repair_ttml_all_libraries(ctx)

    assert result == {
        "scanned": 4,
        "repaired_audio": 3,
        "repaired_sidecars": 1,
        "unchanged": 0,
        "skips": 0,
        "failures": 0,
    }
    assert len(calls) == 3
    assert sidecar.read_text(encoding="utf-8") == '<p begin="1">words</p>'
    assert result["repaired_audio"] + result["repaired_sidecars"] == 4
    ctx.log.assert_any_call(f"Scanning {roots[0]}")
    ctx.log.assert_any_call(f"Scanning {roots[1]}")
    ctx.log.assert_any_call(f"Repaired TTML: {first}")
    ctx.log.assert_any_call(f"Repaired TTML: {sidecar}")

    # The walk includes unindexed files but does not populate or refresh Track rows.
    with session() as s:
        assert not s.exec(select(Track).where(Track.path.in_(
            [str(first), str(second), str(third)]
        ))).all()

    rerun = actions.repair_ttml_all_libraries()
    assert rerun["repaired_audio"] == rerun["repaired_sidecars"] == 0
    assert rerun["unchanged"] == 4


def test_repair_can_be_limited_to_the_selected_library_folder(
    library_roots, monkeypatch
):
    roots, ids = library_roots
    first = roots[0] / "first.flac"
    second = roots[1] / "second.flac"
    first.write_bytes(b"old audio")
    second.write_bytes(b"old audio")
    _repair_fakes(monkeypatch)
    _settings(monkeypatch)

    result = actions.repair_ttml_all_libraries(folder_id=ids[0])

    assert result["scanned"] == 1
    assert result["repaired_audio"] == 1
    assert first.read_bytes() == b"new audio"
    assert second.read_bytes() == b"old audio"


def test_protection_and_scan_filters_skip_audio_sidecars_and_directories(
    library_roots, monkeypatch
):
    roots, ids = library_roots
    protected_audio = roots[0] / "protected.flac"
    protected_sidecar = roots[0] / "protected.ttml"
    excluded_audio = roots[0] / "excluded.mp3"
    excluded_sidecar = roots[0] / "excluded.TTML"
    excluded_peer = roots[0] / "peer.flac"
    peer_sidecar = roots[0] / "peer.ttml"
    hidden_dir = roots[1] / "hidden"
    hidden_dir.mkdir()
    hidden_audio = hidden_dir / "visible.flac"
    hidden_sidecar = hidden_dir / "visible.ttml"
    for path in (protected_audio, excluded_audio, hidden_audio):
        path.write_bytes(b"old audio")
    excluded_peer.write_bytes(b"old audio")
    for path in (
        protected_sidecar, excluded_sidecar, peer_sidecar, hidden_sidecar
    ):
        path.write_text('<p begin="0">text</p>', encoding="utf-8")
    _add_track(ids[0], protected_audio, protected=True)
    _add_track(ids[0], excluded_audio)
    _add_track(ids[1], hidden_audio)
    calls = _repair_fakes(monkeypatch)
    _settings(
        monkeypatch,
        scan_filter_patterns=[r"excluded"],
        scan_exclude_dirs=[str(hidden_dir)],
        scan_exclude_files=[str(excluded_peer)],
    )

    result = actions.repair_ttml_all_libraries()

    assert protected_audio.read_bytes() == b"old audio"
    assert protected_sidecar.read_text(encoding="utf-8") == '<p begin="0">text</p>'
    assert excluded_audio.read_bytes() == b"old audio"
    assert excluded_sidecar.read_text(encoding="utf-8") == '<p begin="0">text</p>'
    assert peer_sidecar.read_text(encoding="utf-8") == '<p begin="0">text</p>'
    assert hidden_audio.read_bytes() == b"old audio"
    assert hidden_sidecar.read_text(encoding="utf-8") == '<p begin="0">text</p>'
    assert len(calls) == 0
    assert result["skips"] >= 6
    assert result["repaired_audio"] == result["repaired_sidecars"] == 0


def test_symlinks_hardlinks_and_quarantine_are_skipped(
    library_roots, tmp_path, monkeypatch
):
    roots, _ids = library_roots
    root = roots[0]
    outside_dir = tmp_path / "outside-target"
    outside_dir.mkdir()
    outside = outside_dir / "outside.flac"
    outside.write_bytes(b"old outside")
    (root / "linked.flac").symlink_to(outside)
    (root / "outside-dir").symlink_to(outside_dir, target_is_directory=True)

    shared = root / "shared.flac"
    hardlink = root / "hardlink.flac"
    shared.write_bytes(b"old shared")
    os.link(shared, hardlink)
    trash = root / ".dragontag-trash"
    trash.mkdir()
    quarantined = trash / "trash.flac"
    quarantined.write_bytes(b"old trash")

    configured_trash = tmp_path / "configured-trash"
    configured_trash.mkdir()
    (root / "configured-trash").symlink_to(
        configured_trash, target_is_directory=True
    )
    (configured_trash / "not-followed.flac").write_bytes(b"old configured")

    _repair_fakes(monkeypatch)
    _settings(monkeypatch)

    result = actions.repair_ttml_all_libraries()

    assert outside.read_bytes() == b"old outside"
    assert shared.read_bytes() == hardlink.read_bytes() == b"old shared"
    assert quarantined.read_bytes() == b"old trash"
    assert (configured_trash / "not-followed.flac").read_bytes() == b"old configured"
    assert result["skips"] >= 3
    assert result["repaired_audio"] == 0


@pytest.mark.parametrize("configured", [False, True])
def test_quarantine_skips_its_tree_and_library_roots_inside_it(
    library_roots, monkeypatch, configured
):
    roots, ids = library_roots
    quarantine = roots[0] / ("safe-trash" if configured else ".dragontag-trash")
    nested_library = quarantine / "nested-library"
    nested_library.mkdir(parents=True)
    quarantined = quarantine / "inside.flac"
    nested = nested_library / "also-inside.flac"
    quarantined.write_bytes(b"old")
    nested.write_bytes(b"old")
    with session() as s:
        folder = LibraryFolder(path=str(nested_library), label="nested trash")
        s.add(folder)
        s.commit()
        folder_id = folder.id
        ids.append(folder_id)

    calls = _repair_fakes(monkeypatch)
    _settings(monkeypatch, quarantine_path=str(quarantine) if configured else "")

    result = actions.repair_ttml_all_libraries()

    assert not calls
    assert result["scanned"] == 0
    assert quarantined.read_bytes() == nested.read_bytes() == b"old"


def test_walk_ignores_atomic_write_temporary_files(library_roots, monkeypatch):
    roots, _ids = library_roots
    audio = roots[0] / ".dgtag-in-progress.flac"
    audio.write_bytes(b"old")
    sidecar = roots[1] / ".dgtag-in-progress.ttml"
    sidecar.write_text('<p begin="0">text</p>', encoding="utf-8")
    calls = _repair_fakes(monkeypatch)
    _settings(monkeypatch)

    assert actions.repair_ttml_all_libraries()["scanned"] == 0
    assert not calls
    assert audio.read_bytes() == b"old"
    assert sidecar.read_text(encoding="utf-8") == '<p begin="0">text</p>'


def test_inaccessible_root_is_logged_and_other_roots_are_still_repaired(
    library_roots, monkeypatch
):
    roots, _ids = library_roots
    roots[0].rmdir()
    audio = roots[1] / "available.flac"
    audio.write_bytes(b"old audio")
    _repair_fakes(monkeypatch)
    _settings(monkeypatch)

    result = actions.repair_ttml_all_libraries()

    assert audio.read_bytes() == b"new audio"
    assert result["repaired_audio"] == 1
    assert result["failures"] >= 1


def test_fails_when_no_library_root_is_accessible(library_roots, monkeypatch):
    _settings(monkeypatch)

    def inaccessible(_path):
        raise PermissionError("unavailable")

    monkeypatch.setattr(actions.os, "scandir", inaccessible)

    with pytest.raises(OSError, match="No configured library root is accessible"):
        actions.repair_ttml_all_libraries()


def test_sidecar_preserves_bom_skips_unsupported_encoding_and_does_not_stage_unchanged(
    library_roots, monkeypatch
):
    roots, _ids = library_roots
    bom_file = roots[0] / "bom.ttml"
    unsupported = roots[1] / "unsupported.ttml"
    unchanged = roots[1] / "unchanged.ttml"
    original = b'\xef\xbb\xbf<p begin="0">word</p>'
    bom_file.write_bytes(original)
    unsupported.write_bytes(b"\xff\xfe<p begin='0'>word</p>")
    unchanged.write_text('<p begin="1">word</p>', encoding="utf-8")
    os.utime(bom_file, (1, 1))
    _settings(monkeypatch)
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_format.repair_ttml_paragraph_starts",
        lambda text: text.replace('begin="0"', 'begin="1"'),
    )
    atomic_calls = []
    from dragontag.app.tagging.writers import _atomic

    real_atomic_inplace = _atomic.atomic_inplace

    def spy_atomic_inplace(path):
        atomic_calls.append(path)
        return real_atomic_inplace(path)

    monkeypatch.setattr(_atomic, "atomic_inplace", spy_atomic_inplace)

    result = actions.repair_ttml_all_libraries()

    assert bom_file.read_bytes() == b'\xef\xbb\xbf<p begin="1">word</p>'
    assert bom_file.stat().st_mtime_ns > 1_000_000_000
    assert unsupported.read_bytes().startswith(b"\xff\xfe")
    assert len(atomic_calls) == 1
    assert result["repaired_sidecars"] == 1
    assert result["unchanged"] == 1
    assert result["skips"] == 1


def test_sidecar_counts_replacement_when_atomic_write_raises_after_replace(
    library_roots, monkeypatch
):
    from contextlib import contextmanager

    roots, _ids = library_roots
    sidecar = roots[0] / "after-replace.ttml"
    sidecar.write_text('<p begin="0">word</p>', encoding="utf-8")
    _settings(monkeypatch)
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_format.repair_ttml_paragraph_starts",
        lambda text: text.replace('begin="0"', 'begin="1"'),
    )
    from dragontag.app.tagging.writers import _atomic

    real_atomic_inplace = _atomic.atomic_inplace

    @contextmanager
    def replace_then_raise(path):
        with real_atomic_inplace(path) as temp:
            yield temp
        raise OSError("directory sync failed after replace")

    monkeypatch.setattr(_atomic, "atomic_inplace", replace_then_raise)

    result = actions.repair_ttml_all_libraries()

    assert sidecar.read_text(encoding="utf-8") == '<p begin="1">word</p>'
    assert result["repaired_sidecars"] == 1
    assert result["failures"] == 0


def test_sidecar_skips_if_audio_association_changes_before_lock(
    library_roots, monkeypatch
):
    from contextlib import contextmanager

    roots, _ids = library_roots
    sidecar = roots[0] / "late.ttml"
    candidate = roots[0] / "late.flac"
    sidecar.write_text('<p begin="0">word</p>', encoding="utf-8")
    _settings(monkeypatch)
    monkeypatch.setattr(
        "dragontag.app.tagging.lyrics_format.repair_ttml_paragraph_starts",
        lambda text: text.replace('begin="0"', 'begin="1"'),
    )
    real_paths_lock = actions.filelock.paths_lock
    injected = False

    @contextmanager
    def add_association(paths):
        nonlocal injected
        if not injected:
            candidate.write_bytes(b"new audio")
            injected = True
        with real_paths_lock(paths) as locked:
            yield locked

    monkeypatch.setattr(actions.filelock, "paths_lock", add_association)

    result = actions.repair_ttml_all_libraries()

    assert injected
    assert sidecar.read_text(encoding="utf-8") == '<p begin="0">word</p>'
    assert result["repaired_sidecars"] == 0
    assert result["skips"] == 1


def test_cancellation_keeps_completed_repairs_and_rerun_is_safe(
    library_roots, monkeypatch
):
    roots, _ids = library_roots
    first, second = roots[0] / "a.flac", roots[0] / "b.flac"
    first.write_bytes(b"old a")
    second.write_bytes(b"old b")
    state = {"mutated": False}

    def repair_audio(path):
        if path.read_bytes().startswith(b"old"):
            path.write_bytes(path.read_bytes().replace(b"old", b"new", 1))
            state["mutated"] = True
            return 1
        return 0

    monkeypatch.setattr(
        "dragontag.app.tagging.partial.repair_embedded_ttml", repair_audio
    )
    _settings(monkeypatch)

    class CancellingContext:
        def phase(self, *_args, **_kwargs):
            pass

        def check_cancelled(self):
            if state["mutated"]:
                raise TaskCancelled()

        def progress(self, *_args, **_kwargs):
            pass

        def log(self, _line):
            pass

    with pytest.raises(TaskCancelled):
        actions.repair_ttml_all_libraries(ctx=CancellingContext())
    assert first.read_bytes() == b"new a"
    assert second.read_bytes() == b"old b"

    resumed = actions.repair_ttml_all_libraries()
    assert resumed["repaired_audio"] == 1
    finished = actions.repair_ttml_all_libraries()
    assert finished["repaired_audio"] == 0
    assert finished["unchanged"] == 2
