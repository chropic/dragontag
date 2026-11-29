import threading

import pytest
from sqlalchemy import create_engine
from sqlmodel import SQLModel

from dragontag.app import db
from dragontag.app.db import session
from dragontag.app.ingest import pipeline
from dragontag.app.models import Job, JobStatus


@pytest.fixture()
def isolated_database(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'feeder.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "_engine", engine)
    yield
    engine.dispose()


def test_submit_is_nonblocking_and_durable_beyond_old_queue_capacity(
    isolated_database, tmp_path, monkeypatch
):
    count = 140
    with session() as s:
        jobs = [
            Job(
                source_path=str(tmp_path / f"{index}.wav"),
                original_name=f"{index}.wav",
            )
            for index in range(count)
        ]
        s.add_all(jobs)
        s.commit()
        ids = [job.id for job in jobs]

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = []
    calls_lock = threading.Lock()

    def process(job_id):
        with calls_lock:
            calls.append(job_id)
            first = len(calls) == 1
        if first:
            entered.set()
            release.wait(5)
        with session() as s:
            job = s.get(Job, job_id)
            job.status = JobStatus.error
            s.add(job)
            s.commit()
        with calls_lock:
            if len(calls) == count:
                finished.set()

    monkeypatch.setattr(pipeline, "process", process)
    submit_done = threading.Event()

    def submit_all():
        for job_id in ids:
            pipeline.submit(job_id)
        submit_done.set()

    submitter = threading.Thread(target=submit_all)
    submitter.start()
    try:
        assert entered.wait(2)
        assert submit_done.wait(2), "submit blocked behind an active worker"
    finally:
        release.set()
        submitter.join(2)
    assert finished.wait(5)
    pipeline.stop_worker()

    assert len(calls) == count
    assert set(calls) == set(ids)
    with session() as s:
        assert all(s.get(Job, job_id).status == JobStatus.error for job_id in ids)


def test_restart_marks_manual_selection_inert_before_feeder_starts(
    isolated_database, tmp_path
):
    with session() as s:
        manual = Job(
            source_path=str(tmp_path / "manual.wav"),
            original_name="manual.wav",
            manual_selection=True,
        )
        recoverable = Job(
            source_path=str(tmp_path / "automatic.wav"),
            original_name="automatic.wav",
            status=JobStatus.identifying,
        )
        maintenance = Job(
            source_path="",
            original_name="scan",
            kind="scan",
            status=JobStatus.running,
        )
        s.add_all((manual, recoverable, maintenance))
        s.commit()
        manual_id, recoverable_id, maintenance_id = (
            manual.id,
            recoverable.id,
            maintenance.id,
        )

    pipeline.resubmit_pending()

    with session() as s:
        assert s.get(Job, manual_id).status == JobStatus.skipped
        assert s.get(Job, recoverable_id).status == JobStatus.queued
        assert s.get(Job, maintenance_id).status == JobStatus.error
    assert pipeline._worker_thread is None


def test_feeder_does_not_start_a_job_if_stopped_during_selection(monkeypatch):
    stop = threading.Event()

    def select_job():
        stop.set()
        return 1

    monkeypatch.setattr(pipeline, "_next_queued_job_id", select_job)
    monkeypatch.setattr(pipeline, "process", lambda _: pytest.fail("worker already stopped"))

    pipeline._worker_loop(stop, threading.Event())
