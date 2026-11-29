from fastapi.testclient import TestClient

from dragontag.app import scheduler
from dragontag.app import main as main_mod
from dragontag.app.ingest import pipeline


def test_two_lifespan_cycles_stop_workers_between_starts(monkeypatch):
    monkeypatch.setattr(pipeline, "resubmit_pending", lambda: None)
    monkeypatch.setattr(pipeline, "_next_queued_job_id", lambda: None)
    monkeypatch.setattr(scheduler, "_tick", lambda: None)
    previous_threads = []

    for _ in range(2):
        with TestClient(main_mod.app) as client:
            assert client.get("/health/live").status_code == 200
            worker = pipeline._worker_thread
            scheduler_thread = scheduler._thread
            assert worker is not None and worker.is_alive()
            assert scheduler_thread is not None and scheduler_thread.is_alive()
            assert worker not in previous_threads
            assert scheduler_thread not in previous_threads
            previous_threads.extend((worker, scheduler_thread))

        assert not worker.is_alive()
        assert not scheduler_thread.is_alive()
        assert pipeline._worker_thread is None
        assert scheduler._thread is None
