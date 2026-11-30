"""Focused template contracts for schedules, authentication, and Help."""
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dragontag.app import main as main_mod, scheduler
from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.models import LibraryFolder, ScheduledTask
from dragontag.app.timeutil import now_utc


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def test_schedule_page_uses_current_context_and_keeps_retired_rows_safe(client, tmp_path):
    with session() as db:
        folder = LibraryFolder(path=str(tmp_path), label="Test library")
        db.add(folder)
        db.commit()
        db.refresh(folder)
        folder_id = folder.id
        active = ScheduledTask(
            name="Nightly cleanup",
            cron="0 3 * * *",
            task_type="cleanup",
            params_json={"folder_id": folder_id, "apply": True},
            last_status="ok",
            last_run_at=now_utc(),
            last_skipped_at=now_utc(),
            next_run_at=now_utc(),
        )
        retired = ScheduledTask(
            name="Old batch",
            cron="0 4 * * *",
            task_type="batch_retag",
            params_json={"source_path": "/old/library", "dry_run": True},
            enabled=False,
            last_status="disabled: task type removed",
        )
        db.add(active)
        db.add(retired)
        db.commit()
        db.refresh(active)
        db.refresh(retired)
        active_id, retired_id = active.id, retired.id

    try:
        response = client.get("/schedule")
        assert response.status_code == 200
        html = response.text
        assert "Schedules" in html
        assert 'href="/schedule" aria-current="page"' in html
        assert f"Timezone: {getattr(main_mod._local_tz(), 'key', None) or 'UTC'}" in html
        assert re.search(r"Library:\s*Test library", html)
        assert "Apply cleanup (merge and quarantine)" in html
        assert "Mode: apply merge + quarantine" in html
        assert "TTML repair checks all configured libraries" in html
        assert 'name="source_path"' not in html
        assert 'name="dry_run"' not in html
        assert "Skipped:" in html
        assert "Retired task type" in html
        assert "/old/library" in html

        task_select = re.search(r'<select id="schedule-task-type".*?</select>', html, re.DOTALL)
        assert task_select
        options = set(re.findall(r'<option value="([^"]+)">', task_select.group()))
        assert options == set(scheduler.TASK_TYPES)
        rows = re.findall(r"<tr data-sched-row.*?</tr>", html, flags=re.DOTALL)
        active_row = next(row for row in rows if "Nightly cleanup" in row)
        retired_row = next(row for row in rows if "Old batch" in row)
        assert f'action="/schedule/{active_id}/run-now"' in active_row
        assert f'action="/schedule/{active_id}/toggle"' in active_row
        assert f'action="/schedule/{active_id}/delete"' in active_row
        assert f'action="/schedule/{retired_id}/run-now"' not in retired_row
        assert f'action="/schedule/{retired_id}/toggle"' not in retired_row
        assert f'action="/schedule/{retired_id}/delete"' in retired_row
    finally:
        with session() as db:
            for row_id in (active_id, retired_id):
                row = db.get(ScheduledTask, row_id)
                if row:
                    db.delete(row)
            folder = db.get(LibraryFolder, folder_id)
            if folder:
                db.delete(folder)
            db.commit()


def test_login_is_generic_and_does_not_echo_submitted_credentials(client, monkeypatch):
    monkeypatch.setattr(
        main_mod,
        "env",
        lambda: SimpleNamespace(
            resolve_password=lambda: "configured-password",
            username="configured-user",
            max_request_bytes=10_000_000,
            trusted_proxy_ips="",
        ),
    )
    monkeypatch.setattr(main_mod.auth, "verify", lambda _password: False)

    response = client.post(
        "/login",
        data={"username": "submitted-user", "password": "submitted-password"},
    )
    assert response.status_code == 401
    assert "Invalid credentials" in response.text
    assert "submitted-user" not in response.text
    assert "submitted-password" not in response.text
    assert 'for="username"' in response.text
    assert '<form id="login-form" name="login" method="post" action="/login" autocomplete="on"' in response.text
    assert 'id="username" name="username" type="text" autocomplete="username"' in response.text
    assert 'for="password"' in response.text
    assert 'id="password" name="password" type="password" autocomplete="current-password"' in response.text


def test_setup_confirms_password_without_echoing_secrets(client, monkeypatch, tmp_path):
    monkeypatch.setattr(
        main_mod,
        "env",
        lambda: SimpleNamespace(
            resolve_password=lambda: None,
            username="setup-user",
            config_path=tmp_path,
            max_request_bytes=10_000_000,
            trusted_proxy_ips="",
        ),
    )
    response = client.get("/setup")
    assert response.status_code == 200
    assert 'name="password" type="password" required autocomplete="new-password"' in response.text
    assert 'name="password_confirm" type="password" required autocomplete="new-password"' in response.text
    assert 'name="acoustid_key" type="password" autocomplete="off"' in response.text
    assert "/library" in response.text and "/drop" in response.text and "/config" in response.text
    assert "volume mounts" in response.text

    response = client.post(
        "/setup",
        data={
            "password": "submitted-password",
            "password_confirm": "different-password",
            "acoustid_key": "submitted-api-key",
        },
    )
    assert response.status_code == 422
    assert "Passwords do not match." in response.text
    assert "submitted-password" not in response.text
    assert "different-password" not in response.text
    assert "submitted-api-key" not in response.text


def test_help_has_task_contents_legacy_anchors_and_current_routes(client):
    response = client.get("/docs")
    assert response.status_code == 200
    html = response.text

    assert 'href="/docs" aria-current="page"' in html
    for task in ("Find &amp; fix", "Import", "Review", "Maintain", "Undo", "Schedule", "Restore", "Operator reference"):
        assert task in html
    for anchor in (
        "start", "flow", "dashboard", "settings", "library",
        "completions", "review", "jobs", "changes", "schedule", "backup",
        "formatting", "reference",
    ):
        assert f'id="{anchor}"' in html
    assert 'href="/queue?view=review"' in html
    assert 'href="/queue"' in html
    assert 'href="/completions"' in html
    assert "Keyboard shortcuts" not in html
    assert 'href="#page-top"' in html
    assert "per-field separators" in html
    assert "per-file checksums" in html
