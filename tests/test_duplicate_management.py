from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape

import dragontag.app.main as main_mod
from dragontag.app import config
from dragontag.app.config import UserSettings
from dragontag.app.db import session
from dragontag.app.library import duplicate_management as duplicates
from dragontag.app.main import app, require_auth
from dragontag.app.models import LibraryFolder, Track


class _Ctx:
    def __init__(self):
        self.phases = []
        self.logs = []

    def phase(self, message, *, item=None):
        self.phases.append((message, item))

    def log(self, line):
        self.logs.append(line)

    def check_cancelled(self):
        pass


def _isolated_store(path: Path):
    result = config._Store()
    result._settings_path = path
    result.user = UserSettings()
    result._save(result.user)
    return result


def test_duplicate_group_ignore_is_stable_and_persistent(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    current_store = _isolated_store(settings_path)
    monkeypatch.setattr(config, "store", lambda: current_store)
    group = [
        Track(path="/library/artist/album/01.flac"),
        Track(path="/library/artist/album/01-copy.flac"),
    ]
    other_group = [
        Track(path="/library/artist/album/02.flac"),
        Track(path="/library/artist/album/02-copy.flac"),
    ]

    key = duplicates.ignore_duplicate_group(group)
    assert key == duplicates.duplicate_group_key(reversed(group))
    assert duplicates.ignore_duplicate_group(reversed(group)) == key
    assert current_store.user.ignored_duplicate_groups == [key]
    assert duplicates.filter_ignored_duplicate_groups([group, other_group]) == [
        other_group
    ]

    restarted_store = config._Store()
    restarted_store._settings_path = settings_path
    restarted_store.user = restarted_store._load()
    monkeypatch.setattr(config, "store", lambda: restarted_store)
    assert duplicates.filter_ignored_duplicate_groups([group, other_group]) == [
        other_group
    ]


def test_duplicate_group_key_rejects_non_groups():
    with pytest.raises(ValueError, match="at least two distinct paths"):
        duplicates.duplicate_group_key([Track(path="/library/only.flac")])


def test_duplicate_health_actions_render_for_each_track():
    template_dir = Path(__file__).parents[1] / "dragontag/app/web/templates"
    templates = Environment(
        loader=FileSystemLoader(template_dir),
        autoescape=select_autoescape(["html"]),
    )
    group = [
        Track(
            id=11, path="/library/Artist/Album/01.flac", title="Song",
            library_folder_id=3,
        ),
        Track(
            id=12, path="/library/Artist/Album/01-copy.flac", title="Song",
            library_folder_id=3,
        ),
    ]

    html = templates.get_template("_completions_duplicates.html").render(
        groups=[group],
        album_groups=[],
        name="duplicates",
        page=2,
        page_size=25,
        total=1,
        total_pages=1,
    )

    assert html.count('name="track_ids"') == 2
    assert 'action="/completions/duplicates/ignore"' in html
    assert 'action="/library/tracks/11/delete-duplicate"' in html
    assert 'action="/library/tracks/12/delete-duplicate"' in html
    assert 'name="confirm_delete" value="yes" required' in html
    assert "Permanently delete audio and its lyric sidecar" in html
    assert html.count("Open / manage") == 2
    assert "Ignore this duplicate group" in html


@pytest.fixture()
def duplicate_library(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    paths = [root / "one.flac", root / "two.flac"]
    for path in paths:
        path.write_bytes(b"audio")
    with session() as s:
        folder = LibraryFolder(path=str(root), label="duplicate test")
        s.add(folder)
        s.commit()
        s.refresh(folder)
        tracks = [
            Track(
                library_folder_id=folder.id, path=str(path),
                title="Song", artist="Artist", mb_track_id="same-recording",
            )
            for path in paths
        ]
        s.add_all(tracks)
        s.commit()
        for track in tracks:
            s.refresh(track)
        folder_id, track_ids = folder.id, [track.id for track in tracks]
    yield root, folder_id, track_ids
    with session() as s:
        for track_id in track_ids:
            track = s.get(Track, track_id)
            if track:
                s.delete(track)
        folder = s.get(LibraryFolder, folder_id)
        if folder:
            s.delete(folder)
        s.commit()


def test_duplicate_delete_removes_audio_sidecar_and_index_row(duplicate_library):
    root, _folder_id, track_ids = duplicate_library
    audio = root / "one.flac"
    sidecar = audio.with_suffix(".lrc")
    sidecar.write_text("[00:01.00] PRIVATE_LYRIC_PAYLOAD", encoding="utf-8")
    ctx = _Ctx()

    result = duplicates.delete_duplicate_track(
        track_ids[0], expected_path=str(audio), ctx=ctx,
    )

    assert result == {"path": str(audio), "sidecar_deleted": True}
    assert [message for message, _item in ctx.phases] == [
        "Checking duplicate deletion",
        "Waiting to safely delete duplicate",
        "Deleting duplicate audio",
    ]
    assert "PRIVATE_LYRIC_PAYLOAD" not in "\n".join(ctx.logs)
    assert not audio.exists()
    assert not sidecar.exists()
    assert (root / "two.flac").exists()
    with session() as s:
        assert s.get(Track, track_ids[0]) is None
        assert s.get(Track, track_ids[1]) is not None


def test_duplicate_delete_keeps_sidecar_shared_with_unindexed_audio(duplicate_library):
    root, _folder_id, track_ids = duplicate_library
    audio = root / "one.flac"
    other_audio = root / "one.mp3"
    other_audio.write_bytes(b"other format")
    sidecar = audio.with_suffix(".lrc")
    sidecar.write_text("[00:01.00] lyrics", encoding="utf-8")

    result = duplicates.delete_duplicate_track(track_ids[0], expected_path=str(audio))

    assert result["sidecar_deleted"] is False
    assert not audio.exists()
    assert other_audio.exists()
    assert sidecar.read_text(encoding="utf-8") == "[00:01.00] lyrics"


def test_duplicate_delete_refuses_protected_track(duplicate_library):
    root, _folder_id, track_ids = duplicate_library
    with session() as s:
        track = s.get(Track, track_ids[0])
        track.protected = True
        s.add(track)
        s.commit()

    with pytest.raises(ValueError, match="Protected"):
        duplicates.delete_duplicate_track(
            track_ids[0], expected_path=str(root / "one.flac"),
        )
    assert (root / "one.flac").exists()


def test_duplicate_delete_refuses_track_outside_library_root(duplicate_library):
    root, folder_id, track_ids = duplicate_library
    outside = root.parent / "outside.flac"
    outside.write_bytes(b"audio")
    with session() as s:
        track = s.get(Track, track_ids[0])
        track.path = str(outside)
        s.add(track)
        s.commit()

    with pytest.raises(ValueError, match="outside"):
        duplicates.delete_duplicate_track(
            track_ids[0], expected_path=str(outside),
        )
    assert outside.exists()


def test_duplicate_delete_refuses_ignored_group(duplicate_library, tmp_path, monkeypatch):
    root, _folder_id, track_ids = duplicate_library
    current_store = _isolated_store(tmp_path / "delete-settings.json")
    monkeypatch.setattr(config, "store", lambda: current_store)
    with session() as s:
        group = [s.get(Track, track_id) for track_id in track_ids]
    duplicates.ignore_duplicate_group(group)

    with pytest.raises(ValueError, match="active duplicate group"):
        duplicates.delete_duplicate_track(
            track_ids[0], expected_path=str(root / "one.flac"),
        )
    assert (root / "one.flac").exists()


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def test_ignore_route_hides_exact_group_from_report_and_counts(
    client, duplicate_library, tmp_path, monkeypatch,
):
    _root, _folder_id, track_ids = duplicate_library
    current_store = _isolated_store(tmp_path / "route-settings.json")
    monkeypatch.setattr(config, "store", lambda: current_store)
    before = main_mod._completions_counts()["dup_groups"]

    response = client.post(
        "/completions/duplicates/ignore",
        data={"track_ids": [str(track_id) for track_id in track_ids], "page": "1"},
    )

    assert response.status_code == 303
    assert "section=duplicates" in response.headers["location"]
    report = client.get("/completions/section/duplicates")
    assert "one.flac" not in report.text and "two.flac" not in report.text
    assert main_mod._completions_counts()["dup_groups"] == before - 1


def test_duplicate_delete_requires_confirmation_and_runs_locked_job(
    client, duplicate_library, monkeypatch,
):
    root, _folder_id, track_ids = duplicate_library
    jobs = []
    monkeypatch.setattr(
        "dragontag.app.main.tasks.run_task",
        lambda _kind, _name, fn: jobs.append(fn) or 987,
    )

    rejected = client.post(
        f"/library/tracks/{track_ids[0]}/delete-duplicate", data={},
    )
    assert rejected.status_code == 303
    assert (root / "one.flac").exists()

    queued = client.post(
        f"/library/tracks/{track_ids[0]}/delete-duplicate",
        data={"confirm_delete": "yes", "page": "1", "expected_path": str(root / "one.flac")},
    )
    assert queued.status_code == 303
    assert len(jobs) == 1
    assert (root / "one.flac").exists()
    jobs[0](SimpleNamespace(
        check_cancelled=lambda: None, log=lambda _line: None,
        phase=lambda *_args, **_kwargs: None,
    ))
    assert not (root / "one.flac").exists()


def test_duplicate_delete_job_refuses_track_moved_after_confirmation(
    client, duplicate_library, monkeypatch,
):
    root, _folder_id, track_ids = duplicate_library
    jobs = []
    monkeypatch.setattr(
        "dragontag.app.main.tasks.run_task",
        lambda _kind, _name, fn: jobs.append(fn) or 987,
    )

    response = client.post(
        f"/library/tracks/{track_ids[0]}/delete-duplicate",
        data={"confirm_delete": "yes", "expected_path": str(root / "one.flac")},
    )
    assert response.status_code == 303
    moved_audio = root / "moved.flac"
    (root / "one.flac").rename(moved_audio)
    with session() as s:
        track = s.get(Track, track_ids[0])
        track.path = str(moved_audio)
        s.add(track)
        s.commit()

    with pytest.raises(ValueError, match="location changed"):
        jobs[0](SimpleNamespace(
            check_cancelled=lambda: None, log=lambda _line: None,
            phase=lambda *_args, **_kwargs: None,
        ))

    assert moved_audio.exists()
    assert (root / "two.flac").exists()
    stale = client.post(
        f"/library/tracks/{track_ids[0]}/delete-duplicate",
        data={"confirm_delete": "yes", "expected_path": str(root / "one.flac")},
    )
    assert stale.status_code == 303
    assert "location+changed" in stale.headers["location"]
    assert len(jobs) == 1
