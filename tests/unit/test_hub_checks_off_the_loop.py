"""The hub save's two GitHub checks run in a thread, not on the worker's event loop (AUD-CORE-19).

The hub is a bare repo in a temp folder and GitHub's API is a stub. No request leaves the machine.
"""

import asyncio
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
import requests
from temporalio.testing import ActivityEnvironment

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from activities import investigate_activities  # noqa: E402
from activities.investigate_activities import save_to_arch_hub  # noqa: E402
from investigator.core.config import Config  # noqa: E402

LOGIN, PERMISSIONS = "https://api.github.com/user", "https://api.github.com/repos/acme/hub"
HANG = 5  # seconds a hung check lasts at most, so a failing test ends


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """An empty bare repo that git reaches as https://github.com/acme/hub.git."""
    bare = tmp_path / "hub.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    monkeypatch.setattr(Config, "ARCH_HUB_MODE", "git")
    monkeypatch.setattr(Config, "ARCH_HUB_BASE_URL", "https://github.com/acme/hub")
    monkeypatch.setattr(Config, "ARCH_HUB_REPO_NAME", "hub")
    monkeypatch.setattr(Config, "ARCH_HUB_FILES_DIR", "")
    monkeypatch.setenv("GITHUB_TOKEN", "FAKE-token")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{bare}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/acme/hub.git")
    return bare


@pytest.fixture
def github(monkeypatch):
    """GitHub's API: wait[url]() runs before answers[url] is sent."""
    api = SimpleNamespace(wait={LOGIN: lambda: None, PERMISSIONS: lambda: None},
                          answers={LOGIN: {"login": "me"}, PERMISSIONS: {"permissions": {"push": True}}})

    def get(url, **kwargs):
        api.wait[url]()
        return SimpleNamespace(status_code=200, json=lambda: api.answers[url])

    monkeypatch.setattr(requests, "get", get)
    return api


def save(environment=None):
    return (environment or ActivityEnvironment()).run(save_to_arch_hub, [{"repo_name": "r", "arch_file_content": "x"}])


def pushed_files(hub):
    return subprocess.run(["git", "-C", str(hub), "ls-tree", "--name-only", "main"],
                          capture_output=True, text=True).stdout.split()


async def test_the_loop_goes_on_while_github_is_slow(hub, github):
    github.wait[LOGIN] = github.wait[PERMISSIONS] = lambda: time.sleep(1)
    longest, last = 0.0, time.monotonic()
    work = asyncio.ensure_future(save())
    while not work.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        longest, last = max(longest, now - last), now

    assert (await work)["status"] == "success"
    assert pushed_files(hub) == ["r.arch.md"]
    assert longest < 0.5


@pytest.mark.parametrize("check", [LOGIN, PERMISSIONS])
async def test_a_save_cancelled_during_a_check_does_not_push(hub, github, monkeypatch, check):
    """The heartbeats go on during the check: a cancel from Temporal comes back with one."""
    monkeypatch.setattr(investigate_activities, "CLONE_HEARTBEAT_SECONDS", 0.05)
    in_the_check, answer = threading.Event(), threading.Event()

    def hang():
        in_the_check.set()
        answer.wait(HANG)
        in_the_check.clear()

    github.wait[check] = hang
    environment = ActivityEnvironment()
    heartbeat_in_the_check = asyncio.Event()
    environment.on_heartbeat = lambda *_: in_the_check.is_set() and heartbeat_in_the_check.set()

    work = asyncio.ensure_future(save(environment))
    heartbeat = asyncio.ensure_future(heartbeat_in_the_check.wait())
    await asyncio.wait([heartbeat, work], return_when=asyncio.FIRST_COMPLETED)
    assert heartbeat.done()
    environment.cancel()
    answer.set()

    with pytest.raises(asyncio.CancelledError):
        await work
    assert pushed_files(hub) == []


async def test_a_token_that_may_not_push_still_fails_the_save(hub, github):
    github.answers[PERMISSIONS] = {"permissions": {"push": False}}
    with pytest.raises(Exception, match="GitHub token for user 'me' does not have push permissions to acme/hub"):
        await save()
    assert pushed_files(hub) == []
