"""One-shot backup/restore of dragontag's persisted state.

A backup is a versioned ``.tar.gz`` containing a ``manifest.json`` (format
version + sha256 of every member) plus:

* ``dragontag.db``   — consistent snapshot via the sqlite backup API
* ``settings.json``  — UI-editable settings
* ``password.hash``  — wizard-written argon2 hash (if present)
* ``acoustid.key``   — wizard-written AcoustID key (if present)

Restore validates the bundle (manifest, hashes, ``PRAGMA integrity_check``,
settings schema) before any live file is touched, then swaps the files in with
``*.pre-restore`` copies of the old state kept alongside.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Callable, ParamSpec, TypeVar

from .timeutil import now_utc

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
_KEEP_BACKUPS = 10
# Config-dir files included in a bundle (besides the DB). Optional ones are skipped.
_CONFIG_FILES = ("settings.json", "password.hash", "acoustid.key")
_backup_lock = threading.Lock()
_RESTORABLE_FILES = frozenset({"dragontag.db", *_CONFIG_FILES})
_ARCHIVE_MEMBERS = _RESTORABLE_FILES | {"manifest.json"}

_operation_lock = threading.RLock()
_operation_state = threading.local()
_P = ParamSpec("_P")
_R = TypeVar("_R")


@contextmanager
def operation_lock():
    """Serialize backup/restore work with job admission across threads/processes."""
    with _operation_lock:
        depth = getattr(_operation_state, "depth", 0)
        if depth:
            _operation_state.depth += 1
            try:
                yield
            finally:
                _operation_state.depth -= 1
            return

        from .config import env

        lock_path = env().config_path / ".dragontag-backup-restore.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            _operation_state.depth = 1
            try:
                yield
            finally:
                _operation_state.depth = 0
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _serialized(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(fn)
    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with operation_lock():
            return fn(*args, **kwargs)
    return wrapped


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def backups_dir() -> Path:
    from .config import env
    d = env().config_path / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


@_serialized
def create_backup(ctx=None) -> Path:
    """Build, verify, and atomically publish a collision-safe backup.

    The temporary archive lives in the backup directory (not system ``/tmp``),
    so publication never crosses filesystems.  ``os.link`` is an atomic
    no-replace publish primitive on the local filesystems dragontag supports:
    readers see either no final name or a complete, verified archive.
    """
    from .config import env

    config = env().config_path
    stamp = now_utc().strftime("%Y%m%d-%H%M%S-%f")
    out_dir = backups_dir()
    temp_path: Path | None = None

    try:
        with tempfile.TemporaryDirectory() as td:
            staging = Path(td)

            # Consistent DB snapshot even while the app is writing.
            db_path = config / "dragontag.db"
            files: dict[str, str] = {}
            if ctx:
                ctx.phase("Creating a consistent database snapshot")
            if db_path.exists():
                snap = staging / "dragontag.db"
                src = sqlite3.connect(str(db_path))
                try:
                    dst = sqlite3.connect(str(snap))
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
                files["dragontag.db"] = _sha256(snap)

            if ctx:
                ctx.phase("Copying configuration state")
            for name in _CONFIG_FILES:
                p = config / name
                if p.exists():
                    target = staging / name
                    target.write_bytes(p.read_bytes())
                    files[name] = _sha256(target)

            manifest = {
                "app": "dragontag",
                "format_version": FORMAT_VERSION,
                "created_at": now_utc().isoformat() + "Z",
                "files": files,
            }
            (staging / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8"
            )

            # A named sibling lets us fsync and validate the exact bytes before
            # making a final name visible. Never use a predictable ``.tmp`` name:
            # concurrent scheduled/manual backups may share a second.
            with tempfile.NamedTemporaryFile(
                mode="wb", suffix=".tar.gz", prefix=".dragontag-backup-",
                dir=out_dir, delete=False,
            ) as temp:
                temp_path = Path(temp.name)
            if ctx:
                ctx.phase("Building backup archive")
            with tarfile.open(temp_path, "w:gz") as tar:
                tar.add(staging / "manifest.json", arcname="manifest.json")
                for name in files:
                    tar.add(staging / name, arcname=name)
            with temp_path.open("rb+") as f:
                os.fsync(f.fileno())
            if ctx:
                ctx.phase("Verifying backup archive")
            checked = validate_bundle(temp_path)
            checked["tmpdir"].cleanup()

        assert temp_path is not None
        with _backup_lock:
            if ctx:
                ctx.phase("Publishing verified backup")
            # A UUID makes collisions extraordinarily unlikely; link() still
            # supplies the actual no-overwrite guarantee if one occurs.
            while True:
                out = out_dir / f"dragontag-backup-{stamp}-{uuid.uuid4().hex}.tar.gz"
                try:
                    os.link(temp_path, out)
                    break
                except FileExistsError:
                    continue
            temp_path.unlink()
            temp_path = None
            if ctx:
                ctx.phase("Applying backup retention")
            _prune_backups()
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                log.warning("could not remove failed backup temporary file: %s", temp_path)
    log.info("backup written: %s", out)
    if ctx:
        ctx.log("Verified backup published.")
    return out


def _prune_backups() -> None:
    old = sorted(backups_dir().glob("dragontag-backup-*.tar.gz"))[:-_KEEP_BACKUPS]
    for p in old:
        try:
            p.unlink()
        except OSError:
            pass


def validate_bundle(tar_path: Path) -> dict:
    """Extract + verify a bundle. Returns ``{"manifest": …, "staging": Path}``.

    The caller owns the returned staging directory (a TemporaryDirectory
    object is included under ``"tmpdir"`` to keep it alive). Raises
    ``ValueError`` with a user-readable message on any validation failure.
    """
    if not tar_path.exists():
        raise ValueError(f"No such file: {tar_path}")

    tmpdir = tempfile.TemporaryDirectory()
    staging = Path(tmpdir.name)

    try:
        with tarfile.open(tar_path, "r:gz") as tar:
            members = tar.getmembers()
            seen: set[str] = set()
            for member in members:
                # Backups have a fixed, flat layout. Do not let tarfile
                # interpret platform-specific paths or materialize links.
                if member.name not in _ARCHIVE_MEMBERS:
                    raise ValueError(f"Unsafe bundle member: {member.name}")
                if member.name in seen:
                    raise ValueError(f"Duplicate bundle member: {member.name}")
                if (
                    member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    or not member.isfile()
                ):
                    raise ValueError(f"Unsafe bundle member: {member.name}")
                if member.size < 0:
                    raise ValueError(f"Unsafe bundle member size: {member.name}")
                seen.add(member.name)

            if "manifest.json" not in seen:
                raise ValueError("Bundle has no manifest.json — not a dragontag backup.")

            # Extract only validated regular files by streaming their content
            # into newly-created leaf files; never delegate path handling to
            # TarFile.extractall().
            for member in members:
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError(f"Could not read bundle member: {member.name}")
                with source, (staging / member.name).open("xb") as target:
                    shutil.copyfileobj(source, target, length=1 << 20)

        manifest_path = staging / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as e:
            raise ValueError(f"Bundle manifest is invalid: {e}") from e
        if not isinstance(manifest, dict):
            raise ValueError("Bundle manifest is invalid.")
        if manifest.get("app") != "dragontag":
            raise ValueError("Bundle was not created by dragontag.")
        version = manifest.get("format_version")
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError("Bundle format version is invalid.")
        if version > FORMAT_VERSION:
            raise ValueError(
                f"Bundle format v{version} is newer than this "
                f"app supports (v{FORMAT_VERSION}). Upgrade dragontag first."
            )

        files = manifest.get("files")
        if not isinstance(files, dict):
            raise ValueError("Bundle manifest has an invalid files list.")
        if not set(files).issubset(_RESTORABLE_FILES):
            raise ValueError("Bundle manifest contains an unsafe file name.")
        if set(files) != seen - {"manifest.json"}:
            raise ValueError("Bundle members do not match the manifest.")
        for name, digest in files.items():
            p = staging / name
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValueError(f"Invalid checksum for {name} in bundle manifest.")
            if _sha256(p) != digest:
                raise ValueError(f"Checksum mismatch for {name} — bundle is corrupt.")

        if "dragontag.db" in files:
            try:
                conn = sqlite3.connect(str(staging / "dragontag.db"))
                try:
                    row = conn.execute("PRAGMA integrity_check").fetchone()
                finally:
                    conn.close()
            except sqlite3.DatabaseError as e:
                raise ValueError("Database in bundle could not be read.") from e
            if not row or row[0] != "ok":
                raise ValueError("Database in bundle failed its integrity check.")

        if "settings.json" in files:
            from .config import UserSettings
            try:
                UserSettings.model_validate_json(
                    (staging / "settings.json").read_text("utf-8")
                )
            except Exception as e:
                raise ValueError(f"settings.json in bundle is invalid: {e}")

        return {"manifest": manifest, "staging": staging, "tmpdir": tmpdir}
    except ValueError:
        tmpdir.cleanup()
        raise
    except Exception as e:
        tmpdir.cleanup()
        raise ValueError(f"Not a valid backup archive: {e}") from e


@_serialized
def restore_bundle(tar_path: Path) -> str:
    """Validate ``tar_path`` and swap its contents into the live config dir.

    Returns a user-readable summary. Raises ``ValueError`` on validation
    failure (live files untouched in that case).
    """
    from .config import env, reset_store
    from .db import reset_engine

    bundle = validate_bundle(tar_path)
    try:
        staging: Path = bundle["staging"]
        files: dict = bundle["manifest"].get("files") or {}
        config = env().config_path

        # Re-stage the validated files *inside* the config dir first. The
        # validation staging dir lives in the system temp, which in the normal
        # Docker layout is a different filesystem from the /config volume —
        # ``Path.replace`` (os.replace) raises EXDEV across filesystems, and
        # failing there *after* a live file was renamed away would leave the
        # config dir with no database at all. shutil.move copies across the FS
        # boundary; every swap below is then a same-FS atomic rename.
        swap_dir = Path(tempfile.mkdtemp(prefix=".dgrestore-", dir=str(config)))
        try:
            for name in files:
                shutil.move(str(staging / name), str(swap_dir / name))

            # Close the live DB before replacing the file under it.
            reset_engine()

            restored = []
            for name in files:
                live = config / name
                if live.exists():
                    live.replace(config / f"{name}.pre-restore")
                (swap_dir / name).replace(live)
                restored.append(name)
        finally:
            shutil.rmtree(swap_dir, ignore_errors=True)

        reset_store()
        log.info("restore complete: %s", ", ".join(restored))
        return (
            f"Restored {', '.join(restored)} from {tar_path.name}. "
            "Previous files kept as *.pre-restore. Restart the container to be safe."
        )
    finally:
        bundle["tmpdir"].cleanup()
