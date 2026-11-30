"""Focused route/template contracts for the redesigned work surfaces."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from dragontag.app import main as main_mod
from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.models import FileChange, Job, JobStatus


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def _add_job(**values):
    with session() as s:
        job = Job(source_path=f"/tmp/{values['original_name']}", **values)
        s.add(job)
        s.commit()
        s.refresh(job)
        return job.id


def _delete_job(job_id):
    with session() as s:
        job = s.get(Job, job_id)
        if job:
            s.delete(job)
            s.commit()


def test_overview_uses_library_search_and_required_content_order(client):
    response = client.get("/")

    assert response.status_code == 200
    page = response.text
    assert 'method="get" action="/library"' in page
    assert "Searches the default library folder" in page
    positions = [
        page.index('id="find-track-heading"'),
        page.index('id="attention-heading"'),
        page.index('id="recent-jobs-heading"'),
        page.index('id="library-stats-heading"'),
    ]
    assert positions == sorted(positions)
    assert "[ import music ]" not in page
    assert "library-tools-heading" not in page
    assert "library health &amp; tools" not in page
    assert 'href="/queue?view=review"' in page
    assert 'href="/queue?filter=failed"' in page
    assert '<title>Overview · dragontag</title>' in page
    assert 'action="/upload" enctype="multipart/form-data"' in page
    assert 'name="return_to" value="/"' in page
    upload_form = page.split('id="overview-upload"', 1)[1].split("</form>", 1)[0]
    assert 'id="overview-files"' in upload_form and 'type="file"' in upload_form
    assert "Upload and tag" not in page
    assert "uploadFiles.addEventListener('change'" in page
    assert "document.addEventListener('drop'" in page
    assert 'href="#main-content"' in page
    assert "Skip to main content" in page


def test_import_page_has_plain_upload_and_server_folder_forms(client):
    response = client.get("/import")

    assert response.status_code == 200
    page = response.text
    assert 'method="post" action="/upload" enctype="multipart/form-data"' in page
    assert 'name="files"' in page and "multiple" in page
    assert "FLAC, MP3, WAV, M4A, MP4" in page
    assert 'method="post" action="/library/bulk-retag"' in page
    assert 'name="source_path"' in page
    assert 'name="return_to" value="/import"' in page
    assert "inside the dragontag container" in page
    assert 'name="dry_run_mode"' in page
    assert "watched drop folder" in page
    assert "selected." in page


@pytest.mark.parametrize(("return_to", "expected"), [(None, "/import"), ("/", "/"), ("//example.com", "/import")])
def test_plain_upload_post_returns_a_partial_batch_result(client, monkeypatch, return_to, expected):
    async def save_uploads(_files):
        return [123], ["bad.txt is not supported"]

    monkeypatch.setattr(main_mod.uploads, "save_uploads", save_uploads)
    response = client.post(
        "/upload",
        data={"return_to": return_to} if return_to is not None else {},
        files=[
            ("files", ("good.mp3", b"audio", "audio/mpeg")),
            ("files", ("bad.txt", b"text", "text/plain")),
        ],
    )

    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    result = parse_qs(location.query)
    assert location.path == expected
    assert "Queued 1" in result["dt_toast"][0]
    assert "Rejected 1" in result["dt_toast"][0]
    toast = json.loads(response.headers["HX-Trigger"])["showToast"]
    assert toast["message"] == result["dt_toast"][0]
    assert toast["level"] == "success"


def test_plain_folder_import_error_returns_to_import_page(client):
    response = client.post(
        "/library/bulk-retag",
        data={"source_path": "", "return_to": "/import"},
    )

    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert location.path == "/import"
    assert "server folder path" in parse_qs(location.query)["dt_toast"][0].lower()


def test_activity_filters_counts_and_actions_are_present(client):
    response = client.get("/queue")

    assert response.status_code == 200
    page = response.text
    for label in ("All", "Waiting/running", "Needs review", "Failed", "Finished"):
        assert label in page
    for action in (
        "/jobs/clear-selected",
        "/jobs/cancel-queued",
        "/jobs/clear-completed",
        "/jobs/clear-errors",
        "/jobs/clear-needs-review",
        "/jobs/clear-all",
    ):
        assert action in page
    assert "current job records" in page
    assert "Running work is not stopped by this action." in page


def test_activity_only_offers_requeue_for_terminal_ingest_jobs(client):
    ingest_id = _add_job(original_name="ui-ingest-requeue.mp3", kind="ingest", status=JobStatus.done)
    task_id = _add_job(original_name="ui-scan-no-requeue", kind="scan", status=JobStatus.done)
    try:
        response = client.get("/queue", params={"page_size": 250})
        assert response.status_code == 200
        page = response.text
        assert f'action="/jobs/{ingest_id}/requeue"' in page
        assert f'action="/jobs/{task_id}/requeue"' not in page
    finally:
        _delete_job(ingest_id)
        _delete_job(task_id)


def test_job_detail_keeps_audit_context_without_requeue_for_generic_task(client):
    job_id = _add_job(
        original_name="ui-generic-task",
        kind="scan",
        status=JobStatus.error,
        error="scan failed for test",
        log="scan started",
        chosen_tags_json={"title": "preserved"},
        destination_path="/library/ui-test",
    )
    try:
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        page = response.text
        assert f"job #{job_id}" in page
        assert "source path" in page and f"/tmp/ui-generic-task" in page
        assert "destination path" in page and "/library/ui-test" in page
        assert "scan failed for test" in page
        assert "scan started" in page
        assert '"title": "preserved"' in page
        assert f'action="/jobs/{job_id}/requeue"' not in page
    finally:
        _delete_job(job_id)


def test_change_history_preserves_separate_actions_and_shows_revert_error(client):
    with session() as s:
        change = FileChange(
            original_name="ui-change.mp3",
            file_path="/library/ui-change.mp3",
            original_path="/drop/ui-change.mp3",
            new_tags_json={"title": "Changed title", "artist_display": "Test artist", "album": "Test album"},
            revert_error="original tags could not be restored",
        )
        s.add(change)
        s.commit()
        s.refresh(change)
        change_id = change.id
    try:
        response = client.get("/changes")
        assert response.status_code == 200
        page = response.text
        assert 'id="changes-filter"' in page
        assert "Library scans update the index and do not add entries here." in page
        assert "original tags could not be restored" in page
        assert f'action="/changes/{change_id}/revert"' in page
        assert f'action="/changes/{change_id}/move-back"' in page
        assert "adds that exact file path to scan exclusions" in page
        assert "Change history cannot be cleared here" in page
        assert 'action="/changes/clear"' not in page
    finally:
        with session() as s:
            row = s.get(FileChange, change_id)
            if row:
                s.delete(row)
                s.commit()
