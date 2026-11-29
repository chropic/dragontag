import io

from PIL import Image
from fastapi.testclient import TestClient

from dragontag.app.main import app, require_auth
from dragontag.app.tagging import coverart


def test_preview_uses_release_thumbnail_and_caps_bytes(monkeypatch):
    out = io.BytesIO()
    Image.new("RGB", (1, 1), "black").save(out, format="PNG")
    calls = {}

    class Response:
        status_code = 200

    monkeypatch.setattr(
        coverart, "_get_json",
        lambda url: {"images": [{"front": True, "thumbnails": {"250": "https://coverartarchive.org/thumb"}}]},
    )

    def fetch(url, **kwargs):
        calls.update(url=url, kwargs=kwargs)
        return Response(), out.getvalue()

    monkeypatch.setattr(coverart, "fetch_bytes", fetch)
    preview = coverart.fetch_preview_for_release("00000000-0000-0000-0000-000000000000")
    assert preview is not None
    assert calls["kwargs"]["max_bytes"] == 512 * 1024
    assert calls["url"].endswith("/thumb")


def test_cover_preview_route_accepts_only_release_mbid(monkeypatch):
    app.dependency_overrides[require_auth] = lambda: None
    monkeypatch.setattr(
        "dragontag.app.tagging.coverart.fetch_preview_for_release",
        lambda release_id: coverart.CoverArt(b"image", "image/png", 1, 1),
    )
    try:
        client = TestClient(app)
        valid = client.get("/musicbrainz/cover-preview/00000000-0000-0000-0000-000000000000")
        invalid = client.get("/musicbrainz/cover-preview/not-a-release")
        assert valid.status_code == 200
        assert valid.headers["content-type"] == "image/png"
        assert valid.headers["cache-control"] == "private, max-age=300"
        assert invalid.status_code == 404
    finally:
        app.dependency_overrides.pop(require_auth, None)
