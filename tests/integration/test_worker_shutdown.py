"""SIGTERM/SIGINT on the real worker process (CORE-15).

On main the worker had no signal handler. Under ECS it runs as PID 1, which
ignores a default-action SIGTERM, so a stopping worker kept polling until
SIGKILL, and every step it held then waited for its start-to-close timeout
(15 min for a model call) before it ran elsewhere (AWS e2e run 5, R5-2/R4-3).

Each test starts src/investigate_worker.py's main() in a child process
(tests/integration/shutdown_worker_proc.py, which stubs only the model call)
against Temporal's local dev server, signals that child by its PID, and reads
the events it wrote and the workflow histories.
"""

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import uuid
from datetime import timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity, workflow  # noqa: E402
from temporalio.common import RetryPolicy  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

PROC = Path(__file__).with_name("shutdown_worker_proc.py")
QUEUE = "investigate-task-queue"
PROBE_QUEUE = "core15-probe"  # the probe workflow's own queue: the child never polls it
GRACE = 4


@workflow.defn(sandboxed=False)
class ModelCallProbe:
    """One model call on the worker queue, with the real workflow's timeout and retries."""

    @workflow.run
    async def run(self, seconds: float) -> str:
        return await workflow.execute_activity(
            "analyze_with_claude_context", seconds, task_queue=QUEUE, result_type=str,
            start_to_close_timeout=timedelta(minutes=15),
            retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=1)))


@activity.defn(name="analyze_with_claude_context")
async def other_worker_call(seconds: float) -> str:
    return "done by the other worker"


@pytest.fixture
async def server():
    env = await WorkflowEnvironment.start_local(data_converter=pydantic_data_converter, dev_server_log_level="error")
    async with env:
        async with Worker(env.client, task_queue=PROBE_QUEUE, workflows=[ModelCallProbe]):
            yield env


class Child:
    """investigate_worker's main() in a process of its own."""

    def __init__(self, address, tmp_path, **env):
        self.events_file = tmp_path / "events.jsonl"
        self.log = tmp_path / "worker.log"
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("AWS_", "ANTHROPIC_", "CLAUDE_", "TEMPORAL_", "WORKER_SHUTDOWN"))}
        clean.update(TEMPORAL_SERVER_URL=address,
                     HEALTH_FILE=str(tmp_path / "health"))
        clean.update({"WORKER_SHUTDOWN_GRACE_SECONDS": str(GRACE), **env})
        with open(self.log, "w") as log:
            self.proc = subprocess.Popen([sys.executable, str(PROC), str(self.events_file)],
                                         env=clean, stdout=log, stderr=subprocess.STDOUT)

    def events(self, kind=None):
        if not self.events_file.exists():
            return []
        rows = [json.loads(line) for line in self.events_file.read_text().splitlines() if line.strip()]
        return [r for r in rows if kind is None or r["kind"] == kind]

    async def wait_for(self, check, what, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return
            if self.proc.poll() is not None:
                raise AssertionError(f"worker exited {self.proc.returncode} before {what}: {self.text()[-3000:]}")
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}: {self.text()[-3000:]}")

    async def wait_polling(self):
        await self.wait_for(lambda: "TEMPORAL WORKER IS RUNNING" in self.text(), "the worker to poll")

    def signal(self, signum=signal.SIGTERM):
        os.kill(self.proc.pid, signum)  # only this child, by its PID
        return time.time()

    async def exit_code(self, timeout):
        end = time.time() + timeout
        while self.proc.poll() is None and time.time() < end:
            await asyncio.sleep(0.05)
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
            raise AssertionError(f"worker still running {timeout} s after the signal: {self.text()[-3000:]}")
        return self.proc.returncode

    def text(self):
        return self.log.read_text() if self.log.exists() else ""

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)


@pytest.fixture
def child(server, tmp_path):
    children = []

    def make(**env):
        home = tmp_path / f"child{len(children)}"
        home.mkdir()
        c = Child(server.client.service_client.config.target_host, home, **env)
        children.append(c)
        return c
    yield make
    for c in children:
        c.close()


async def start_probe(client, seconds):
    return await client.start_workflow(ModelCallProbe.run, seconds, id=f"core15-{uuid.uuid4().hex[:8]}",
                                       task_queue=PROBE_QUEUE)


async def last_start(handle):
    """The recorded start of the probe's model call (Temporal records only the last attempt's)."""
    async for e in handle.fetch_history_events():
        if e.HasField("activity_task_started_event_attributes"):
            return e.activity_task_started_event_attributes, e.event_time.ToDatetime(tzinfo=timezone.utc).timestamp()


