"""Move a file into the library, with conflict detection.

Conflicts are *not* resolved automatically — they're surfaced through the
review queue so the user explicitly picks replace / rename / skip. The
``cover.jpg`` sidecar writer has its own overwrite policy (size-gated) since
it's an auto-generated sidecar, not the audio file itself.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from errno import EXDEV
from pathlib import Path
from stat import S_ISREG


@dataclass
class MoveResult:
    moved: bool
    destination: Path
    conflict: bool = False  # True iff we refused to overwrite an existing file


def move(source: Path, destination: Path, *, overwrite: bool = False) -> MoveResult:
    """Move ``source`` to ``destination``.

    Creates parent directories as needed (belt-and-braces only: canonical
    library destinations are created inside ``paths.build_destination``'s
    ``ensure_dirs=True`` critical section, which is what guarantees the
    case-folded resolve and the mkdir happen atomically — this mkdir is
    idempotent by then). Non-overwrite moves publish with an exclusive hard
    link so a destination created concurrently is never clobbered.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        # Re-tagging a file already at its canonical path resolves
        # ``source == destination`` (the Re-tag / Nuclear batches re-ingest
        # files in place). That's a successful no-op, not a conflict — without
        # this guard every correctly-placed file would be flagged as a
        # destination conflict, and an ``overwrite`` self-move would unlink the
        # file and then fail on the now-missing source.
        same = source == destination
        if not same:
            try:
                same = source.exists() and os.path.samefile(str(source), str(destination))
            except OSError:
                # Source vanished between the exists() check and samefile(), or
                # another FS error — treat as "not the same file" and let the
                # move attempt below surface a precise error.
                same = False
        if same:
            return MoveResult(moved=True, destination=destination)
        if not overwrite:
            return MoveResult(moved=False, destination=destination, conflict=True)

    if overwrite:
        # Stage and atomically replace even if the path was initially absent:
        # an explicit replace also applies to a destination created mid-move.
        return MoveResult(moved=True, destination=_staged_replace(source, destination))
    return _move_new(source, destination)


def _same_filesystem(source: Path, destination: Path) -> bool:
    return source.stat().st_dev == destination.parent.stat().st_dev


def _temporary_path(destination: Path) -> Path:
    fd, name = tempfile.mkstemp(
        dir=str(destination.parent), prefix=".dgmove-"
    )
    os.close(fd)
    return Path(name)


def _verify_size(path: Path, expected: int) -> None:
    actual = path.stat().st_size
    if actual != expected:
        raise OSError(
            f"move verification failed: {path} is {actual} bytes, expected {expected}"
        )


