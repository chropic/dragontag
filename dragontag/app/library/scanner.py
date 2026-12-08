"""Index existing on-disk files into the Track table.

Used to populate the library DB from files that were tagged outside of
dragontag (or by older versions) and to refresh metadata after manual edits.
Runs in a background daemon thread so the triggering HTTP request returns
immediately.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from stat import S_ISREG

from sqlmodel import select

from ..config import settings
from ..db import session
from ..identify.existing_tags import read as read_existing
from ..ingest.pipeline import SUPPORTED_EXTS
from ..models import Job, Track
from ..timeutil import now_utc
from .filters import is_path_excluded

log = logging.getLogger(__name__)

_BATCH_SIZE = 50


def scan_folder(folder_path: Path, folder_id: int, ctx=None) -> int:
    """Walk folder_path, upsert a Track row for every supported audio file.

    ``ctx`` is an optional ``tasks.TaskCtx`` for job-tracked progress/log
    reporting. Returns the count of files processed.
    """
    if ctx:
        ctx.phase("Scanning library folder", item=folder_path.name)
    cfg = settings()
    if not folder_path.is_dir():
        raise OSError(f"Library folder is unavailable: {folder_path}")

    def walk_error(error):
        raise error

    count = 0
    batch: list[Path] = []
    indexing_started = False
    if ctx:
        ctx.progress(0)
    for root, dirs, names in os.walk(folder_path, onerror=walk_error):
        root_path = Path(root)
        dirs[:] = sorted(
            name for name in dirs
            if not is_path_excluded(root_path / name, [], cfg.scan_exclude_dirs)
        )
        for name in sorted(names):
            if ctx:
                ctx.check_cancelled()
            path = root_path / name
            if (
                path.suffix.lower() not in SUPPORTED_EXTS
                or is_path_excluded(
                    path,
                    cfg.scan_filter_patterns,
                    cfg.scan_exclude_dirs,
                    cfg.scan_exclude_files,
                )
            ):
                continue
            try:
                if not S_ISREG(path.stat().st_mode):
                    continue
            except FileNotFoundError:
                continue
            batch.append(path)
            if len(batch) < _BATCH_SIZE:
                continue
            if ctx and not indexing_started:
                ctx.phase("Indexing discovered audio metadata", item=path.name)
                indexing_started = True
            _flush_batch(batch, folder_id, ctx=ctx)
            count += len(batch)
            batch.clear()
            if ctx:
                ctx.progress(count, item=path.name)
            if count % 500 == 0:
                log.info("scanner: %d files indexed in %s", count, folder_path)
    if batch:
        if ctx and not indexing_started:
            ctx.phase("Indexing discovered audio metadata", item=batch[0].name)
        _flush_batch(batch, folder_id, ctx=ctx)
        count += len(batch)
    if ctx:
        ctx.phase("Pruning stale track rows", item=folder_path.name)
    removed = _prune_missing(folder_id, scanned_count=count)
    if ctx:
        ctx.progress(count, count)
        ctx.log(f"Finished — {count} file(s) indexed" + (f", {removed} stale row(s) pruned" if removed else ""))
    log.info("scanner: finished %s — %d files, %d stale rows pruned", folder_path, count, removed)
    return count


def _prune_missing(folder_id: int, *, scanned_count: int) -> int:
    """Delete Track rows in this folder whose file no longer exists on disk.

    The scan only upserts rows for files it finds, so without this a deleted
    file lingers as a phantom row forever — inflating the dashboard
    explicit/lyrics counters and producing spurious "missing" errors in the
    organizer. Existence is checked per row (not via ``last_seen``) so rows
    for files the scan filters skip are still kept.
    """
    removed = 0
    with session() as s:
        rows = s.exec(select(Track).where(Track.library_folder_id == folder_id)).all()

        def missing_file(track: Track) -> bool:
            try:
                Path(track.path).stat()
                return False
            except (FileNotFoundError, NotADirectoryError):
                return True

        missing = [t for t in rows if missing_file(t)]
        if rows and scanned_count == 0:
            # shortcut: keep all-empty scans unpruned, even for intentional emptying; add persisted mount identity before allowing it.
            raise OSError("scan found no audio files; refusing to prune an unverifiable library")
        if rows and (
            len(missing) == len(rows)
            or (len(rows) >= 3 and len(missing) * 3 >= len(rows) * 2)
        ):
            raise OSError(
                f"scan would prune {len(missing)} of {len(rows)} tracks; refusing suspicious mass pruning"
            )
        for t in missing:
            # Detach referencing jobs first so Job.track_id never dangles
            # (same care as the manual delete route in main.py).
            for j in s.exec(select(Job).where(Job.track_id == t.id)).all():
                j.track_id = None
                s.add(j)
            s.delete(t)
            removed += 1
        if removed:
            s.commit()
    return removed


def _flush_batch(paths: list[Path], folder_id: int, ctx=None) -> None:
    failed: list[str] = []
    with session() as s:
        for p in paths:
            # Each file gets its own SAVEPOINT so a single unreadable file rolls
            # back only its own partial work — not the whole batch. (A plain
            # ``s.rollback()`` here would discard every already-upserted Track in
            # the batch, silently dropping them on the final commit.)
            try:
                with s.begin_nested():
                    _upsert_from_disk(s, p, folder_id)
            except Exception:
                log.exception("scanner: failed to index %s", p)
                failed.append(p.name)
        s.commit()
    if ctx:
        for name in failed:
            ctx.log(f"Could not index {name}")


def _upsert_from_disk(s, path: Path, folder_id: int) -> Track:
    raw = read_existing(path)
    now = now_utc()
    fields = _track_fields(raw, folder_id, now)
    existing = s.exec(select(Track).where(Track.path == str(path))).first()
    if existing:
        for k, v in fields.items():
            setattr(existing, k, v)
        s.add(existing)
        return existing
    track = Track(path=str(path), indexed_at=now, **fields)
    s.add(track)
    return track


def _track_fields(raw: dict, folder_id: int, now) -> dict:
    return {
        "library_folder_id": folder_id,
        "title": raw.get("title"),
        "artist": raw.get("artist"),
        "album": raw.get("album"),
        "album_artist": raw.get("album_artist"),
        "track_num": _parse_num(raw.get("track")),
        "track_total": _parse_total(raw.get("track")) or _parse_num(raw.get("track_total")),
        "disc_num": _parse_num(raw.get("disc")),
        "disc_total": _parse_total(raw.get("disc")) or _parse_num(raw.get("disc_total")),
        "duration": raw.get("duration"),
        "mb_track_id": raw.get("mb_track_id"),
        "mb_album_id": raw.get("mb_album_id"),
        "mb_release_track_id": raw.get("mb_release_track_id"),
        "mb_release_group_id": raw.get("mb_release_group_id"),
        "mb_album_artist_id": raw.get("mb_album_artist_id"),
        "advisory": raw.get("advisory"),
        "has_lyrics": bool(raw.get("has_lyrics")),
        "last_seen": now,
    }


def _parse_num(v: str | None) -> int | None:
    """Parse "03" or "03/12" into 3."""
    if not v:
        return None
    try:
        return int(str(v).split("/")[0])
    except (ValueError, TypeError):
        return None


def _parse_total(v: str | None) -> int | None:
    """Parse "03/12" into 12; returns None for bare numbers."""
    if not v or "/" not in str(v):
        return None
    try:
        return int(str(v).split("/")[1])
    except (ValueError, TypeError, IndexError):
        return None
