"""Every step of a run that reads the clone runs where the clone is (CORE-12).

The clone is on the disk of the worker that ran the clone activity. On main,
with 2 workers, the other worker's steps found no repo: no file text in their
prompts, latest_commit None, and the run FAILED after all 17 model calls (AWS
e2e run 4, R4-5).

These tests start real worker processes (tests/integration/multi_worker_proc.py)
against Temporal's local dev server, each with its own copy of src/ and its own
clone directory. The model, DynamoDB and the hub are stubbed. A copy of main
(OLD_COMMIT) stands for an older worker image.

The last tests use the time-skipping server in this process for the paths
that end the run: no clone to be had, and no commit.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Optional

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowFailureError  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker  # noqa: E402

from activities.clone_location import REPO_MISSING  # noqa: E402
from models.activities import CacheCheckInput, CacheCheckOutput  # noqa: E402
from workflows.investigate_repos_workflow import CHILD_ONE_ATTEMPT_PATCH, SKIP_OPEN_RUN_PATCH, InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import (  # noqa: E402
    CLEANUP_PATCH, CLONE_CANCEL_PATCH, CLONE_NO_RETRY_PATCH, COMMIT_CHECK_PATCH, COMMIT_PATCH, OLD_HOLDER_PATCH, PIN_PATCH, RECLONE_PATCH,
    InvestigateSingleRepoWorkflow,
)

ROOT = Path(__file__).resolve().parents[2]
PROC = Path(__file__).with_name("multi_worker_proc.py")
DATA = Path(__file__).with_name("data")
OLD_COMMIT = "4a347313851876ee6fdeb904adc1e1767c5a1fd4"  # main before CORE-12
QUEUE = "investigate-task-queue"
MARKER = "router.get('/orders/:id', loadOrderWithCustomer)"
STEPS = 17
REPLAYER = Replayer(workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow],
                    data_converter=pydantic_data_converter)


@pytest.fixture(scope="module")
def fixture_repo(tmp_path_factory):
    repo = tmp_path_factory.mktemp("fixture") / "demo"
    (repo / "src" / "routes").mkdir(parents=True)
    (repo / "package.json").write_text('{"name": "demo", "dependencies": {"express": "^5.1.0"}}\n')
    (repo / "src" / "index.js").write_text("const app = require('express')()\nrequire('./routes/orders')(app)\n")
    (repo / "src" / "routes" / "orders.js").write_text(f"module.exports = router => {{\n  {MARKER}\n}}\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "fixture"], check=True)
    return repo


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    """main's src/ and prompts/ (OLD_COMMIT), as an older worker image has them."""
    if subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{OLD_COMMIT}^{{commit}}"]).returncode:
        subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "--depth", "1", "origin", OLD_COMMIT], check=True)
    out = tmp_path_factory.mktemp("old")
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", OLD_COMMIT, "src", "prompts"],
                             check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(out)], input=archive, check=True)
    return out


class Fleet:
    """Worker processes on one server, each with its own copy of the code and clone directory."""

    def __init__(self, address, base, fixture_repo, repos=None, env=None):
        self.address, self.base, self.fixture, self.extra_env = address, base, fixture_repo, env or {}
        self.work = base / "work"
        self.work.mkdir(parents=True)
        self.storage = base / "storage"  # shared prompt storage: DynamoDB's role
        self.procs = {}
        self.repos = repos or {}

    def start(self, name, tree=ROOT):
        home = self.base / name
        shutil.copytree(tree / "src", home / "src", ignore=shutil.ignore_patterns("temp", "__pycache__"))
        shutil.copytree(tree / "prompts", home / "prompts")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("AWS_", "ANTHROPIC_", "CLAUDE_", "ARCH_HUB", "PROMPT_", "TEMPORAL_"))}
        env.update(PROMPT_CONTEXT_STORAGE="file", PROMPT_CONTEXT_STORAGE_DIR=str(self.storage),
                   ANTHROPIC_API_KEY="test-key-not-real", CLAUDE_MODEL="claude-haiku-5-5",
                   LOCAL_TESTING="true", SKIP_DYNAMODB_CHECK="true",
                   MW_FIXTURE_REPO=str(self.fixture), MW_MARKER=MARKER,
                   MW_REPOS_JSON=json.dumps({"repositories": self.repos}),
                   PYTHONPATH=str(home / "src"), **self.extra_env)
        log = open(self.base / f"{name}.log", "w")
        self.procs[name] = subprocess.Popen(
            [sys.executable, str(PROC), str(home / "src"), self.address, str(self.work), name],
            env=env, stdout=log, stderr=subprocess.STDOUT)
        self.wait(lambda: any(e["kind"] == "started" and e["worker"] == name for e in self.events()),
                  f"worker {name} start", 60)
        return home

    def clone_root(self, name):
        return self.base / name / "src" / "temp"

    def kill(self, name):  # a crash: no clean shutdown
        self.procs[name].kill()
        self.procs[name].wait(10)

    def stop(self, name):  # a deploy stopping the container
        self.procs[name].send_signal(signal.SIGTERM)
        self.procs[name].wait(60)

    def close(self):
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)

    def events(self, kind=None, wf=None):
        path = self.work / "events.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return [r for r in rows if (kind is None or r["kind"] == kind) and (wf is None or r.get("wf") == wf)]

    def wait(self, check, what, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return
            for name, proc in self.procs.items():
                if proc.poll() is not None and proc.returncode not in (0, -9, -15):
                    raise AssertionError(f"worker {name} exited {proc.returncode}: "
                                         f"{(self.base / f'{name}.log').read_text()[-3000:]}")
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
async def server():
    # The dev server hands an activity to the workflow's own worker when it can
    # (eager execution), which would hide the bug. A deployed server does not by
    # default: on AWS the steps alternated between the 2 workers.
    env = await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter, dev_server_log_level="error",
        dev_server_extra_args=["--dynamic-config-value", "system.enableActivityEagerExecution=false"])
    async with env:
        yield env


@pytest.fixture
def fleet(server, tmp_path, fixture_repo):
    fleets = []

    def make(repos=None, env=None):
        f = Fleet(server.client.service_client.config.target_host, tmp_path / f"fleet{len(fleets)}",
                  fixture_repo, repos, env)
        fleets.append(f)
        return f
    yield make
    for f in fleets:
        f.close()


