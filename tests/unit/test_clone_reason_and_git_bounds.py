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


def test_git_reason_of_a_killed_git_that_only_named_its_clone_dir_names_the_signal():
    killed = "git was killed by signal 9 (an out-of-memory kill is signal 9)"
    assert gm.git_reason("Cloning into '/app/src/temp/r_1234'...\n", -9) == killed
    assert gm.git_reason("Cloning into bare repository 'x'...\n", -9) == killed
    # git's own reason still wins when it gave one before it was killed.
    assert gm.git_reason("Cloning into 'x'...\nfatal: early EOF\n", -9) == "fatal: early EOF"


def test_git_reason_of_a_killed_git_keeps_a_last_line_that_is_not_the_clone_dir_line():
    killed = "git was killed by signal 13 (an out-of-memory kill is signal 9)"
    ssh = "ssh: connect to host h port 22: Connection timed out"
    assert gm.git_reason(f"{ssh}\n", -13) == f"{killed}; {ssh}"
    assert gm.git_reason(f"Cloning into 'x'...\n{ssh}\n", -13) == f"{killed}; {ssh}"
    assert gm.git_reason("Cloning into 'x'...\nReceiving objects:  45% (450/1000)\n", -13) == \
        f"{killed}; Receiving objects:  45% (450/1000)"
    # Only git's own line is dropped, not any line that starts and ends like it.
    for said in ("Cloning into production failed: disk full...", "Cloning into 'x'... Authentication failed ..."):
        assert gm.git_reason(f"{said}\n", -13) == f"{killed}; {said}"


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


# --- which failures start the low-memory fallback clones (AUD-CORE-14) ---------------------------

INDEX_PACK_DIED = ["fatal: fetch-pack: invalid index-pack output",  # git 2.50, also after an out-of-memory kill
                   "error: index-pack died of signal 9\nfatal: index-pack failed",
                   # A v0/v1 http server and a pack under 100 objects: git unpacks with unpack-objects.
                   "error: unpack-objects died of signal 9\nfatal: unpack-objects failed",
                   # The same child in a --depth clone: git names it by its first argument.
                   "error: --shallow-file died of signal 9\nfatal: unpack-objects failed"]
PLAIN_FAILURES = [
    "fatal: repository 'https://h/o/r.git/' not found",
    "remote: Repository not found.\nfatal: Authentication failed for 'https://h/o/r.git/'",
    "fatal: unable to access 'https://h/o/r.git/': Could not resolve host: h",
    "fatal: '/no/such/repo' does not appear to be a git repository\nfatal: Could not read from remote repository.",
    # index-pack ended for a reason git gives: not a silent death.
    "error: RPC failed; curl 18 transfer closed\nfatal: early EOF\nfatal: fetch-pack: invalid index-pack output",
    "fatal: write error: No space left on device\nfatal: fetch-pack: invalid index-pack output",
    # unpack-objects ended for a reason git gives: not a silent death.
    "error: inflate returned -3\nfatal: unpack-objects failed",
    "fatal: early EOF\nfatal: unpack-objects failed",
    "fatal: unable to write loose object file: No space left on device\nfatal: unpack-objects failed",
]


@pytest.fixture
def failing_git(tmp_path, monkeypatch):
    """`git` on PATH that, for the clone kinds in FAILS (full, shallow), writes SAID and exits 128, else real git."""
    bin_dir = tmp_path / "failing-bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/bash\nkind=\nfor a in \"$@\"; do [ \"$a\" = clone ] && kind=full; done\n"
        "[ \"$kind\" = full ] && case \" $* \" in *' --depth '*) kind=shallow;; esac\n"
        "[ -n \"$kind\" ] && case \",$FAILS,\" in *\",$kind,\"*) "
        "printf '%s\\n' \"Cloning into 'x'...\" \"$SAID\" >&2; exit 128;; esac\n"
        f"exec {REAL_GIT} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def fail(kinds, said):
        monkeypatch.setenv("FAILS", kinds)
        monkeypatch.setenv("SAID", said)
    return fail


def _source_repo(tmp_path):
    src = tmp_path / "source"
    subprocess.run([REAL_GIT, "init", "-q", "-b", "main", str(src)], check=True)
    (src / "f.txt").write_text("x\n")
    subprocess.run([REAL_GIT, "-C", str(src), "add", "f.txt"], check=True)
    subprocess.run([REAL_GIT, "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"],
                   check=True)
    return f"file://{src}"


def _count_git(monkeypatch):
    """The git commands the manager runs from here on."""
    calls, real = [], gm._run_git

    def counting(cmd, *a, **k):
        calls.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(gm, "_run_git", counting)
    return calls


@pytest.mark.parametrize("said", INDEX_PACK_DIED)
@pytest.mark.parametrize("kinds", ["full", "full,shallow"])
def test_a_clone_whose_index_pack_died_is_tried_again_with_less_history(kinds, said, failing_git, tmp_path):
    failing_git(kinds, said)
    target = str(tmp_path / "clone")

    assert gm.GitRepositoryManager(LOG)._clone_repository(_source_repo(tmp_path), target) == target
    assert os.path.exists(os.path.join(target, "f.txt"))


def test_the_log_of_a_dead_shallow_clone_names_both_children_that_may_have_died(failing_git, tmp_path, caplog):
    failing_git("full,shallow", "error: unpack-objects died of signal 9\nfatal: unpack-objects failed")

    with caplog.at_level("ERROR", logger=LOG.name):
        gm.GitRepositoryManager(LOG)._clone_repository(_source_repo(tmp_path), str(tmp_path / "clone"))

    assert "Even shallow clone was killed or its index-pack or unpack-objects died" in caplog.text


@pytest.mark.parametrize("said", PLAIN_FAILURES)
def test_a_plain_clone_failure_is_not_tried_again(said, failing_git, tmp_path, monkeypatch):
    failing_git("full,shallow", said)
    calls = _count_git(monkeypatch)

    text = _err(lambda: gm.GitRepositoryManager(LOG)._clone_repository(_source_repo(tmp_path), str(tmp_path / "c")))

    assert len(calls) == 1
    assert text.startswith(f"{PREFIX}: ") and "hallow" not in text and "inimal" not in text


