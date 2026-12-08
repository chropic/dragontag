from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

import dragontag.app.main as main_mod
from dragontag.app.db import session
from dragontag.app.library import actions
from dragontag.app.main import app, require_auth
from dragontag.app.models import HealthItem, IncompleteAlbum, Job, JobStatus, LibraryFolder, Track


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
        row = LibraryFolder(path=str(tmp_path), label="bulk-test")
        s.add(row)
        s.commit()
        s.refresh(row)
        folder_id = row.id
    yield folder_id, tmp_path
    with session() as s:
        for job in s.exec(select(Job)).all():
            if job.source_path.startswith(f"album:{folder_id}:"):
                s.delete(job)
        for model in (HealthItem, IncompleteAlbum, Track):
            for row in s.exec(
                select(model).where(model.library_folder_id == folder_id)
            ).all():
                s.delete(row)
        row = s.get(LibraryFolder, folder_id)
        if row:
            s.delete(row)
        s.commit()


def _track(folder_id, path: Path, **fields):
    with session() as s:
        track = Track(library_folder_id=folder_id, path=str(path), **fields)
        s.add(track)
        s.commit()
        s.refresh(track)
        return track.id


def test_fetch_all_selects_every_current_finding_across_pages(
    client, folder, monkeypatch,
):
    folder_id, root = folder
    ids = []
    with session() as s:
        for index in range(13):
            track = Track(
                library_folder_id=folder_id,
                path=str(root / f"track-{index}.flac"),
                has_lyrics=False,
            )
            s.add(track)
            s.flush()
            ids.append(track.id)
            s.add(HealthItem(
                category="missing_cover", library_folder_id=folder_id,
                track_id=track.id, path=track.path,
            ))
        s.commit()

    queued = []
    monkeypatch.setattr(
        main_mod.tasks, "run_task",
        lambda kind, name, fn, **kwargs: queued.append((kind, name, kwargs)) or 77,
    )
    response = client.post("/completions/fix-all/covers", data={"confirm_all": "1"})

    assert response.status_code == 303
    message = parse_qs(urlsplit(response.headers["location"]).query)["dt_toast"][0]
    assert "13 affected track(s) across all pages" in message
    assert queued == [(
        "fetch_covers", "Fetch covers for all health findings (13)",
        {"source_path": "completions:all:covers", "deduplicate": True},
    )]
    assert main_mod._completions_all_fix_track_ids("covers") == ids


def test_fetch_all_requires_confirmation_and_rejects_other_sections(
    client, monkeypatch,
):
    started = []
    monkeypatch.setattr(
        main_mod.tasks, "run_task",
        lambda *args, **kwargs: started.append(args) or 88,
    )

    missing_confirmation = client.post("/completions/fix-all/genres")
    invalid_issue = client.post(
        "/completions/fix-all/untagged", data={"confirm_all": "1"},
    )

    assert missing_confirmation.status_code == 303
    assert invalid_issue.status_code == 404
    assert not started


def test_health_cover_uses_configured_release_group_fallback_and_resolves_report(
    folder, monkeypatch,
):
    folder_id, root = folder
    path = root / "song.wav"
    sibling_path = root / "sibling.wav"
    path.write_bytes(b"audio")
    sibling_path.write_bytes(b"audio")
    track_id = _track(
        folder_id, path, mb_album_id="release", mb_release_group_id="group",
    )
    sibling_id = _track(
        folder_id, sibling_path, mb_album_id="release", mb_release_group_id="group",
    )
    with session() as s:
        for current_id, current_path in ((track_id, path), (sibling_id, sibling_path)):
            s.add(HealthItem(
                category="missing_cover", library_folder_id=folder_id,
                track_id=current_id, path=str(current_path),
            ))
        s.commit()

    release_calls = []
    group_calls = []
    writes = []
    cover = SimpleNamespace(data=b"cover", mime="image/jpeg", width=600)
    monkeypatch.setattr(
        "dragontag.app.tagging.coverart.fetch_for_release",
        lambda release: release_calls.append(release) or None,
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.coverart.fetch_for_release_group",
        lambda group: group_calls.append(group) or cover,
    )
    monkeypatch.setattr(actions, "_find_cover", lambda _path: None)
    monkeypatch.setattr(actions, "_read_embedded_picture", lambda _path: (None, None))
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_cover",
        lambda path, *_args: writes.append(("embedded", path)),
    )
    monkeypatch.setattr(
        "dragontag.app.library.mover.write_cover_jpg",
        lambda path, *_args, **_kwargs: writes.append(("sidecar", path)) or path / "cover.jpg",
    )
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            cover_min_overwrite_pixels=0, cover_allow_release_group_fallback=True,
        ),
    )
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda _line: None,
    )

    result = main_mod._run_completions_fix("covers", (track_id,), ctx)

    assert result == {"processed": 1, "fetched": 1}
    assert release_calls == ["release"]
    assert group_calls == ["group"]
    assert [kind for kind, _path in writes] == ["embedded", "sidecar"]
    with session() as s:
        assert not s.exec(select(HealthItem).where(
            HealthItem.category == "missing_cover",
            HealthItem.library_folder_id == folder_id,
        )).all()