def _discard_temp(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # A leftover staging file is recoverable; never mask the move error.
        pass


def _remove_published_if_ours(
    destination: Path, reference: Path, source: Path, original: os.stat_result,
) -> None:
    try:
        if _source_matches(source, original) and os.path.samefile(destination, reference):
            destination.unlink()
    except OSError:
        # Leave a recoverable duplicate if the source vanished or another
        # process replaced the destination after our publish.
        pass


def _move_new(source: Path, destination: Path) -> MoveResult:
    """Publish a new destination atomically without replacing a racing file."""
    # shortcut: atomic no-clobber publish requires hard-link support; use a
    # platform-specific no-replace rename if the target filesystem lacks it.
    src_stat = _regular_source(source)
    if _same_filesystem(source, destination):
        try:
            os.link(str(source), str(destination))
        except FileExistsError:
            return MoveResult(moved=False, destination=destination, conflict=True)
        except OSError as exc:
            if exc.errno != EXDEV:
                raise
        else:
            try:
                _verify_size(destination, src_stat.st_size)
                if not os.path.samefile(str(destination), str(source)):
                    raise OSError(f"move destination changed during publish: {destination}")
                _unlink_source(source, src_stat)
            except BaseException:
                _remove_published_if_ours(destination, source, source, src_stat)
                raise
            return MoveResult(moved=True, destination=destination)

    # Cross-filesystem copies are staged beside the destination. Keep the
    # source until the complete copy is verified and exclusively published.
    tmp_path = _temporary_path(destination)
    try:
        shutil.copy2(str(source), str(tmp_path))
        _verify_size(tmp_path, src_stat.st_size)
        try:
            os.link(str(tmp_path), str(destination))
        except FileExistsError:
            return MoveResult(moved=False, destination=destination, conflict=True)
        try:
            _verify_size(destination, src_stat.st_size)
            if not os.path.samefile(str(destination), str(tmp_path)):
                raise OSError(f"move destination changed during publish: {destination}")
            _unlink_source(source, src_stat)
        except BaseException:
            _remove_published_if_ours(destination, tmp_path, source, src_stat)
            raise
        return MoveResult(moved=True, destination=destination)
    finally:
        _discard_temp(tmp_path)


def _regular_source(source: Path) -> os.stat_result:
    info = source.lstat()
    if not S_ISREG(info.st_mode):
        raise OSError(f"Move source is not a regular file: {source}")
    return info


def _source_matches(source: Path, original: os.stat_result) -> bool:
    current = _regular_source(source)
    return (
        os.path.samestat(original, current)
        and (current.st_size, current.st_mtime_ns) == (original.st_size, original.st_mtime_ns)
    )


def _unlink_source(source: Path, original: os.stat_result) -> None:
    if not _source_matches(source, original):
        raise OSError(f"Move source changed before removal: {source}")
    source.unlink()


def _staged_replace(source: Path, destination: Path) -> Path:
    """Stage ``source`` beside ``destination``, verify, then atomically swap.

    On any failure before the final ``os.replace`` the original destination
    is left completely untouched. A same-filesystem staged source is restored
    with an exclusive hard link on failure; a cross-filesystem source remains
    in place until its staged copy is verified and published.
    """
    src_stat = _regular_source(source)
    tmp_path = _temporary_path(destination)
    source_in_tmp = False
    try:
        if _same_filesystem(source, destination):
            try:
                os.rename(str(source), str(tmp_path))
            except OSError as exc:
                if exc.errno != EXDEV:
                    raise
            else:
                source_in_tmp = True
        if not source_in_tmp:
            shutil.copy2(str(source), str(tmp_path))
        _verify_size(tmp_path, src_stat.st_size)
        os.replace(tmp_path, destination)
        if not source_in_tmp:
            _unlink_source(source, src_stat)
    except BaseException:
        if source_in_tmp:
            try:
                # Do not overwrite a file that appeared at the original path.
                os.link(str(tmp_path), str(source))
                tmp_path.unlink()
            except OSError:
                # Leave the orphan temp — recoverable, unlike an unlink.
                pass
        else:
            _discard_temp(tmp_path)
        raise
    return destination


def move_lyric_sidecar(old_audio: Path, new_audio: Path) -> bool:
    """Move a matching ``.lrc`` sidecar alongside a renamed/moved audio file.

    Best-effort: never raises and never overwrites an existing target — a
    sidecar miss must not block the audio file's own rename/move.
    """
    src = old_audio.with_suffix(".lrc")
    if not src.exists():
        return False
    dest = new_audio.with_suffix(".lrc")
    if src == dest or dest.exists():
        return False
    try:
        return move(src, dest, overwrite=False).moved
    except OSError:
        return False


def _image_width(path: Path) -> int | None:
    """Header-only width read of an existing image; None if unreadable."""
    try:
        from PIL import Image
        with Image.open(str(path)) as im:
            return im.size[0]
    except Exception:
        return None


def write_cover_jpg(
    folder: Path,
    data: bytes,
    *,
    min_overwrite_pixels: int,
    new_width: int,
) -> Path | None:
    """Save the album cover as ``cover.jpg`` next to the audio files.

    If a cover already exists we only overwrite when the new image's width
    clears ``min_overwrite_pixels`` *and* is at least the existing cover's
    own width — that protects a hand-curated high-res cover from being
    clobbered by a smaller fetched one. Callers that pass ``new_width=0``
    (explicit user-chosen art) bypass the comparison and always write.

    Returns the written path, or ``None`` if we skipped (existing cover OK).
    """
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "cover.jpg"
    if target.exists() and new_width:
        if new_width < min_overwrite_pixels:
            return None
        existing_width = _image_width(target)
        if existing_width and new_width < existing_width:
            return None
    # Write to a temp file in the same dir and atomically swap it in, so a crash
    # mid-write can't truncate an existing cover.jpg.
    fd, tmp = tempfile.mkstemp(dir=str(folder), prefix=".dgcover-", suffix=".jpg")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target