async def start_single(client, name, force=True):
    return await client.start_workflow(
        InvestigateSingleRepoWorkflow.run,
        {"repo_name": name, "repo_url": f"https://github.com/example/{name}", "force": force},
        id=f"core12-{name}-{uuid.uuid4().hex[:6]}", task_queue=QUEUE)


def push_newer(repo):
    """A new commit on the default branch, with text no prompt of an older run may hold."""
    token = f"pushed-after-the-first-clone-{uuid.uuid4().hex}"
    (repo / "src" / f"{token}.js").write_text(f"// {token}\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "-m", "newer"], check=True)
    return token


def markers(history):
    """The patch ids recorded in a history."""
    return {json.loads(e.marker_recorded_event_attributes.details["patch-data"].payloads[0].data)["id"]
            for e in history.events if e.HasField("marker_recorded_event_attributes")
            and "patch-data" in e.marker_recorded_event_attributes.details}


def assert_run_saw_files(f, wf):
    calls = f.events("model_call", wf)
    assert len(calls) == STEPS, f"{wf}: {len(calls)} model calls"
    assert all(c["has_files"] and c["has_marker"] for c in calls), [c for c in calls if not c["has_marker"]]
    steps = f.events("step", wf)
    assert steps and all(s["found"] for s in steps), [s for s in steps if not s["found"]]


def clones_left(f, name):
    root = f.clone_root(name)
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


@pytest.mark.parametrize("workers", [2, 3])
async def test_every_step_sees_the_clone_with_several_workers(server, fleet, workers):
    f = fleet()
    names = [f"w{i}" for i in range(workers)]
    for name in names:
        f.start(name)
    handles = [await start_single(server.client, f"demo{i}") for i in range(2 * workers)]

    results = await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles)), 240)

    assert [r.status for r in results] == ["success"] * len(handles)
    assert all(r.latest_commit and len(r.latest_commit) == 40 for r in results)
    for h in handles:
        assert_run_saw_files(f, h.id)
        (clone,) = f.events("clone", h.id)
        assert clone["task_queue"] == f"{QUEUE}-clone" and clone["queue"]
        holder = clone["worker"]
        assert {s["worker"] for s in f.events("step", h.id)} == {holder}  # every clone step on the holder
        history = await h.fetch_history()
        assert PIN_PATCH in markers(history)
        await REPLAYER.replay_workflow(history)
    # The model calls (shared queue) did spread to workers without the clone,
    # so the pinning is what kept the clone steps on the holder. No clone left.
    assert any(c["worker"] != f.events("clone", h.id)[0]["worker"]
               for h in handles for c in f.events("model_call", h.id))
    assert all(clones_left(f, n) == [] for n in names)


async def test_cached_repo_is_skipped_and_its_clone_removed_where_it_was_made(server, fleet):
    f = fleet(env={"MW_REPO_CACHED": "1"})
    for name in ("w0", "w1"):
        f.start(name)
    handles = [await start_single(server.client, f"demo{i}", force=False) for i in range(4)]

    results = await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles)), 120)

    assert [r.status for r in results] == ["skipped"] * 4
    for h in handles:
        (clone,) = f.events("clone", h.id)
        steps = f.events("step", h.id)
        assert [s["activity"] for s in steps] == ["cache_check", "cleanup"]
        assert all(s["found"] and s["worker"] == clone["worker"] for s in steps)
        assert f.events("model_call", h.id) == []
        await REPLAYER.replay_workflow(await h.fetch_history())
    assert clones_left(f, "w0") == [] and clones_left(f, "w1") == []


async def test_step_cache_hit_still_runs_on_the_clone_holder(server, fleet):
    """Same repo and commit again without force: every step comes from the prompt cache."""
    f = fleet()
    for name in ("w0", "w1"):
        f.start(name)
    first = await start_single(server.client, "demo")
    await asyncio.wait_for(first.result(), 120)
    again = await start_single(server.client, "demo", force=False)

    result = await asyncio.wait_for(again.result(), 120)

    assert result.status == "success" and f.events("model_call", again.id) == []
    (clone,) = f.events("clone", again.id)
    steps = f.events("step", again.id)
    assert steps and all(s["found"] and s["worker"] == clone["worker"] for s in steps)
    assert clones_left(f, "w0") == [] and clones_left(f, "w1") == []


async def test_killed_clone_holder_mid_run_clones_again(server, fleet):
    f = fleet()
    f.start("a")
    f.start("b")
    (f.work / "hold").touch()  # each model call waits for its go-<token> file
    handle = await start_single(server.client, "demo")
    released = set()

    def next_call():
        return [c for c in f.events("model_call", handle.id) if c["token"] and c["token"] not in released]

    killed = None
    while killed is None:
        f.wait(lambda: next_call(), "a held model call", 60)
        call = next_call()[0]
        holder = f.events("clone", handle.id)[0]["worker"]
        if call["worker"] != holder and len(f.events("model_call", handle.id)) >= 3:
            # The holder has nothing in flight (the run waits on this call): kill it
            f.kill(holder)
            killed = holder
            (f.work / "hold").unlink()
            newer = push_newer(f.fixture)  # someone pushes meanwhile: the new clone must still read the run's commit
        released.add(call["token"])
        (f.work / f"go-{call['token']}").touch()

    result = await asyncio.wait_for(handle.result(), 180)

    assert result.status == "success"
    clones = f.events("clone", handle.id)
    assert [c["worker"] for c in clones] == [killed, ({"a", "b"} - {killed}).pop()]
    calls = f.events("model_call", handle.id)
    assert len(calls) == STEPS and all(c["has_marker"] and newer not in c["newer"] for c in calls)
    assert all(s["found"] for s in f.events("step", handle.id))
    assert clones[1]["commit"] == clones[1]["head"] == clones[0]["head"] == result.latest_commit
    survivor = clones[1]["worker"]
    assert clones_left(f, survivor) == []
    history = await handle.fetch_history()
    assert {PIN_PATCH, RECLONE_PATCH} <= markers(history)
    await REPLAYER.replay_workflow(history)