# --- "Killed" in a repo's name is not a kill (AUD-CORE-15) ---------------------------------------

def test_a_repo_named_killed_that_fails_once_is_cloned_once(tmp_path, monkeypatch):
    calls = _count_git(monkeypatch)
    url, target = f"file://{tmp_path}/none/KilledBuildsTracker", str(tmp_path / "KilledBuildsTracker_1a2b3c4d")

    text = _err(lambda: gm.GitRepositoryManager(LOG)._clone_repository(url, target))

    assert len(calls) == 1
    assert text.startswith(f"{PREFIX}: fatal: ") and "hallow" not in text and "inimal" not in text


@pytest.mark.parametrize("name", ["index-pack failed", "invalid index-pack output"])
def test_a_repo_named_like_gits_index_pack_text_that_fails_once_is_cloned_once(name, refusing, tmp_path, monkeypatch):
    """git quotes the URL in its one fatal line; the name in it is not git's own index-pack line."""
    calls = _count_git(monkeypatch)
    url = f"http://127.0.0.1:{refusing.port}/o/{name}-nope"

    text = _err(lambda: gm.GitRepositoryManager(LOG)._clone_repository(url, str(tmp_path / "c")))

    assert name in text and len(calls) == 1
    assert text.startswith(f"{PREFIX}: ") and "hallow" not in text and "inimal" not in text


def test_a_failed_shallow_clone_of_a_repo_named_killed_is_not_tried_again(tmp_path, oom_git, monkeypatch):
    oom_git("full")  # the full clone is killed, so the shallow clone runs and fails by itself
    calls = _count_git(monkeypatch)
    url, target = f"file://{tmp_path}/none/KilledBuildsTracker", str(tmp_path / "KilledBuildsTracker_1a2b3c4d")

    text = _err(lambda: gm.GitRepositoryManager(LOG)._clone_repository(url, target))

    assert len(calls) == 2
    assert text.startswith(f"{PREFIX} even with shallow clone: Shallow clone failed: fatal: ") and "inimal" not in text


@pytest.mark.parametrize("said", ["Killed", "remote: Killed", "bash: line 1: 4242 Killed    git-upload-pack 'o/r.git'",
                                  "bash: line 1: 77 Killed: 9   git-upload-pack 'o/r.git'",  # bash on macOS
                                  "remote: Killed."])
def test_the_word_killed_standing_alone_still_starts_the_fallback(said, failing_git, tmp_path):
    failing_git("full", said)
    target = str(tmp_path / "clone")

    assert gm.GitRepositoryManager(LOG)._clone_repository(_source_repo(tmp_path), target) == target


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

    def run_git(cmd, timeout, groups=None, env=None, text=False, url=None):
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
    runs its clone, git config, add, commit and push through _git_job."""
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
    assert ia.HUB_GIT_JOB_TIMEOUT_SECONDS == 540 and jobs == ["git:cloning", "git:configuring", "git:adding_files",
                                                         "git:committing", "git:pushing"]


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


# --- round 2: the one scrub (_safe_stderr) for server-echoed secret shapes (M1) -------------------

from utils import git_process as gp  # noqa: E402

TOK = "glpat-FAKE/p4+tok=="  # fake; has chars that %-encoding and base64 change
URLPW = "pw-FAKE+core23/x"  # fake


def _b64(b, urlsafe=False, pad=True):
    import base64
    out = (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(b).decode()
    return out if pad else out.rstrip("=")


def _shapes():
    from urllib.parse import quote
    t = TOK.encode()
    q = quote(TOK, safe="")
    return {
        "plain": TOK,
        "pct_upper": q,
        "pct_lower_hex": q.replace("%2F", "%2f").replace("%2B", "%2b").replace("%3D", "%3d"),
        "pct_partial": q.replace("%2F", "/"),
        "b64_oauth2": "Basic " + _b64(b"oauth2:" + t),
        "b64_x_access_token": "Basic " + _b64(b"x-access-token:" + t),
        "b64_env_user": "Basic " + _b64(b"bbuser-FAKE:" + t),
        "b64_bare": _b64(t),
        "b64_urlsafe_nopad": _b64(t, urlsafe=True, pad=False),
        "b64_offset1": _b64(b"Q" + t + b"zz"),
        "b64_offset2": _b64(b"QQ" + t + b"zz"),
        "ansi_split": TOK[:6] + "\x1b[31m" + TOK[6:],
        "nul_split": TOK[:6] + "\x00" + TOK[6:],
        "cr_split": TOK[:6] + "\r" + TOK[6:],
        "line_split": TOK[:6] + "\nremote: " + TOK[6:],
        "b64_line_split": (lambda e: e[:10] + "\nremote: " + e[10:])(_b64(b"oauth2:" + t)),
        "b64_urlsafe_in_header": _b64(b"oauth2:" + t, urlsafe=True),
        "pct_from_second_char": TOK[0] + "".join(f"%{b:02X}" for b in t[1:]),
    }


@pytest.mark.parametrize("shape", sorted(_shapes()))
def test_the_scrub_masks_every_echoed_shape_of_a_secret(shape):
    env = {"GITLAB_TOKEN": TOK, "BITBUCKET_USERNAME": "bbuser-FAKE"}
    out = gp._safe_stderr(f"remote: token {_shapes()[shape]} refused\nfatal: Authentication failed\n", env)
    flat = out.replace("\nremote: ", "").replace("\n", "")
    from urllib.parse import unquote
    bare = _b64(TOK.encode())[2:-4]
    for needle in (TOK, TOK[4:-4], "p4%2Btok", "p4%2btok", bare, bare.replace("+", "-").replace("/", "_")):
        assert needle not in flat, (shape, out)
    assert TOK[4:-4] not in unquote(flat), (shape, out)
    assert "***" in out and "fatal: Authentication failed" in out


@pytest.mark.parametrize("where", ["argv", "url"])
def test_the_scrub_masks_the_urls_own_password_bare_and_encoded(where):
    from urllib.parse import quote
    url = f"https://u-FAKE:{quote(URLPW, safe='')}@git.example.invalid/o/r.git"
    cmd = ["git", "clone", "--", url, "/x"] if where == "argv" else ["git", "fetch", "origin"]
    for echoed in (URLPW, quote(URLPW, safe=""), _b64(f"u-FAKE:{URLPW}".encode())):
        result = gp._safe_stderr(f"remote: bad password {echoed}\n", {}, cmd + ([url] if where == "url" else []))
        assert URLPW not in result and quote(URLPW, safe="") not in result and "***" in result, (echoed, result)


def test_run_git_masks_the_origin_password_it_is_given(tmp_path):
    script = tmp_path / "say.sh"
    script.write_text(f"#!/bin/sh\necho 'remote: pw {URLPW}' >&2\nexit 1\n")
    script.chmod(0o755)
    from urllib.parse import quote
    out = gp._run_git([str(script)], 10, text=True, url=f"https://u:{quote(URLPW, safe='')}@h.invalid/r.git").stderr
    assert URLPW not in out and "***" in out


@pytest.mark.parametrize("path", ["pinned_fetch", "manager_minimal", "activity_minimal_step"])
def test_the_three_paths_that_now_show_server_text_mask_echoed_shapes(path, tmp_path, monkeypatch):
    """This PR newly routes git's text onto these paths: each echoed shape stays masked there."""
    bin_dir = tmp_path / "fb"
    bin_dir.mkdir()
    said = tmp_path / "said.txt"  # git's stderr, written byte for byte (no printf escapes)
    said.write_bytes(("".join(f"remote: {v}\n" for v in [*_shapes().values(), URLPW]) + "fatal: refused\n").encode())
    (bin_dir / "git").write_text(
        "#!/bin/bash\nfor a in \"$@\"; do case \"$a\" in fetch|init) cat '" + str(said) + "' >&2; "
        "exit 128;; esac; done\n" + f"exec {REAL_GIT} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITLAB_TOKEN", TOK)
    monkeypatch.setenv("BITBUCKET_USERNAME", "bbuser-FAKE")
    from urllib.parse import quote
    url = f"https://u-FAKE:{quote(URLPW, safe='')}@git.example.invalid/o/r.git"  # its password echoed too
    if path == "pinned_fetch":
        clone = tmp_path / "c"
        subprocess.run([REAL_GIT, "init", "-q", str(clone)], check=True)
        call = lambda: ia._checkout_commit(url, str(clone), "a" * 40)  # noqa: E731
    elif path == "manager_minimal":
        call = lambda: gm.GitRepositoryManager(LOG)._minimal_clone_fallback(url, str(tmp_path / "m"))  # noqa: E731
    else:
        call = lambda: ia._minimal_clone_repository(url, str(tmp_path / "a"), logger=LOG)  # noqa: E731
    text = _err(call)
    flat = text.replace("; remote: ", "").replace(" ", "")
    assert "remote:" in text and TOK not in flat and TOK[4:-4] not in flat and "p4%2Btok" not in flat, text
    assert URLPW not in flat and URLPW[2:-2] not in flat, text


