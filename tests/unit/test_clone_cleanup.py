"""A clone step that fails or is cancelled leaves no dir of its run under the clone root (CORE-13)."""

import asyncio
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import ActivityEnvironment  # noqa: E402

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager  # noqa: E402


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path):
    """A local repo with one commit; returns (path, commit)."""
    repo = tmp_path / "source"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "app.py").write_text("print('hi')\n")
    git("add", ".", cwd=repo)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one", cwd=repo)
    return str(repo), git("rev-parse", "HEAD", cwd=repo)


@pytest.fixture
def root(tmp_path, monkeypatch):
    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    monkeypatch.setattr(ia, "_clone_root", lambda: str(clone_root))
    return clone_root


def left(root):
    return sorted(os.listdir(root))


async def test_a_clone_at_the_runs_commit_is_kept(source, root):
    path, commit = source
    result = await ia.clone_repository_activity(path, "demo", commit)

    assert result["head"] == commit and left(root) == [os.path.basename(result["repo_path"])]


async def test_checkout_of_a_commit_that_is_gone_removes_the_clone(source, root):
    path, _ = source
    with pytest.raises(ApplicationError) as error:
        await ia.clone_repository_activity(path, "demo", "d" * 40)

    assert error.value.type == ia.COMMIT_GONE and error.value.non_retryable
    assert "no longer in the repository" in error.value.message
    assert left(root) == []


async def test_clone_at_another_head_is_removed(source, root):
    """The workflow stops CloneWrongCommit on this result and never uses the clone."""
    path, commit = source
    result = await ia.clone_repository_activity(path, "demo", commit[:7])  # checks out, HEAD is the full id

    assert result["head"] == commit and left(root) == []


async def test_each_failed_clone_of_a_missing_repo_leaves_no_dir(tmp_path, root):
    """R5-5: a missing repo fails every attempt (the activity retries 3 times); real git, no fakes."""
    missing = str(tmp_path / "no-such-repo")
    for _ in range(3):
        with pytest.raises(Exception, match="Failed to clone repository"):
            await ia.clone_repository_activity(missing, "no-such-repo")

    assert left(root) == []


async def test_clone_that_fails_midway_removes_what_it_wrote(source, root, monkeypatch):
    def half_clone(self, url, target):
        os.makedirs(os.path.join(target, ".git"))
        open(os.path.join(target, "partial"), "w").close()
        raise RuntimeError("connection reset")
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", half_clone)

    with pytest.raises(Exception, match="connection reset"):
        await ia.clone_repository_activity(source[0], "demo")

    assert left(root) == []


async def test_cancel_while_the_clone_thread_runs_removes_it_after_the_thread(source, root, monkeypatch):
    """The thread is not stopped by the cancel; the dir is removed once it has finished writing."""
    def slow_clone(self, url, target):
        time.sleep(0.5)
        os.makedirs(target)
        open(os.path.join(target, "late"), "w").close()
        return target
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", slow_clone)
    env = ActivityEnvironment()

    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, source[0], "demo"))
    await asyncio.sleep(0.1)
    env.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    await asyncio.sleep(1)  # well past the thread's end

    assert left(root) == []


async def test_a_failed_clone_leaves_another_runs_clone_of_the_same_repo(source, root):
    path, commit = source
    kept = await ia.clone_repository_activity(path, "demo", commit)
    with pytest.raises(ApplicationError):
        await ia.clone_repository_activity(path, "demo", "d" * 40)

    assert left(root) == [os.path.basename(kept["repo_path"])]


async def test_dir_already_gone_keeps_the_real_error(source, root, monkeypatch):
    import shutil

    def gone(repo_url, repo_path, commit, groups=None):
        shutil.rmtree(repo_path)
        raise ApplicationError("gone", type=ia.COMMIT_GONE, non_retryable=True)
    monkeypatch.setattr(ia, "_checkout_commit", gone)

    with pytest.raises(ApplicationError) as error:
        await ia.clone_repository_activity(source[0], "demo", source[1])

    assert error.value.type == ia.COMMIT_GONE and left(root) == []


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file modes")
async def test_read_only_clone_root_fails_the_clone_and_leaves_nothing(source, root):
    os.chmod(root, 0o555)
    try:
        with pytest.raises(Exception):
            await ia.clone_repository_activity(source[0], "demo")
        assert left(root) == []
    finally:
        os.chmod(root, 0o755)