async def test_sigterm_on_the_clone_holder_during_its_model_call(server, fleet):
    """A deploy stops the clone holder while it runs a model call (CORE-15, AWS run 5 R5-2).

    On main the worker had no SIGTERM handler: it kept polling until SIGKILL,
    and the call it held waited for its 15 min start-to-close timeout.
    """
    f = fleet(env={"WORKER_SHUTDOWN_GRACE_SECONDS": "2"})
    f.start("a")
    f.start("b")
    (f.work / "hold").touch()  # each model call waits for its go-<token> file, forever if none comes
    handle = await start_single(server.client, "demo")
    released = set()

    def held():
        return [c for c in f.events("model_call", handle.id) if c["token"] and c["token"] not in released]

    stopped = None
    while stopped is None:
        f.wait(lambda: held(), "a held model call", 60)
        call = held()[0]
        holder = f.events("clone", handle.id)[0]["worker"]
        if call["worker"] == holder and len(f.events("model_call", handle.id)) >= 2:
            sent = time.time()
            f.procs[holder].send_signal(signal.SIGTERM)  # our own child, by its Popen
            (f.work / "hold").unlink()
            stopped = holder
            break
        released.add(call["token"])
        (f.work / f"go-{call['token']}").touch()
    assert f.procs[stopped].wait(30) == 0  # 2 s grace, then the held call is handed back
    exited = time.time()

    result = await asyncio.wait_for(handle.result(), 180)
    done = time.time()

    assert exited - sent < 15
    assert [e["code"] for e in f.events("stopped") if e["worker"] == stopped] == [0]
    assert result.status == "success"
    calls = f.events("model_call", handle.id)
    after = [c for c in calls if c["t"] > sent]
    assert after and all(c["worker"] != stopped for c in after)  # nothing new on the stopping worker
    assert all(c["has_files"] and c["has_marker"] for c in calls)
    assert {c["worker"] for c in f.events("clone", handle.id)} == {"a", "b"}  # cloned again on the survivor
    # The held call came back at once; the pinned steps waited out their 30 s
    # schedule-to-start, then the run cloned again. Not 15 min.
    assert done - sent < 120
    history = await handle.fetch_history()
    assert RECLONE_PATCH in markers(history)
    await REPLAYER.replay_workflow(history)


async def test_old_and_new_workers_side_by_side(server, fleet, old_tree):
    """A rolling deploy: one worker on main's code, one on this branch."""
    f = fleet()
    f.start("old", old_tree)
    f.start("new")
    handles = [await start_single(server.client, f"demo{i}") for i in range(6)]

    results = await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles), return_exceptions=True), 240)

    for h, result in zip(handles, results):
        history = await h.fetch_history()
        if PIN_PATCH in markers(history):
            # New workflow code: cloned on the new worker (only it polls the clone queue), pinned there
            assert result.status == "success", result
            assert_run_saw_files(f, h.id)
            assert {c["worker"] for c in f.events("clone", h.id)} == {"new"}
        else:
            # main's workflow code took this run's first task: not pinned. A step
            # on the new worker without the clone stops the run at once. A step
            # on the old worker without it still reads nothing: that is main's
            # code on both sides, which this change cannot reach (Upgrade notes).
            missed_on_new = [e for e in f.events("step", h.id) if e["worker"] == "new" and not e["found"]]
            if missed_on_new:
                assert isinstance(result, WorkflowFailureError), result
                assert "is not on this worker" in str(result.cause.cause)
                last = max(e["t"] for e in missed_on_new)
                assert not [c for c in f.events("model_call", h.id) if c["t"] > last]
        await REPLAYER.replay_workflow(history)


async def test_run_open_during_upgrade_keeps_going(server, fleet, old_tree):
    """Started on main's worker; that worker is replaced by two new ones mid-run."""
    f = fleet()
    f.start("old", old_tree)
    handle = await start_single(server.client, "demo")
    f.wait(lambda: len(f.events("model_call", handle.id)) >= 3, "3 model calls on the old worker", 60)
    f.stop("old")  # its disk, and the clone, go with it
    newer = push_newer(f.fixture)  # someone pushes during the deploy
    f.start("new1")
    f.start("new2")

    result = await asyncio.wait_for(handle.result(), 180)

    assert result.status == "success"
    calls = f.events("model_call", handle.id)
    after = [c for c in calls if c["worker"] != "old"]
    assert len(calls) >= STEPS and after and all(c["has_marker"] and newer not in c["newer"] for c in calls)
    clones = f.events("clone", handle.id)
    assert [c["worker"] for c in clones][0] == "old" and len(clones) == 2
    # main's run: the re-clone still went to the clone queue, at the run's commit
    assert clones[1]["task_queue"] == f"{QUEUE}-clone"
    assert clones[1]["commit"] == clones[1]["head"] == result.latest_commit
    history = await handle.fetch_history()
    assert PIN_PATCH not in markers(history) and RECLONE_PATCH in markers(history)
    await REPLAYER.replay_workflow(history)


async def test_daily_batch_children_see_the_clone(server, fleet):
    repos = {f"demo{i}": {"url": f"https://github.com/example/demo{i}", "type": "generic"} for i in range(4)}
    f = fleet(repos)
    f.start("w0")
    f.start("w1")
    handle = await server.client.start_workflow(
        "InvestigateReposWorkflow", args=[{"force": True, "sleep_hours": 1, "chunk_size": 4}, 0],
        id=f"core12-daily-{uuid.uuid4().hex[:6]}", task_queue=QUEUE)

    f.wait(lambda: len(f.events("hub")) == 4, "4 children to save", 240)

    for name in repos:
        wf = f"investigate-single-repo-{name}"
        assert_run_saw_files(f, wf)
        child = await server.client.get_workflow_handle(wf).fetch_history()
        assert PIN_PATCH in markers(child)
        await REPLAYER.replay_workflow(child)
    await REPLAYER.replay_workflow(await handle.fetch_history())
    await handle.terminate("test done")  # it now sleeps until the next cycle


@pytest.mark.parametrize("name", ["single_repo_history_before_core12.json",
                                  "daily_parent_history_before_core12.json",
                                  "daily_child_history_before_core12.json"])
async def test_histories_recorded_on_main_replay(name):
    from temporalio.client import WorkflowHistory
    history = WorkflowHistory.from_json("recorded", (DATA / name).read_text())
    await REPLAYER.replay_workflow(history)


