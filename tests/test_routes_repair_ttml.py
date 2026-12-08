from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.models import LibraryFolder


def test_library_actions_requires_authentication(monkeypatch):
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
        response = TestClient(app, follow_redirects=False).post(
            "/library/actions",
            data={"folder_id": "12", "action_keys": "repair_ttml"},
        )
        assert response.status_code == 303
        assert response.headers["location"] in {"/setup", "/login"}
    finally:
        if previous is not None:
            app.dependency_overrides[require_auth] = previous


def test_repair_ttml_queues_with_selected_folder_helpers(monkeypatch, tmp_path):
    from dragontag.app import main
    from dragontag.app.library import actions

    app.dependency_overrides[require_auth] = lambda: None
    with session() as s:
        folder = LibraryFolder(path=str(tmp_path), label="TTML test")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        folder_id = folder.id

    submitted = []
    called = []
    monkeypatch.setitem(
        actions.LIBRARY_ACTIONS,
        "repair_ttml",
        ("Repair TTML timing", "", lambda fid, ctx=None: called.append((fid, ctx))),
    )
    monkeypatch.setattr(
        main.tasks,
        "run_task",
        lambda kind, name, fn: submitted.append((kind, name, fn)) or 712,
    )
    try:
        response = TestClient(app, follow_redirects=False).post(
            "/library/actions",
            data={"folder_id": str(folder_id), "action_keys": "repair_ttml"},
        )
        assert response.status_code == 303
        assert len(submitted) == 1
        kind, name, run = submitted[0]
        assert (kind, name) == (
            "repair_ttml", f"Repair TTML timing (folder {folder_id})",
        )
        ctx = SimpleNamespace(phase=lambda *_args, **_kwargs: None)
        run(ctx)
        assert called == [(folder_id, ctx)]

        location = urlsplit(response.headers["location"])
        assert location.path == "/library/tools"
        assert parse_qs(location.query)["folder_id"] == [str(folder_id)]
        assert parse_qs(location.query)["dt_job"] == ["712"]
    finally:
        app.dependency_overrides.pop(require_auth, None)
        with session() as s:
            row = s.get(LibraryFolder, folder_id)
            if row:
                s.delete(row)
            s.commit()
