import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from dragontag.app import main as main_mod
from dragontag.app.main import app


def test_default_host_policy_allows_docker_proxy_host():
    """A bridge/proxy-provided host must not break normal Docker access."""
    response = TestClient(app).get("/health", headers={"host": "172.31.0.7:7593"})
    assert response.status_code == 200


def test_csp_allows_the_vendored_alpine_expression_runtime():
    response = TestClient(app).get("/health")
    assert "script-src 'self' 'unsafe-inline' 'unsafe-eval'" in response.headers["content-security-policy"]


def test_readiness_fails_closed_when_a_storage_mount_is_missing(tmp_path, monkeypatch):
    library = tmp_path / "library"
    drop = tmp_path / "missing-drop"
    library.mkdir()
    monkeypatch.setattr(
        main_mod,
        "env",
        lambda: SimpleNamespace(library_path=library, drop_path=drop),
    )

    response = main_mod.health()

    assert response.status_code == 503
    assert json.loads(response.body)["checks"]["drop"]["status"] == "unavailable"
