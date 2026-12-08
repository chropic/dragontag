from fastapi.testclient import TestClient

from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.models import Job, JobStatus


def test_running_job_log_is_escaped_and_polls_only_while_activity_detail_open():
    app.dependency_overrides[require_auth] = lambda: None
    with session() as s:
        job = Job(
            source_path="",
            original_name="log test",
            kind="scan",
            status=JobStatus.running,
            log="<script>running</script>",
            progress_current=1,
            progress_total=4,
            progress_item="track & one",
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id
    try:
        response = TestClient(app).get(
            f"/jobs/{job_id}/log?source=activity"
        )

        assert response.status_code == 200
        assert f'id="job-log-fragment-{job_id}"' in response.text
        assert f'data-job-status="running"' in response.text
        assert "Status: running" in response.text
        assert "every 2s" in response.text
        assert f"log-details-{job_id}" in response.text
        assert "1/4" in response.text
        assert "track &amp; one" in response.text
        assert "<script>running</script>" not in response.text
        assert "&lt;script&gt;running&lt;/script&gt;" in response.text
    finally:
        with session() as s:
            row = s.get(Job, job_id)
            if row:
                s.delete(row)
                s.commit()
        app.dependency_overrides.pop(require_auth, None)


def test_terminal_job_log_shows_error_and_stops_polling():
    app.dependency_overrides[require_auth] = lambda: None
    with session() as s:
        job = Job(
            source_path="",
            original_name="log error test",
            kind="scan",
            status=JobStatus.error,
            log="Last phase",
            error="<script>failed</script>",
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id
    try:
        response = TestClient(app).get(f"/jobs/{job_id}/log")

        assert response.status_code == 200
        assert "Last phase" in response.text
        assert "failed" in response.text
        assert "&lt;script&gt;failed&lt;/script&gt;" in response.text
        assert "hx-trigger" not in response.text
        assert "hx-get" not in response.text
    finally:
        with session() as s:
            row = s.get(Job, job_id)
            if row:
                s.delete(row)
                s.commit()
        app.dependency_overrides.pop(require_auth, None)
