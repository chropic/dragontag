"""Safely rebuild the Track index from every configured library root.

Unlike ``scanner.scan_folder``, this service validates a complete inventory
before changing the database. It reads audio metadata only; it never writes,
moves, or deletes files.
"""
from __future__ import annotations

import os
from collections import Counter
from itertools import batched
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG

from sqlalchemy import text
from sqlmodel import select

from ..config import env, settings
from ..db import session
from ..identify.existing_tags import read as read_existing
from ..ingest.pipeline import SUPPORTED_EXTS
from ..models import (
    ACTIVE_JOB_STATUSES,
    HealthItem,
    IncompleteAlbum,
    Job,
    LibraryFolder,
    Track,
)
from ..timeutil import now_utc
from . import filelock
from .filters import is_path_excluded
from .scanner import _track_fields


def _overlaps(first: Path, second: Path) -> bool:
    return (
        first == second
        or first.is_relative_to(second)
        or second.is_relative_to(first)
    )


def _signature(info) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _path_signature(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    if S_ISLNK(info.st_mode) or not S_ISREG(info.st_mode):
        raise OSError(f"Audio file changed or is not a regular file: {path}")
    return _signature(info)


def _validate_root(folder: LibraryFolder, cfg) -> tuple[Path, Path, list[str]]:
    if not folder.path or not Path(folder.path).is_absolute():
        raise OSError(f"Library root must be an absolute path: {folder.path!r}")

    root = Path(os.path.abspath(folder.path))
    if root != Path(folder.path):
        raise OSError(f"Library root must be a normalized absolute path: {folder.path}")
    try:
        info = root.lstat()
        if S_ISLNK(info.st_mode) or not S_ISDIR(info.st_mode):
            raise OSError(f"Library root is not a real directory: {root}")
        resolved = root.resolve(strict=True)
        if resolved == Path(resolved.anchor):
            raise OSError(f"Refusing filesystem root as a library: {root}")
        with os.scandir(root):
            pass
    except (OSError, RuntimeError) as exc:
        raise OSError(f"Library root is unavailable or unsafe: {root}") from exc

    protected = [
        path for path in (
            env().config_path,
            env().drop_path,
            env().staging_path,
            env().slskd_downloads_path,
        )
        if path is not None
    ]
    for path in protected:
        try:
            protected_path = Path(path).resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise OSError(f"Could not validate protected data paths for {root}") from exc
        if _overlaps(resolved, protected_path):
            raise OSError(f"Library root overlaps a protected data path: {root}")

    excluded_dirs = list(cfg.scan_exclude_dirs)
    quarantine = (cfg.quarantine_path or "").strip()
    quarantine_root = Path(quarantine) if quarantine else root / ".dragontag-trash"
    try:
        resolved_quarantine = quarantine_root.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise OSError(f"Could not resolve quarantine path for {root}") from exc
    if resolved.is_relative_to(resolved_quarantine):
        raise OSError(f"Library root is inside its quarantine directory: {root}")
    excluded_dirs.append(str(quarantine_root))
    return root, resolved, excluded_dirs


def _check_track_paths(
    tracks: list[Track], roots_by_folder: dict[int, tuple[Path, Path, list[str]]]
) -> None:
    for track in tracks:
        root_info = roots_by_folder.get(track.library_folder_id)
        if root_info is None or not Path(track.path).is_absolute():
            raise OSError(f"Indexed track has an unsafe path: {track.path}")
        try:
            resolved_path = Path(track.path).resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise OSError(f"Could not validate indexed path: {track.path}") from exc
        if not resolved_path.is_relative_to(root_info[1]):
            raise OSError(f"Indexed track is outside its configured root: {track.path}")


def _inventory_root(
    root_info: tuple[Path, Path, list[str]],
    cfg,
    ctx=None,
) -> tuple[
    set[str],
    list[tuple[Path, tuple[int, int, int, int]]],
    dict[Path, tuple[int, int, int, int]],
]:
    root, _resolved, excluded_dirs = root_info
    present: set[str] = set()
    audio: list[tuple[Path, tuple[int, int, int, int]]] = []
    directories: dict[Path, tuple[int, int, int, int]] = {}
    pending = [root]

    while pending:
        if ctx:
            ctx.check_cancelled()
        directory = pending.pop()
        try:
            before = directory.stat(follow_symlinks=False)
            with os.scandir(directory) as entries:
                entries = sorted(entries, key=lambda entry: entry.name)
                after = directory.stat(follow_symlinks=False)
        except OSError as exc:
            raise OSError(f"Could not completely scan library directory: {directory}") from exc
        if not S_ISDIR(after.st_mode) or _signature(before) != _signature(after):
            raise OSError(f"Library changed during rebuild: {directory}")
        directories[directory] = _signature(after)

        child_dirs: list[Path] = []
        for entry in entries:
            if ctx:
                ctx.check_cancelled()
            path = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise OSError(f"Could not inspect library entry: {path}") from exc
            if S_ISLNK(info.st_mode):
                raise OSError(f"Symbolic links are not safe in a rebuild inventory: {path}")
            if S_ISDIR(info.st_mode):
                if (
                    not entry.name.startswith(".dragontag-trash")
                    and not is_path_excluded(path, [], excluded_dirs)
                ):
                    child_dirs.append(path)
                continue

            present.add(str(path))
            if (
                S_ISREG(info.st_mode)
                and path.suffix.lower() in SUPPORTED_EXTS
                and not is_path_excluded(
                    path,
                    cfg.scan_filter_patterns,
                    excluded_dirs,
                    cfg.scan_exclude_files,
                )
            ):
                audio.append((path, _signature(info)))
        pending.extend(reversed(child_dirs))

    return present, audio, directories


def rebuild_library_index(ctx=None) -> dict[str, int]:
    """Reconcile every configured folder from a complete, readable inventory.

    Returns counts: ``folders``, ``scanned`` (audio metadata reads), ``created``,
    ``updated``, ``pruned``, ``health_invalidated``, and
    ``incomplete_marked_stale``. Pass a ``TaskCtx`` when running as a tracked
    task, for cancellation, progress, and log reporting.

    Discovery and metadata reads finish before the database transaction starts.
    All upserts, reference detaches, pruning, and snapshot invalidation then
    commit together; an unreadable/unsafe root, suspicious mass disappearance,
    cancellation, or database error leaves the old index and snapshots intact.
    """
    if ctx:
        ctx.phase("Loading the current library index")
    cfg = settings()
    with session() as s:
        folders = s.exec(
            select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)
        ).all()
        folder_rows = [(folder.id, folder.path) for folder in folders]
        folder_ids = [folder.id for folder in folders]
        old_tracks = (
            s.exec(select(Track).where(Track.library_folder_id.in_(folder_ids))).all()
            if folder_ids else []
        )
        old_track_rows = {
            track.id: (track.path, track.library_folder_id) for track in old_tracks
        }
    if not folders:
        raise OSError("No configured library roots to rebuild")

    if ctx:
        ctx.phase("Validating configured library roots")
    roots_by_folder: dict[int, tuple[Path, Path, list[str]]] = {}
    resolved_roots: list[Path] = []
    for folder in folders:
        if folder.id is None:
            raise OSError("Configured library folder has no database ID")
        root_info = _validate_root(folder, cfg)
        root, resolved = root_info[0], root_info[1]
        if any(_overlaps(resolved, other) for other in resolved_roots):
            raise OSError(f"Configured library roots overlap: {root}")
        if is_path_excluded(root, [], root_info[2]):
            raise OSError(f"Configured library root is excluded from scanning: {root}")
        roots_by_folder[folder.id] = root_info
        resolved_roots.append(resolved)

    _check_track_paths(old_tracks, roots_by_folder)
    if ctx:
        ctx.log(f"Validating {len(folders)} configured library root(s)")

    present_by_folder: dict[int, set[str]] = {}
    directories: dict[Path, tuple[int, int, int, int]] = {}
    audio: list[tuple[int, Path, tuple[int, int, int, int]]] = []
    for index, folder in enumerate(folders, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.phase(
                "Inventorying library files",
                item=folder.label or Path(folder.path).name,
            )
            ctx.progress(
                index - 1,
                len(folders),
                item=folder.label or Path(folder.path).name,
            )
        present, found_audio, found_directories = _inventory_root(
            roots_by_folder[folder.id], cfg, ctx
        )
        present_by_folder[folder.id] = present
        directories.update(found_directories)
        audio.extend(
            (folder.id, path, signature) for path, signature in found_audio
        )

    records: dict[str, tuple[int, dict]] = {}
    lock_paths = [path for _folder_id, path, _signature_value in audio]
    lock_paths.extend(Path(track.path) for track in old_tracks)
    if ctx:
        ctx.phase("Reading audio metadata", item=f"{len(audio)} audio file(s)")
    with filelock.paths_lock(lock_paths):
        for folder_id, path, expected_signature in audio:
            if ctx:
                ctx.check_cancelled()
            if _path_signature(path) != expected_signature:
                raise OSError(f"Library changed during rebuild: {path}")
            try:
                raw = read_existing(path, strict=True)
            except Exception as exc:
                raise OSError(f"Could not read audio metadata: {path}") from exc
            if _path_signature(path) != expected_signature:
                raise OSError(f"Library changed during rebuild: {path}")
            if str(path) in records:
                raise OSError(f"Audio path appears in more than one library root: {path}")
            records[str(path)] = (folder_id, raw)
            if ctx:
                ctx.progress(len(records), len(audio), item=path.name)

        # Catch changes to early files while later files were being read, as
        # well as additions/removals during the walk.
        if ctx:
            ctx.phase("Verifying the scanned library inventory")
        for index, (_, path, expected_signature) in enumerate(audio, start=1):
            if ctx:
                ctx.check_cancelled()
            if _path_signature(path) != expected_signature:
                raise OSError(f"Library changed during rebuild: {path}")
            if ctx:
                ctx.progress(index, len(audio), item=path.name)
        if ctx:
            ctx.phase(
                "Verifying scanned directories",
                item=f"{len(directories)} director(ies)",
            )
        for index, (directory, expected_signature) in enumerate(
            directories.items(), start=1
        ):
            try:
                current = directory.stat(follow_symlinks=False)
            except OSError as exc:
                raise OSError(f"Library changed during rebuild: {directory}") from exc
            if _signature(current) != expected_signature:
                raise OSError(f"Library changed during rebuild: {directory}")
            if ctx:
                ctx.progress(index, len(directories), item=directory.name)

        # Existing rows under intentionally excluded directories are not in
        # the inventory. Check them directly before deciding what to prune.
        if ctx:
            ctx.phase(
                "Checking previously indexed paths",
                item=f"{len(old_tracks)} track(s)",
            )
        for index, track in enumerate(old_tracks, start=1):
            if ctx:
                ctx.check_cancelled()
            present = present_by_folder[track.library_folder_id]
            if track.path not in present:
                path = Path(track.path)
                try:
                    info = path.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as exc:
                    raise OSError(f"Could not verify indexed path: {path}") from exc
                if S_ISLNK(info.st_mode):
                    raise OSError(f"Symbolic links are not safe in a rebuild inventory: {path}")
                present.add(track.path)
            if ctx:
                ctx.progress(index, len(old_tracks), item=Path(track.path).name)

        if ctx:
            ctx.check_cancelled()
            ctx.phase("Applying library index updates", item="library index")

        with session() as s, s.begin():
            # Claim the SQLite write transaction before validating the index.
            s.execute(text("BEGIN IMMEDIATE"))
            if ctx and s.exec(select(Job.id).where(
                Job.id != ctx.job_id, Job.status.in_(ACTIVE_JOB_STATUSES),
            )).first() is not None:
                raise OSError("Another job started during the library-index rebuild; retry when idle")
            current_folders = s.exec(
                select(LibraryFolder).order_by(LibraryFolder.priority, LibraryFolder.id)
            ).all()
            if [(folder.id, folder.path) for folder in current_folders] != folder_rows:
                raise OSError("Configured library folders changed during rebuild; retry")

            current_tracks = s.exec(
                select(Track).where(Track.library_folder_id.in_(folder_ids))
            ).all()
            if {
                track.id: (track.path, track.library_folder_id)
                for track in current_tracks
            } != old_track_rows:
                raise OSError("Library index changed during rebuild; retry")

            missing_by_folder: dict[int, list[Track]] = {
                folder_id: [] for folder_id in folder_ids
            }
            for track in current_tracks:
                if track.path not in present_by_folder[track.library_folder_id]:
                    missing_by_folder[track.library_folder_id].append(track)

            indexed_counts = Counter(track.library_folder_id for track in current_tracks)
            scanned_counts = Counter(folder_id for folder_id, _ in records.values())
            for folder_id, missing in missing_by_folder.items():
                indexed = indexed_counts[folder_id]
                if indexed and not scanned_counts[folder_id]:
                    raise OSError(
                        f"{roots_by_folder[folder_id][0]}: scan found no audio files; "
                        "refusing to prune an unverifiable library"
                    )
                if indexed and (
                    len(missing) == indexed
                    or (indexed >= 3 and len(missing) * 3 >= indexed * 2)
                ):
                    raise OSError(
                        f"{roots_by_folder[folder_id][0]}: "
                        f"scan would prune {len(missing)} of {indexed} tracks; "
                        "refusing suspicious mass pruning"
                    )

            now = now_utc()
            created = updated = 0
            refreshed_track_ids: set[int] = set()
            all_tracks = s.exec(select(Track)).all()
            tracks_by_path = {track.path: track for track in all_tracks}
            for path, (folder_id, raw) in records.items():
                if ctx:
                    ctx.check_cancelled()
                track = tracks_by_path.get(path)
                fields = _track_fields(raw, folder_id, now)
                if track:
                    refreshed_track_ids.add(track.id)
                    for key, value in fields.items():
                        setattr(track, key, value)
                    updated += 1
                else:
                    track = Track(path=path, indexed_at=now, **fields)
                    created += 1
                s.add(track)
                tracks_by_path[path] = track

            pruned = [track for rows in missing_by_folder.values() for track in rows]
            pruned_ids = [track.id for track in pruned]
            stale_track_ids = refreshed_track_ids.union(pruned_ids)
            for ids in batched(pruned_ids, 500):
                for job in s.exec(select(Job).where(Job.track_id.in_(ids))).all():
                    job.track_id = None
                    s.add(job)

            health_items = s.exec(
                select(HealthItem).where(
                    HealthItem.library_folder_id.in_(folder_ids)
                )
            ).all()
            for ids in batched(stale_track_ids, 500):
                health_items.extend(s.exec(select(HealthItem).where(
                    HealthItem.track_id.in_(ids),
                    (HealthItem.library_folder_id.is_(None)
                     | HealthItem.library_folder_id.not_in(folder_ids)),
                )).all())
            for item in health_items:
                s.delete(item)
            s.flush()

            for track in pruned:
                s.delete(track)

            incomplete_rows = s.exec(
                select(IncompleteAlbum).where(
                    IncompleteAlbum.library_folder_id.in_(folder_ids)
                )
            ).all()
            for album in incomplete_rows:
                album.stale = True
                s.add(album)

            if ctx:
                ctx.check_cancelled()

    result = {
        "folders": len(folders),
        "scanned": len(records),
        "created": created,
        "updated": updated,
        "pruned": len(pruned),
        "health_invalidated": len(health_items),
        "incomplete_marked_stale": len(incomplete_rows),
    }
    if ctx:
        ctx.progress(len(records), len(records))
        ctx.log(
            f"Rebuilt {len(folders)} folder(s): {len(records)} audio file(s), "
            f"{created} added, {updated} refreshed, {len(pruned)} stale row(s) pruned"
        )
    return result