# --- round 2: the blind helper's finds ---------------------------------------------------------

HS = "ghp_FAKEfake1234567890abcdEFGH"


@pytest.mark.parametrize("said", [
    "%".join([""] + [f"{b:02X}" for b in HS.encode()])[:5] + "\n" + "%".join([""] + [f"{b:02X}" for b in HS.encode()])[5:],
    HS[:10] + "\x1b[38:5:1m" + HS[10:], HS[:10] + "\x1b[>4;2m" + HS[10:], HS[:10] + "\x1bPq#0\x1b\\" + HS[10:],
    HS[:10] + "\x1b(B" + HS[10:], HS[:10] + "\x1b#8" + HS[10:], HS[:10] + "\x85" + HS[10:], HS[:10] + "\u2028" + HS[10:],
], ids=["split_in_pct_escape", "csi_colon", "csi_private", "dcs", "charset", "esc_hash", "nel", "u2028"])
def test_the_helpers_split_shapes_are_masked(said):
    out = gp._safe_stderr(f"remote: {said}\n", {"GITHUB_TOKEN": HS})
    assert "FAKEfake" not in out and "***" in out, out


def test_an_8bit_csi_in_bytes_is_removed_before_masking():
    out = gp._safe_stderr(HS[:10].encode() + b"\x9b0m" + HS[10:].encode(), {"GITHUB_TOKEN": HS})
    assert b"FAKEfake" not in out and b"***" in out, out


def test_run_git_in_text_mode_masks_a_token_split_by_crs():
    out = gp._run_git(["sh", "-c", f"printf '{HS[:10]}\\r\\r{HS[10:]}' >&2"], 10,
                      env={**os.environ, "GITHUB_TOKEN": HS}, text=True).stderr
    assert "FAKEfake" not in out and "***" in out, out


def test_a_url_that_does_not_parse_still_has_its_password_masked():
    out = gp._safe_stderr("pw fakeurlpw12345\n", {}, ["git", "clone", "https://u:fakeurlpw12345@[h/x"])
    assert "fakeurlpw12345" not in out


@pytest.mark.parametrize("sep", ["\u2028", "\x85", "\r"])
def test_a_server_line_cannot_pose_as_gits_fatal_line(sep):
    said = f"remote: progress{sep}fatal: remote error: upload-pack: not our ref {C}\n"
    fetch = subprocess.CompletedProcess([], 128, "", gp._safe_stderr(said, {}))
    assert not ia._commit_gone(fetch, C)


def test_run_git_keeps_a_cr_from_making_a_fatal_line(tmp_path):
    result = gp._run_git(["sh", "-c", f"printf 'remote: x\\rfatal: remote error: upload-pack: not our ref {C}\\n' >&2; "
                          "exit 128"], 10, text=True)
    assert not ia._commit_gone(result, C), result.stderr


