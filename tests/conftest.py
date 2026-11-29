"""Test setup: redirect DRAGONTAG_* paths to a temp dir before importing the app."""
import ipaddress
import os
import socket
import tempfile
import threading
import traceback
from pathlib import Path

import pytest

_tmp = Path(tempfile.mkdtemp(prefix="dragontag-tests-"))
os.environ["DRAGONTAG_CONFIG_PATH"] = str(_tmp / "config")
os.environ["DRAGONTAG_LIBRARY_PATH"] = str(_tmp / "library")
os.environ["DRAGONTAG_DROP_PATH"] = str(_tmp / "drop")
for p in ("config", "library", "drop"):
    (_tmp / p).mkdir(parents=True, exist_ok=True)


def _is_loopback(host):
    if isinstance(host, str) and host.rstrip(".").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


_network_attempts: list[str] = []
_current_test: str | None = None
_original_network_functions = None


def pytest_sessionstart(session):
    """Keep the guard active between tests so leaked workers cannot use the network."""
    global _original_network_functions
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    _original_network_functions = real_getaddrinfo, real_connect, real_connect_ex

    def blocked(operation, address):
        stack = "".join(traceback.format_stack(limit=8))
        _network_attempts.append(
            f"{_current_test or 'between tests'}; {threading.current_thread().name}: "
            f"{operation} {address!r}\n{stack}"
        )
        raise OSError(f"test network guard blocked {operation} to {address!r}")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not (_is_loopback(host) or _is_ip_literal(host)):
            return blocked("DNS", host)
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(sock, address):
        if isinstance(address, tuple) and address and not _is_loopback(address[0]):
            return blocked("connect", address)
        return real_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if isinstance(address, tuple) and address and not _is_loopback(address[0]):
            return blocked("connect_ex", address)
        return real_connect_ex(sock, address)

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex


def pytest_runtest_setup(item):
    global _current_test
    _current_test = item.nodeid


def pytest_runtest_teardown(item, nextitem):
    global _current_test
    _current_test = None


def pytest_sessionfinish(session, exitstatus):
    if not _network_attempts:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.write_sep("!", "Blocked non-loopback network attempts")
        for attempt in _network_attempts:
            reporter.write_line(attempt)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config):
    if _original_network_functions is None:
        return
    getaddrinfo, connect, connect_ex = _original_network_functions
    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex


@pytest.fixture(autouse=True)
def stop_test_background_threads(monkeypatch):
    """Keep test-launched daemons from leaking work or mocks into later tests."""
    yield
    from dragontag.app import scheduler, tasks
    from dragontag.app.ingest import pipeline

    scheduler.stop()
    tasks.stop_all(timeout=0.5)
    worker = pipeline._worker_thread
    pipeline.stop_worker()

    leaked = [thread.name for thread in [worker] if thread and thread.is_alive()]
    with tasks._threads_lock:
        leaked.extend(thread.name for thread in tasks._live_threads.values() if thread.is_alive())
    if leaked:
        pytest.fail("background threads survived test teardown: " + ", ".join(leaked))