async def poller_identities(client):
    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
    answer = await client.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
        namespace=client.namespace, task_queue=TaskQueue(name=QUEUE),
        task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY))
    return {p.identity for p in answer.pollers}


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
async def test_stop_signal_drains_and_hands_back_work(server, child, signum):
    w = child()
    await w.wait_polling()
    # Its own identity (main: investigate-worker for every container of the image).
    # The server lists a poller once its first poll arrives.
    seen = set()
    for _ in range(100):
        seen = await poller_identities(server.client)
        if seen:
            break
        await asyncio.sleep(0.1)
    assert len(seen) == 1, seen
    assert re.fullmatch(rf"investigate-worker-{re.escape(socket.gethostname())}-{w.proc.pid}-[0-9a-f]{{6}}",
                        seen.pop())
    short = await start_probe(server.client, 1.5)  # ends inside the grace: finishes here
    long = await start_probe(server.client, 600)  # a call the grace cannot cover: handed back
    await w.wait_for(lambda: {e["wf"] for e in w.events("start")} == {short.id, long.id}, "both calls to start")

    sent = w.signal(signum)
    later = await start_probe(server.client, 0.1)  # sent after the signal: must not start here
    code = await w.exit_code(GRACE + 15)
    exited = time.time()

    assert code == 0, w.text()[-3000:]
    assert exited - sent < GRACE + 10
    ends = {e["wf"] for e in w.events("end")}
    assert short.id in ends  # finished inside the grace, on this worker
    (cut,) = w.events("cancelled")
    assert cut["wf"] == long.id and cut["worker_shutdown"] and cut["t"] - sent >= GRACE - 0.5
    assert later.id not in {e["wf"] for e in w.events("start")}, "took new work after the signal"

    # Another worker takes the handed-back call at once, not after 15 min.
    async with Worker(server.client, task_queue=QUEUE, activities=[other_worker_call], identity="other"):
        assert await asyncio.wait_for(short.result(), 30) == f"done by {w.proc.pid}"
        assert await asyncio.wait_for(long.result(), 30) == "done by the other worker"
        assert await asyncio.wait_for(later.result(), 30) == "done by the other worker"
    started, at = await last_start(long)
    assert started.attempt == 2 and started.identity == "other"
    assert at - sent < GRACE + 15


async def test_second_signal_keeps_the_grace(server, child):
    w = child()
    await w.wait_polling()
    short = await start_probe(server.client, 2.5)
    await w.wait_for(lambda: w.events("start"), "the call to start")

    sent = w.signal()
    await asyncio.sleep(0.5)
    w.signal()  # a second SIGTERM (or Ctrl-C twice) neither kills nor cuts the grace
    code = await w.exit_code(GRACE + 15)

    assert code == 0
    assert [e["wf"] for e in w.events("end")] == [short.id] and not w.events("cancelled")
    assert "already stopping" in w.text()
    assert time.time() - sent < GRACE + 10
    assert await asyncio.wait_for(short.result(), 10) == f"done by {w.proc.pid}"


async def test_idle_worker_exits_at_once(server, child):
    w = child()
    await w.wait_polling()
    sent = w.signal()
    assert await w.exit_code(15) == 0
    assert time.time() - sent < 3


async def test_grace_zero_hands_back_at_once(server, child):
    w = child(WORKER_SHUTDOWN_GRACE_SECONDS="0")
    await w.wait_polling()
    handle = await start_probe(server.client, 600)
    await w.wait_for(lambda: w.events("start"), "the call to start")
    sent = w.signal()
    assert await w.exit_code(15) == 0
    (cut,) = w.events("cancelled")
    assert cut["t"] - sent < 2
    async with Worker(server.client, task_queue=QUEUE, activities=[other_worker_call], identity="other"):
        assert await asyncio.wait_for(handle.result(), 30) == "done by the other worker"


async def test_signal_before_the_connection_exits_clean(tmp_path):
    """SIGTERM while the worker still waits for Temporal (a server that accepts and never answers)."""
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        w = Child(f"127.0.0.1:{silent.getsockname()[1]}", tmp_path)
        try:
            await w.wait_for(lambda: "Step 4" in w.text(), "the connect step")
            await asyncio.sleep(0.5)
            sent = w.signal()
            assert await w.exit_code(15) == 0, w.text()[-3000:]
            assert time.time() - sent < 3
            assert "Stopped before the connection to Temporal was made" in w.text()
        finally:
            w.close()