def test_a_push_error_hides_the_dir_also_when_git_cannot_start_and_with_a_user_name_in_it(tmp_path, monkeypatch):
    monkeypatch.setenv("BITBUCKET_USERNAME", "clones")
    gone = tmp_path / "clones" / "repo1" / "gone"
    result = gm.GitRepositoryManager(LOG).push_with_authentication(str(gone))
    assert result["status"] == "failed" and str(tmp_path) not in result["message"], result
    assert "<clone dir>" in result["message"], result


def test_commit_gone_splits_only_on_gits_own_line_breaks():
    for sep in ("\u2028", "\x85", "\r", "\x1c"):
        fetch = subprocess.CompletedProcess([], 128, "", f"remote: x{sep}fatal: remote error: upload-pack: not our ref {C}\n")
        assert not ia._commit_gone(fetch, C), repr(sep)


def test_clone_failure_hides_the_dir_when_a_user_name_is_part_of_its_path(tmp_path, monkeypatch):
    monkeypatch.setenv("BITBUCKET_USERNAME", "clones")
    d = str(tmp_path / "clones" / "repo1")
    text = gm.GitRepositoryManager(LOG).clone_failure(f"fatal: could not create work tree dir '{d}': Permission denied",
                                                      "https://git.example.invalid/o/r.git", 128, d)
    assert "<clone dir>" in text and str(tmp_path) not in text, text


# --- round 3: the scrub reads a tail window only (MF1), SF1, SF2 ----------------------------------

R3_ENV = {"GITLAB_TOKEN": TOK, "GITHUB_TOKEN": "ghp_FAKE" + "A" * 32, "BITBUCKET_APP_PASSWORD": "bbpass-FAKE-0000"}


def _window_start(text, env, cmd=None):
    _, reach, _ = gp._secret_patterns(env, cmd)
    drop = reach + 4
    return len(text) - (drop + gp.GIT_STDERR_KEEP_CHARS + 64), drop


def _forms():
    from urllib.parse import quote
    t = TOK.encode()
    pct = "".join(f"%{b:02X}" for b in t)
    return {"plain": TOK, "pct": pct, "pct_split": pct[:7] + "\nremote:    " + pct[7:],
            "b64_0": _b64(t), "b64_1": _b64(b"Q" + t), "b64_2": _b64(b"QQ" + t),
            "b64_safe": _b64(b"oauth2:" + t, urlsafe=True), "line_split": TOK[:6] + "\nremote:\t " + TOK[6:]}


@pytest.mark.parametrize("form", sorted(_forms()))
def test_a_secret_across_the_window_start_or_the_kept_start_never_shows(form):
    """Every encoded form placed at each offset across the window start and across the start of the
    kept text (window start + drop): the kept text holds no 6 chars of it in a row."""
    said = _forms()[form]
    tail = "fatal: the tail line\n" * 2000
    head = 10**6
    start, drop = _window_start("y" * head + said + tail, R3_ENV)
    for anchor in (0, drop):
        for shift in range(-len(said) - 3, 4):
            # `said` begins at window start + anchor + shift (the window is counted from the end)
            text = "y" * (start + anchor + shift) + said + tail
            out = gp._safe_stderr(text, R3_ENV)
            flat = out.replace("\nremote:    ", "").replace("\nremote:\t ", "")
            core = said.replace("\nremote:    ", "").replace("\nremote:\t ", "")
            for i in range(0, len(core) - 6):
                piece = core[i:i + 6]
                if piece.strip("Q=") and piece not in "fatal: the tail line":
                    assert piece not in flat, (form, anchor, shift, piece)


@pytest.mark.parametrize("family", ["remote: %        \n", "%\n", "%\n6", "g\n", "\x1b[", "progress",
                                    "token_minus_1"])
def test_the_scrub_costs_by_the_kept_size_not_by_the_input(family):
    """c83bef3 took 2-8 s on 30 MB of these with 3 secrets (scrub over all of it)."""
    unit = {"progress": "Receiving objects:  12% (1/9)\r", "token_minus_1": TOK[:-1] + "\n"}.get(family, family)
    text = (unit * (30_000_000 // len(unit) + 1))[:30_000_000] + "\nfatal: the real reason\n"
    started = time.monotonic()
    out = gp._safe_stderr(text, R3_ENV, ["git", "clone", f"https://u:{URLPW}@h/r"])
    took = time.monotonic() - started
    print(f"{family!r}: 30 MB in {took:.3f} s")
    assert took < 0.5 and len(out) < gp.GIT_STDERR_KEEP_CHARS + 100
    if family != "\x1b[":  # all of it is removed: the 1 MB window cleans to less than drop, nothing kept
        assert out.endswith("fatal: the real reason\n"), out[-200:]


def test_the_scrub_on_bad_bytes_costs_by_the_kept_size():
    data = b"\xff\x9b1" * 10_000_000 + b"\nfatal: the real reason\n"
    started = time.monotonic()
    out = gp._safe_stderr(data, R3_ENV)
    assert time.monotonic() - started < 0.5 and out.endswith(b"fatal: the real reason\n")


def test_the_window_grows_when_cleaning_shrinks_it():
    text = "fatal: the real reason\n" + "\x00" * 12000  # removed: the 1st window keeps under 4000 chars
    assert "fatal: the real reason" in gp._safe_stderr(text, R3_ENV)


def test_a_window_of_only_removed_chars_stays_bounded():
    text = "fatal: x\n" + "\x00" * 30_000_000
    started = time.monotonic()
    out = gp._safe_stderr(text, R3_ENV)
    assert time.monotonic() - started < 0.5 and len(out) < 100, out


@pytest.mark.parametrize("pad", [" ", "   ", "\t", " \t  ", " " * 40])
def test_a_token_split_over_indented_remote_lines_is_masked(pad):
    out = gp._safe_stderr(f"remote:{pad}{TOK[:9]}\nremote:{pad}{TOK[9:]}\n", {"GITLAB_TOKEN": TOK})
    assert TOK[:9] not in out and TOK[9:] not in out, out


def test_a_non_ascii_url_password_percent_encoded_is_masked():
    from urllib.parse import quote
    pw = "p\u00e4sswo\u0308rd-FAKE"
    url = f"https://u:{quote(pw, safe='')}@h.invalid/r.git"
    import re as _re
    for said in (quote(pw, safe=""), _re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), quote(pw, safe=""))):
        out = gp._safe_stderr(f"remote: {said}\n", {}, ["git", "clone", url])
        assert "***" in out and "rd-FAKE" not in out, out


