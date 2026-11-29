"""The lyrics settings form round-trips quality tiers and fallback sources."""
import pytest
from fastapi.testclient import TestClient

from dragontag.app.config import settings, store
from dragontag.app.main import app, require_auth


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def _base_form():
    return {
        "score_threshold": "0.85",
        "filename_template_single": "{track:02d}. {title}.{ext}",
        "filename_template_multidisc": "{track:02d}. {title}.{ext}",
        "multidisc_folder_template": "Disc {disc}",
        **{
            f"sep_{key}": ";"
            for key in (
                "ARTIST", "album_artist", "ARTISTS", "ARTISTSORT",
                "ALBUMARTISTSORT", "GENRE", "LABEL", "ISRC", "COMPOSER",
                "CONDUCTOR", "LYRICIST", "ARRANGER",
            )
        },
    }


def test_lyrics_controls_save_and_unchecked_boxes_clear(client, monkeypatch):
    from dragontag.app import main as main_mod

    monkeypatch.setattr(main_mod.watcher, "start", lambda: None)
    monkeypatch.setattr(main_mod.watcher, "stop", lambda: None)
    before = settings().model_dump()
    try:
        resp = client.post(
            "/settings",
            data={
                **_base_form(),
                "lyrics_enabled": "on",
                "lyrics_fetch_native": "on",
                "lyrics_fetch_synced": "on",
                "lyrics_skip_existing": "on",
                "lyrics_fallback_providers": ["lrclib", "kuwo"],
            },
        )
        assert resp.status_code == 303
        assert settings().lyrics_enabled is True
        assert settings().lyrics_fetch_native is True
        assert settings().lyrics_fetch_synced is True
        assert settings().lyrics_fetch_unsynced is False
        assert settings().lyrics_fallback_providers == ["lrclib", "kuwo"]
        assert settings().lyrics_skip_existing is True

        resp = client.post("/settings", data=_base_form())
        assert resp.status_code == 303
        assert settings().lyrics_enabled is False
        assert settings().lyrics_fetch_native is False
        assert settings().lyrics_fetch_synced is False
        assert settings().lyrics_fetch_unsynced is False
        assert settings().lyrics_fallback_providers == []
        assert settings().lyrics_skip_existing is False
    finally:
        store().update(before)