# Recorded on this change (by the tests above and below). Each patch id is in at least one, so
# removing, renaming or reordering a `workflow.patched` call fails replay here (core rejects a
# recorded marker that the code no longer asks for).
HISTORIES_WITH_MARKERS = {
    "single_repo_history_core12_holder_killed.json": {PIN_PATCH, RECLONE_PATCH, COMMIT_CHECK_PATCH},
    "single_repo_history_core12_open_during_upgrade.json": {RECLONE_PATCH, COMMIT_CHECK_PATCH},
    "single_repo_history_core12_no_commit.json": {PIN_PATCH, COMMIT_PATCH, CLEANUP_PATCH},
    "single_repo_history_core12_reclone_fails.json": {PIN_PATCH, RECLONE_PATCH, COMMIT_CHECK_PATCH, CLEANUP_PATCH},
    "single_repo_history_core12_old_holder.json": {PIN_PATCH, OLD_HOLDER_PATCH},
    # Recorded on #69's code (a231bdf): a step's result and the cancel in one workflow task. It
    # arrives as that step's ActivityError there, so CORE-13's run-level CancelledError handler is
    # not taken; replays on the old path.
    "single_repo_history_core12_cancel_at_a_step_result.json": {PIN_PATCH, CLEANUP_PATCH},
    # CORE-13, recorded by the cancel tests at the end of this file (local paths and host name replaced).
    "single_repo_history_core13_cancel_during_clone.json": {PIN_PATCH, CLONE_CANCEL_PATCH},
    "single_repo_history_core13_cancel_during_reclone.json": {PIN_PATCH, RECLONE_PATCH, CLONE_CANCEL_PATCH},
    # CORE-17, recorded by the tests of the same names (host name replaced): the cancel stops
    # a hung clone's retries (dev server); the cancel and then the clone's result in one task.
    "single_repo_history_core17_cancel_during_hung_clone.json": {PIN_PATCH, CLONE_CANCEL_PATCH, CLONE_NO_RETRY_PATCH},
    "single_repo_history_core17_cancel_then_clone_result.json": {PIN_PATCH, CLONE_CANCEL_PATCH, CLONE_NO_RETRY_PATCH},
    # CORE-18, recorded by test_a_child_that_fails_is_started_once_per_cycle (host name and paths
    # replaced): the daily parent starts a failing child with one attempt.
    "daily_parent_history_core18_failed_child.json": {CHILD_ONE_ATTEMPT_PATCH},
    # CORE-21, recorded by test_a_repo_with_an_open_api_run_is_skipped_and_the_others_start (host
    # name replaced): the daily parent skips a repo with an open single run, starts the other.
    "daily_parent_history_core21_open_run_skipped.json": {CHILD_ONE_ATTEMPT_PATCH, SKIP_OPEN_RUN_PATCH},
}


@pytest.mark.parametrize("name", sorted(HISTORIES_WITH_MARKERS))
async def test_histories_recorded_on_this_change_replay(name):
    from temporalio.client import WorkflowHistory
    history = WorkflowHistory.from_json("recorded", (DATA / name).read_text())
    assert markers(history) == HISTORIES_WITH_MARKERS[name]
    await REPLAYER.replay_workflow(history)


def _patch_ids_in_code() -> set:
    """Every id passed to patched / deprecate_patch in src/workflows/*.py.

    Matches `workflow.patched(...)`, a bare `patched(...)` and an alias from
    `from temporalio.workflow import patched as p`. The id
    must be a string literal or a module-level constant of that module.
    """
    import ast
    import importlib
    names = ("patched", "deprecate_patch")
    ids = set()
    for path in sorted((ROOT / "src" / "workflows").glob("*.py")):
        module = importlib.import_module(f"workflows.{path.stem}")
        tree = ast.parse(path.read_text())
        bare = set(names) | {a.asname for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                             for a in n.names if a.name in names and a.asname}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not ((isinstance(func, ast.Attribute) and func.attr in names)
                    or (isinstance(func, ast.Name) and func.id in bare)):
                continue
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                ids.add(arg.value)
            elif isinstance(arg, ast.Name) and isinstance(getattr(module, arg.id, None), str):
                ids.add(getattr(module, arg.id))
            else:
                pytest.fail(f"{path.name}:{node.lineno}: a patch id must be a string literal or a module-level "
                            f"constant, so this test can check it has a recorded history: {ast.unparse(node)}")
    return ids


def test_every_patch_id_has_a_recorded_history():
    """A new workflow.patched id fails here until a history recorded with it is in HISTORIES_WITH_MARKERS."""
    in_code = _patch_ids_in_code()
    assert {PIN_PATCH, RECLONE_PATCH, COMMIT_PATCH, CLEANUP_PATCH, COMMIT_CHECK_PATCH, OLD_HOLDER_PATCH,
            CLONE_CANCEL_PATCH, CLONE_NO_RETRY_PATCH, CHILD_ONE_ATTEMPT_PATCH, SKIP_OPEN_RUN_PATCH} <= in_code
    assert set().union(*HISTORIES_WITH_MARKERS.values()) == in_code


# --- paths that end the run: time-skipping server, one in-process worker ------

model_calls = []
clone_count = []
cleanups = []


@activity.defn(name="check_dynamodb_health")
async def health() -> dict:
    return {"status": "healthy", "message": "stub"}


@activity.defn(name="get_prompts_config_activity")
async def prompts(repo_path: str, repo_type: str, repo_url: str) -> dict:
    from activities.investigate_activities import get_prompts_config_activity
    return await get_prompts_config_activity(repo_path, repo_type, repo_url)


@activity.defn(name="analyze_with_claude_context")
async def claude(params: dict) -> dict:
    model_calls.append(params)
    raise ApplicationError("must not be reached", non_retryable=True)


RUN_COMMIT = "a" * 40
clone_args = []


def clone_to(queue, head=None):
    @activity.defn(name="clone_repository_activity")
    async def clone(repo_url: str, repo_name: str, commit: str = None) -> dict:
        clone_count.append(activity.info().task_queue)
        clone_args.append(commit)
        result = {"repo_path": "/clone/demo", "temp_dir": "/clone/demo", "status": "success"}
        if queue:
            result["worker_task_queue"] = queue
        if head or commit:
            result["head"] = head or commit
        return result
    return clone


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_ok(params: CacheCheckInput) -> CacheCheckOutput:
    return CacheCheckOutput(needs_investigation=True, reason="stub", latest_commit=RUN_COMMIT, branch_name="main")