def test_overlapping_secrets_and_a_secret_inside_anothers_base64_are_both_masked():
    a, b = "AAAAfake1111BBBB", "BBBBfake2222CCCC"
    out = gp._safe_stderr(f"x {a}fake2222CCCC y\n", {"GITHUB_TOKEN": a, "GITLAB_TOKEN": b})
    assert out == "x *** y\n", out
    b2 = "fakeSECRETvalue99"
    bb = _b64(b2.encode())
    out = gp._safe_stderr(f"x {bb} y\n", {"GITHUB_TOKEN": bb[2:12], "GITLAB_TOKEN": b2})
    assert bb[4:-4] not in out and bb[12:20] not in out, out


HT = "ghp_FAKEfakeFAKEfake0123456789abcdefABCD"
GC = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("said", ["\x1b" + HT, "\x1b[1" + HT, "\x9b" + HT, "\x1b(" + HT, "\x1b#" + HT,
                                  HT[:10] + "\x1b" + HT[10:]], ids=["esc", "csi", "c1_csi", "charset", "esc_hash", "esc_in"])
def test_an_escape_next_to_a_token_never_eats_part_of_it(said):
    out = gp._safe_stderr(f"remote: {said}\n", {"GITHUB_TOKEN": HT})
    assert "FAKEfake" not in out and "0123456789" not in out, out


def test_a_cut_remote_line_cannot_pose_as_gits_fatal_line():
    g = f"fatal: couldn't find remote ref {GC}\n"
    tail = "fatal: protocol error: bad pack header\n"
    said = "remote: " + g + "remote: " + "p" * (4000 - len(g) - len(tail) - 9) + "\n" + tail
    for text in (said, "remote: x\n" * 5000 + said):
        out = gp._safe_stderr(text.encode(), {"GITHUB_TOKEN": HT}).decode()
        assert not ia._commit_gone(subprocess.CompletedProcess([], 128, "", out), GC), out[:120]


def test_an_escape_string_never_swallows_a_sign_line():
    said = ("remote: hi\x1b]\nerror: RPC failed; HTTP 500 curl 22 The requested URL returned error: 500\n" + "\n" * 200
            + "\x07" + f"fatal: couldn't find remote ref {GC}\n")
    out = gp._safe_stderr(said, {"GITHUB_TOKEN": HT})
    assert "returned error: 500" in out and not ia._commit_gone(subprocess.CompletedProcess([], 128, "", out), GC)


def test_a_whole_first_kept_line_keeps_its_sign():
    line = "fatal: Authentication failed for 'https://x-access-token@github.com/o/r/'\n"
    out = gp._safe_stderr(("a" * 3000 + "\n" + line + "z" * (4000 - len(line))).encode(), {}).decode()
    assert "Authentication failed" in out, out[:120]


def test_a_secret_across_the_kept_start_when_cleaning_shrank_the_window():
    """The window grew to its cap and cleaned to just over `start`: a token across `start` is masked whole."""
    env = {"GITHUB_TOKEN": HT}
    _, reach, _ = gp._secret_patterns(env, None)
    start = reach + 4
    body = "y" * (start - 10) + HT + "z" * 80 + "\n"
    out = gp._safe_stderr("\x00" * 400_000 + body, env)
    assert "FAKEfake" not in out and HT[10:] not in out and out.rstrip().endswith("z" * 80), out[:200]


def test_a_token_across_the_raw_window_start_never_shows_when_the_window_is_at_its_cap():
    """The window grew to _WINDOW_MAX (it is mostly NULs, removed): its start splits a token. The part in
    the window is within `start` of it, so it is not kept."""
    env = {"GITHUB_TOKEN": HT}
    end = "\nfatal: end\n"
    window = HT[10:] + "\x00" * (gp._WINDOW_MAX - len(HT[10:]) - len(end)) + end
    out = gp._safe_stderr("y" * 1000 + HT[:10] + window, env)
    assert HT[14:20] not in out and HT[24:30] not in out, out[:200]  # nothing kept here (stated limit)


def test_a_token_split_by_an_esc_letter_and_a_csi_is_masked():
    for esc in ("\x1bF",):  # the F is the token's own (an 8-bit CSI + letter is a real CSI: under Not covered)
        out = gp._safe_stderr("fatal: x " + HT[:4] + esc + HT[5:12] + "\x1b[0m" + HT[12:] + "\n", {"GITHUB_TOKEN": HT})
        assert "0123456789" not in out and "FAKEfake" not in out, out


def test_a_match_across_start_never_lets_a_server_line_start_a_line():
    env = {"GITHUB_TOKEN": HT}
    _, reach, _ = gp._secret_patterns(env, None)
    size = reach + 8 + gp.GIT_STDERR_KEEP_CHARS + 64
    start = reach + 4
    seg = "remote: " + HT[:8] + "\n" + "remote: " + HT[8:]
    win = "y" * (start - 17 - 1) + "\n" + seg + f"fatal: not our ref {GC}\n" + ("remote: " + HT + "\n") * 16
    win += "remote: " + "z" * max(0, size - len(win) - 9) + "\n"
    out = gp._safe_stderr("remote: big\n" * 1000 + win, env)
    assert not ia._commit_gone(subprocess.CompletedProcess([], 128, "", out), GC), out[:150]


