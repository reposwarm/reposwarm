"""The clone activity's OOM fallbacks (shallow, minimal) and the git manager's fallbacks hand a
credential only as git_manager's one host rule decides, and only through the child's environment.

The token must never be in argv (visible in the process list), in .git/config, in a raised error
or in a log line, and a URL whose host is not exactly the provider's gets no credential at all.
"""

import logging
import os
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager as gm  # noqa: E402

TOKEN = "gh-FAKE-core22-token"
SECRET_ENV = ("GITHUB_TOKEN", "GITLAB_TOKEN", "BITBUCKET_USERNAME", "BITBUCKET_APP_PASSWORD",
              "AZURE_DEVOPS_PAT", "CODECOMMIT_USERNAME", "CODECOMMIT_PASSWORD", "GITLAB_HOST",
              "BITBUCKET_HOST", "GIT_CONFIG_COUNT")

NO_CREDENTIAL = [
    "https://evil.example/github.com/x",
    "https://github.com.evil.example/x",
    "https://github.com@evil.example/x",
    "https://evil.example/x?github.com",
    "https://evil.example/x#github.com",
    "https://notgithub.com/x",
    "http://github.com/x",
    "https://[::1]/github.com/x",
    "https://github.com\t.evil.example/x",
    "https://git\thub.com/x",
    "https://github.com\n/x",
    "https://github%2ecom/x",
    "https://github。com/x",
    "https://githuб.com/x",
    "https://www.github.com/x",
]
WITH_CREDENTIAL = {
    "https://github.com/o/r.git": "credential.https://github.com.helper",
    "https://GitHub.COM/o/r.git": "credential.https://github.com.helper",
    "https://github.com./o/r.git": "credential.https://github.com..helper",
    "https://github.com:8443/o/r.git": "credential.https://github.com:8443.helper",
}


@pytest.fixture(autouse=True)
def only_a_github_token(monkeypatch):
    for name in SECRET_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)


def _record(monkeypatch, fail_fetch=False):
    calls = []

    def run_git(cmd, timeout, groups=None, env=None, text=False, url=None):
        calls.append(SimpleNamespace(cmd=list(cmd), env=dict(env or {}), groups=groups, timeout=timeout))
        code = 128 if fail_fetch and ("clone" in cmd or "fetch" in cmd) else 0
        return subprocess.CompletedProcess(cmd, code, "", "fatal: nope" if code else "")
    monkeypatch.setattr(ia, "_run_git", run_git)
    monkeypatch.setattr(gm, "_run_git", run_git)
    return calls


def _activity_paths(tmp_path):
    log = logging.getLogger("t")
    groups = ia._GitGroups()
    return groups, {
        "activity_shallow": lambda u: ia._shallow_clone_repository(u, str(tmp_path / "s"), logger=log, groups=groups),
        "activity_minimal": lambda u: ia._minimal_clone_repository(u, str(tmp_path / "m"), logger=log, groups=groups),
        "manager_shallow": lambda u: gm.GitRepositoryManager(log, groups)._shallow_clone_fallback(u, str(tmp_path / "gs")),
        "manager_minimal": lambda u: gm.GitRepositoryManager(log, groups)._minimal_clone_fallback(u, str(tmp_path / "gm")),
    }


def _network_calls(calls):
    return [c for c in calls if {"clone", "fetch", "checkout"} & set(c.cmd)]