async def test_cancel_while_the_checkout_thread_runs_removes_the_clone_after_it(source, root, monkeypatch):
    """Clone, checkout and HEAD read are one thread job: the removal waits for the checkout too."""
    path, commit = source
    real = ia._checkout_commit

    def slow_checkout(repo_url, repo_path, c, groups=None):
        time.sleep(0.6)  # a slow fetch of the run's commit; git makes the dirs it writes to
        os.makedirs(os.path.join(repo_path, ".git", "objects", "pack"), exist_ok=True)
        open(os.path.join(repo_path, ".git", "objects", "pack", "fetched-late.pack"), "w").close()
        real(repo_url, repo_path, c, groups)
    monkeypatch.setattr(ia, "_checkout_commit", slow_checkout)
    env = ActivityEnvironment()

    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, path, "demo", commit))
    await asyncio.sleep(0.3)  # the clone is done, the checkout runs
    env.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    await asyncio.sleep(1)

    assert left(root) == []


async def test_a_second_cancel_while_waiting_for_the_thread_still_removes_the_clone(source, root, monkeypatch):
    """A start-to-close timeout and then a worker shutdown cancel the activity twice."""
    def slow_clone(self, url, target):
        time.sleep(0.6)
        os.makedirs(target)
        return target
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", slow_clone)

    task = asyncio.ensure_future(ia.clone_repository_activity(source[0], "demo"))
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(1)

    assert left(root) == []


async def test_a_clone_thread_that_never_ends_does_not_hold_the_activity(source, root, monkeypatch, caplog):
    """The wait is bounded. Past it the activity ends, the dir is left (the thread may still write) and logged.

    Only a thread stuck outside git gets here: git commands are killed first (CORE-18)."""
    import logging
    import threading
    gate = threading.Event()

    def hung_clone(self, url, target):
        os.makedirs(target)
        gate.wait(10)
        open(os.path.join(target, "late"), "w").close()
        return target
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", hung_clone)
    monkeypatch.setattr(ia, "CLONE_THREAD_WAIT_SECONDS", 0.5)
    caplog.set_level(logging.WARNING)
    env = ActivityEnvironment()

    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, source[0], "demo"))
    await asyncio.sleep(0.1)
    env.cancel()
    started = time.monotonic()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 5)
        assert time.monotonic() - started < 3
        assert len(left(root)) == 1  # not removed under a live thread
        assert any("did not end within" in r.getMessage() for r in caplog.records)
    finally:
        gate.set()


# --- every git command the job runs is in a process group of its own --------------

MARK = f"20.{os.getpid()}{int(time.time() * 1000) % 1000:03d}"  # this run's 20 s sleep, to find its processes


def sleepers():
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    return [int(line.split()[0]) for line in out.splitlines() if line.split()[1:] == ["sleep", MARK]]


@pytest.fixture
def hanging_git(tmp_path, monkeypatch):
    """`git` on PATH runs the real git, except the subcommand in HANG, which starts a child that sleeps.

    The child does not hold git's output pipes (as a transport helper may not), so
    reading git's output does not wait for it.
    """
    import shutil
    real = shutil.which("git")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f'''#!/bin/sh
for a in "$@"; do [ "$a" = "$HANG" ] && {{ sleep {MARK} </dev/null >/dev/null 2>&1; exit 1; }}; done
exec "{real}" "$@"
''')
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield lambda subcommand: monkeypatch.setenv("HANG", subcommand)
    for pid in sleepers():  # only this test's sleep, by exact pid
        os.kill(pid, 9)


def _timed_out_and_left_nothing(call):
    started = time.monotonic()
    # TimeoutExpired from a bare git step; from _clone_at_commit its text without the command (CORE-23)
    with pytest.raises(Exception, match="timed out after"):
        call()
    assert time.monotonic() - started < 5
    assert sleepers() == []  # git's child was killed with it


def test_fetch_timeout_kills_the_whole_group(source, hanging_git, monkeypatch):
    path, _ = source
    hanging_git("fetch")
    monkeypatch.setattr(ia, "GIT_FETCH_TIMEOUT_SECONDS", 1)
    _timed_out_and_left_nothing(lambda: ia._checkout_commit(path, ia._clone_at_commit(
        path, "demo", ia._new_clone_dir(path), None)["repo_path"], "d" * 40))


def test_checkout_timeout_kills_the_whole_group(source, hanging_git, monkeypatch):
    path, commit = source
    clone = ia._clone_at_commit(path, "demo", ia._new_clone_dir(path), None)["repo_path"]
    hanging_git("checkout")
    monkeypatch.setattr(ia, "GIT_LOCAL_TIMEOUT_SECONDS", 1)
    _timed_out_and_left_nothing(lambda: ia._checkout_commit(path, clone, commit))


def test_head_read_timeout_kills_the_whole_group(source, root, hanging_git, monkeypatch):
    path, _ = source
    hanging_git("rev-parse")
    monkeypatch.setattr(ia, "GIT_LOCAL_TIMEOUT_SECONDS", 1)
    _timed_out_and_left_nothing(lambda: ia._clone_at_commit(path, "demo", ia._new_clone_dir(path), None))


