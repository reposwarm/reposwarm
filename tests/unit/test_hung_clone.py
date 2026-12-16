"""A first clone against a git server that hangs is killed, and leaves no git, thread or dir (R7-1, CORE-18).

A local stub git server (smart HTTP through `git http-backend`, on 127.0.0.1) hangs where a
test asks: on info/refs, or after half of the pack. No network beyond loopback. Every git
command the clone job starts is recorded by its pid (= its process group), and each test checks
that no process of those groups runs afterwards.
"""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.testing import ActivityEnvironment  # noqa: E402

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager  # noqa: E402
from utils import git_process  # noqa: E402

GIT = shutil.which("git")


def git(*args, cwd):
    return subprocess.run([GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def bare(tmp_path):
    """A bare repo with one commit and ~200 kB of incompressible data, so a pack has a middle."""
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / "app.py").write_text("print('hi')\n")
    (work / "blob.bin").write_bytes(os.urandom(200_000))
    git("add", ".", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one", cwd=work)
    projects = tmp_path / "srv"
    projects.mkdir()
    git("clone", "-q", "--bare", str(work), str(projects / "demo.git"), cwd=tmp_path)
    return projects


class StubGitServer:
    """Smart HTTP via git http-backend. mode: ok | hang_refs | hang_pack | auth | slow."""

    def __init__(self, root, mode):
        self.root, self.mode, self.release = str(root), mode, threading.Event()
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                server.handle(self, "GET")

            def do_POST(self):
                server.handle(self, "POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/demo.git"

    def handle(self, h, method):
        path, _, query = h.path.partition("?")
        self.requests.append((method, path))
        if self.mode == "auth":
            h.send_response(401)
            h.send_header("WWW-Authenticate", 'Basic realm="stub"')
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if self.mode == "hang_refs" and path.endswith("/info/refs"):
            self.release.wait(60)
            return
        if self.mode == "slow":
            time.sleep(0.7)  # each request; the clone is slow but alive
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0)) if method == "POST" else b""
        env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": self.root, "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": method,
               "CONTENT_TYPE": h.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
               "GIT_PROTOCOL": h.headers.get("Git-Protocol", "")}
        out = subprocess.run([GIT, "http-backend"], input=body, env=env, capture_output=True).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(": ")
            if name.lower() == "status":
                status = int(value.split()[0])
            elif name:
                headers.append((name, value))
        h.send_response(status)
        for name, value in headers:
            h.send_header(name, value)
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        if self.mode == "hang_pack" and method == "POST":
            h.wfile.write(payload[: len(payload) // 2])
            h.wfile.flush()
            self.release.wait(60)
            return
        h.wfile.write(payload)

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(bare):
    made = []

    def start(mode):
        s = StubGitServer(bare, mode)
        made.append(s)
        return s
    yield start
    for s in made:
        s.close()


@pytest.fixture
def root(tmp_path, monkeypatch):
    clone_root = tmp_path / "clones"
    clone_root.mkdir()
    monkeypatch.setattr(ia, "_clone_root", lambda: str(clone_root))
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    return clone_root


@pytest.fixture
def groups_started(monkeypatch):
    """The pid (= process group) of every git command the code under test starts through _run_git."""
    pids = []
    real = git_process.subprocess.Popen

    class Recording(real):
        def __init__(self, cmd, *a, **kw):
            super().__init__(cmd, *a, **kw)
            if kw.get("start_new_session"):
                pids.append(self.pid)
    monkeypatch.setattr(git_process.subprocess, "Popen", Recording)
    yield pids
    for pid in pids:  # a group the code left alive: end it, by exact pgid, so it cannot outlive the test
        if git_process._group_alive(pid):
            os.killpg(pid, signal.SIGKILL)


def none_alive(pids):
    return pids and not [p for p in pids if git_process._group_alive(p)]


async def wait_until(check, timeout=10):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


# --- the clone works as before ----------------------------------------------------------------

async def test_a_clone_over_http_works(server, root, groups_started):
    s = server("ok")
    result = await ia.clone_repository_activity(s.url, "demo")
    assert os.path.isfile(os.path.join(result["repo_path"], "blob.bin")) and len(result["head"]) == 40
    assert none_alive(groups_started)


async def test_a_slow_but_alive_clone_finishes_inside_its_bound(server, root, groups_started, monkeypatch):
    s = server("slow")
    monkeypatch.setattr(ia, "CLONE_JOB_TIMEOUT_SECONDS", 20)
    started = time.monotonic()
    result = await ia.clone_repository_activity(s.url, "demo")
    assert time.monotonic() - started > 1.4  # really slow: 2+ requests at 0.7 s
    assert os.path.isfile(os.path.join(result["repo_path"], "blob.bin"))


async def test_an_auth_failure_fails_at_once_and_leaves_nothing(server, root, groups_started):
    s = server("auth")
    started = time.monotonic()
    with pytest.raises(Exception, match="Failed to clone repository"):
        await ia.clone_repository_activity(s.url, "demo")
    assert time.monotonic() - started < 5
    assert os.listdir(root) == [] and none_alive(groups_started)


# --- a hang is killed at the job's bound -----------------------------------------------------

@pytest.mark.parametrize("mode", ["hang_refs", "hang_pack"])
async def test_a_hung_first_clone_is_killed_at_the_bound(server, root, groups_started, monkeypatch, mode, caplog):
    s = server(mode)
    monkeypatch.setattr(ia, "CLONE_JOB_TIMEOUT_SECONDS", 2)
    started = time.monotonic()
    with pytest.raises(Exception, match="timed out") as error:
        await ia.clone_repository_activity(s.url, "demo")
    took = time.monotonic() - started
    assert 1.5 < took < 2 + git_process.GIT_GROUP_EXIT_WAIT_SECONDS + 1, took
    assert s.url not in str(error.value)  # str(TimeoutExpired) would quote the URL (and a password in it)
    assert os.listdir(root) == [] and none_alive(groups_started)
    assert not any("did not end within" in r.getMessage() for r in caplog.records)
    if mode == "hang_pack":
        assert ("POST", "/demo.git/git-upload-pack") in s.requests  # it hung mid-pack, not before


def test_the_job_bound_is_clearly_under_the_clone_start_to_close():
    from workflows.investigate_single_repo_workflow import CLONE_START_TO_CLOSE
    # 60 s left to kill git, remove the partial dir and report before the server times the attempt out.
    assert ia.CLONE_JOB_TIMEOUT_SECONDS + 60 <= CLONE_START_TO_CLOSE.total_seconds()
    assert git_manager.GIT_CLONE_TIMEOUT_SECONDS <= ia.CLONE_JOB_TIMEOUT_SECONDS


def test_the_deadline_cuts_every_command_of_the_job():
    groups = git_process._GitGroups(deadline=time.monotonic() + 0.5)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        git_process._run_git(["sleep", "30"], 600, groups)
    assert time.monotonic() - started < 3
    with pytest.raises(subprocess.TimeoutExpired):  # past the deadline: no new command starts
        git_process._run_git([GIT, "--version"], 600, groups)


def test_a_clone_command_killed_by_its_groups_is_not_read_as_an_oom_kill(server, root, groups_started):
    """A cancel kills git with SIGKILL, the same -9 as the kernel's OOM killer. The OOM path
    starts a shallow clone; after a cancel no command may start, and the error must say so."""
    s = server("hang_refs")
    groups = git_process._GitGroups()
    manager = git_manager.GitRepositoryManager(__import__("logging").getLogger("t"), groups)
    threading.Timer(0.5, groups.kill).start()
    with pytest.raises(RuntimeError, match="abandoned"):
        manager.clone_or_update(s.url, str(root / "x"))
    assert len(groups_started) == 1 and none_alive(groups_started)  # no fallback clone started


# --- a cancel ends the clone within seconds ---------------------------------------------------

@pytest.mark.parametrize("mode", ["hang_refs", "hang_pack"])
async def test_a_cancel_during_a_hung_clone_ends_it_in_seconds(server, root, groups_started, mode):
    s = server(mode)
    env = ActivityEnvironment()
    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, s.url, "demo"))
    want = ("POST", "/demo.git/git-upload-pack") if mode == "hang_pack" else ("GET", "/demo.git/info/refs")
    await wait_until(lambda: want in s.requests)
    await asyncio.sleep(0.3)
    env.cancel()
    cancelled = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 15)
    assert time.monotonic() - cancelled < 3  # not the 60 s thread wait, not the 540 s bound
    assert os.listdir(root) == [] and none_alive(groups_started)