PATHS = ["activity_shallow", "activity_minimal", "manager_shallow", "manager_minimal"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("url", NO_CREDENTIAL)
def test_no_credential_for_a_url_that_is_not_github_itself(monkeypatch, tmp_path, path, url):
    calls = _record(monkeypatch)
    _, paths = _activity_paths(tmp_path)
    paths[path](url)
    assert calls
    for c in calls:
        assert not any(TOKEN in a for a in c.cmd)
        assert "REPOSWARM_GIT_PASSWORD" not in c.env
        assert not any(k.startswith("GIT_CONFIG_KEY_") for k in c.env)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("url,helper_key", WITH_CREDENTIAL.items())
def test_github_gets_the_token_through_the_scoped_helper_only(monkeypatch, tmp_path, path, url, helper_key):
    calls = _record(monkeypatch)
    _, paths = _activity_paths(tmp_path)
    paths[path](url)
    net = _network_calls(calls)
    assert net
    for c in calls:
        assert not any(TOKEN in a for a in c.cmd)  # never in argv (the process list)
    for c in net:  # clone, and for minimal both the fetch and the checkout (blob:none fetches then)
        assert c.env.get("REPOSWARM_GIT_PASSWORD") == TOKEN
        keys = {v for k, v in c.env.items() if k.startswith("GIT_CONFIG_KEY_")}
        assert keys == {helper_key}
    if "minimal" in path:
        assert [c for c in net if "checkout" in c.cmd]


@pytest.mark.parametrize("path", PATHS)
def test_the_url_follows_a_double_dash(monkeypatch, tmp_path, path):
    calls = _record(monkeypatch)
    _, paths = _activity_paths(tmp_path)
    paths[path]("https://github.com/o/r.git")
    sites = [c.cmd for c in calls if "https://github.com/o/r.git" in c.cmd]
    assert sites
    for cmd in sites:
        assert "--" in cmd and cmd.index("--") < cmd.index("https://github.com/o/r.git")


@pytest.mark.parametrize("path", PATHS)
def test_fallbacks_run_killable_in_the_jobs_groups(monkeypatch, tmp_path, path):
    calls = _record(monkeypatch)
    groups, paths = _activity_paths(tmp_path)
    paths[path]("https://github.com/o/r.git")
    assert calls and all(c.groups is groups for c in calls)


def test_activity_minimal_remote_is_the_plain_url(monkeypatch, tmp_path):
    calls = _record(monkeypatch)
    _, paths = _activity_paths(tmp_path)
    paths["activity_minimal"]("https://github.com/o/r.git")
    remote = [c.cmd for c in calls if "remote" in c.cmd]
    assert remote and remote[0][-1] == "https://github.com/o/r.git"


def test_checkout_commit_fetch_uses_the_same_rule(monkeypatch, tmp_path):
    calls = []

    def run_git(cmd, timeout, groups=None, env=None, text=False, url=None):
        calls.append(SimpleNamespace(cmd=list(cmd), env=dict(env or {})))
        # A checkout fails until a fetch ran just before it, so each call fetches.
        fetched = len(calls) > 1 and "fetch" in calls[-2].cmd
        return subprocess.CompletedProcess(cmd, 1 if "checkout" in cmd and not fetched else 0, "", "")
    monkeypatch.setattr(ia, "_run_git", run_git)
    ia._checkout_commit("https://github.com.evil.example/o/r.git", str(tmp_path), "a" * 40)
    ia._checkout_commit("https://github.com/o/r.git", str(tmp_path), "b" * 40)
    fetches = [c for c in calls if "fetch" in c.cmd]
    assert "REPOSWARM_GIT_PASSWORD" not in fetches[0].env
    assert len(fetches) == 2 and fetches[1].env.get("REPOSWARM_GIT_PASSWORD") == TOKEN
    # A checkout in a partial clone fetches the blobs it lacks: it needs the same env.
    checkouts = [c for c in calls if "checkout" in c.cmd]
    assert len(checkouts) == 4
    assert all("REPOSWARM_GIT_PASSWORD" not in c.env for c in checkouts[:2])
    assert all(c.env.get("REPOSWARM_GIT_PASSWORD") == TOKEN for c in checkouts[2:])


# ---- with a real (fake) git binary: what git prints never carries the token ----

FAKE_GIT = """#!/bin/sh
echo "fatal: could not read from https://x-access-token:$REPOSWARM_GIT_PASSWORD@github.com/o/r.git" >&2
echo "remote: token $GITHUB_TOKEN refused" >&2
case " $* " in *" clone "*|*" fetch "*) exit 128;; esac
exit 0
"""


@pytest.fixture
def fake_git_on_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = bin_dir / "git"
    git.write_text(FAKE_GIT)
    git.chmod(git.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("path", ["activity_shallow", "activity_minimal"])
def test_failure_text_and_logs_hold_no_token(fake_git_on_path, tmp_path, caplog, path):
    caplog.set_level(logging.DEBUG)
    _, paths = _activity_paths(tmp_path)
    with pytest.raises(Exception) as error:
        paths[path]("https://github.com/o/r.git")
    assert "failed" in str(error.value)
    assert TOKEN not in str(error.value)
    assert not [r for r in caplog.records if TOKEN in r.getMessage()]


def test_activity_minimal_writes_no_token_to_git_config(tmp_path, monkeypatch):
    """Real git: the remote URL the minimal clone stores is the plain URL. Every request goes to
    a proxy on 127.0.0.1:9, where nothing listens, so nothing leaves the host."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.proxy")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    target = tmp_path / "m"
    with pytest.raises(Exception, match="Minimal fetch failed"):
        ia._minimal_clone_repository("https://github.com/o/r.git", str(target), logger=logging.getLogger("t"))
    config = (target / ".git" / "config").read_text()
    assert "url = https://github.com/o/r.git" in config and TOKEN not in config


# ---- real git: a partial (minimal) clone, then a pin to an older commit, auth required ----

class _AuthGitServer:
    """Smart HTTP on 127.0.0.1 through git http-backend; every request needs x-access-token:TOKEN."""

    def __init__(self, root):
        import base64
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.root, self.refuse, self.requests = str(root), False, []
        want = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.serve("GET")

            def do_POST(self):
                self.serve("POST")

            def serve(self, method):
                path, _, query = self.path.partition("?")
                ok = self.headers.get("Authorization") == want and not server.refuse
                server.requests.append((method, path, ok))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else b""
                if not ok:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="t"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": server.root, "GIT_HTTP_EXPORT_ALL": "1",
                       "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": method,
                       "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                       "GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
                out = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout
                head, _, payload = out.partition(b"\r\n\r\n")
                status, headers = 200, []
                for line in head.decode().split("\r\n"):
                    name, _, value = line.partition(": ")
                    if name.lower() == "status":
                        status = int(value.split()[0])
                    elif name:
                        headers.append((name, value))
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def private_repo(tmp_path, monkeypatch):
    """A private repo with two commits on a local auth server, and _git_env_for giving its helper.

    The one rule gives credentials to https hosts only; this server is plain http on loopback, so
    the env is built the same way (gm._HELPER, scoped to the server's origin) by hand.
    """
    def git(*args, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    (work / "README.md").write_text("one\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "one", cwd=work)
    old = git("rev-parse", "HEAD", cwd=work)
    (work / "README.md").write_text("two\n")
    git("commit", "-qam", "two", cwd=work)
    srv = tmp_path / "srv"
    srv.mkdir()
    git("clone", "-q", "--bare", str(work), str(srv / "r.git"), cwd=tmp_path)
    git("config", "uploadpack.allowFilter", "true", cwd=srv / "r.git")
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=srv / "r.git")
    server = _AuthGitServer(srv)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    key = f"credential.{server.origin}.helper"
    auth = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": key, "GIT_CONFIG_VALUE_1": gm._HELPER,
            gm._ENV_USER: "x-access-token", gm._ENV_PASS: TOKEN}
    monkeypatch.setattr(ia, "_git_env_for", lambda url: {**os.environ, **auth})
    yield SimpleNamespace(url=f"{server.origin}/r.git", old=old, server=server)
    server.close()


def test_pin_to_an_older_commit_after_a_minimal_clone_of_a_private_repo(private_repo, tmp_path):
    target = tmp_path / "m"
    ia._minimal_clone_repository(private_repo.url, str(target), logger=logging.getLogger("t"))
    assert (target / "README.md").read_text() == "two\n"
    assert subprocess.run(["git", "-C", str(target), "config", "remote.origin.partialclonefilter"],
                          capture_output=True, text=True).stdout.strip() == "blob:none"
    ia._checkout_commit(private_repo.url, str(target), private_repo.old)
    assert (target / "README.md").read_text() == "one\n"


def test_a_refused_lazy_fetch_at_checkout_is_not_reported_as_commit_gone(private_repo, tmp_path):
    """The commit is here (fetched, without its blobs), then the server refuses the checkout's blob
    fetch: a retryable error that names the checkout, not CommitGone."""
    target = tmp_path / "m"
    ia._minimal_clone_repository(private_repo.url, str(target), logger=logging.getLogger("t"))
    subprocess.run(["git", "-C", str(target), "fetch", "-q", "--depth", "1", "origin", private_repo.old], check=True,
                   env=ia._git_env_for(private_repo.url), capture_output=True)
    private_repo.server.refuse = True
    with pytest.raises(Exception) as error:
        ia._checkout_commit(private_repo.url, str(target), private_repo.old)
    assert type(error.value) is Exception
    assert str(error.value).startswith(f"Checkout of commit {private_repo.old} failed:")
    assert TOKEN not in str(error.value)


def test_a_commit_that_is_not_there_is_still_commit_gone(private_repo, tmp_path):
    from temporalio.exceptions import ApplicationError
    target = tmp_path / "m"
    ia._minimal_clone_repository(private_repo.url, str(target), logger=logging.getLogger("t"))
    with pytest.raises(ApplicationError) as error:
        ia._checkout_commit(private_repo.url, str(target), "d" * 40)
    assert error.value.type == ia.COMMIT_GONE


# ---- real git: what the Azure DevOps credential gives git (git credential fill, no network) ----

def test_git_takes_the_azure_devops_credential(monkeypatch, tmp_path):
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "az-FAKE-core22")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    url = "https://dev.azure.com/o/p/_git/r"
    env = {**os.environ, **gm.GitRepositoryManager(logging.getLogger("t"))._git_auth_env(url)}
    out = subprocess.run(["git", "credential", "fill"], input=f"url={url}\n\n", env=env, capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    fields = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    assert fields["host"] == "dev.azure.com" and fields["username"] and fields["password"] == "az-FAKE-core22"