def test_a_wide_gapped_form_across_the_window_start_never_shows():
    """A %-encoded token with a 64-space `remote:` gap inside every escape: one match is longer than the
    kept text, so the window and the drop must cover reach, not only the ANSI bound."""
    gap = "\nremote:" + " " * 64
    said = gap.join("%" + gap + f"{b:02X}"[0] + gap + f"{b:02X}"[1] for b in HT.encode())
    env = {"GITHUB_TOKEN": HT}
    tail = "fatal: the tail line\n" * 300
    _, reach, _ = gp._secret_patterns(env, None)
    size = reach + 8 + gp.GIT_STDERR_KEEP_CHARS + 64
    for into in (10, len(said) // 3, len(said) // 2, len(said) - 2000):
        # `said` begins `len(said) - into` chars before the window start (the window is counted from the end)
        text = "y" * (10**6 - (len(said) - into)) + said + "y" * (size - into - len(tail)) + tail
        out = gp._safe_stderr(text, env).replace(gap, "")
        enc = "".join(f"%{b:02X}" for b in HT.encode())
        for i in range(0, len(enc) - 6, 3):
            assert enc[i:i + 6] not in out, (into, enc[i:i + 6])


# --- round 4: escapes removed whole on the matching texts; the zone a cut form can reach; SF-A ------

R4T = "ghp_FAKE0123456789abcdefghijklmnopqrstuv"
R4F = "fatal: unable to access 'https://h/o/r/': The requested URL returned error: 500\n"
_A4, _B4 = R4T[:20], R4T[20:]
R4_SHAPES = {
    "csi_256_params": _A4 + "\x1b[" + "1" * 256 + "m" + _B4, "csi_300_params": _A4 + "\x1b[" + "1;" * 150 + "m" + _B4,
    "csi_300_inter": _A4 + "\x1b[1" + " " * 300 + "m" + _B4, "csi_20_params": _A4 + "\x1b[" + "1" * 20 + "m" + _B4,
    "osc_300_bel": _A4 + "\x1b]" + "x" * 300 + "\x07" + _B4, "osc_200_bel": _A4 + "\x1b]" + "x" * 200 + "\x07" + _B4,
    "dcs_300_st": _A4 + "\x1bP" + "q" * 300 + "\x1b\\" + _B4, "nf_300": _A4 + "\x1b" + " " * 300 + "B" + _B4,
    "esc_Q": _A4 + "\x1bQ" + _B4, "esc_c": _A4 + "\x1bc" + _B4, "esc_7": _A4 + "\x1b7" + _B4, "esc_eq": _A4 + "\x1b=" + _B4,
    "esc_F_of_token": R4T.replace("F", "\x1bF", 1), "c1_csi_x": _A4 + "\x9bx" + _B4, "reset": _A4 + "\x1b[0m" + _B4,
    "inside_osc": "\x1b]0;" + R4T + "\x07", "inside_osc_300": "\x1b]0;" + "y" * 300 + R4T + "\x07",
    "esc_before": "\x1b" + R4T, "esc_F_and_reset": R4T[:4] + "\x1bF" + R4T[5:12] + "\x1b[0m" + R4T[12:],
}


@pytest.mark.parametrize("shape", sorted(R4_SHAPES))
@pytest.mark.parametrize("as_bytes", [False, True])
def test_every_escape_shape_inside_a_token_is_masked(shape, as_bytes):
    """The re-test's escape shapes (c83bef3 masked all; 7e776ef showed both halves of several)."""
    text = "remote: " + R4_SHAPES[shape] + "\n" + R4F
    out = gp._safe_stderr(text.encode("utf-8", "surrogateescape") if as_bytes else text, {"GITHUB_TOKEN": R4T})
    out = out.decode("utf-8", "surrogateescape") if as_bytes else out
    for half in (_A4, _B4):
        assert half[:12] not in out and half[-12:] not in out, (shape, out[:200])


def _r4_size(env):
    _, reach, _ = gp._secret_patterns(env, None)
    return reach + 8 + gp.GIT_STDERR_KEEP_CHARS + 64


def test_a_longest_gapped_form_across_the_window_start_never_shows():
    """The re-test's kill.py R1: a %-form with a 64-space `remote:` gap at every step (as long as a match
    can be) cut by the window start at many points, with NULs to set the kept size."""
    import re as _re
    env = {"GITHUB_TOKEN": R4T}
    size = _r4_size(env)
    gap = "\nremote:" + " " * 64
    form = gap.join("%" + gap + f"{b:02X}"[0] + gap + f"{b:02X}"[1] for b in R4T.encode())
    pct = "".join("%%%02X" % b for b in R4T.encode())
    norm = _re.compile(r"\nremote:[ \t]*|\n")
    fatal = R4F.encode()
    for cut_at in range(1, len(form), 211):
        for nul in range(0, 9000, 450):
            tail = form[cut_at:].encode()
            fill = size - len(tail) - len(fatal)
            if fill - nul < 1:
                continue
            data = b"x" * 3000 + form[:cut_at].encode() + tail + b"\0" * nul + b"z" * (fill - nul) + fatal
            out = norm.sub("", gp._safe_stderr(data, env).decode())
            assert not any(pct[-k:] in out for k in range(4, len(pct) + 1)), (cut_at, nul)


@pytest.mark.parametrize("extra_esc", [False, True])
def test_a_csi_cut_by_the_window_start_inside_a_gapped_form_never_shows(extra_esc):
    """The re-test's w12.py: a long CSI after the form's first `%`, cut by the window start; the window
    holds no other escape (or one more)."""
    import re as _re
    env = {"GITHUB_TOKEN": R4T}
    size = _r4_size(env)
    gap = "\nremote:" + " " * 64
    form = gap.join("%" + gap + f"{b:02X}"[0] + gap + f"{b:02X}"[1] for b in R4T.encode())
    csi = "\x1b[" + "0" * 256 + " " * 256 + "m"
    pct = "".join("%%%02X" % b for b in R4T.encode())
    norm = _re.compile(r"\nremote:[ \t]*|\n")
    for nul in range(0, 1200, 25):
        body = "[" + csi[2:] + form[1:]
        fill = size - len(body) - len(R4F)
        if fill - nul < 1:
            continue
        tail = body + "\0" * nul + ("\x1b[0m" + "z" * (fill - nul - 4) if extra_esc else "z" * (fill - nul)) + R4F
        data = ("remote: x\n" * 50 + "%" + "\x1b" + tail).encode()
        assert data[-size:].startswith(b"[0")
        out = norm.sub("", gp._safe_stderr(data, env).decode("utf-8", "surrogateescape"))
        assert not any(pct[-k:] in out for k in range(3, len(pct) + 1)), nul


@pytest.mark.parametrize("short_tail", [False, True])
def test_a_token_split_by_a_cut_osc_string_across_the_window_start_never_shows(short_tail):
    """`ESC]` before the window start, its body (longer than reach) across it, BEL, then the token's
    second half: the whole err removes the string and joins the halves; the window drops the zone
    up to the first escape starter. With a short tail, more than reach chars of the cut body lie in
    the window, so without that zone `start` would land in the body and keep the second half."""
    env = {"GITHUB_TOKEN": R4T}
    size = _r4_size(env)
    lines = (gp.GIT_STDERR_KEEP_CHARS - 20 - len(R4F) - len(_B4) - 2) // 10 if short_tail else 600
    tail = "\x07" + _B4 + "\n" + "remote: z\n" * lines + R4F
    body_in_window = size - len(tail)
    data = "remote: " + _A4 + "\x1b]" + "o" * 5000 + "o" * body_in_window + tail
    out = gp._safe_stderr(data, env)
    assert _B4[:12] not in out and _B4[-12:] not in out, out[:200]


@pytest.mark.parametrize("filler", ["\x00", "\x1b]" + "o" * 1000 + "\x07", "\x1b[31m\x1b[0m", "\x1b"])
def test_git_s_own_last_lines_survive_a_window_of_escape_or_control_text(filler):
    """SF-A: 300 KB of escape or control text before git's gone line: the line is kept, CommitGone holds."""
    gone = f"fatal: remote error: upload-pack: not our ref {GC}\n"
    pad = (filler * (300_000 // len(filler) + 1))[:300_000]
    out = gp._safe_stderr(("remote: x" + pad + "\n" + gone).encode(), {"GITHUB_TOKEN": R4T}).decode()
    assert gone.strip() in out and ia._commit_gone(subprocess.CompletedProcess([], 128, "", out), GC), out[-200:]


def test_the_window_grows_to_its_256_kb_cap_to_keep_the_full_kept_size():
    """Git's earlier lines, then 150 KB of NUL, then a few lines: the window grows past the NUL run
    to the earlier lines, so the full kept size is shown (a 32 KB cap would keep only the last lines)."""
    early = "".join(f"remote: early line {i:05d}\n" for i in range(400))
    out = gp._safe_stderr((early + "\x00" * 150_000 + "fatal: the last line\n").encode(), {"GITHUB_TOKEN": R4T}).decode()
    assert "fatal: the last line" in out and len(out) >= gp.GIT_STDERR_KEEP_CHARS, len(out)


def test_the_sf_a_rule_is_off_when_a_secret_holds_fatal():
    """A secret that holds `fatal` could run on into git's line: then the rule keeps nothing."""
    secret = "ab-fatal-FAKE-token-0099"
    gone = f"fatal: remote error: upload-pack: not our ref {GC}\n"
    out = gp._safe_stderr(("remote: x" + "\x00" * 300_000 + "\n" + gone).encode(), {"GITHUB_TOKEN": secret}).decode()
    assert "not our ref" not in out, out[-200:]


def test_the_url_safe_base64_of_a_secret_is_masked():
    secret = "tok>>>???FAKE>>>???"  # its base64 holds `+` and `/`, so the URL-safe form differs
    for k in range(3):
        safe = _b64(b"x" * k + secret.encode(), urlsafe=True, pad=False)
        assert "-" in safe and "_" in safe
        out = gp._safe_stderr(f"remote: {safe}\n", {"GITHUB_TOKEN": secret})
        assert safe[4:-4] not in out and "***" in out, (k, out)


def test_a_secret_read_with_a_trailing_newline_is_masked_without_it():
    out = gp._safe_stderr(f"remote: token {TOK} refused\n", {"GITLAB_TOKEN": TOK + "\n"})
    assert TOK not in out and out == "remote: token *** refused\n"


def test_the_scrub_on_big_adversarial_input_stays_fast():
    env = {"GITLAB_TOKEN": TOK, "GITHUB_TOKEN": "ghp_FAKE" + "A" * 32, "BITBUCKET_USERNAME": "bbuser-FAKE"}
    for text in ("%67%6c" * 800_000, (TOK[:-3] + "\n") * 250_000, "\nremote: " * 500_000, "\x1b[" * 2_000_000,
                 _b64(TOK.encode())[:-4] * 200_000):
        started = time.monotonic()
        gp._safe_stderr(text, env, ["git", "clone", f"https://u:{URLPW}@h/r"])
        assert time.monotonic() - started < 10  # measured 0.01-0.47 s each (4-5 MB) on the dev host


# --- round 2: CommitGone only from git's own fatal line naming the run's commit (M2) -------------

C = "a" * 40


@pytest.mark.parametrize("code, stderr, gone", [
    (128, f"remote: not our ref {C}\nfatal: Authentication failed for 'https://h/r.git/'\n", False),       # (a)
    (128, "remote: couldn't find remote ref\nfatal: unable to access 'https://h/r.git/': The requested URL "
          "returned error: 403\n", False),                                                                 # (b)
    (128, "remote: hint: no such remote ref\nfatal: the remote end hung up unexpectedly\n", False),         # (c)
    (128, f"fatal: remote error: upload-pack: not our ref {'b' * 40}\n", False),                            # (d)
    (0, "", False),                                                                                        # exit 0
    (128, f"remote: fatal: remote error: upload-pack: not our ref {C}\n", False),                          # remote: line
    (128, f"error: Server does not allow request for unadvertised object {C}\n", False),                   # S5
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: early EOF\n", False),                # network sign
    (128, f"fatal: remote error: upload-pack: not our ref {C}\n", True),
    (128, f"fatal: git upload-pack: not our ref {C}\nfatal: remote error: upload-pack: not our ref {C}\n", True),
    (128, f"fatal: couldn't find remote ref {C}\n", True),
    (128, f"fatal: remote error: upload-pack: not our ref {C.upper()}\n", True),                     # id case
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: the remote end hung up unexpectedly\n",
     True),                                                                                  # SF3: http v0
    (128, f"fatal: the remote end hung up unexpectedly\nfatal: remote error: upload-pack: not our ref {C}\n",
     False),                                                                                 # hung up before
    (128, "fatal: the remote end hung up unexpectedly\n", False),                                  # hung up alone
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nremote: fatal: the remote end hung up unexpectedly\n",
     False),                                                                                 # a remote: copy
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: the remote end hung up unexpectedly\n"
          "fatal: unable to access 'https://h/r.git/': Could not resolve host: h\n", False),        # + DNS
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: the remote end hung up unexpectedly\n"
          "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\n", False),  # + HTTP error
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: the remote end hung up unexpectedly\n"
          "fatal: Authentication failed for 'https://h/r.git/'\n", False),                         # + credential
    (128, f"fatal: remote error: upload-pack: not our ref {C}\nfatal: the remote end hung up unexpectedly\n"
          "error: connection reset by peer\n", False),                                            # + reset
])
def test_commit_gone_only_from_gits_fatal_line_naming_the_runs_commit(code, stderr, gone, tmp_path, monkeypatch):
    from temporalio.exceptions import ApplicationError
    clone = _clone_lacking_commit(tmp_path, "https://git.example.invalid/o/r.git")
    real = ia._run_git

    def fake_fetch(cmd, *a, **k):
        if "fetch" in cmd:
            return subprocess.CompletedProcess(cmd, code, "", stderr)
        return real(cmd, *a, **k)
    monkeypatch.setattr(ia, "_run_git", fake_fetch)
    with pytest.raises(Exception) as e:
        ia._checkout_commit("https://git.example.invalid/o/r.git", clone, C)
    if gone:
        assert isinstance(e.value, ApplicationError) and e.value.type == ia.COMMIT_GONE
    else:
        assert type(e.value) is Exception and str(e.value).startswith(f"{PREFIX}: the fetch of commit {C} failed")


