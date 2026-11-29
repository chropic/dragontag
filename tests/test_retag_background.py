"""The retag route must return immediately (the folder walk + per-file enqueue
used to run in the HTTP request thread and hang the browser on large folders);
the enqueue now runs as a background 'retag' task that _batch_guard ignores."""
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from dragontag.app.db import session
from dragontag.app.main import _batch_guard, app, require_auth
from dragontag.app.models import Job, JobStatus, Track


@pytest.fixture()
def client():
    app.dependency_overrides[require_auth] = lambda: None
    try:
        yield TestClient(app, follow_redirects=False)
    finally:
        app.dependency_overrides.pop(require_auth, None)


def _make_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 50)


def _wait_for_job(job_id: int, timeout: float = 10.0) -> Job:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with session() as s:
            row = s.get(Job, job_id)
            if row and row.status not in (JobStatus.running, JobStatus.queued):
                return row
        time.sleep(0.05)
    raise AssertionError("retag job did not finish in time")


@pytest.mark.parametrize(
    ("mode", "legacy", "expected"),
    [
        (None, None, None),
        ("default", None, None),
        ("preview", None, True),
        ("write", None, False),
        (None, "on", True),
        (None, "off", False),
    ],
)
def test_dry_run_run_mode_is_explicit(mode, legacy, expected):
    from dragontag.app.main import _dry_run_override

    assert _dry_run_override(mode, legacy) is expected


def test_dry_run_run_mode_rejects_unknown_value():
    from dragontag.app.main import _dry_run_override

    with pytest.raises(ValueError):
        _dry_run_override("maybe", None)


def test_retag_returns_immediately_and_enqueues_in_background(client, tmp_path, monkeypatch):
    from dragontag.app.ingest import bulk

    monkeypatch.setattr(bulk, "submit", lambda _job_id, **_kwargs: None)
    for n in ("01.wav", "02.wav"):
        _make_wav(tmp_path / "Album" / n)

    resp = client.post(
        "/library/bulk-retag",
        data={"source_path": str(tmp_path), "dry_run_mode": "preview"},
    )

    assert resp.status_code == 303
    with session() as s:
        retag_job = s.exec(
            select(Job).where(Job.kind == "retag").order_by(Job.id.desc())
        ).first()
    assert retag_job is not None
    done = _wait_for_job(retag_job.id)
    assert done.status == JobStatus.done, done.error
    # The background task actually created the per-file ingest jobs.
    with session() as s:
        ingest = s.exec(
            select(Job).where(
                Job.kind == "ingest",
                Job.source_path.in_([str(tmp_path / "Album" / n) for n in ("01.wav", "02.wav")]),
            )
        ).all()
    assert len(ingest) == 2
    assert all(job.dry_run_override is True for job in ingest)
    # Album grouping metadata was applied at enqueue time.
    assert all(j.group_key == str((tmp_path / "Album").resolve()) for j in ingest)


def test_bulk_album_is_not_visible_until_all_jobs_are_persisted(tmp_path, monkeypatch):
    from dragontag.app.ingest import bulk, pipeline

    source = tmp_path / "library"
    first = source / "Album" / "01.wav"
    _make_wav(first)
    _make_wav(source / "Album" / "02.wav")
    monkeypatch.setattr(
        bulk,
        "settings",
        lambda: SimpleNamespace(
            scan_filter_patterns=[], scan_exclude_dirs=[], scan_exclude_files=[]
        ),
    )
    monkeypatch.setattr(bulk, "submit", lambda _job_id: None)

    original_enqueue = bulk.enqueue
    first_persisted = threading.Event()
    continue_enqueue = threading.Event()
    selector_started = threading.Event()
    selection_finished = threading.Event()
    observed = []
    failures = []

    def pause_after_first(path, **kwargs):
        job = original_enqueue(path, **kwargs)
        if path == first:
            first_persisted.set()
            if not continue_enqueue.wait(5):
                raise AssertionError("timed out waiting to finish album enqueue")
        return job

    def enqueue_album():
        try:
            bulk.enqueue_folder(source)
        except BaseException as exc:
            failures.append(exc)

    def select_job():
        selector_started.set()
        try:
            pipeline._next_queued_job_id()
            with session() as s:
                rows = s.exec(
                    select(Job).where(
                        Job.kind == "ingest",
                        Job.group_key == str((source / "Album").resolve()),
                    )
                ).all()
            observed.append(len(rows))
        except BaseException as exc:
            failures.append(exc)
        finally:
            selection_finished.set()

    monkeypatch.setattr(bulk, "enqueue", pause_after_first)
    enqueue_thread = threading.Thread(target=enqueue_album)
    select_thread = threading.Thread(target=select_job)
    enqueue_thread.start()
    try:
        assert first_persisted.wait(5)
        select_thread.start()
        assert selector_started.wait(5)
        assert not selection_finished.wait(0.1)
    finally:
        continue_enqueue.set()
        enqueue_thread.join(5)
        if select_thread.ident is not None:
            select_thread.join(5)

    assert not enqueue_thread.is_alive()
    assert not select_thread.is_alive()
    assert failures == []
    assert observed == [2]


