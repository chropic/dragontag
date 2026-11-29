from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from dragontag.app.main import app, require_auth


def test_repair_ttml_requires_authentication(monkeypatch):
    from dragontag.app import main

    previous = app.dependency_overrides.pop(require_auth, None)
    monkeypatch.setattr(
        main.tasks,
        "run_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unauthenticated route queued work")
        ),
    )
    try:
        response = TestClient(app, follow_redirects=False).post("/library/repair-ttml")
        assert response.status_code == 303
        assert response.headers["location"] in {"/setup", "/login"}
    finally:
        if previous is not None:
            app.dependency_overrides[require_auth] = previous


def test_repair_ttml_queues_one_global_job_and_redirects_to_queue(monkeypatch):
    from dragontag.app import main

    app.dependency_overrides[require_auth] = lambda: None
    submitted = []
    job_calls = []

    def run_task(kind, name, fn):
        submitted.append((kind, name, fn))
        return 712

    def repair_all(ctx=None):
        job_calls.append(ctx)
        return {"repaired_audio": 0}

    monkeypatch.setattr(main.tasks, "run_task", run_task)
    monkeypatch.setattr(
        "dragontag.app.library.actions.repair_ttml_all_libraries", repair_all
    )
    try:
        response = TestClient(app, follow_redirects=False).post(
            "/library/repair-ttml?folder_id=12&q=only-this-tab",
            data={"folder_id": "12", "q": "only-this-search"},
        )
        assert response.status_code == 303
        assert len(submitted) == 1
        kind, name, fn = submitted[0]
        assert (kind, name) == (
            "repair_ttml",
            "Repair TTML lyrics (all libraries)",
        )
        fn("task-context")
        assert job_calls == ["task-context"]

        location = urlsplit(response.headers["location"])
        assert location.path == "/queue"
        query = parse_qs(location.query)
        assert query["dt_job"] == ["712"]
        assert "TTML repair queued for all libraries" in query["dt_toast"][0]
    finally:
        app.dependency_overrides.pop(require_auth, None)