async def test_a_hung_fetch_times_out_and_leaves_no_dir_and_no_process(source, root, hanging_git, monkeypatch):
    path, _ = source
    hanging_git("fetch")
    monkeypatch.setattr(ia, "GIT_FETCH_TIMEOUT_SECONDS", 1)

    with pytest.raises(Exception, match="^Failed to clone repository: a git command timed out after 1 s") as e:
        await ia.clone_repository_activity(path, "demo", "d" * 40)
    assert type(e.value) is Exception and path not in str(e.value)  # no command line, no local path

    assert left(root) == [] and sleepers() == []


async def test_a_fetch_abandoned_at_the_bound_is_killed_and_its_dir_removed(source, root, hanging_git, monkeypatch):
    """Cancelled during a fetch with a long timeout: at the bound its group is killed, then the dir goes."""
    path, _ = source
    hanging_git("fetch")
    monkeypatch.setattr(ia, "CLONE_THREAD_WAIT_SECONDS", 0.5)
    env = ActivityEnvironment()

    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, path, "demo", "d" * 40))
    while not sleepers():
        await asyncio.sleep(0.05)
    env.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 10)

    assert left(root) == [] and sleepers() == []


def test_fetch_timeout_is_below_the_clone_start_to_close():
    """Else the server times the clone out first and the fetch's group is never killed by its timeout."""
    from unittest.mock import AsyncMock, Mock, patch
    from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow
    instance = InvestigateSingleRepoWorkflow()
    instance._repo_name = "demo"
    with patch("workflows.investigate_single_repo_workflow.workflow") as wf:
        wf.now.return_value = Mock()
        wf.execute_activity = AsyncMock(return_value={"repo_path": "/c", "temp_dir": "/c", "status": "success",
                                                      "worker_task_queue": "own"})
        wf.start_activity = wf.execute_activity
        asyncio.run(instance._clone_repository("https://github.com/o/demo", "demo"))
        start_to_close = wf.execute_activity.call_args.kwargs["start_to_close_timeout"].total_seconds()

    assert ia.GIT_FETCH_TIMEOUT_SECONDS + ia.GIT_LOCAL_TIMEOUT_SECONDS <= start_to_close


@pytest.mark.parametrize("value, seconds", [
    ("120", 120), ("1", 1), ("540", 540),
    ("900", 540),  # above the clone's start-to-close budget
    ("99999999999999999999", 540),  # would overflow communicate(timeout=)
    ("x", 540), ("1.5", 540), ("", 540), ("0", 540), ("-5", 540),
])
def test_fetch_timeout_env(monkeypatch, value, seconds):
    monkeypatch.setenv("GIT_FETCH_TIMEOUT_SECONDS", value)
    assert ia._seconds_from_env("GIT_FETCH_TIMEOUT_SECONDS", 540, 540) == seconds


def test_any_error_while_git_runs_kills_its_group(hanging_git):
    """Not only a timeout: here communicate() raises OverflowError for a huge timeout."""
    hanging_git("fetch")
    with pytest.raises(OverflowError):
        ia._run_git(["git", "fetch"], 10 ** 20)
    assert sleepers() == []


def test_no_git_command_starts_after_the_groups_were_killed():
    groups = ia._GitGroups()
    groups.kill()
    with pytest.raises(RuntimeError, match="abandoned"):
        ia._run_git(["git", "--version"], 5, groups)


def test_a_finished_command_leaves_no_group_to_kill():
    groups = ia._GitGroups()
    assert ia._run_git(["git", "--version"], 5, groups).returncode == 0
    assert groups.procs == {}  # a later kill() never signals a reused pid


def test_on_a_timeout_no_group_member_is_alive_when_the_caller_sees_it(hanging_git, monkeypatch):
    started = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        started.append(proc.pid)
        return proc
    monkeypatch.setattr(ia.subprocess, "Popen", popen)
    import signal
    import threading
    real_killpg = os.killpg

    def slow_death(pgid, sig):  # git goes at once, its child 0.3 s after the kill
        if sig == signal.SIGKILL:
            os.kill(pgid, sig)
            threading.Timer(0.3, real_killpg, (pgid, sig)).start()
        else:
            real_killpg(pgid, sig)
    monkeypatch.setattr(ia.os, "killpg", slow_death)
    hanging_git("fetch")  # git (the wrapper) and its sleep child
    with pytest.raises(subprocess.TimeoutExpired):
        ia._run_git(["git", "fetch"], 0.5)

    assert not ia._group_alive(started[-1])