def test_invalid_path_errors_without_creating_a_job(client, tmp_path):
    with session() as s:
        before = len(s.exec(select(Job).where(Job.kind == "retag")).all())

    resp = client.post("/library/bulk-retag", data={"source_path": str(tmp_path / "nope")})

    assert resp.status_code == 204  # htmx-less toast path returns no redirect on error
    assert "error" in resp.headers.get("HX-Trigger", "")
    with session() as s:
        after = len(s.exec(select(Job).where(Job.kind == "retag")).all())
    assert after == before


def test_htmx_request_gets_toast_without_redirect(client, tmp_path, monkeypatch):
    from dragontag.app.ingest import bulk

    monkeypatch.setattr(bulk, "submit", lambda _job_id, **_kwargs: None)
    _make_wav(tmp_path / "one.wav")
    resp = client.post(
        "/library/bulk-retag",
        data={"source_path": str(tmp_path), "dry_run": "on"},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 204
    assert "showToast" in resp.headers.get("HX-Trigger", "")


def test_bulk_retag_skips_protected_track_even_without_scan_exclusion(tmp_path, monkeypatch):
    from dragontag.app.ingest import bulk

    source = tmp_path / "library"
    p = source / "protected.wav"
    _make_wav(p)
    with session() as s:
        s.add(Track(path=str(p), protected=True))
        s.commit()

    monkeypatch.setattr(
        bulk, "settings",
        lambda: SimpleNamespace(
            scan_filter_patterns=[], scan_exclude_dirs=[], scan_exclude_files=[]
        ),
    )
    monkeypatch.setattr(bulk, "submit", lambda _job_id, **_kwargs: None)

    assert bulk.enqueue_folder(source) == 0
    with session() as s:
        jobs = s.exec(
            select(Job).where(Job.kind == "ingest", Job.source_path == str(p))
        ).all()
    assert jobs == []


def test_retag_selected_does_not_enqueue_protected_track(client, tmp_path, monkeypatch):
    from dragontag.app import main as main_mod

    p = tmp_path / "protected.flac"
    p.write_bytes(b"audio")
    with session() as s:
        track = Track(path=str(p), protected=True)
        s.add(track)
        s.commit()
        s.refresh(track)
        track_id = track.id

    monkeypatch.setattr(main_mod.pipeline, "submit", lambda _job_id: None)
    response = client.post("/library/retag-selected", data={"track_ids": str(track_id)})
    assert response.status_code == 303
    with session() as s:
        jobs = s.exec(
            select(Job).where(Job.kind == "ingest", Job.source_path == str(p))
        ).all()
    assert jobs == []


def test_worker_skips_job_protected_after_queueing(tmp_path, monkeypatch):
    from dragontag.app.ingest import pipeline

    p = tmp_path / "queued.wav"
    _make_wav(p)
    original = p.read_bytes()
    with session() as s:
        track = Track(path=str(p), protected=False)
        job = Job(source_path=str(p), original_name=p.name)
        s.add(track)
        s.add(job)
        s.commit()
        s.refresh(track)
        s.refresh(job)
        track_id, job_id = track.id, job.id

    with session() as s:
        track = s.get(Track, track_id)
        track.protected = True
        s.add(track)
        s.commit()

    monkeypatch.setattr(pipeline.mbq, "search_candidates", lambda **_kwargs: [])
    monkeypatch.setattr(pipeline.acid, "lookup", lambda *_args, **_kwargs: [])
    pipeline.process(job_id)

    with session() as s:
        assert s.get(Job, job_id).status == JobStatus.skipped
    assert p.read_bytes() == original


def test_worker_stays_active_until_change_audit_is_written(tmp_path, monkeypatch):
    from dragontag.app import notify
    from dragontag.app.ingest import pipeline
    from dragontag.app.tagging import partial
    from dragontag.app.tagging.schema import TrackTags

    p = tmp_path / "active.wav"
    p.write_bytes(b"audio")
    dest = tmp_path / "library" / "active.wav"
    with session() as s:
        job = Job(source_path=str(p), original_name=p.name, status=JobStatus.tagging)
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    monkeypatch.setattr(
        pipeline,
        "settings",
        lambda: SimpleNamespace(
            lyrics_enabled=False,
            lyrics_skip_existing=True,
            cover_min_overwrite_pixels=0,
        ),
    )
    monkeypatch.setattr(pipeline.existing_tags, "read", lambda _path: {})
    monkeypatch.setattr(partial, "read_lyrics_bundle", lambda _path: (None, None))
    monkeypatch.setattr(pipeline.snapshot, "capture", lambda _path: {})
    monkeypatch.setattr(pipeline, "write_tags", lambda *_args: None)
    monkeypatch.setattr(pipeline, "_pick_library_folder", lambda: tmp_path / "library")
    monkeypatch.setattr(
        pipeline, "build_destination", lambda *_args, **_kwargs: dest
    )
    monkeypatch.setattr(
        pipeline, "move", lambda *_args, **_kwargs: SimpleNamespace(moved=True, conflict=False)
    )
    monkeypatch.setattr(pipeline, "move_lyric_sidecar", lambda *_args: None)
    monkeypatch.setattr(pipeline, "write_cover_jpg", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pipeline, "_upsert_track", lambda *_args, **_kwargs: SimpleNamespace(id=None)
    )
    monkeypatch.setattr(notify, "post_done", lambda *_args: None)

    def check_audit_order(s, job, **_kwargs):
        assert job.status == JobStatus.moving
        with session() as check:
            assert check.get(Job, job_id).status == JobStatus.moving

    monkeypatch.setattr(pipeline, "_record_change", check_audit_order)

    with session() as s:
        job = s.get(Job, job_id)
        pipeline._commit_tag_path(
            s,
            job,
            p,
            TrackTags(title="Active", cover_bytes=b"art"),
            score=1.0,
        )
        assert job.status == JobStatus.done


def test_commit_rechecks_protection_before_tag_write(tmp_path, monkeypatch):
    from dragontag.app.ingest import pipeline
    from dragontag.app.tagging import partial
    from dragontag.app.tagging.schema import TrackTags

    p = tmp_path / "protected.flac"
    p.write_bytes(b"original")
    with session() as s:
        s.add(Track(path=str(p), protected=True))
        job = Job(source_path=str(p), original_name=p.name, status=JobStatus.tagging)
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    monkeypatch.setattr(pipeline.existing_tags, "read", lambda _path: {})
    monkeypatch.setattr(partial, "read_lyrics_bundle", lambda _path: (None, None))
    monkeypatch.setattr(pipeline, "_should_fetch_lyrics", lambda **_kwargs: False)
    writes = []
    monkeypatch.setattr(pipeline, "write_tags", lambda *args: writes.append(args))

    with session() as s:
        job = s.get(Job, job_id)
        pipeline._commit_tag_path(
            s, job, p, TrackTags(title="replacement", cover_bytes=b"art"), score=1.0
        )
        assert job.status == JobStatus.skipped
    assert writes == []
    assert p.read_bytes() == b"original"


def test_batch_guard_ignores_running_retag():
    with session() as s:
        row = Job(source_path="x", original_name="x", kind="retag", status=JobStatus.running)
        s.add(row)
        s.commit()
        s.refresh(row)
        rid = row.id
    try:
        assert _batch_guard() is None
    finally:
        with session() as s:
            s.delete(s.get(Job, rid))
            s.commit()