@activity.defn(name="analyze_repository_structure_activity")
async def structure_missing(repo_path: str) -> dict:
    raise ApplicationError(f"The clone {repo_path!r} is not on this worker", type=REPO_MISSING, non_retryable=True)


@activity.defn(name="cleanup_repository_activity")
async def cleanup(repo_path: str, temp_dir: str = None) -> dict:
    cleanups.append((activity.info().task_queue, repo_path))
    return {"status": "success", "message": "stub"}


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_no_clone(params: CacheCheckInput) -> CacheCheckOutput:
    raise ApplicationError("The clone '/clone/demo' is not on this worker", type=REPO_MISSING, non_retryable=True)


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_no_commit(params: CacheCheckInput) -> CacheCheckOutput:
    return CacheCheckOutput(needs_investigation=True, reason="storage error: boom", latest_commit=None)


async def _ending_run(activities, queues=(QUEUE, f"{QUEUE}-clone"), monkeypatch=None):
    """Run to its end. Unsandboxed so the timeouts can be short here."""
    import workflows.investigate_single_repo_workflow as wf
    monkeypatch.setattr(wf, "PINNED_START_TIMEOUT", timedelta(seconds=2))
    monkeypatch.setattr(wf, "CLONE_QUEUE_START_TIMEOUT", timedelta(seconds=2))
    model_calls.clear()
    clone_count.clear()
    clone_args.clear()
    cleanups.clear()
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        workers = [Worker(env.client, task_queue=q, activities=activities + [cleanup],
                          workflows=[InvestigateSingleRepoWorkflow] if q == QUEUE else [],
                          workflow_runner=UnsandboxedWorkflowRunner()) for q in queues]
        for w in workers:
            asyncio.ensure_future(w.run())
        try:
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run,
                {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
                id=f"core12-end-{uuid.uuid4().hex[:6]}", task_queue=QUEUE,
                execution_timeout=timedelta(hours=1))
            with pytest.raises(WorkflowFailureError) as failure:
                await asyncio.wait_for(handle.result(), 120)
            history = await handle.fetch_history()
        finally:
            for w in workers:
                await w.shutdown()
    await REPLAYER.replay_workflow(history)
    return failure.value.cause


async def test_no_clone_anywhere_fails_before_any_model_call(monkeypatch):
    cause = await _ending_run([health, prompts, claude, clone_to(None), cache_no_clone], monkeypatch=monkeypatch)

    assert cause.type == "CloneUnavailable"
    assert "cannot be reached" in cause.message and "after 3 clone(s)" in cause.message
    assert clone_count == [f"{QUEUE}-clone"] * 3 and model_calls == []


async def test_clone_holder_never_answers_fails_before_any_model_call(monkeypatch):
    """The clone reports a queue nobody polls: each pinned step times out on schedule-to-start."""
    cause = await _ending_run([health, prompts, claude, clone_to("nobody-polls-this")], monkeypatch=monkeypatch)

    assert cause.type == "CloneUnavailable" and "did not take the step" in cause.message
    assert clone_count == [f"{QUEUE}-clone"] * 3 and model_calls == []


async def test_no_commit_fails_before_any_model_call(monkeypatch):
    cause = await _ending_run([health, prompts, claude, clone_to("own"), cache_no_commit], queues=(QUEUE, f"{QUEUE}-clone", "own"),
                              monkeypatch=monkeypatch)

    assert cause.type == "CommitUnknown" and "before any model call" in cause.message
    assert model_calls == []
    assert cleanups == [("own", "/clone/demo")]  # the failed run removed its clone, on its holder


async def test_no_clone_queue_poller_falls_back_to_the_shared_queue(monkeypatch):
    """Nobody takes the clone from the clone queue: clone on the shared queue; a new worker's clone is pinned."""
    cause = await _ending_run([health, prompts, claude, clone_to("own"), cache_no_commit], queues=(QUEUE, "own"),
                              monkeypatch=monkeypatch)

    assert clone_count == [QUEUE]
    assert cause.type == "CommitUnknown" and cleanups == [("own", "/clone/demo")]


async def test_clone_made_by_an_older_worker_stops_the_run(monkeypatch):
    """Only an older worker took the fallback clone (no queue reported): stop, before any model call."""
    cause = await _ending_run([health, prompts, claude, clone_to(None), cache_ok], queues=(QUEUE,),
                              monkeypatch=monkeypatch)

    assert cause.type == "CloneUnavailable" and "older worker" in cause.message
    assert clone_count == [QUEUE] and model_calls == [] and cleanups == [(QUEUE, "/clone/demo")]


def _activity_error(cause):
    from temporalio.exceptions import RetryState
    from temporalio.exceptions import ActivityError
    error = ActivityError("activity failed", scheduled_event_id=1, started_event_id=2, identity="w",
                          activity_type="a", activity_id="1", retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED)
    error.__cause__ = cause
    return error


def test_which_failures_mean_the_clone_is_out_of_reach():
    from temporalio.exceptions import TimeoutError, TimeoutType
    from workflows.investigate_single_repo_workflow import _clone_unreachable

    def timeout(kind):
        return _activity_error(TimeoutError("t", type=kind, last_heartbeat_details=[]))

    assert _clone_unreachable(timeout(TimeoutType.SCHEDULE_TO_START), pinned=False)
    assert _clone_unreachable(timeout(TimeoutType.START_TO_CLOSE), pinned=True)  # holder died on the last attempt
    assert _clone_unreachable(timeout(TimeoutType.START_TO_CLOSE), pinned=False) is None  # any worker: a real timeout
    assert _clone_unreachable(_activity_error(ApplicationError("x", type=REPO_MISSING)), pinned=False)
    assert _clone_unreachable(_activity_error(ApplicationError("x", type="Other")), pinned=True) is None


