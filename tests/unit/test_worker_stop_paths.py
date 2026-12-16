"""The stop paths of investigate_worker that the real-process tests do not reach (CORE-15).

- every one of the three Workers (shared queue, clone queue, own queue) gets the grace;
- work that does not report within grace + SHUTDOWN_REPORT_SECONDS exits 1;
- a worker that stops with an error before any signal exits 1, not 0.
"""

import asyncio
import os
import sys
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

import investigate_worker  # noqa: E402
from workflows.investigate_single_repo_workflow import clone_task_queue  # noqa: E402


class FakeWorker:
    """Records how it was built; run() ends on shutdown(), or raises / hangs as told."""

    def __init__(self, client=None, *, task_queue="q", run_error=None, run_returns=False, hang_on_shutdown=False,
                 **kwargs):
        self.task_queue, self.kwargs = task_queue, kwargs
        self.run_error, self.run_returns, self.hang = run_error, run_returns, hang_on_shutdown
        self._stop = asyncio.Event()
        self.shutdowns = 0

    async def run(self):
        if self.run_error:
            raise self.run_error
        if self.run_returns:
            return
        await self._stop.wait()

    async def shutdown(self):
        self.shutdowns += 1
        if self.hang:
            await asyncio.Event().wait()  # an activity that never reports
        self._stop.set()


def test_every_worker_gets_the_grace(monkeypatch):
    built = []
    monkeypatch.setattr(investigate_worker, "Worker", lambda *a, **kw: built.append(FakeWorker(*a, **kw)) or built[-1])
    investigate_worker.build_workers(object(), "investigate-task-queue", activities=[], grace=7)
    queues = [w.task_queue for w in built]
    assert queues[0] == "investigate-task-queue" and queues[1] == clone_task_queue("investigate-task-queue")
    assert queues[2].startswith("investigate-task-queue-worker-")
    assert [w.kwargs.get("graceful_shutdown_timeout") for w in built] == [timedelta(seconds=7)] * 3


def test_grace_defaults_to_the_env_value(monkeypatch):
    built = []
    monkeypatch.setattr(investigate_worker, "Worker", lambda *a, **kw: built.append(FakeWorker(*a, **kw)) or built[-1])
    monkeypatch.setenv("WORKER_SHUTDOWN_GRACE_SECONDS", "12")
    investigate_worker.build_workers(object(), "q", activities=[])
    assert [w.kwargs.get("graceful_shutdown_timeout") for w in built] == [timedelta(seconds=12)] * 3


async def test_clean_stop_returns_0():
    workers = [FakeWorker() for _ in range(3)]
    stop = asyncio.Event()
    stop.set()
    assert await investigate_worker.run_until_stopped(workers, stop, 0) == 0
    assert [w.shutdowns for w in workers] == [1, 1, 1]


async def test_work_that_never_reports_returns_1(monkeypatch):
    monkeypatch.setattr(investigate_worker, "SHUTDOWN_REPORT_SECONDS", 0.2)
    workers = [FakeWorker(), FakeWorker(hang_on_shutdown=True), FakeWorker()]
    stop = asyncio.Event()
    stop.set()
    code = await asyncio.wait_for(investigate_worker.run_until_stopped(workers, stop, 0), 5)
    assert code == 1


async def test_worker_error_before_any_signal_raises_and_stops_the_others():
    workers = [FakeWorker(), FakeWorker(run_error=RuntimeError("poller died")), FakeWorker()]
    with pytest.raises(RuntimeError, match="poller died"):
        await asyncio.wait_for(investigate_worker.run_until_stopped(workers, asyncio.Event(), 0), 5)
    assert [w.shutdowns for w in workers] == [1, 1, 1]


async def test_worker_ending_without_error_or_signal_raises():
    workers = [FakeWorker(run_returns=True), FakeWorker()]
    with pytest.raises(RuntimeError, match="without an error and without a signal"):
        await asyncio.wait_for(investigate_worker.run_until_stopped(workers, asyncio.Event(), 0), 5)


async def test_main_exits_1_when_serve_fails(monkeypatch):
    codes = []

    async def failing_serve(stop):
        raise RuntimeError("worker died before any signal")

    monkeypatch.setattr(investigate_worker, "serve", failing_serve)
    monkeypatch.setattr(investigate_worker, "exit_now", codes.append)
    monkeypatch.setattr(investigate_worker, "install_stop_signals", lambda stop: None)
    await investigate_worker.main()
    assert codes == [1]


async def test_main_passes_on_the_stop_code(monkeypatch):
    codes = []

    async def serve(stop):
        return 0

    monkeypatch.setattr(investigate_worker, "serve", serve)
    monkeypatch.setattr(investigate_worker, "exit_now", codes.append)
    monkeypatch.setattr(investigate_worker, "install_stop_signals", lambda stop: None)
    await investigate_worker.main()
    assert codes == [0]
