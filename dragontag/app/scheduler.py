"""Cron scheduler for recurring maintenance tasks.

A single daemon thread wakes every 30 seconds, computes which enabled
``ScheduledTask`` rows are due (standard 5-field cron expressions via
``croniter``), and dispatches each through ``tasks.run_task`` so scheduled runs
appear in the jobs list like any other background task.

Deliberately simple — no APScheduler, no persistence of missed runs: if the
container was down when a task was due, the run is skipped and the next
occurrence is computed from "now".
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlmodel import select

from . import tasks
from .db import session
from .models import Job, JobStatus, LibraryFolder, ScheduledTask
from .timeutil import now_utc

log = logging.getLogger(__name__)

_POLL_SECONDS = 30.0

# task_type -> human label, shown in the Schedule UI.
TASK_TYPES = {
    "scan": "Scan library folder",
    "organize": "Organize library folder",
    "retag": "Re-tag a folder (full identify → tag → move pass)",
    "fetch_lyrics": "Fetch lyrics for folder",
    "fetch_covers": "Fetch cover art for folder",
    "cleanup": "Library cleanup (report or quarantine)",
    "backup": "Create config backup",
}
# Re-tagging a selected source is intentionally manual-only. Keep old rows in
# history via _RETIRED_TASK_TYPES below, but do not expose it in new schedules.
TASK_TYPES.pop("retag", None)

# Removed task kinds (the old batch compositions). Rows with these types are
# disabled at boot instead of deleted, so the user's schedule history survives
# and nothing compound ever runs unattended again. "bulk_retag" is accepted as
# a legacy alias for "retag" at dispatch time.
_RETIRED_TASK_TYPES = {"batch_organize", "batch_retag", "bulk_retag", "retag"}


def is_valid_cron(expr: str) -> bool:
    return croniter.is_valid(expr)


def describe_cron(expr: str) -> str | None:
    """Human-readable description of a cron expression ("At 06:00 AM, only on
    Tuesday"), or None when the expression is invalid."""
    if not is_valid_cron(expr):
        return None
    try:
        from cron_descriptor import get_description
        return get_description(expr)
    except Exception:
        return None


def _cron_tz() -> ZoneInfo:
    """Timezone cron expressions are interpreted in — the same resolution as
    the UI's display timezone (``main._local_tz``): Docker ``TZ`` env wins,
    else the in-app ``settings().timezone`` override, else UTC."""
    import os

    from .config import settings
    tz = os.environ.get("TZ") or settings().timezone or "UTC"
    try:
        return ZoneInfo(tz)
    except Exception:
        return ZoneInfo("UTC")


def next_run(expr: str, base: datetime | None = None) -> datetime | None:
    """Next fire time as naive UTC (the app's storage convention).

    The cron expression itself is interpreted in the user's display timezone:
    ``describe_cron`` shows "At 06:00 AM" with no qualifier, so ``0 6 * * *``
    must mean 6 AM in the timezone the UI renders times in, not UTC.
    ``base`` is naive UTC, matching stored ``last_run_at``/``created_at``.
    """
    try:
        base_utc = (base or now_utc()).replace(tzinfo=timezone.utc)
        nxt = croniter(expr, base_utc.astimezone(_cron_tz())).get_next(datetime)
        return nxt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return None


def _folder(folder_id: int) -> LibraryFolder | None:
    with session() as s:
        return s.get(LibraryFolder, folder_id)


def _scan_step(f: LibraryFolder) -> list[tuple[str, object]]:
    """A chain step that re-scans ``f`` before a scheduled batch runs."""
    from .library.scanner import scan_folder
    path, fid = Path(f.path), f.id
    return [(f"Scan {f.label or f.path}", lambda ctx: scan_folder(path, fid, ctx=ctx))]


def run_task_by_type(task: ScheduledTask) -> int | None:
    """Dispatch one scheduled task as a tracked Job. Returns the job id."""
    params = task.params_json or {}
    kind = task.task_type
    name = task.name or TASK_TYPES.get(kind, kind)

    if kind == "scan":
        f = _folder(int(params.get("folder_id", 0)))
        if not f:
            raise ValueError("library folder not found")
        from .library.scanner import scan_folder
        path, fid = Path(f.path), f.id
        return tasks.run_task("scan", name, lambda ctx: scan_folder(path, fid, ctx=ctx))

    if kind == "organize":
        f = _folder(int(params.get("folder_id", 0)))
        if not f:
            raise ValueError("library folder not found")
        from .library.organizer import organize_folder
        fid = f.id
        return tasks.run_task("organize", name, lambda ctx: organize_folder(fid, ctx=ctx))

    if kind == "cleanup":
        f = _folder(int(params.get("folder_id", 0)))
        if not f:
            raise ValueError("library folder not found")
        from .library.actions import cleanup_library
        fid = f.id
        do_apply = bool(params.get("apply"))
        # Scan first so twin-merge repoints Track rows for files edited since the
        # last scan (same stale-Track-data reason as the other batches).
        steps = _scan_step(f) + [
            ("Cleanup", lambda ctx: cleanup_library(fid, ctx=ctx, apply=do_apply)),
        ]
        return tasks.run_chain("cleanup", name, steps)

    if kind == "fetch_lyrics":
        fid = int(params.get("folder_id", 0))
        from .library.actions import fetch_lyrics_for_folder
        return tasks.run_task("fetch_lyrics", name, lambda ctx: fetch_lyrics_for_folder(fid, ctx=ctx))

    if kind == "fetch_covers":
        fid = int(params.get("folder_id", 0))
        from .library.actions import fetch_covers_for_folder
        return tasks.run_task("fetch_covers", name, lambda ctx: fetch_covers_for_folder(fid, ctx=ctx))

    if kind == "backup":
        from .backup import create_backup
        return tasks.run_task("backup", name, lambda ctx: str(create_backup()))

    raise ValueError(f"unknown task type: {kind}")


def _tick() -> None:
    # These DB reads/updates are not covered by a running-job row.
    # Serialize them with restore for the full tick.
    from .backup import operation_lock

    with operation_lock():
        _tick_locked()


def _tick_locked() -> None:
    # Reap stalled/hung tasks first so a wedged job can't block its task type
    # from ever running again (and so the same-kind check below sees the truth).
    tasks.reap_stale_jobs()

    now = now_utc()
    with session() as s:
        rows = s.exec(select(ScheduledTask)).all()

    for t in rows:
        # next_run_at is the persisted due marker. Recalculating from an old
        # last_run_at here would replay work that happened while offline.
        due_at = t.next_run_at or next_run(t.cron)
        with session() as s:
            row = s.get(ScheduledTask, t.id)
            if not row:
                continue
            # Gate on the freshly-fetched row, not the stale loop copy ``t``:
            # the task may have been toggled between the two reads.
            due_at = row.next_run_at or next_run(row.cron)
            row.next_run_at = due_at if row.enabled else None
            if not row.enabled or due_at is None or due_at > now:
                s.add(row)
                s.commit()
                continue

            # Due. Skip if a same-kind task is still running. Check inside this
            # same session, immediately before dispatch, to keep the
            # check→dispatch window as small as possible (M4).
            already_running = s.exec(
                select(Job).where(
                    Job.kind == row.task_type, Job.status == JobStatus.running
                )
            ).first()
            if already_running is not None:
                row.last_status = "skipped: previous run still active"
                row.last_run_at = now
            else:
                try:
                    run_task_by_type(row)
                    row.last_status = "ok"
                except Exception as e:  # noqa: BLE001
                    log.exception("scheduled task %s failed to dispatch", row.name)
                    row.last_status = f"error: {e}"
                row.last_run_at = now
            row.next_run_at = next_run(row.cron, now)
            s.add(row)
            s.commit()


_stop_event = threading.Event()
_thread: threading.Thread | None = None


def _reconcile_missed_runs() -> None:
    """Persist skipped-offline state without replaying cron occurrences."""
    now = now_utc()
    with session() as s:
        rows = s.exec(select(ScheduledTask).where(ScheduledTask.enabled == True)).all()  # noqa: E712
        for row in rows:
            due = row.next_run_at or next_run(row.cron, row.last_run_at or row.created_at)
            if due is not None and due <= now:
                row.last_skipped_at = now
                row.last_status = "skipped: missed occurrence(s) while offline"
                row.next_run_at = next_run(row.cron, now)
                s.add(row)
        s.commit()


def _loop() -> None:
    while not _stop_event.is_set():
        try:
            _tick()
        except Exception:
            log.exception("scheduler tick failed")
        _stop_event.wait(_POLL_SECONDS)


_started = False


def _disable_retired_tasks() -> None:
    """Disable (never delete) schedule rows whose task type no longer exists.

    The batch compositions were removed on purpose — a cron row must not keep
    firing them. Rows survive so the user can see what was disabled and why.
    """
    with session() as s:
        rows = s.exec(
            select(ScheduledTask).where(ScheduledTask.task_type.in_(_RETIRED_TASK_TYPES))
        ).all()
        for row in rows:
            if row.enabled:
                row.enabled = False
                row.next_run_at = None
                row.last_status = "disabled: task type removed (batches retired)"
                s.add(row)
                log.warning(
                    "schedule '%s' disabled: task type %r was removed",
                    row.name, row.task_type,
                )
        s.commit()


def start() -> None:
    """Idempotently start the scheduler thread (called from app startup)."""
    global _started, _thread
    if _started:
        return
    try:
        _disable_retired_tasks()
        _reconcile_missed_runs()
    except Exception:
        log.exception("failed to disable retired scheduled tasks")
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="dragontag-scheduler", daemon=True)
    _thread.start()
    _started = True


def stop() -> None:
    """Stop the loop for orderly FastAPI lifespan shutdown."""
    global _started, _thread
    _stop_event.set()
    if _thread is not None:
        _thread.join(timeout=5)
    _thread = None
    _started = False