async def test_reclone_after_the_commit_is_known_never_falls_back_to_an_older_worker(monkeypatch):
    """B: the holder lost the clone and no worker polls the clone queue: stop, do not clone some other commit."""
    cause = await _ending_run([health, prompts, claude, clone_to("own"), cache_ok, structure_missing],
                              queues=(QUEUE, "own"), monkeypatch=monkeypatch)

    assert cause.type == "CloneUnavailable" and RUN_COMMIT in cause.message and "older worker" in cause.message
    assert clone_count == [QUEUE]  # the first clone only (no commit yet); the re-clone was refused
    assert model_calls == [] and cleanups == [("own", "/clone/demo")]


async def test_every_reclone_carries_the_run_commit(monkeypatch):
    cause = await _ending_run([health, prompts, claude, clone_to("own"), cache_ok, structure_missing],
                              queues=(QUEUE, f"{QUEUE}-clone", "own"), monkeypatch=monkeypatch)

    assert cause.type == "CloneUnavailable"  # the stub holder never has the clone
    assert clone_args == [None, RUN_COMMIT, RUN_COMMIT] and clone_count == [f"{QUEUE}-clone"] * 3


async def test_reclone_at_another_commit_stops_the_run(monkeypatch):
    cause = await _ending_run([health, prompts, claude, clone_to("own", head="b" * 40), cache_ok, structure_missing],
                              queues=(QUEUE, f"{QUEUE}-clone", "own"), monkeypatch=monkeypatch)

    assert cause.type == "CloneWrongCommit" and RUN_COMMIT in cause.message and "b" * 40 in cause.message
    assert model_calls == []


async def test_cancelled_run_removes_its_clone(monkeypatch):
    import workflows.investigate_single_repo_workflow as wf
    monkeypatch.setattr(wf, "PINNED_START_TIMEOUT", timedelta(seconds=2))
    started = asyncio.Event()

    @activity.defn(name="analyze_repository_structure_activity")
    async def structure_waits(repo_path: str) -> dict:
        started.set()
        await asyncio.sleep(3600)

    cleanups.clear()
    acts = [health, prompts, claude, clone_to("own"), cache_ok, structure_waits, cleanup]
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        workers = [Worker(env.client, task_queue=q, activities=acts,
                          workflows=[InvestigateSingleRepoWorkflow] if q == QUEUE else [],
                          workflow_runner=UnsandboxedWorkflowRunner()) for q in (QUEUE, f"{QUEUE}-clone", "own")]
        for w in workers:
            asyncio.ensure_future(w.run())
        try:
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run,
                {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
                id=f"core12-cancel-{uuid.uuid4().hex[:6]}", task_queue=QUEUE)
            await asyncio.wait_for(started.wait(), 60)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), 60)
            history = await handle.fetch_history()
        finally:
            for w in workers:
                await w.shutdown()
    assert cleanups == [("own", "/clone/demo")]
    assert CLEANUP_PATCH in markers(history)
    await REPLAYER.replay_workflow(history)


# --- CORE-13: a cancel while a clone runs leaves no clone dir --------------------

def clone_waits(release: asyncio.Event, started: asyncio.Event, paths=("/clone/demo",)):
    """The n-th clone returns paths[n] on queue "own"; the last one waits for release first."""
    @activity.defn(name="clone_repository_activity")
    async def clone(repo_url: str, repo_name: str, commit: str = None) -> dict:
        n = len(clone_count)
        clone_count.append(activity.info().task_queue)
        if n == len(paths) - 1:
            started.set()
            await release.wait()
        return {"repo_path": paths[n], "temp_dir": paths[n], "status": "success",
                "worker_task_queue": "own", "head": commit or RUN_COMMIT}
    return clone


async def _cancelled_during_clone(monkeypatch, *, paths=("/clone/demo",), extra=(), stop_workflow_worker=False,
                                  clone=None, release=None, started=None, server=None, cancel_first=False):
    """Cancel the run while its last clone runs; the clone then finishes. Returns the history.

    stop_workflow_worker: the workflow worker is stopped first, so the clone's result
    and the cancel reach the run in one workflow task (cancel just after the clone).
    server: run on this dev server instead of the time-skipping one, which retries an
    activity after a cancel request (a real server does not).
    """
    import workflows.investigate_single_repo_workflow as wf
    monkeypatch.setattr(wf, "PINNED_START_TIMEOUT", timedelta(seconds=2))
    release, started = release or asyncio.Event(), started or asyncio.Event()
    clone_count.clear()
    cleanups.clear()
    model_calls.clear()
    acts = [health, prompts, claude, clone or clone_waits(release, started, paths), cache_ok, cleanup, *extra]
    async with (contextlib.nullcontext(server) if server else
                await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)) as env:
        def worker(q):
            return Worker(env.client, task_queue=q, activities=acts,
                          workflows=[InvestigateSingleRepoWorkflow] if q == QUEUE else [],
                          workflow_runner=UnsandboxedWorkflowRunner(), max_cached_workflows=0)
        workers = [worker(q) for q in (QUEUE, f"{QUEUE}-clone", "own")]
        for w in workers:
            asyncio.ensure_future(w.run())
        try:
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run,
                {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
                id=f"core13-cancel-{uuid.uuid4().hex[:6]}", task_queue=QUEUE)
            await asyncio.wait_for(started.wait(), 60)
            if stop_workflow_worker:
                await workers[0].shutdown()
                if cancel_first:  # the cancel, then the clone's result, in one workflow task
                    await handle.cancel()
                    release.set()
                    await asyncio.sleep(1)
                else:
                    release.set()
                    await asyncio.sleep(1)  # the clone's result is in history, no workflow task has run
                    await handle.cancel()
                workers[0] = worker(QUEUE)
                asyncio.ensure_future(workers[0].run())
            else:
                await handle.cancel()
                await asyncio.sleep(1)  # the run has the cancel; the clone still runs
                release.set()
            with pytest.raises(WorkflowFailureError) as failure:
                await asyncio.wait_for(handle.result(), 60)
            history = await handle.fetch_history()
        finally:
            release.set()
            for w in workers:
                await w.shutdown()
    from temporalio.exceptions import CancelledError
    assert isinstance(failure.value.cause, CancelledError)
    await REPLAYER.replay_workflow(history)
    return history


async def test_cancel_during_the_clone_removes_it(monkeypatch):
    history = await _cancelled_during_clone(monkeypatch)

    assert cleanups == [("own", "/clone/demo")]  # on the worker that made it
    assert model_calls == [] and CLONE_CANCEL_PATCH in markers(history)


