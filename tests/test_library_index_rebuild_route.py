from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

import dragontag.app.main as main_mod
from dragontag.app.db import session
from dragontag.app.main import app, require_auth
from dragontag.app.models import LibraryFolder


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


@pytest.fixture()
def folder(tmp_path):
    with session() as s:
        folder = LibraryFolder(path=str(tmp_path), label="index-rebuild-test")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        folder_id = folder.id
    yield folder_id
    with session() as s:
        folder = s.get(LibraryFolder, folder_id)
        if folder:
            s.delete(folder)
        s.commit()


def test_rebuild_route_requires_confirmation_and_queues_tracked_work(
    client, folder, monkeypatch,
):
    monkeypatch.setattr(
        main_mod, "_library_index_rebuild_state",
        lambda _exclude_job_id=None: (0, 1),
    )
    started = []
    callbacks = []

    def run_task(kind, name, fn, **kwargs):
        started.append((kind, name, kwargs))
        callbacks.append(fn)
        return 701

    monkeypatch.setattr(main_mod.tasks, "run_task", run_task)

    no_confirmation = client.post("/settings/rebuild-library-index")
    queued_response = client.post(
        "/settings/rebuild-library-index", data={"confirm_rebuild": "1"},
    )

    assert no_confirmation.status_code == 303
    assert queued_response.status_code == 303
    assert started == [(
        "library_index_rebuild",
        "Rebuild library index",
        {"source_path": "library:index-rebuild", "deduplicate": True},
    )]
    events = []

    def rebuild_library_index(*, ctx):
        events.append(("rebuild", ctx.job_id))
        return {"scanned": 0}

    monkeypatch.setattr(
        "dragontag.app.library.rebuild.rebuild_library_index",
        rebuild_library_index,
    )
    ctx = SimpleNamespace(
        job_id=-1,
        phase=lambda message, **kwargs: events.append(("phase", message, kwargs)),
    )
    assert callbacks[0](ctx) == {"scanned": 0}
    assert events[0][0] == "phase"
    assert events[1] == ("rebuild", -1)


def test_rebuild_route_refuses_to_start_while_a_job_is_active(
    client, folder, monkeypatch,
):
    monkeypatch.setattr(
        main_mod, "_library_index_rebuild_state",
        lambda _exclude_job_id=None: (1, 1),
    )
    response = client.post(
        "/settings/rebuild-library-index", data={"confirm_rebuild": "1"},
    )

    assert response.status_code == 303
    message = parse_qs(urlsplit(response.headers["location"]).query)["dt_toast"][0]
    assert "refused while 1 job(s) are active" in message
