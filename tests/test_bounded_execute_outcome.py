"""`_execute_bounded` decides from what the WORK did, not from who won the slot-accounting lock.

The outer bound runs the executor on a worker thread and stops waiting at a deadline. A worker that
finishes the work right as the deadline passes still has to take `_abandoned_lock` to settle the slot
count, and the caller takes the same lock to decide whether the call was abandoned. If the caller
got there first it used to read the call as unfinished and refuse it with `resource_limit`, throwing
away a result (or an error) the executor had in fact produced.

These tests force that ordering deterministically, without sleeps: a stand-in for `_abandoned_lock`
holds the worker at the lock until the caller has made its decision, and holds the caller's decision
until the worker has reached the lock, i.e. until the executor has returned. The deadline itself is
zero, so the caller's wait always expires with the worker still parked.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import execute_sql  # noqa: E402

# Every wait in this file is bounded so a regression shows as a failed assertion, never a hung run.
_WAIT_S = 5.0
_WORKER_NAME = "agami-bounded-execute"


def _drain(baseline: int) -> None:
    """Wait for abandoned workers to return their slots (the counter is process-wide)."""
    deadline = time.monotonic() + _WAIT_S
    while execute_sql._abandoned_workers != baseline and time.monotonic() < deadline:
        time.sleep(0.01)


@pytest.fixture
def baseline():
    """The slot count before the test, after any worker an earlier test abandoned has returned."""
    _drain(0)
    start = execute_sql._abandoned_workers
    yield start
    _drain(start)


@pytest.fixture(autouse=True)
def _zero_deadline(monkeypatch):
    # A zero budget and zero skew make the caller's wait expire at once, so the ordering below is
    # forced by the gate rather than by a clock.
    monkeypatch.setattr(execute_sql, "_resolve_timeout_s", lambda: 0)
    monkeypatch.setattr(execute_sql, "_OUTER_BOUND_SKEW_S", 0)


class _CallerFirstLock:
    """A stand-in for `_abandoned_lock` that makes the caller's decision win the race to the lock.

    The worker thread, on reaching the lock, signals that it has arrived (its executor has returned by
    then) and waits until the caller has released the lock. The caller's second acquisition, the
    decision after the wait expired, does not proceed until the worker has arrived. The first
    acquisition is the saturation check before the worker starts, and is left alone.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._caller_acquisitions = 0
        self.worker_at_lock = threading.Event()
        self.caller_decided = threading.Event()

    def __enter__(self) -> _CallerFirstLock:
        if threading.current_thread().name == _WORKER_NAME:
            self.worker_at_lock.set()
            assert self.caller_decided.wait(_WAIT_S), "the caller never took the lock"
        else:
            self._caller_acquisitions += 1
            if self._caller_acquisitions == 2:
                assert self.worker_at_lock.wait(_WAIT_S), "the worker never reached the lock"
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()
        if threading.current_thread().name != _WORKER_NAME and self._caller_acquisitions == 2:
            self.caller_decided.set()


class _Returns:
    def execute(self, vetted_sql: str, creds: dict, *, profile: str) -> execute_sql.ExecResult:
        return execute_sql.ExecResult(columns=["c"], rows=[(1,)], truncated=False)


class _Raises:
    def execute(self, vetted_sql: str, creds: dict, *, profile: str) -> execute_sql.ExecResult:
        raise execute_sql.ExecutorError("no such column: nope", code=5)


class _Blocks:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def execute(self, vetted_sql: str, creds: dict, *, profile: str) -> execute_sql.ExecResult:
        self.entered.set()
        self.release.wait(_WAIT_S)
        return execute_sql.ExecResult(columns=["c"], rows=[(1,)], truncated=False)


def _wait_for_worker_to_settle(gate: _CallerFirstLock) -> None:
    assert gate.caller_decided.wait(_WAIT_S)
    for thread in threading.enumerate():
        if thread.name == _WORKER_NAME:
            thread.join(_WAIT_S)


def test_a_result_returned_as_the_wait_expires_is_used_not_refused(monkeypatch, baseline):
    """The executor returned, but its worker was still waiting on the accounting lock when the caller
    took it. The caller must return the result, not refuse with `resource_limit`."""
    gate = _CallerFirstLock()
    monkeypatch.setattr(execute_sql, "_abandoned_lock", gate)

    result = execute_sql._execute_bounded(_Returns(), "SELECT 1", {}, profile="acme")

    assert result.rows == [(1,)]
    assert gate.worker_at_lock.is_set()  # the losing ordering really happened
    _wait_for_worker_to_settle(gate)
    assert execute_sql._abandoned_workers == baseline  # no slot taken, none released twice


def test_an_error_raised_as_the_wait_expires_propagates_not_refused(monkeypatch, baseline):
    """The same ordering, with an executor that raised: the caller gets the executor's own error, so
    `execute_guarded` classifies it, rather than a refusal claiming the executor never returned."""
    gate = _CallerFirstLock()
    monkeypatch.setattr(execute_sql, "_abandoned_lock", gate)

    with pytest.raises(execute_sql.ExecutorError, match="no such column"):
        execute_sql._execute_bounded(_Raises(), "SELECT 1", {}, profile="acme")

    _wait_for_worker_to_settle(gate)
    assert execute_sql._abandoned_workers == baseline


def test_an_executor_still_running_at_the_bound_is_refused_and_its_slot_returns(baseline):
    """A genuinely hung executor is still refused at the outer bound, takes one slot while it runs,
    and gives the slot back when it finally returns."""
    executor = _Blocks()
    try:
        with pytest.raises(execute_sql._OuterBoundExpired):
            execute_sql._execute_bounded(executor, "SELECT 1", {}, profile="acme")
        assert executor.entered.wait(_WAIT_S)
        assert execute_sql._abandoned_workers == baseline + 1
    finally:
        executor.release.set()

    _drain(baseline)
    assert execute_sql._abandoned_workers == baseline


def test_a_prompt_result_takes_no_slot(baseline, monkeypatch):
    """The ordinary case, with the real lock: the executor returns well inside the bound."""
    monkeypatch.setattr(execute_sql, "_resolve_timeout_s", lambda: 30)

    result = execute_sql._execute_bounded(_Returns(), "SELECT 1", {}, profile="acme")

    assert result.rows == [(1,)]
    assert execute_sql._abandoned_workers == baseline
