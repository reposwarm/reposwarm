"""CORE-23: every clone path keeps git's own reason (masked and capped by _run_git) and says when no
credential applies to the host (R11-1); the update (fetch, pull) and the hub push are killable and
bounded like the clone. Real git against servers on loopback (threads of this process). Fake
secrets only."""

import asyncio
import http.server
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager as gm  # noqa: E402

TOKEN = "glpat-FAKE-core23-token"  # fake
PW = "FAKE-core23-pw"  # fake
PREFIX = "Failed to clone repository"
NO_CRED = "the server wants a credential and the worker has none for this host (no provider token or password in its environment applies to it)"
REAL_GIT = shutil.which("git")
LOG = logging.getLogger("t")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in ("GITHUB_TOKEN", "GITLAB_TOKEN", "GITLAB_HOST", "BITBUCKET_USERNAME", "BITBUCKET_APP_PASSWORD",
                 "BITBUCKET_HOST", "AZURE_DEVOPS_PAT", "CODECOMMIT_USERNAME", "CODECOMMIT_PASSWORD",
                 "GIT_CONFIG_COUNT", "GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CORE23_TEST", str(tmp_path))  # marks this test's git processes (see _gits)


def _gits(tmp_path):
    """Running processes (not zombies) whose environment marks them as this test's."""
    mark = f"CORE23_TEST={tmp_path}".encode()
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/stat") as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
            with open(f"/proc/{pid}/environ", "rb") as f:
                env = f.read()
        except OSError:
            continue
        if state != "Z" and mark in env.split(b"\0") and int(pid) != os.getpid():
            found.append(int(pid))
    return found


