"""Re-organize existing library files to match the current filename/folder templates.

For each Track in a LibraryFolder, compute where the file *should* be based on
its stored tag snapshot and the active settings, then move it if the path has
changed.  The Track row is updated to reflect the new path.

Design notes:
* Tags are read from the Track DB row, not re-read from disk.  If the user
  has edited tags outside dragontag they should run a library scan first.
* Conflicts (destination already occupied by a different file) are logged and
  counted but do not abort the run; the user can re-run after resolving them.
* Runs in a background daemon thread so the triggering HTTP request returns
  immediately.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from sqlmodel import select

from ..db import session
from ..library import filelock
from ..library.mover import move, move_lyric_sidecar
from ..library.paths import DestinationUnresolved, build_destination
from ..models import LibraryFolder, Track
from ..tagging.schema import TrackTags

log = logging.getLogger(__name__)


def organize_folder(folder_id: int, ctx=None) -> dict:
    """Move all tracks in folder_id to their canonical paths.

    ``ctx`` is an optional ``tasks.TaskCtx`` for progress reporting.
    Returns ``{"moved": N, "skipped": N, "errors": [...]}``.
    """
    moved = 0
    skipped = 0
    errors: list[str] = []
    diverged: list[str] = []  # files left out of sync with the DB (loud failure)
    source_dirs: set[Path] = set()

    if ctx:
        ctx.phase("Loading tracks to organize")
    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        if not folder:
            return {"moved": 0, "skipped": 0, "errors": ["Folder not found"]}
        lib_root = Path(folder.path)
        tracks = s.exec(
            select(Track).where(Track.library_folder_id == folder_id)
        ).all()

    if ctx:
        ctx.phase("Organizing library tracks", item=lib_root.name)
        ctx.progress(0, len(tracks))
    for i, track in enumerate(tracks, start=1):
        if ctx:
            ctx.check_cancelled()
            ctx.progress(i, len(tracks), item=Path(track.path).name)
        source_dirs.add(Path(track.path).parent)
        src = Path(track.path)
        if not src.exists():
            errors.append(f"missing: {src}")
            if ctx:
                ctx.log(f"Skipped missing track: {src.name}")
            continue
        try:
            tags = _track_to_tags(track)
            dest = build_destination(tags, src.suffix, library_root=lib_root, ensure_dirs=True)
            if dest == src:
                skipped += 1
                continue
            # Serialize against the ingest worker and revert/move-back: all
            # three mutate the same physical files and must not interleave.
            with filelock.path_lock(src):
                result = move(src, dest, overwrite=False)
                if result.conflict:
                    errors.append(f"conflict: {src} -> {dest}")
                    if ctx:
                        ctx.log(f"Skipped move because destination exists: {src.name}")
                    continue
                # The file has already moved on disk. ``Track.path`` is the
                # only record of where it now lives, so if the DB update fails
                # we must move the file back rather than leave the library
                # pointing at a path that no longer holds the file.
                try:
                    with session() as s2:
                        t = s2.get(Track, track.id)
                        if t:
                            t.path = str(dest)
                            s2.add(t)
                            s2.commit()
                except Exception:
                    log.exception("organize: DB update failed; rolling %s back to %s", dest, src)
                    rolled_back = False
                    try:
                        rolled_back = move(dest, src, overwrite=False).moved
                    except Exception:
                        pass
                    if rolled_back:
                        errors.append(f"db-failed (rolled back): {src}")
                        if ctx:
                            ctx.log(f"Database update failed; rolled back move for {src.name}")
                    else:
                        # The DB write failed and the file could not be moved
                        # back (rollback raised, or ``src`` is now occupied):
                        # the file is physically at ``dest`` while the DB still
                        # says ``src``. No safe automatic recovery exists —
                        # make it loud so the user can fix it manually.
                        log.critical(
                            "organize: DIVERGED — file at %s but DB has %s; "
                            "manual intervention required", dest, src,
                        )
                        diverged.append(f"{src} -> {dest}")
                        errors.append(f"DIVERGED: file at {dest} but DB has {src}")
                        if ctx:
                            ctx.log(
                                f"DIVERGED: {src.name} is at {dest.name}, "
                                f"but the index still points to {src.name}"
                            )
                    continue
                move_lyric_sidecar(src, dest)
            moved += 1
            log.info("organize: %s -> %s", src.name, dest)
        except DestinationUnresolved as e:
            # Library scan failed mid-resolution — moving anyway could mint a
            # case-variant twin directory. Skip the file; re-run organize once
            # the share is healthy.
            errors.append(f"destination unresolved (skipped): {src}: {e}")
            log.warning("organize: destination unresolved for %s: %s", src, e)
            if ctx:
                ctx.log(f"Skipped {src.name}: destination could not be safely resolved")
        except Exception as e:
            errors.append(f"error moving {src}: {e}")
            log.exception("organize: failed on %s", src)
            if ctx:
                ctx.log(f"Failed to organize {src.name}: {e}")

    if ctx:
        ctx.phase("Removing empty source directories", item=lib_root.name)
    removed_dirs = _prune_empty_dirs(source_dirs, lib_root)

    summary = {
        "moved": moved,
        "skipped": skipped,
        "errors": errors,
        "diverged": diverged,
        "removed_dirs": removed_dirs,
    }
    log.info("organize folder %d complete: %s", folder_id, summary)
    if ctx:
        ctx.log(f"Moved {moved}, skipped {skipped}, errors {len(errors)}, pruned {removed_dirs} empty dir(s)")
    return summary


def _prune_empty_dirs(starting_dirs: set[Path], lib_root: Path) -> int:
    """Remove directories under ``lib_root`` that are *completely* empty.

    Never deletes a directory that contains any file. Walks bottom-up so that
    parents become eligible after their (empty) children are removed. Stops at
    ``lib_root`` itself — never deletes the library root.
    """
    removed = 0
    try:
        lib_root_resolved = lib_root.resolve()
    except Exception:
        return 0

    # Build the set of all candidate dirs: every original source dir and every
    # ancestor up to (but not including) the library root.
    candidates: set[Path] = set()
    for d in starting_dirs:
        try:
            dr = d.resolve()
        except Exception:
            continue
        try:
            dr.relative_to(lib_root_resolved)
        except ValueError:
            continue  # outside the library, skip
        cur = dr
        while cur != lib_root_resolved and cur.parent != cur:
            candidates.add(cur)
            cur = cur.parent

    # Sort by depth descending so children are processed before parents.
    for d in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
        try:
            if not d.exists() or not d.is_dir():
                continue
            if any(d.iterdir()):
                continue  # contains *anything* (file or non-empty dir) — skip
            os.rmdir(d)
            removed += 1
            log.info("organize: removed empty dir %s", d)
        except OSError as e:
            log.debug("organize: could not remove %s: %s", d, e)
    return removed


def _track_to_tags(track: Track) -> TrackTags:
    """Build the minimal TrackTags subset needed by build_destination."""
    return TrackTags(
        title=track.title,
        artist_display=track.artist,
        album=track.album,
        album_artist_display=track.album_artist,
        track=track.track_num,
        track_total=track.track_total,
        disc=track.disc_num,
        disc_total=track.disc_total,
    )
