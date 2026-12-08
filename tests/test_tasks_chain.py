"""tasks.run_chain: ordering, failure tolerance, progress_item persistence."""
import threading
import time

from dragontag.app import tasks
from dragontag.app.db import session
from dragontag.app.models import MAX_JOB_LOG_BYTES, Job, JobStatus


def _wait_for(job_id: int, timeout: float = 10.0) -> Job:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with session() as s:
            j = s.get(Job, job_id)
            if j and j.status in (JobStatus.done, JobStatus.error, JobStatus.skipped):
                s.expunge(j)
                return j
        time.sleep(0.05)
    raise AssertionError("job did not finish in time")


def test_phase_flushes_immediately_while_worker_is_blocked():
    entered = threading.Event()
    release = threading.Event()

    def wait_in_phase(ctx):
        ctx.phase("Waiting on opaque operation", item="album A")
        ctx.phase("Still waiting on opaque operation")
        entered.set()
        release.wait(10)

    job_id = tasks.run_task("test_task", "blocked task", wait_in_phase)
    assert entered.wait(5)
    try:
        with session() as s:
            job = s.get(Job, job_id)
            assert job.status == JobStatus.running
            assert "Started: blocked task" in job.log
            assert "Waiting on opaque operation" in job.log
            assert "Still waiting on opaque operation" in job.log
            assert job.progress_item == "album A"
    finally:
        release.set()

    job = _wait_for(job_id)
    assert job.status == JobStatus.done


def test_task_logs_start_and_success():
    job = _wait_for(tasks.run_task("test_task", "successful task", lambda _ctx: None))

    assert job.status == JobStatus.done
    assert "Started: successful task" in job.log
    assert "Task finished." in job.log


def test_task_failure_is_in_log_and_error_traceback():
    def fail(_ctx):
        raise ValueError("visible failure")

    job = _wait_for(tasks.run_task("test_task", "failing task", fail))

    assert job.status == JobStatus.error
    assert "Started: failing task" in job.log
    assert "Failed: visible failure" in job.log
    assert "visible failure" in job.error
    assert "Traceback" in job.error


def test_task_cancellation_is_logged():
    entered = threading.Event()
    release = threading.Event()

    def wait_for_cancel(ctx):
        entered.set()
        release.wait(10)
        ctx.check_cancelled()

    job_id = tasks.run_task("test_task", "cancellable task", wait_for_cancel)
    assert entered.wait(5)
    try:
        assert tasks.request_cancel(job_id)
    finally:
        release.set()

    job = _wait_for(job_id)
    assert job.status == JobStatus.skipped
    assert "Started: cancellable task" in job.log
    assert "Stopped by user." in job.log


def test_chain_runs_steps_in_order():
    calls: list[str] = []
    steps = [
        ("one", lambda ctx: calls.append("one")),
        ("two", lambda ctx: calls.append("two")),
        ("three", lambda ctx: calls.append("three")),
    ]
    job = _wait_for(tasks.run_chain("test_chain", "ordered chain", steps))
    assert calls == ["one", "two", "three"]
    assert job.status == JobStatus.done
    assert "[1/3] one" in job.log and "[3/3] three" in job.log


def test_chain_phase_is_persisted_while_step_is_blocked():
    entered = threading.Event()
    release = threading.Event()

    def wait_in_first(ctx):
        entered.set()
        release.wait(10)

    job_id = tasks.run_chain(
        "test_chain",
        "blocked chain",
        [("waiting", wait_in_first), ("later", lambda _ctx: None)],
    )
    assert entered.wait(5)
    try:
        with session() as s:
            job = s.get(Job, job_id)
            assert job.status == JobStatus.running
            assert "[1/2] waiting: started" in job.log
            assert job.progress_item == "[1/2] waiting"
    finally:
        release.set()

    job = _wait_for(job_id)
    assert job.status == JobStatus.done
    assert "[2/2] later" in job.log


def test_chain_continues_past_failed_step():
    calls: list[str] = []

    def boom(ctx):
        raise RuntimeError("kaboom")

    steps = [
        ("first", lambda ctx: calls.append("first")),
        ("bad", boom),
        ("last", lambda ctx: calls.append("last")),
    ]
    job = _wait_for(tasks.run_chain("test_chain", "failing chain", steps))
    assert calls == ["first", "last"]
    assert job.status == JobStatus.done  # only one step failed
    assert "FAILED: kaboom" in job.log
    assert "Completed with failures: bad" in job.log


def test_chain_errors_when_all_steps_fail():
    def boom(ctx):
        raise RuntimeError("nope")

    job = _wait_for(tasks.run_chain("test_chain", "doomed chain", [("only", boom)]))
    assert job.status == JobStatus.error


def test_progress_item_persisted():
    def report(ctx):
        ctx.progress(1, 2, item="some-file.flac")
        ctx._maybe_flush(force=True)

    job = _wait_for(tasks.run_task("test_task", "progress task", report))
    assert job.status == JobStatus.done
    # progress_item carries the last reported item label
    assert job.progress_item and "some-file.flac" in job.progress_item


def test_large_task_result_is_capped():
    job = _wait_for(
        tasks.run_task(
            "test_task",
            "large result",
            lambda ctx: "x" * (MAX_JOB_LOG_BYTES * 2),
        )
    )
    assert job.status == JobStatus.done
    assert len(job.log.encode("utf-8")) <= MAX_JOB_LOG_BYTES
