"""Backup archive validation and restore-coordination regressions."""
import asyncio
from datetime import datetime
import io
import json
import tarfile
import threading

import pytest

from dragontag.app import backup as bk


def _archive(path, entries):
    with tarfile.open(path, "w:gz") as tar:
        for name, member_type, content, linkname in entries:
            member = tarfile.TarInfo(name)
            member.type = member_type
            member.linkname = linkname
            if member_type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                member.size = len(content)
                tar.addfile(member, io.BytesIO(content))
            else:
                tar.addfile(member)


class _Ctx:
    def __init__(self):
        self.phases = []
        self.logs = []

    def phase(self, message, *, item=None):
        self.phases.append((message, item))

    def log(self, line):
        self.logs.append(line)


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "/absolute",
        "nested/settings.json",
        "..\\outside",
        "C:/outside",
    ],
)
def test_validate_bundle_rejects_noncanonical_paths(tmp_path, name):
    archive = tmp_path / "unsafe.tar.gz"
    _archive(archive, [(name, tarfile.REGTYPE, b"payload", "")])

    with pytest.raises(ValueError, match="Unsafe bundle member"):
        bk.validate_bundle(archive)


@pytest.mark.parametrize(
    "member_type",
    [
        tarfile.SYMTYPE,
        tarfile.LNKTYPE,
        tarfile.FIFOTYPE,
        tarfile.CHRTYPE,
        tarfile.BLKTYPE,
    ],
)
def test_validate_bundle_rejects_links_and_special_files(tmp_path, member_type):
    archive = tmp_path / "unsafe.tar.gz"
    _archive(
        archive,
        [("settings.json", member_type, b"", "../outside")],
    )

    with pytest.raises(ValueError, match="Unsafe bundle member"):
        bk.validate_bundle(archive)


def test_validate_bundle_rejects_duplicate_members(tmp_path):
    archive = tmp_path / "duplicate.tar.gz"
    _archive(
        archive,
        [
            ("manifest.json", tarfile.REGTYPE, b"{}", ""),
            ("manifest.json", tarfile.REGTYPE, b"{}", ""),
        ],
    )

    with pytest.raises(ValueError, match="Duplicate bundle member"):
        bk.validate_bundle(archive)


def test_validate_bundle_rejects_manifest_path_names(tmp_path):
    archive = tmp_path / "manifest-path.tar.gz"
    manifest = json.dumps(
        {
            "app": "dragontag",
            "format_version": 1,
            "files": {"../outside": "0" * 64},
        }
    ).encode()
    _archive(archive, [("manifest.json", tarfile.REGTYPE, manifest, "")])

    with pytest.raises(ValueError, match="unsafe file name"):
        bk.validate_bundle(archive)


def test_backup_names_do_not_collide_within_one_timestamp(monkeypatch):
    fixed = datetime(2026, 11, 28, 12, 0, 0, 123456)
    monkeypatch.setattr(bk, "now_utc", lambda: fixed)

    first = bk.create_backup()
    second = bk.create_backup()

    assert first != second
    assert first.exists()
    assert second.exists()


def test_backup_reports_verified_phases_before_atomic_publication():
    ctx = _Ctx()

    path = bk.create_backup(ctx=ctx)

    phases = [message for message, _item in ctx.phases]
    assert phases == [
        "Creating a consistent database snapshot",
        "Copying configuration state",
        "Building backup archive",
        "Verifying backup archive",
        "Publishing verified backup",
        "Applying backup retention",
    ]
    assert phases.index("Verifying backup archive") < phases.index("Publishing verified backup")
    assert path.is_file()
    assert ctx.logs == ["Verified backup published."]
    assert not any("password" in message or "acoustid.key" in message for message in phases)


def test_operation_lock_is_reentrant_and_serializes_threads():
    first_inside = threading.Event()
    release_first = threading.Event()
    second_attempting = threading.Event()
    second_inside = threading.Event()

    def hold_lock():
        with bk.operation_lock(), bk.operation_lock():
            first_inside.set()
            assert release_first.wait(2)

    def wait_for_lock():
        assert first_inside.wait(2)
        second_attempting.set()
        with bk.operation_lock():
            second_inside.set()

    first = threading.Thread(target=hold_lock)
    second = threading.Thread(target=wait_for_lock)
    first.start()
    assert first_inside.wait(2)
    second.start()
    assert second_attempting.wait(2)
    try:
        assert not second_inside.wait(0.05)
    finally:
        release_first.set()
    assert second_inside.wait(2)
    first.join(2)
    second.join(2)
    assert not first.is_alive()
    assert not second.is_alive()


def test_restore_gate_drains_sync_http_handlers(monkeypatch):
    from starlette.requests import Request
    from starlette.responses import Response

    from dragontag.app import main as main_mod

    gate = main_mod._RestoreRequestGate()
    monkeypatch.setattr(main_mod, "_restore_request_gate", gate)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/settings",
        "raw_path": b"/settings",
        "query_string": b"",
        "headers": [],
        "client": ("test", 1),
        "server": ("test", 80),
        "root_path": "",
    }
    request = Request(scope)

    async def exercise_gate():
        sync_handler_started = threading.Event()
        finish_sync_handler = threading.Event()
        later_handler_started = threading.Event()

        def sync_handler():
            sync_handler_started.set()
            assert finish_sync_handler.wait(2)

        # FastAPI executes a synchronous settings handler in a worker thread.
        async def call_next(_request):
            await asyncio.to_thread(sync_handler)
            return Response()

        active_request = asyncio.create_task(
            main_mod._gate_restore_requests(request, call_next)
        )
        assert await asyncio.to_thread(sync_handler_started.wait, 2)

        restore = asyncio.create_task(gate.enter_restore())
        await asyncio.sleep(0)
        assert not restore.done()
        finish_sync_handler.set()
        await asyncio.wait_for(active_request, timeout=2)
        await asyncio.wait_for(restore, timeout=2)

        async def later_call_next(_request):
            later_handler_started.set()
            return Response()

        later_request = asyncio.create_task(
            main_mod._gate_restore_requests(request, later_call_next)
        )
        await asyncio.sleep(0)
        assert not later_handler_started.is_set()

        await gate.exit_restore()
        await asyncio.wait_for(later_request, timeout=2)
        assert later_handler_started.is_set()

    asyncio.run(exercise_gate())


def test_scheduler_tick_serializes_its_db_work_with_restore(monkeypatch):
    from dragontag.app import scheduler

    tick_entered = threading.Event()
    release_tick = threading.Event()
    restore_attempting = threading.Event()
    restore_lock_acquired = threading.Event()

    def hold_tick():
        tick_entered.set()
        assert release_tick.wait(2)

    def acquire_restore_lock():
        restore_attempting.set()
        with bk.operation_lock():
            restore_lock_acquired.set()

    monkeypatch.setattr(scheduler, "_tick_locked", hold_tick)
    tick = threading.Thread(target=scheduler._tick)
    tick.start()
    assert tick_entered.wait(2)

    restore = threading.Thread(target=acquire_restore_lock)
    restore.start()
    try:
        assert restore_attempting.wait(2)
        assert not restore_lock_acquired.wait(0.05)
    finally:
        release_tick.set()

    assert restore_lock_acquired.wait(2)
    tick.join(2)
    restore.join(2)
    assert not tick.is_alive()
    assert not restore.is_alive()