def test_health_genre_zero_result_logs_why(folder, monkeypatch):
    folder_id, root = folder
    path = root / "song.wav"
    path.write_bytes(b"audio")
    track_id = _track(
        folder_id, path, mb_track_id="recording", mb_release_group_id="group",
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_recording",
        lambda _id: {"tag-list": []},
    )
    monkeypatch.setattr(
        "dragontag.app.identify.musicbrainz.fetch_release_group",
        lambda _id: {"tag-list": []},
    )
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.read_genre", lambda _path: None,
    )
    logs = []
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=logs.append,
    )

    result = main_mod._run_completions_fix("genres", (track_id,), ctx)

    assert result == {"processed": 1, "tagged": 0}
    assert "No usable MusicBrainz genres were found" in "\n".join(logs)


def test_existing_genre_clears_stale_finding_without_musicbrainz_id(folder, monkeypatch):
    folder_id, root = folder
    path = root / "track.wav"
    path.touch()
    track_id = _track(folder_id, path)
    with session() as s:
        item = HealthItem(
            category="missing_genre", track_id=track_id, path=str(path),
            library_folder_id=folder_id,
        )
        s.add(item)
        s.commit()
        s.refresh(item)
        item_id = item.id
    monkeypatch.setattr("dragontag.app.tagging.partial.read_genre", lambda _: ["Jazz"])
    ctx = SimpleNamespace(
        check_cancelled=lambda: None, phase=lambda *args, **kwargs: None,
        progress=lambda *args, **kwargs: None,
        log=lambda _: None,
    )

    assert main_mod._run_completions_fix("genres", (track_id,), ctx)["tagged"] == 0
    with session() as s:
        assert s.get(HealthItem, item_id) is None


def test_cover_sidecar_failure_keeps_embedded_success_and_other_findings(
    folder, monkeypatch,
):
    folder_id, root = folder
    selected_path = root / "selected.wav"
    sibling_path = root / "sibling.wav"
    selected_path.write_bytes(b"audio")
    sibling_path.write_bytes(b"audio")
    selected_id = _track(folder_id, selected_path, mb_album_id="release")
    sibling_id = _track(folder_id, sibling_path, mb_album_id="release")
    with session() as s:
        for track_id, path in (
            (selected_id, selected_path), (sibling_id, sibling_path),
        ):
            s.add(HealthItem(
                category="missing_cover", library_folder_id=folder_id,
                track_id=track_id, path=str(path),
            ))
        s.commit()
    monkeypatch.setattr(
        "dragontag.app.tagging.coverart.fetch_for_release",
        lambda _release: SimpleNamespace(data=b"cover", mime="image/jpeg", width=600),
    )
    monkeypatch.setattr(actions, "_find_cover", lambda _path: None)
    monkeypatch.setattr(actions, "_read_embedded_picture", lambda _path: (None, None))
    embedded = []
    monkeypatch.setattr(
        "dragontag.app.tagging.partial.write_cover",
        lambda path, *_args: embedded.append(path),
    )
    monkeypatch.setattr(
        "dragontag.app.library.mover.write_cover_jpg",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("read-only directory")),
    )
    monkeypatch.setattr(
        "dragontag.app.config.settings",
        lambda: SimpleNamespace(
            cover_min_overwrite_pixels=0, cover_allow_release_group_fallback=False,
        ),
    )
    logs = []
    ctx = SimpleNamespace(
        check_cancelled=lambda: None,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=logs.append,
    )

    result = main_mod._run_completions_fix("covers", (selected_id,), ctx)

    assert result == {"processed": 1, "fetched": 1}
    assert embedded == [selected_path]
    assert any("embedded" in line and "sidecar write failed" in line for line in logs)
    with session() as s:
        findings = s.exec(select(HealthItem).where(
            HealthItem.category == "missing_cover",
        )).all()
        assert [finding.track_id for finding in findings] == [sibling_id]


