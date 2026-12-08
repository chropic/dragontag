"""Persistent ignore state for duplicate groups in Library Health."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

from sqlmodel import select

from .. import config
from ..db import session
from ..models import Job, LibraryFolder, Track


def duplicate_group_key(group: Iterable[Track]) -> str:
    """Return a stable key for this exact set of indexed audio paths."""
    paths = sorted({track.path for track in group})
    if len(paths) < 2:
        raise ValueError("a duplicate group must contain at least two distinct paths")
    identity = json.dumps(paths, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"duplicate-group-v1:{identity}".encode("utf-8")).hexdigest()


def ignore_duplicate_group(group: Iterable[Track]) -> str:
    """Persist an exact duplicate group as permanently ignored; return its key."""
    key = duplicate_group_key(group)

    def add_key(current):
        return {
            "ignored_duplicate_groups": sorted(
                set(current.ignored_duplicate_groups) | {key}
            )
        }

    config.store().transact(add_key)
    return key


def filter_ignored_duplicate_groups(
    groups: Iterable[list[Track]],
) -> list[list[Track]]:
    """Filter ignored groups before report totals and pagination are calculated."""
    ignored = set(config.settings().ignored_duplicate_groups)
    return [group for group in groups if duplicate_group_key(group) not in ignored]


def delete_duplicate_track(
    track_id: int, expected_path: str, ctx=None,
) -> dict[str, str | bool]:
    """Permanently delete one indexed duplicate and its matching .lrc sidecar.

    The caller must create a tracked Job for this destructive operation. Recheck
    duplicate membership, protection, and the resolved library boundary under
    the audio path lock before unlinking anything.
    """
    from ..ingest.pipeline import SUPPORTED_EXTS
    from .filelock import paths_lock
    from .actions import duplicate_groups

    if ctx:
        ctx.phase("Checking duplicate deletion", item=Path(expected_path).name)
    with session() as s:
        track = s.get(Track, track_id)
        if not track:
            raise ValueError("Track is no longer in the library.")
        if track.path != expected_path:
            raise ValueError("Track location changed after confirmation.")
        path_text = expected_path
        folder_id = track.library_folder_id
        if track.protected:
            raise ValueError("Protected tracks cannot be permanently deleted here.")
        folder = s.get(LibraryFolder, folder_id) if folder_id is not None else None
        if not folder:
            raise ValueError("Track has no configured library folder.")
        root_text = folder.path
        tracks = s.exec(select(Track)).all()

    audio = Path(path_text)
    sidecar = audio.with_suffix(".lrc")

    def validate_audio(root: Path) -> None:
        if audio.is_symlink() or not audio.is_file() or audio.suffix.lower() not in SUPPORTED_EXTS:
            raise ValueError("Track is not a regular supported audio file.")
        resolved = audio.resolve(strict=True)
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Track is outside its configured library folder.") from exc
        quarantine = config.settings().quarantine_path
        qroot = Path(quarantine) if quarantine else root / ".dragontag-trash"
        try:
            resolved.relative_to(qroot.resolve(strict=False))
            in_quarantine = True
        except ValueError:
            in_quarantine = False
        if in_quarantine or any(part.startswith(".dragontag-trash") for part in relative.parts):
            raise ValueError("Tracks in quarantine cannot be deleted from this report.")

    def active_group(live_tracks: list[Track]) -> list[Track] | None:
        eligible = [
            track for track in live_tracks
            if Path(track.path).is_file()
            and not Path(track.path).is_symlink()
            and Path(track.path).suffix.lower() in SUPPORTED_EXTS
        ]
        groups = filter_ignored_duplicate_groups(duplicate_groups(eligible))
        return next(
            (group for group in groups if any(track.id == track_id for track in group)),
            None,
        )

    root = Path(root_text).resolve(strict=True)
    validate_audio(root)
    group = active_group(tracks)
    if not group:
        raise ValueError("Track is no longer in an active duplicate group.")
    locked_paths = [Path(track.path) for track in group]
    locked_paths.append(sidecar)
    if ctx:
        ctx.phase("Waiting to safely delete duplicate", item=audio.name)
    with paths_lock(locked_paths):
        validate_audio(root)
        with session() as s:
            track = s.get(Track, track_id)
            if (not track or track.path != path_text
                    or track.library_folder_id != folder_id or track.protected):
                raise ValueError("Track changed or became protected; nothing was deleted.")
            folder = s.get(LibraryFolder, folder_id) if folder_id is not None else None
            if not folder or folder.path != root_text:
                raise ValueError("Track's configured library folder changed.")
            tracks = s.exec(select(Track)).all()
        if not active_group(tracks):
            raise ValueError("Track is no longer in an active duplicate group.")

        has_sidecar = sidecar.is_file() and not sidecar.is_symlink()
        shared_sidecar = False
        if has_sidecar:
            try:
                shared_sidecar = any(
                    sibling != audio
                    and sibling.stem.casefold() == audio.stem.casefold()
                    and sibling.suffix.lower() in SUPPORTED_EXTS
                    and sibling.is_file()
                    for sibling in audio.parent.iterdir()
                )
            except OSError:
                # Keep the sidecar if the directory cannot be checked safely.
                shared_sidecar = True
        if ctx:
            ctx.check_cancelled()
            ctx.phase("Deleting duplicate audio", item=audio.name)
            ctx.log(f"Permanently deleting duplicate audio: {audio}")
        audio.unlink()
        sidecar_deleted = False
        if has_sidecar and not shared_sidecar:
            try:
                sidecar.unlink()
                sidecar_deleted = True
            except OSError as exc:
                if ctx:
                    ctx.log(f"Could not remove lyric sidecar {sidecar}: {exc}")
        elif shared_sidecar and ctx:
            ctx.log(f"Keeping shared lyric sidecar used by another audio file: {sidecar}")
        with session() as s:
            current = s.get(Track, track_id)
            if current and current.path == path_text:
                for job in s.exec(select(Job).where(Job.track_id == track_id)).all():
                    job.track_id = None
                    s.add(job)
                from ..models import HealthItem
                for item in s.exec(
                    select(HealthItem).where(HealthItem.track_id == track_id)
                ).all():
                    s.delete(item)
                s.delete(current)
                s.commit()
            elif current is None:
                pass
            else:
                raise RuntimeError(
                    f"Audio was deleted but library row changed concurrently: {audio}"
                )
        if ctx:
            ctx.log(f"Deleted duplicate audio; lyric sidecar "
                    f"{'deleted' if sidecar_deleted else 'not present or could not be removed'}: {audio}")
    return {"path": path_text, "sidecar_deleted": sidecar_deleted}