# --- round 2: S1-S3 --------------------------------------------------------------------------------

def test_non_utf8_git_output_never_raises(tmp_path):
    script = tmp_path / "latin1.sh"
    script.write_text("#!/bin/sh\nprintf 'remote: caf\\351\\n' >&2\nprintf 'ok \\377\\n'\nexit 0\n")
    script.chmod(0o755)
    result = gp._run_git([str(script)], 10, text=True)
    assert result.returncode == 0 and "caf\ufffd" in result.stderr and "\ufffd" in result.stdout


def test_an_update_whose_server_prints_latin1_still_succeeds(tmp_path, monkeypatch):
    repo = _repo_with_origin(tmp_path, "https://git.example.invalid/o/r.git")
    bin_dir = tmp_path / "fb"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/bash\ncase \" $* \" in *' fetch -v -- origin '*|*' pull -v -- origin '*) "
                                 "printf 'remote: caf\\351\\n' >&2; exit 0;; esac\n" + f"exec {REAL_GIT} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    assert gm.GitRepositoryManager(LOG)._update_repository(repo, "https://git.example.invalid/o/r.git") == repo


def _fake_git_says(tmp_path, monkeypatch, line):
    bin_dir = tmp_path / "fs"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "git").write_text(f"#!/bin/sh\nprintf '%s\\n' \"{line}\" >&2\nexit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_a_provider_user_name_in_gits_text_is_masked(tmp_path, monkeypatch):
    monkeypatch.setenv("BITBUCKET_USERNAME", "bb-user-FAKE")
    monkeypatch.setenv("BITBUCKET_APP_PASSWORD", "bb-pass-FAKE")
    _fake_git_says(tmp_path, monkeypatch, "fatal: user bb-user-FAKE is not allowed")
    text = _err(lambda: ia._shallow_clone_repository("https://bitbucket.org/o/r.git", str(tmp_path / "s"), logger=LOG))
    assert "bb-user-FAKE" not in text and text == "Shallow clone failed: fatal: user *** is not allowed"


def test_a_credential_applies_but_git_still_asks_for_a_user_name(tmp_path, monkeypatch):
    """e.g. a redirect to another host, where the helper (scoped to the origin) is not asked: the text is
    git's own line, without the no-credential sentence and without a provider."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_FAKE-core23")
    line = "fatal: could not read Username for 'https://other.example.invalid': terminal prompts disabled"
    _fake_git_says(tmp_path, monkeypatch, line)
    text = _err(lambda: ia._shallow_clone_repository("https://github.com/o/r.git", str(tmp_path / "s"), logger=LOG))
    assert text == f"Shallow clone failed: {line}"


@pytest.mark.parametrize("origin, passed, gets", [("https://github.com/o/r.git", "https://evil.example/o/r.git", True),
                                                  ("https://evil.example/o/r.git", "https://github.com/o/r.git", False)])
def test_pull_takes_the_credential_from_the_origin_not_the_passed_url(origin, passed, gets, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    envs = []

    def run_git(cmd, timeout, groups=None, env=None, text=False, url=None):
        envs.append(dict(env or {}))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(gm, "_run_git", run_git)
    gm.GitRepositoryManager(LOG)._update_repository(_repo_with_origin(tmp_path, origin), passed)
    assert envs and all((e.get(gm._ENV_PASS) == TOKEN) is gets for e in envs)


def test_a_push_error_names_the_clone_dir_not_its_path(tmp_path, monkeypatch):
    repo = _repo_with_origin(tmp_path, "https://git.example.invalid/o/r.git")

    def run_git(cmd, timeout, groups=None, env=None, text=False, url=None):
        return subprocess.CompletedProcess(cmd, 1, "", f"error: unable to write {repo}/.git/refs/x\n")
    monkeypatch.setattr(gm, "_run_git", run_git)
    result = gm.GitRepositoryManager(LOG).push_with_authentication(repo)
    assert result["message"] == "Failed to push changes: error: unable to write <clone dir>/.git/refs/x"