def test_complete_all_selects_only_eligible_release_rows(client, folder, monkeypatch):
    folder_id, _root = folder
    with session() as s:
        eligible = IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release-eligible",
            album="Eligible", stale=False, inventory_complete=True,
            release_tracks_json=[{"status": "missing"}],
        )
        stale = IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release-stale",
            album="Stale", stale=True, inventory_complete=True,
            release_tracks_json=[{"status": "missing"}],
        )
        uncertain = IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release-uncertain",
            album="Uncertain", stale=False, inventory_complete=True,
            release_tracks_json=[{"status": "uncertain"}],
        )
        for row in (eligible, stale, uncertain):
            s.add(row)
        s.commit()
        s.refresh(eligible)

    monkeypatch.setattr(main_mod.album_completion, "configured", lambda: True)
    scheduled = []
    monkeypatch.setattr(
        main_mod, "_run_complete_all",
        lambda refs, _ctx: scheduled.append(refs),
    )
    monkeypatch.setattr(
        main_mod.tasks, "run_task",
        lambda _kind, _name, fn, **_kwargs: fn(SimpleNamespace()) or 90,
    )

    response = client.post(
        "/library/incomplete/complete-all",
        data={"confirm_all": "1", "page": "3", "page_size": "25"},
    )

    assert response.status_code == 303
    message = parse_qs(urlsplit(response.headers["location"]).query)["dt_toast"][0]
    assert "1 eligible album(s)" in message
    assert scheduled == [((eligible.id, folder_id, "release-eligible", "Eligible"),)]


def test_stopping_complete_all_leaves_current_album_job_running(folder, monkeypatch):
    folder_id, _root = folder
    refs = []
    with session() as s:
        for release_id in ("release-one", "release-two"):
            album = IncompleteAlbum(
                library_folder_id=folder_id, mb_album_id=release_id,
                album=release_id, stale=False, inventory_complete=True,
                release_tracks_json=[{"status": "missing"}],
            )
            s.add(album)
            s.flush()
            refs.append((album.id, folder_id, release_id, release_id))
        s.commit()

    queued = []

    def queue(child_folder_id, release_id, title):
        with session() as s:
            job = Job(
                source_path=f"album:{child_folder_id}:{release_id}",
                original_name=title, kind="album_completion",
                status=JobStatus.running,
            )
            s.add(job)
            s.commit()
            s.refresh(job)
            job_id = job.id
        queued.append((release_id, job_id))
        return job_id

    monkeypatch.setattr(main_mod.album_completion, "queue", queue)
    checks = 0

    def check_cancelled():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise main_mod.tasks.TaskCancelled()

    ctx = SimpleNamespace(
        check_cancelled=check_cancelled,
        phase=lambda *_args, **_kwargs: None,
        progress=lambda *_args, **_kwargs: None,
        log=lambda *_args, **_kwargs: None,
    )
    with pytest.raises(main_mod.tasks.TaskCancelled):
        main_mod._run_complete_all(tuple(refs), ctx)

    assert [release for release, _job_id in queued] == ["release-one"]
    with session() as s:
        child = s.get(Job, queued[0][1])
        assert child.status == JobStatus.running


def test_bulk_controls_are_shown_only_for_supported_reports(
    client, folder, monkeypatch,
):
    folder_id, root = folder
    track_id = _track(folder_id, root / "missing.flac", has_lyrics=False)
    with session() as s:
        s.add(HealthItem(
            category="missing_cover", library_folder_id=folder_id,
            track_id=track_id, path=str(root / "missing.flac"),
        ))
        s.add(HealthItem(
            category="missing_genre", library_folder_id=folder_id,
            track_id=track_id, path=str(root / "missing.flac"),
        ))
        s.add(IncompleteAlbum(
            library_folder_id=folder_id, mb_album_id="release",
            album="Album", stale=False, inventory_complete=True,
            release_tracks_json=[{"status": "missing"}],
        ))
        s.commit()
    monkeypatch.setattr(main_mod.album_completion, "configured", lambda: True)

    lyrics = client.get("/completions?section=no-lyrics")
    covers = client.get("/completions?section=covers")
    genres = client.get("/completions?section=genres")
    missing = client.get("/completions?section=missing-tracks")

    assert 'action="/completions/fix-all/no-lyrics"' in lyrics.text
    assert "Fetch all lyrics" in lyrics.text
    assert 'action="/completions/fix-all/covers"' in covers.text
    assert "Fetch all covers" in covers.text
    assert 'action="/completions/fix-all/genres"' in genres.text
    assert "Fetch all genres" in genres.text
    assert 'action="/library/incomplete/complete-all"' in missing.text
    assert "Complete all eligible albums" in missing.text
