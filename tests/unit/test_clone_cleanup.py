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

    def gone(repo_url, repo_path, commit):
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
