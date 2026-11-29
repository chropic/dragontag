"""Activity/review routes preserve the supported legacy URLs and auth gate."""
from fastapi.testclient import TestClient

from dragontag.app.main import app, _safe_queue_return, _safe_ui_return_url

client = TestClient(app, follow_redirects=False)


def test_jobs_redirects_to_queue():
    r = client.get("/jobs")
    assert r.status_code == 308
    assert r.headers["location"] == "/queue?page=1"


def test_jobs_redirect_preserves_page():
    r = client.get("/jobs", params={"page": 3})
    assert r.status_code == 308
    assert r.headers["location"] == "/queue?page=3"


def test_review_redirects_to_queue():
    r = client.get("/review")
    assert r.status_code == 308
    assert r.headers["location"] == "/queue?view=review"


def test_review_redirect_preserves_supported_list_context():
    r = client.get("/review", params={"page": 3, "page_size": 25, "reason": "low_score"})
    assert r.status_code == 308
    assert r.headers["location"] == "/queue?view=review&page=3&page_size=25&reason=low_score"


def test_queue_is_auth_gated():
    r = client.get("/queue")
    # No password configured in the test env → bounced to /setup (303),
    # or /login when one is. Either way: not a 200 without a session.
    assert r.status_code == 303
    assert r.headers["location"] in ("/setup", "/login")


def test_job_detail_route_still_exists():
    # /jobs/{id} must NOT be swallowed by the /jobs redirect.
    r = client.get("/jobs/999999")
    assert r.status_code == 303  # auth bounce, not 308 redirect to /queue


def test_return_context_is_allowlisted_and_keeps_supported_view_state():
    assert _safe_queue_return("https://evil.example/") == "/queue"
    assert _safe_queue_return("/queue?view=review&page=2&reason=low_score") == (
        "/queue?view=review&page=2&reason=low_score"
    )
    assert _safe_ui_return_url("//evil.example", "/library") == "/library"
    assert _safe_ui_return_url(
        "/completions?section=genres&page=3&page_size=25", "/library"
    ) == "/completions?section=genres&page=3&page_size=25"
