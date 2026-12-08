"""Scheduler dispatch normalizes dry_run to a real bool (Finding 7)."""
import dragontag.app.ingest.bulk as bulk
from dragontag.app import scheduler
from dragontag.app.models import ScheduledTask


class _Ctx:
    def __init__(self):
        self.phases = []

    def phase(self, message, *, item=None):
        self.phases.append((message, item))

    def log(self, *a, **k):
        pass

    def progress(self, *a, **k):
        pass

    def check_cancelled(self):
        pass


def _run_dispatch(monkeypatch, params) -> dict:
    captured: dict = {}

    def fake_enqueue(path, dry_run=False, ctx=None):
        captured["dry_run"] = dry_run
        return ["job"]

    def fake_run_task(kind, name, fn):
        fn(_Ctx())          # run synchronously instead of in a daemon thread
        return 1

    monkeypatch.setattr(bulk, "enqueue_folder", fake_enqueue)
    monkeypatch.setattr(scheduler.tasks, "run_task", fake_run_task)

    task = ScheduledTask(name="x", cron="0 0 * * *", task_type="bulk_retag", params_json=params)
    scheduler.run_task_by_type(task)
    return captured


def test_bulk_retag_is_rejected_for_unattended_dispatch(monkeypatch):
    import pytest
    with pytest.raises(ValueError, match="unknown task type"):
        _run_dispatch(monkeypatch, {"source_path": "/some/path", "dry_run": 1})


def test_cleanup_dispatch_runs_chain_with_apply(monkeypatch, tmp_path):
    """The `cleanup` task type dispatches a scan+cleanup chain, forwarding the
    apply flag to cleanup_library."""
    from dragontag.app import scheduler as sch
    from dragontag.app.db import session
    from dragontag.app.library import actions
    from dragontag.app.models import LibraryFolder

    with session() as s:
        f = LibraryFolder(path=str(tmp_path), label="t")
        s.add(f); s.commit(); s.refresh(f)
        fid = f.id

    captured = {}
    monkeypatch.setattr(actions, "cleanup_library",
                        lambda folder_id, ctx=None, apply=False: captured.update(apply=apply) or {})
    # scan step is irrelevant here; stub it to a no-op label
    monkeypatch.setattr(sch, "_scan_step", lambda f: [])

    ran = {}
    def fake_run_chain(kind, name, steps):
        for _label, fn in steps:
            fn(_Ctx())
        ran["kind"] = kind
        return 1
    monkeypatch.setattr(sch.tasks, "run_chain", fake_run_chain)

    task = ScheduledTask(name="c", cron="0 0 * * *", task_type="cleanup",
                         params_json={"folder_id": fid, "apply": True})
    sch.run_task_by_type(task)
    assert ran["kind"] == "cleanup"
    assert captured["apply"] is True

    with session() as s:
        s.delete(s.get(LibraryFolder, fid)); s.commit()


def test_repair_ttml_dispatch_uses_the_library_action_job_kind(monkeypatch):
    from dragontag.app.library import actions

    captured = {}
    monkeypatch.setattr(
        actions, "repair_ttml_all_libraries",
        lambda ctx=None: captured.update(ctx=ctx),
    )

    def fake_run_task(kind, name, fn):
        captured.update(kind=kind, name=name)
        fn(_Ctx())
        return 1

    monkeypatch.setattr(scheduler.tasks, "run_task", fake_run_task)
    task = ScheduledTask(name="", cron="0 0 * * *", task_type="repair_ttml")

    scheduler.run_task_by_type(task)

    assert captured["kind"] == "repair_ttml"
    assert captured["name"] == scheduler.TASK_TYPES["repair_ttml"]
    assert isinstance(captured["ctx"], _Ctx)


def test_scheduled_backup_passes_its_task_context(monkeypatch, tmp_path):
    from dragontag.app import backup

    captured = {}
    ctx = _Ctx()

    def fake_backup(*, ctx):
        captured["ctx"] = ctx
        return tmp_path / "backup.tar.gz"

    def fake_run_task(kind, name, fn):
        captured.update(kind=kind, name=name)
        fn(ctx)
        return 1

    monkeypatch.setattr(backup, "create_backup", fake_backup)
    monkeypatch.setattr(scheduler.tasks, "run_task", fake_run_task)
    task = ScheduledTask(name="nightly", cron="0 0 * * *", task_type="backup")

    scheduler.run_task_by_type(task)

    assert captured["ctx"] is ctx
    assert captured["kind"] == "backup"
    assert ctx.phases == [("Starting scheduled backup", None)]


def test_unsupported_enabled_schedules_are_disabled_not_deleted():
    from datetime import datetime

    from dragontag.app.db import session

    retired_types = ("batch_organize", "batch_retag", "bulk_retag", "retag", "unknown")
    with session() as s:
        rows = [
            ScheduledTask(
                name=f"retired-{kind}", cron="0 0 * * *", task_type=kind,
                enabled=True, next_run_at=datetime(2030, 1, 1),
            )
            for kind in retired_types
        ]
        s.add_all(rows)
        s.commit()
        for row in rows:
            s.refresh(row)
        ids = [row.id for row in rows]

    scheduler._disable_retired_tasks()

    with session() as s:
        rows = [s.get(ScheduledTask, row_id) for row_id in ids]
        assert all(row is not None for row in rows)
        assert all(not row.enabled for row in rows)
        assert all(row.next_run_at is None for row in rows)
        assert all("removed" in row.last_status for row in rows)
        for row in rows:
            s.delete(row)
        s.commit()


def test_registry_sanity():
    """Only tasks with an unattended-safe scheduler dispatcher are registered."""
    from dragontag.app.library.actions import LIBRARY_ACTIONS

    assert "cleanup" in LIBRARY_ACTIONS
    for gone in ("reidentify", "fix_album_splits", "unify_artist_folders",
                 "check_album_consistency", "fix_disc_folders", "normalize_filenames"):
        assert gone not in LIBRARY_ACTIONS
    assert set(scheduler.TASK_TYPES) == {
        "scan", "organize", "fetch_lyrics", "fetch_covers", "cleanup",
        "repair_ttml", "backup",
    }
    for gone in ("batch_organize", "batch_retag", "bulk_retag", "retag"):
        assert gone not in scheduler.TASK_TYPES
