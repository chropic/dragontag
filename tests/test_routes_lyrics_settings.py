"""The lyrics settings form round-trips quality tiers and fallback sources."""
import re

import pytest
from fastapi.testclient import TestClient

from dragontag.app.config import UserSettings, settings, store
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
                "lyrics_upgrade_native": "on",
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
        assert settings().lyrics_upgrade_native is True

        resp = client.post("/settings", data=_base_form())
        assert resp.status_code == 303
        assert settings().lyrics_enabled is False
        assert settings().lyrics_fetch_native is False
        assert settings().lyrics_fetch_synced is False
        assert settings().lyrics_fetch_unsynced is False
        assert settings().lyrics_fallback_providers == []
        assert settings().lyrics_skip_existing is False
        assert settings().lyrics_upgrade_native is False
    finally:
        store().update(before)


def test_settings_page_has_all_controls_and_section_index(client):
    assert UserSettings().lyrics_upgrade_native is False
    response = client.get("/settings")
    assert response.status_code == 200
    html = response.text
    assert 'href="/settings" aria-current="page"' in html

    for section in (
        "Ingest &amp; identification", "Lyrics &amp; artwork",
        "Tag formatting &amp; genres", "File naming &amp; folders",
        "Scan filters", "Integrations", "System &amp; time zone",
        "Library index",
    ):
        assert section in html

    expected_names = {
        "acoustid_enabled", "score_threshold", "network_timeout_seconds",
        "fingerprint_timeout_seconds", "watcher_enabled", "watcher_settle_seconds",
        "watcher_ignore_patterns_raw", "dry_run", "lyrics_enabled",
        "lyrics_fetch_native", "lyrics_fetch_synced", "lyrics_fetch_unsynced",
        "lyrics_fallback_providers", "lyrics_skip_existing",
        "lyrics_upgrade_native",
        "cover_allow_release_group_fallback", "cover_min_overwrite_pixels",
        "format_title_case", "format_fix_qualifiers", "format_grammar_correct",
        "format_grammar_fix_allcaps", "format_grammar_fix_contractions",
        "format_grammar_fix_possessives", "format_grammar_fix_punct_spacing",
        "genre_whitelist_enabled", "genre_limit", "genre_casing",
        "sep_ARTIST", "sep_album_artist", "sep_ARTISTS", "sep_ARTISTSORT",
        "sep_ALBUMARTISTSORT", "sep_GENRE", "sep_LABEL", "sep_ISRC",
        "sep_COMPOSER", "sep_CONDUCTOR", "sep_LYRICIST", "sep_ARRANGER",
        "skip_fields", "filename_template_single", "filename_template_multidisc",
        "multidisc_folder_template", "folder_artist_split_separators",
        "fold_edition_suffixes", "quarantine_path", "scan_filter_patterns_raw",
        "scan_exclude_dirs_raw", "scan_exclude_files_raw", "replaygain_tool_path",
        "webhook_url", "webhook_on_done", "webhook_on_error",
        "musicbrainz_server", "musicbrainz_user_agent", "max_recent_changes",
        "log_verbosity", "timezone",
    }
    controls = re.findall(r"<(?:input|select|textarea)\b([^>]*)>", html)
    names = {match.group(1) for attrs in controls if (match := re.search(r'\bname="([^"]+)"', attrs))}
    assert expected_names <= names
    assert not any(re.search(r"\bdisabled(?:\s|=|$)", attrs) for attrs in controls)

    assert 'href="#ingest-identification"' in html
    assert 'href="#library-index"' in html
    assert 'action="/settings/rebuild-library-index"' in html
    assert "Audio files will not be modified" in html
    assert 'href="/backup/download"' in html
    assert 'action="/backup/restore"' in html
    assert "replaces the current database and configuration" in html