async def test_a_cancel_before_git_starts_leaves_nothing(root, groups_started):
    env = ActivityEnvironment()
    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, "http://127.0.0.1:9/never.git", "demo"))
    env.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 15)
    await asyncio.sleep(0.5)
    assert os.listdir(root) == [] and not [p for p in groups_started if git_process._group_alive(p)]


async def test_the_clone_heartbeats_while_git_runs(server, root, groups_started):
    """Temporal delivers a cancel to a running activity only in a heartbeat reply (R7-1)."""
    s = server("hang_refs")
    beats = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(time.monotonic())
    run = asyncio.ensure_future(env.run(ia.clone_repository_activity, s.url, "demo"))
    await asyncio.sleep(2.5)
    env.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 15)
    assert len(beats) >= 2, beats


# --- the kill reaches only the groups the job started ----------------------------------------

async def test_a_cancel_signals_only_its_own_groups(server, root, groups_started, monkeypatch):
    s = server("hang_pack")
    bystander = subprocess.Popen(["sleep", "30"], start_new_session=True)  # not the job's
    signalled = []
    real_killpg = os.killpg

    def killpg(pgid, sig):
        signalled.append(pgid)
        real_killpg(pgid, sig)
    monkeypatch.setattr(git_process.os, "killpg", killpg)
    try:
        env = ActivityEnvironment()
        run = asyncio.ensure_future(env.run(ia.clone_repository_activity, s.url, "demo"))
        await wait_until(lambda: ("POST", "/demo.git/git-upload-pack") in s.requests)
        await asyncio.sleep(0.3)
        env.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, 15)
        assert signalled and set(signalled) <= set(groups_started) - {bystander.pid}
        assert bystander.poll() is None  # still running
        assert os.getpgid(0) not in signalled  # never the test's (the worker's) own group
    finally:
        bystander.kill()  # by its exact pid
        bystander.wait(5)
