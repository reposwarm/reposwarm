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



# --- a hung first clone on the real worker (R7-1, CORE-18) ------------------------------------

@workflow.defn(sandboxed=False)
class CloneProbe:
    """The clone activity on the clone queue, with the real workflow's timeout and retries and no
    heartbeat timeout; a cancel of this workflow asks Temporal to cancel the clone and waits."""

    @workflow.run
    async def run(self, url: str) -> dict:
        return await workflow.execute_activity(
            "clone_repository_activity", args=[url, "demo", None], task_queue=f"{QUEUE}-clone", result_type=dict,
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=10)),
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED)


SLEEP_MARK = f"40.{os.getpid()}{int(time.time() * 1000) % 1000:03d}"  # this run's fake-git sleep


def fake_git_sleeps():
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    return [int(line.split()[0]) for line in out.splitlines() if line.split()[1:] == ["sleep", SLEEP_MARK]]


@pytest.fixture
def hung_clone(tmp_path):
    """Env for a worker child whose `git clone` hangs (a git server that never answers), and its clone root.

    The fake git starts a child (as git starts git-remote-http) that sleeps; both are in the
    group the clone activity started. Any sleep left is killed by its exact pid afterwards.
    """
    import shutil
    bin_dir, clones = tmp_path / "bin", tmp_path / "clones"
    bin_dir.mkdir()
    clones.mkdir()
    (bin_dir / "git").write_text(f'''#!/bin/sh
for a in "$@"; do [ "$a" = clone ] && {{ sleep {SLEEP_MARK} </dev/null >/dev/null 2>&1; exit 128; }}; done
exec "{shutil.which("git")}" "$@"
''')
    (bin_dir / "git").chmod(0o755)
    yield {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CLONE_ROOT": str(clones)}, clones
    for pid in fake_git_sleeps():
        os.kill(pid, signal.SIGKILL)


@pytest.fixture
async def clone_server():
    env = await WorkflowEnvironment.start_local(data_converter=pydantic_data_converter, dev_server_log_level="error")
    async with env:
        async with Worker(env.client, task_queue=PROBE_QUEUE, workflows=[CloneProbe]):
            yield env


async def test_a_cancel_ends_a_hung_clone_in_seconds_on_a_live_worker(clone_server, tmp_path, hung_clone):
    """Main: the clone sent no heartbeat, so the cancel waited for the 10 min start-to-close, and
    after it the git process, the thread and the dir stayed on the live worker (R7-1)."""
    env, clones = hung_clone
    home = tmp_path / "w"
    home.mkdir()
    w = Child(clone_server.client.service_client.config.target_host, home, **env)
    try:
        await w.wait_polling()
        handle = await clone_server.client.start_workflow(
            CloneProbe.run, "https://git.invalid/o/demo", id=f"core18-{uuid.uuid4().hex[:8]}", task_queue=PROBE_QUEUE)
        await w.wait_for(lambda: fake_git_sleeps() and os.listdir(clones), "the clone to hang")
        await asyncio.sleep(1)
        await handle.cancel()
        cancelled = time.monotonic()
        with pytest.raises(Exception):
            await asyncio.wait_for(handle.result(), 30)
        took = time.monotonic() - cancelled
        print(f"cancel to close: {took:.2f} s")
        assert took < 8, took  # heartbeat (1 s) + throttle (2 s) + kill; main: up to 600 s
        assert fake_git_sleeps() == [] and os.listdir(clones) == []
        assert "did not end within" not in w.text()
        assert w.proc.poll() is None  # the worker lives on
        attempts = [e async for e in handle.fetch_history_events() if e.HasField("activity_task_started_event_attributes")]
        assert len(attempts) == 1
    finally:
        w.signal()
        await w.exit_code(GRACE + 15)


async def test_sigterm_during_a_hung_clone_kills_git_and_removes_the_dir(clone_server, tmp_path, hung_clone):
    env, clones = hung_clone
    home = tmp_path / "w"
    home.mkdir()
    w = Child(clone_server.client.service_client.config.target_host, home, **env)
    try:
        await w.wait_polling()
        handle = await clone_server.client.start_workflow(
            CloneProbe.run, "https://git.invalid/o/demo", id=f"core18-{uuid.uuid4().hex[:8]}", task_queue=PROBE_QUEUE)
        await w.wait_for(lambda: fake_git_sleeps() and os.listdir(clones), "the clone to hang")
        sent = w.signal()
        code = await w.exit_code(GRACE + 20)
        assert code == 0, w.text()[-3000:]
        print(f"SIGTERM to exit: {time.time() - sent:.2f} s (grace {GRACE} s)")
        assert time.time() - sent < GRACE + 10  # grace, then the cancel kills git at once (main: +65 s)
        assert fake_git_sleeps() == [] and os.listdir(clones) == []
        assert "did not end within" not in w.text()
        await handle.terminate("test done")
    finally:
        w.close()