class _Server:
    """http on loopback: 'refuse' answers 401 to everything; 'hang' accepts and never answers."""

    def __init__(self, kind):
        self.held = []
        if kind == "refuse":
            class H(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="x"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                do_POST = do_GET

                def log_message(self, *_a):
                    pass
            self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            self.port = self.httpd.server_address[1]
            self.sock = None
        else:
            self.httpd = None
            self.sock = socket.socket()
            self.sock.bind(("127.0.0.1", 0))
            self.sock.listen(16)
            self.port = self.sock.getsockname()[1]

            def accept():
                while True:
                    try:
                        self.held.append(self.sock.accept()[0])
                    except OSError:
                        return
            threading.Thread(target=accept, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}/o/r.git"

    def close(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.sock:
            self.sock.close()
        for c in self.held:
            c.close()


@pytest.fixture
def refusing():
    s = _Server("refuse")
    yield s
    s.close()


@pytest.fixture
def hung():
    s = _Server("hang")
    yield s
    s.close()


@pytest.fixture
def oom_git(tmp_path, monkeypatch):
    """`git` on PATH that SIGKILLs itself (as an OOM kill) for the kinds in OOM (full, shallow), else real git."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/bash\nkind=\nfor a in \"$@\"; do [ \"$a\" = clone ] && kind=full; done\n"
        "[ \"$kind\" = full ] && case \" $* \" in *' --depth '*) kind=shallow;; esac\n"
        "[ -n \"$kind\" ] && case \",$OOM,\" in *\",$kind,\"*) kill -9 $$;; esac\n"
        f"exec {REAL_GIT} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return lambda kinds: monkeypatch.setenv("OOM", kinds)


def _err(call):
    with pytest.raises(Exception) as e:
        call()
    return str(e.value)


# --- git_reason ---------------------------------------------------------------------------------

def test_git_reason_keeps_git_lines_and_drops_the_clone_dir_line():
    stderr = "Cloning into '/app/src/temp/r_1234'...\nremote: Counting\nfatal: could not read Username\n"
    assert gm.git_reason(stderr) == "remote: Counting; fatal: could not read Username"


def test_git_reason_of_a_killed_git_with_no_output_names_the_signal():
    assert gm.git_reason("", -9) == "git was killed by signal 9 (an out-of-memory kill is signal 9)"
    assert gm.git_reason("", 128) == "git gave no reason"
    assert gm.git_reason("odd last line\n", 1) == "odd last line"


# --- every clone path, real git, no credential for the host --------------------------------------

def _paths(tmp_path, oom_git):
    def manager(kinds, name):
        def run(url):
            oom_git(kinds)
            return gm.GitRepositoryManager(LOG)._clone_repository(url, str(tmp_path / name))
        return run

    def activity(fn, name):
        def run(url):
            oom_git("")
            return fn(url, str(tmp_path / name), logger=LOG)
        return run

    def sync(url):
        oom_git("")
        return ia._clone_repository_sync(url, "r", str(tmp_path / "sync"))

    def pinned(url):
        oom_git("")
        return ia._clone_at_commit(url, "r", str(tmp_path / "pin"), "a" * 40)
    return {
        "first": manager("", "first"),
        "manager_shallow": manager("full", "ms"),
        "manager_minimal": manager("full,shallow", "mm"),
        "activity_shallow": activity(ia._shallow_clone_repository, "as"),
        "activity_minimal": activity(ia._minimal_clone_repository, "am"),
        "activity_sync": sync,
        "pinned_reclone": pinned,
    }


@pytest.mark.parametrize("path", ["first", "manager_shallow", "manager_minimal", "activity_shallow",
                                  "activity_minimal", "activity_sync", "pinned_reclone"])
def test_every_clone_path_says_no_credential_with_gits_reason(path, refusing, oom_git, tmp_path):
    text = _err(lambda: _paths(tmp_path, oom_git)[path](refusing.url))

    assert NO_CRED in text
    assert f"could not read Username for 'http://127.0.0.1:{refusing.port}'" in text
    assert text.count(PREFIX) <= 1 and str(tmp_path) not in text and "cmdline" not in text
    assert "Command '[" not in text and "GitHub" not in text and "unknown" not in text
    assert _gits(tmp_path) == []


def test_a_refused_fetch_of_the_pinned_commit_is_retryable_not_commit_gone(refusing, tmp_path):
    src, clone = tmp_path / "src", tmp_path / "clone"
    subprocess.run([REAL_GIT, "init", "-q", str(src)], check=True)
    subprocess.run([REAL_GIT, "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    subprocess.run([REAL_GIT, "clone", "-q", str(src), str(clone)], check=True)
    subprocess.run([REAL_GIT, "-C", str(clone), "remote", "set-url", "origin", refusing.url], check=True)

    with pytest.raises(Exception) as e:
        ia._checkout_commit(refusing.url, str(clone), "a" * 40)

    assert type(e.value) is Exception  # retryable; CommitGone is a non-retryable ApplicationError
    assert str(e.value).startswith(f"{PREFIX}: the fetch of commit {'a' * 40} failed: {NO_CRED}")


@pytest.mark.parametrize("path", ["first", "manager_shallow", "manager_minimal", "activity_shallow",
                                  "activity_minimal"])
def test_a_refused_url_password_keeps_its_wording_on_every_path(path, refusing, oom_git, tmp_path):
    url = f"http://u:{PW}@127.0.0.1:{refusing.port}/o/r.git"
    text = _err(lambda: _paths(tmp_path, oom_git)[path](url))
    assert ("Authentication failed: the user and password in the repository URL were refused. "
            "Check the URL's own credentials.") in text
    assert PW not in text and NO_CRED not in text


def test_a_refused_provider_token_keeps_its_wording(tmp_path, monkeypatch):
    """git sends the token only over https; a fake git says what git says when the token is refused."""
    bin_dir = tmp_path / "fb"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/sh\nprintf \"fatal: Authentication failed for 'https://git.corp/o/r.git/'\\n\" >&2\n"
                                 "exit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITLAB_HOST", "git.corp")
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    text = _err(lambda: ia._shallow_clone_repository("https://git.corp/o/r.git", str(tmp_path / "s"), logger=LOG))
    assert text == "Shallow clone failed: Authentication failed for GitLab. Check credentials."


def test_secrets_in_gits_text_stay_masked_in_the_reason(tmp_path, monkeypatch):
    """git's reason comes from _run_git's stderr (the one scrub): the token and a URL password are masked."""
    bin_dir = tmp_path / "fb"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/sh\necho \"Cloning into '$PWD/x'...\" >&2\n"
                                 "echo \"fatal: unable to access 'https://u:$CORE23_PW@git.corp/': token $GITLAB_TOKEN\" >&2\n"
                                 "exit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CORE23_PW", PW)
    monkeypatch.setenv("GITLAB_HOST", "git.corp")
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    for call in (lambda: gm.GitRepositoryManager(LOG)._clone_repository("https://git.corp/o/r.git", str(tmp_path / "c")),
                 lambda: ia._shallow_clone_repository("https://git.corp/o/r.git", str(tmp_path / "s"), logger=LOG),
                 lambda: ia._minimal_clone_repository("https://git.corp/o/r.git", str(tmp_path / "m"), logger=LOG)):
        text = _err(call)
        assert "fatal: unable to access 'https://***@git.corp/': token ***" in text
        assert TOKEN not in text and PW not in text and "Cloning into" not in text


def test_a_killed_minimal_clone_names_the_kill_not_a_command_line(tmp_path, oom_git, refusing, monkeypatch):
    oom_git("full,shallow")
    real = gm.GitRepositoryManager._git

    def kill_fetch(self, cmd, *a, **k):  # the minimal fallback's fetch is killed too
        if "fetch" in cmd:
            raise subprocess.CalledProcessError(-9, cmd, "", "")
        return real(self, cmd, *a, **k)
    monkeypatch.setattr(gm.GitRepositoryManager, "_git", kill_fetch)
    text = _err(lambda: gm.GitRepositoryManager(LOG)._clone_repository(refusing.url, str(tmp_path / "k")))
    assert text == (f"{PREFIX} even with shallow clone: Minimal clone failed: git was killed by signal 9 "
                    "(an out-of-memory kill is signal 9)")


# --- update (fetch, pull) and push: killable and bounded ---------------------------------------

def _repo_with_origin(tmp_path, url):
    src, clone = tmp_path / "src", tmp_path / "clone"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run([REAL_GIT, "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run([REAL_GIT, "-C", str(src), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
    subprocess.run([REAL_GIT, "clone", "-q", str(src), str(clone)], check=True)
    subprocess.run([REAL_GIT, "-C", str(clone), "remote", "set-url", "origin", url], check=True)
    subprocess.run([REAL_GIT, "-C", str(clone), "commit", "-q", "--allow-empty", "-m", "y"], check=True, env=env)
    return str(clone)


def test_a_hung_pull_ends_at_its_bound_with_a_retryable_error_and_no_git_left(hung, tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "GIT_PULL_TIMEOUT_SECONDS", 2)
    repo = _repo_with_origin(tmp_path, hung.url)
    started = time.monotonic()
    with pytest.raises(Exception) as e:
        gm.GitRepositoryManager(LOG)._update_repository(repo, hung.url)
    took = time.monotonic() - started
    assert 1.9 < took < 6, took
    assert type(e.value) is Exception and str(e.value).startswith("Git pull timed out (bound 2 s")
    assert repo not in str(e.value) and _gits(tmp_path) == []


def test_a_hung_pull_is_cut_by_the_jobs_deadline(hung, tmp_path):
    repo = _repo_with_origin(tmp_path, hung.url)
    started = time.monotonic()
    with pytest.raises(Exception, match="Git pull timed out"):
        gm.GitRepositoryManager(LOG, gm._GitGroups(deadline=time.monotonic() + 2))._update_repository(repo, hung.url)
    assert time.monotonic() - started < 6 and _gits(tmp_path) == []


def test_a_hung_push_ends_at_its_bound_with_a_failed_result_and_no_git_left(hung, tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "GIT_PUSH_TIMEOUT_SECONDS", 2)
    repo = _repo_with_origin(tmp_path, hung.url)
    started = time.monotonic()
    result = gm.GitRepositoryManager(LOG).push_with_authentication(repo)
    took = time.monotonic() - started
    assert 1.9 < took < 6, took
    assert result["status"] == "failed" and result["message"].startswith("Failed to push changes: git push timed out")
    assert _gits(tmp_path) == []


def test_a_hung_push_is_cut_by_the_jobs_deadline(hung, tmp_path):
    repo = _repo_with_origin(tmp_path, hung.url)
    started = time.monotonic()
    result = gm.GitRepositoryManager(LOG, gm._GitGroups(deadline=time.monotonic() + 2)).push_with_authentication(repo)
    assert time.monotonic() - started < 6 and result["status"] == "failed" and _gits(tmp_path) == []


@pytest.mark.parametrize("step", ["pull", "push"])
def test_pull_and_push_use_the_one_host_rule_through_the_env(step, tmp_path, monkeypatch):
    """The credential env of _git_auth_env, only for the origin's own host; never in argv."""
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    calls = []

    def run_git(cmd, timeout, groups=None, env=None, text=False):
        calls.append((list(cmd), dict(env or {}), timeout))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(gm, "_run_git", run_git)
    for url, gets in (("https://github.com/o/r.git", True), ("https://github.com.evil.example/o/r.git", False)):
        repo = _repo_with_origin(tmp_path / url.split("/")[2], url)
        calls.clear()
        manager = gm.GitRepositoryManager(LOG)
        manager._update_repository(repo, url) if step == "pull" else manager.push_with_authentication(repo)
        assert calls and all((env.get(gm._ENV_PASS) == TOKEN) is gets for _, env, _ in calls)
        assert all(TOKEN not in " ".join(cmd) for cmd, _, _ in calls)
        assert all(t <= 540 for _, _, t in calls)


async def test_a_cancelled_hub_git_job_kills_its_git_and_ends_in_seconds(hung, tmp_path):
    """save_to_arch_hub runs its clone and push through _git_job: a cancel kills git, as the clone's."""
    repo = _repo_with_origin(tmp_path, hung.url)
    groups = gm._GitGroups()
    manager = gm.GitRepositoryManager(LOG, groups)
    task = asyncio.ensure_future(ia._git_job(groups, "git:pushing", manager.push_with_authentication, repo))
    await asyncio.sleep(1.5)
    assert _gits(tmp_path)  # git is running against the hung server
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 6 and _gits(tmp_path) == []


def test_a_failed_local_step_of_the_minimal_clone_keeps_gits_reason(tmp_path, monkeypatch):
    """The activity's minimal clone: a failing init/remote/config/checkout step says git's reason, not
    CalledProcessError's text (the command, no reason)."""
    bin_dir = tmp_path / "fb"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/sh\necho 'fatal: cannot mkdir: No space left on device' >&2\nexit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    text = _err(lambda: ia._minimal_clone_repository("https://git.example.invalid/o/r.git", str(tmp_path / "m"),
                                                     logger=LOG))
    assert text == "Minimal clone failed at git init: fatal: cannot mkdir: No space left on device"


async def test_the_hub_save_runs_its_git_in_one_bounded_killable_job(monkeypatch, tmp_path):
    """save_to_arch_hub gives its git manager groups with a deadline of HUB_GIT_JOB_TIMEOUT_SECONDS and
    runs both its clone and its push through _git_job."""
    from investigator.core.config import Config
    monkeypatch.setattr(Config, "ARCH_HUB_MODE", "git", raising=False)
    monkeypatch.setattr(Config, "ARCH_HUB_BASE_URL", "https://github.com/o", raising=False)
    seen = {}

    class FakeManager:
        def __init__(self, _logger, groups=None):
            seen["groups"] = groups

        def clone_or_update(self, _url, repo_dir):
            subprocess.run([REAL_GIT, "init", "-q", "-b", "main", repo_dir], check=True)
            return repo_dir

        def configure_git_user(self, repo_dir, name, email):
            subprocess.run([REAL_GIT, "-C", repo_dir, "config", "user.name", "t"], check=True)
            subprocess.run([REAL_GIT, "-C", repo_dir, "config", "user.email", "t@t"], check=True)
            return True

        def validate_github_token(self):
            return {"status": "no_token", "message": "no token"}

        def get_current_branch(self, _repo_dir):
            return "main"

        def push_with_authentication(self, _repo_dir, _branch):
            raise RuntimeError("stop here")
    monkeypatch.setattr(gm, "GitRepositoryManager", FakeManager)
    jobs = []
    real_job = ia._git_job

    async def job(groups, detail, fn, *args):
        jobs.append(detail)
        return await real_job(groups, detail, fn, *args)
    monkeypatch.setattr(ia, "_git_job", job)
    before = time.monotonic()
    with pytest.raises(Exception, match="stop here"):
        await ia.save_to_arch_hub([{"repo_name": "r", "arch_file_content": "x"}])
    deadline = seen["groups"].deadline
    assert before + ia.HUB_GIT_JOB_TIMEOUT_SECONDS <= deadline <= time.monotonic() + ia.HUB_GIT_JOB_TIMEOUT_SECONDS
    assert ia.HUB_GIT_JOB_TIMEOUT_SECONDS == 540 and jobs == ["git:cloning", "git:pushing"]


async def test_the_hub_git_job_heartbeats_while_git_runs():
    """The heartbeat is how Temporal delivers a cancel to a running activity."""
    from temporalio.testing import ActivityEnvironment
    beats = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *d: beats.append(d)
    await env.run(ia._git_job, gm._GitGroups(), "git:pushing", time.sleep, 2.5)
    assert len(beats) >= 2 and beats[0] == ("git:pushing",)


# --- blind helper findings (CORE-23 round 1) --------------------------------------------------

def _clone_lacking_commit(tmp_path, url):
    src, clone = tmp_path / "src", tmp_path / "clone"
    subprocess.run([REAL_GIT, "init", "-q", str(src)], check=True)
    subprocess.run([REAL_GIT, "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    subprocess.run([REAL_GIT, "clone", "-q", str(src), str(clone)], check=True)
    subprocess.run([REAL_GIT, "-C", str(clone), "remote", "set-url", "origin", url], check=True)
    return str(clone)


@pytest.mark.parametrize("origin", ["dropped", "closed_port", "killed"])
def test_a_pinned_fetch_that_got_no_gone_answer_is_retryable(origin, tmp_path, monkeypatch):
    """Only the server's own "not our ref" makes CommitGone: a dropped connection, a refused
    connection or a killed fetch is retryable."""
    if origin == "dropped":
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(4)

        def drop():
            while True:
                try:
                    sock.accept()[0].close()
                except OSError:
                    return
        threading.Thread(target=drop, daemon=True).start()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/o/r.git"
    else:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = f"git://127.0.0.1:{sock.getsockname()[1]}/r.git"  # bound, not listening: refused
    clone = _clone_lacking_commit(tmp_path, url)
    if origin == "killed":
        real = ia._run_git

        def kill_fetch(cmd, *a, **k):
            if "fetch" in cmd:
                return subprocess.CompletedProcess(cmd, -9, "", "")
            return real(cmd, *a, **k)
        monkeypatch.setattr(ia, "_run_git", kill_fetch)
    try:
        with pytest.raises(Exception) as e:
            ia._checkout_commit(url, clone, "a" * 40)
    finally:
        sock.close()
    assert type(e.value) is Exception
    assert str(e.value).startswith(f"{PREFIX}: the fetch of commit {'a' * 40} failed:")
    assert clone not in str(e.value)


def test_gits_text_names_the_clone_dir_not_its_path(tmp_path):
    bare = tmp_path / "b.git"
    subprocess.run([REAL_GIT, "init", "-q", "--bare", str(bare)], check=True)
    for name, call in (("first", lambda d: gm.GitRepositoryManager(LOG)._clone_repository(f"file://{bare}", d)),
                       ("act_shallow", lambda d: ia._shallow_clone_repository(f"file://{bare}", d, logger=LOG)),
                       ("act_minimal", lambda d: ia._minimal_clone_repository(f"file://{bare}", d, logger=LOG))):
        parent = tmp_path / name
        parent.mkdir()
        target = parent / "c"
        target.mkdir()
        target.chmod(0o555)
        real = gm.GitRepositoryManager._ensure_clean_directory
        try:
            gm.GitRepositoryManager._ensure_clean_directory = lambda self, d: None  # keep it read-only
            text = _err(lambda: call(str(target)))
        finally:
            gm.GitRepositoryManager._ensure_clean_directory = real
            target.chmod(0o755)
        assert "<clone dir>" in text and str(tmp_path) not in text, (name, text)


def test_a_failed_update_says_gits_reason_without_the_command_or_dir(refusing, tmp_path):
    import git
    repo = _repo_with_origin(tmp_path, refusing.url)
    with pytest.raises(git.exc.GitCommandError) as e:
        gm.GitRepositoryManager(LOG)._update_repository(repo, refusing.url)
    assert NO_CRED in str(e.value) and repo not in str(e.value) and str(tmp_path) not in str(e.value)


def test_a_rejected_push_keeps_gits_rejected_line(tmp_path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    bare, a, b = tmp_path / "b.git", tmp_path / "a", tmp_path / "bb"
    subprocess.run([REAL_GIT, "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    for d in (a, b):
        subprocess.run([REAL_GIT, "clone", "-q", str(bare), str(d)], check=True, capture_output=True)
        subprocess.run([REAL_GIT, "-C", str(d), "checkout", "-q", "-b", "main"], check=True)
        subprocess.run([REAL_GIT, "-C", str(d), "commit", "-q", "--allow-empty", "-m", d.name], check=True, env=env)
    subprocess.run([REAL_GIT, "-C", str(a), "push", "-q", "origin", "main"], check=True, capture_output=True)
    result = gm.GitRepositoryManager(LOG).push_with_authentication(str(b), "main")
    assert result["status"] == "failed" and "! [rejected]" in result["message"]