async def test_cancel_just_after_the_clone_removes_it(monkeypatch):
    history = await _cancelled_during_clone(monkeypatch, stop_workflow_worker=True)

    assert cleanups == [("own", "/clone/demo")]
    assert CLONE_CANCEL_PATCH in markers(history)


async def test_cancel_then_the_clone_result_in_one_workflow_task_removes_it(monkeypatch):
    """The cancel comes first: the run must take the result before it cancels the clone (CORE-17)."""
    history = await _cancelled_during_clone(monkeypatch, stop_workflow_worker=True, cancel_first=True)

    assert cleanups == [("own", "/clone/demo")]
    assert CLONE_CANCEL_PATCH in markers(history)


async def test_cancel_during_a_reclone_removes_both_clones(monkeypatch):
    """The first clone is lost (RepoMissing), the re-clone is cancelled: neither stays."""
    history = await _cancelled_during_clone(monkeypatch, paths=("/clone/first", "/clone/second"),
                                            extra=[structure_missing])

    assert clone_count == [f"{QUEUE}-clone"] * 2
    assert sorted(cleanups) == [("own", "/clone/first"), ("own", "/clone/second")]
    assert {RECLONE_PATCH, CLONE_CANCEL_PATCH} <= markers(history)


def clone_fails_after_release(release: asyncio.Event, started: asyncio.Event, *, retryable=False):
    """Clone-queue clones wait for release (the cancel), then fail. A shared-queue clone would succeed."""
    @activity.defn(name="clone_repository_activity")
    async def clone(repo_url: str, repo_name: str, commit: str = None) -> dict:
        clone_count.append(activity.info().task_queue)
        if activity.info().task_queue == QUEUE:
            return {"repo_path": "/clone/fallback", "temp_dir": "/clone/fallback", "status": "success",
                    "worker_task_queue": "own", "head": RUN_COMMIT}
        started.set()
        await release.wait()
        raise ApplicationError("clone failed after the cancel", non_retryable=not retryable)
    return clone


async def _clone_fails_after_cancel(monkeypatch, server=None, **kw):
    release, started = asyncio.Event(), asyncio.Event()
    await _cancelled_during_clone(monkeypatch, clone=clone_fails_after_release(release, started, **kw),
                                  release=release, started=started, server=server)


async def test_clone_that_fails_after_the_cancel_ends_the_run_cancelled(monkeypatch):
    await _clone_fails_after_cancel(monkeypatch)  # asserts CANCELED

    assert clone_count == [f"{QUEUE}-clone"]  # one clone, no second one
    assert cleanups == [] and model_calls == []  # the activity removed its own dir


async def test_failed_clone_after_the_cancel_does_not_fall_back_to_the_shared_queue(monkeypatch):
    """A clone on the shared queue would succeed here; the cancelled run must not take it."""
    await _clone_fails_after_cancel(monkeypatch)

    assert QUEUE not in clone_count and len(clone_count) == 1
    assert cleanups == [] and model_calls == []


async def test_a_retryable_failure_after_the_cancel_ends_the_run_cancelled(monkeypatch, server):
    """A retryable failure after the cancel: no second attempt (CORE-17; CORE-13 ran all 3), CANCELED."""
    await _clone_fails_after_cancel(monkeypatch, server=server, retryable=True)

    assert clone_count == [f"{QUEUE}-clone"]
    assert cleanups == [] and model_calls == []


# --- CORE-17: a cancel stops the clone's retries (AWS e2e run 6, R6-2) --------------
# On a dead git server each attempt hangs to its start-to-close timeout. CORE-13 waited
# for the clone with its retries, so a cancelled run started new attempts and stayed
# open (on AWS a new attempt began 9 min after the cancel). These run on the dev server:
# the time-skipping server retries an activity after a cancel request; a real one does not.

ATTEMPT_BOUND = 3  # seconds: CLONE_START_TO_CLOSE in these tests
attempts = []  # (task queue, attempt) of each clone attempt


def clone_by_attempt(*modes, queue="own"):
    """Attempt n does modes[n-1] (the last mode repeats): "hang", "fail" (retryable) or "ok"."""
    @activity.defn(name="clone_repository_activity")
    async def clone(repo_url: str, repo_name: str, commit: Optional[str] = None) -> dict:
        info = activity.info()
        attempts.append((info.task_queue, info.attempt))
        mode = modes[min(len(attempts), len(modes)) - 1]
        if mode == "hang":
            await asyncio.sleep(3600)
        if mode == "fail":
            raise ApplicationError("git server refused the connection")
        path = f"/clone/{len(attempts)}"
        return {"repo_path": path, "temp_dir": path, "status": "success", "worker_task_queue": queue,
                "head": commit or RUN_COMMIT}
    return clone


@contextlib.asynccontextmanager
async def _run(server, monkeypatch, acts, queues=(QUEUE, f"{QUEUE}-clone", "own"), clone_queue_start=120):
    import workflows.investigate_single_repo_workflow as wf
    monkeypatch.setattr(wf, "PINNED_START_TIMEOUT", timedelta(seconds=2))
    monkeypatch.setattr(wf, "CLONE_QUEUE_START_TIMEOUT", timedelta(seconds=clone_queue_start))
    monkeypatch.setattr(wf, "CLONE_START_TO_CLOSE", timedelta(seconds=ATTEMPT_BOUND))
    attempts.clear()
    cleanups.clear()
    model_calls.clear()
    acts = [health, prompts, claude, cleanup, *acts]

    def worker(q):
        return Worker(server.client, task_queue=q, activities=acts,
                      workflows=[InvestigateSingleRepoWorkflow] if q == QUEUE else [],
                      workflow_runner=UnsandboxedWorkflowRunner(), max_cached_workflows=0)
    workers = {q: worker(q) for q in queues}
    for w in workers.values():
        asyncio.ensure_future(w.run())
    handle = await server.client.start_workflow(
        InvestigateSingleRepoWorkflow.run,
        {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
        id=f"core17-{uuid.uuid4().hex[:6]}", task_queue=QUEUE, execution_timeout=timedelta(minutes=5))
    try:
        yield handle, workers, worker
    finally:
        for w in workers.values():
            await w.shutdown()


async def _until(check, what, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


async def _ends_cancelled(handle, within):
    """The run ends CANCELED within `within` seconds; its history replays."""
    from temporalio.exceptions import CancelledError
    sent = time.time()
    with pytest.raises(WorkflowFailureError) as failure:
        await asyncio.wait_for(handle.result(), 60)
    took = time.time() - sent
    assert isinstance(failure.value.cause, CancelledError), failure.value.cause
    assert took < within, f"closed {took:.1f} s after the cancel"
    history = await handle.fetch_history()
    await REPLAYER.replay_workflow(history)
    return history


async def test_cancel_during_a_hung_clone_ends_within_one_attempt(monkeypatch, server):
    """R6-2: the attempt hangs to its timeout; no attempt after it, the run ends CANCELED."""
    async with _run(server, monkeypatch, [clone_by_attempt("hang"), cache_ok]) as (handle, _, _w):
        await _until(lambda: attempts, "the first clone attempt")
        await handle.cancel()
        history = await _ends_cancelled(handle, within=ATTEMPT_BOUND + 3)

    assert attempts == [(f"{QUEUE}-clone", 1)] and model_calls == [] and cleanups == []
    assert {CLONE_CANCEL_PATCH, CLONE_NO_RETRY_PATCH} <= markers(history)


async def test_hung_clone_without_a_cancel_keeps_its_retries(monkeypatch, server):
    """Not cancelled: attempts 1 and 2 time out, attempt 3 clones; the run goes on (here to CommitUnknown)."""
    async with _run(server, monkeypatch, [clone_by_attempt("hang", "hang", "ok"), cache_no_commit]) as (handle, _, _w):
        with pytest.raises(WorkflowFailureError) as failure:
            await asyncio.wait_for(handle.result(), 90)
        history = await handle.fetch_history()

    assert isinstance(failure.value.cause, ApplicationError) and failure.value.cause.type == "CommitUnknown"
    assert attempts == [(f"{QUEUE}-clone", n) for n in (1, 2, 3)]
    assert cleanups == [("own", "/clone/3")] and CLONE_NO_RETRY_PATCH not in markers(history)
    await REPLAYER.replay_workflow(history)


async def test_cancel_in_the_retry_backoff_ends_the_run_at_once(monkeypatch, server):
    """Attempt 1 failed; the cancel comes in the 10 s backoff: no attempt 2."""
    async with _run(server, monkeypatch, [clone_by_attempt("fail", "ok"), cache_ok]) as (handle, _, _w):
        await _until(lambda: attempts, "the first clone attempt")
        await asyncio.sleep(1)
        await handle.cancel()
        await _ends_cancelled(handle, within=3)

    assert attempts == [(f"{QUEUE}-clone", 1)] and cleanups == []


async def test_cancel_before_the_clone_starts_ends_the_run_at_once(monkeypatch, server):
    """Nobody polls the clone queue yet: the run is cancelled, no clone anywhere (not on the shared queue)."""
    async with _run(server, monkeypatch, [clone_by_attempt("ok"), cache_ok], queues=(QUEUE, "own")) as (handle, _, _w):
        async def scheduled():
            return any(e.HasField("activity_task_scheduled_event_attributes")
                       and e.activity_task_scheduled_event_attributes.activity_type.name == "clone_repository_activity"
                       for e in (await handle.fetch_history()).events)
        end = time.time() + 30
        while not await scheduled():
            assert time.time() < end, "no clone scheduled"
            await asyncio.sleep(0.1)
        await handle.cancel()
        await _ends_cancelled(handle, within=3)

    assert attempts == [] and cleanups == []


async def test_cancel_during_the_shared_queue_fallback_clone(monkeypatch, server):
    """No worker polls the clone queue (2 s here); the fallback clone on the shared queue hangs."""
    async with _run(server, monkeypatch, [clone_by_attempt("hang"), cache_ok], queues=(QUEUE, "own"),
                    clone_queue_start=2) as (handle, _, _w):
        await _until(lambda: attempts, "the fallback clone attempt")
        await handle.cancel()
        await _ends_cancelled(handle, within=ATTEMPT_BOUND + 3)

    assert attempts == [(QUEUE, 1)] and cleanups == []


async def test_cancel_during_a_hung_reclone(monkeypatch, server):
    """The holder lost the first clone (RepoMissing); the re-clone hangs; the first clone is still removed."""
    async with _run(server, monkeypatch, [clone_by_attempt("ok", "hang"), cache_ok, structure_missing]) as (handle, _, _w):
        await _until(lambda: len(attempts) == 2, "the re-clone attempt")
        await handle.cancel()
        await _ends_cancelled(handle, within=ATTEMPT_BOUND + 3)

    assert attempts == [(f"{QUEUE}-clone", 1)] * 2  # each clone is its own activity: attempt 1 of each
    assert cleanups == [("own", "/clone/1")]


async def test_cancel_twice_during_a_hung_clone(monkeypatch, server):
    async with _run(server, monkeypatch, [clone_by_attempt("hang"), cache_ok]) as (handle, _, _w):
        await _until(lambda: attempts, "the first clone attempt")
        await handle.cancel()
        await asyncio.sleep(0.5)
        await handle.cancel()
        history = await _ends_cancelled(handle, within=ATTEMPT_BOUND + 3)

    assert attempts == [(f"{QUEUE}-clone", 1)]
    assert sum(e.HasField("activity_task_cancel_requested_event_attributes") for e in history.events) == 1


async def test_cancel_then_the_clone_worker_stops(monkeypatch, server):
    """A deploy stops the worker running the cancelled run's clone: no attempt on the new worker."""
    async with _run(server, monkeypatch, [clone_by_attempt("hang", "ok"), cache_ok]) as (handle, workers, worker):
        await _until(lambda: attempts, "the first clone attempt")
        await handle.cancel()
        await asyncio.sleep(0.5)
        await workers[f"{QUEUE}-clone"].shutdown()  # cancels the attempt in flight, as SIGTERM does
        workers[f"{QUEUE}-clone"] = worker(f"{QUEUE}-clone")  # the replacement task
        asyncio.ensure_future(workers[f"{QUEUE}-clone"].run())
        await _ends_cancelled(handle, within=ATTEMPT_BOUND + 3)

    assert attempts == [(f"{QUEUE}-clone", 1)] and cleanups == []
