"""Clone failure text says its prefix once and blames the right credential; table calls have
client-side timeouts (CORE-21). Fake secrets only."""

import logging
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager  # noqa: E402
from utils import dynamodb_client  # noqa: E402

PW = "hunter2-FAKE-pw"  # fake
TOKEN = "glpat-FAKE-token-0000"  # fake
PREFIX = "Failed to clone repository"


@pytest.fixture
def failing_git(tmp_path, monkeypatch):
    """`git` on PATH that fails a clone the way git does when the server refuses the credentials."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text("#!/bin/sh\n[ \"$1\" = version ] && echo 'git version 2.40.1' && exit 0\nprintf \"fatal: Authentication failed for 'https://git.corp/o/r.git/'\\n\" >&2\n"
                                 "exit 128\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITLAB_HOST", "git.corp")
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    (tmp_path / "clones").mkdir()
    monkeypatch.setattr(ia, "_clone_root", lambda: str(tmp_path / "clones"))
    return tmp_path


def _clone_error(tmp_path, url):
    manager = git_manager.GitRepositoryManager(logging.getLogger("t"))
    with pytest.raises(Exception) as e:
        manager._clone_repository(url, str(tmp_path / "c"))
    return str(e.value)


@pytest.mark.parametrize("url", [f"https://x-access-token:{PW}@git.corp/o/r.git",
                                 f"https://u%40corp:{PW}@git.corp:443/o/r.git",
                                 "https://u:@git.corp/o/r.git"])  # an empty password is sent as given too
def test_refused_url_credentials_are_named_not_the_provider_token(failing_git, url):
    """R9-5: git sends a password from the URL and asks no helper, so the GitLab token was not tried."""
    text = _clone_error(failing_git, url)

    assert text == (f"{PREFIX}: Authentication failed: the user and password in the repository URL were "
                    "refused. Check the URL's own credentials.")
    assert "GitLab" not in text and PW not in text and TOKEN not in text


@pytest.mark.parametrize("url, provider", [("https://git.corp/o/r.git", "GitLab"),
                                           ("https://oauth2@git.corp/o/r.git", "GitLab")])  # no password: helper asked
def test_without_a_url_password_the_provider_is_named_as_before(failing_git, url, provider):
    assert _clone_error(failing_git, url) == f"{PREFIX}: Authentication failed for {provider}. Check credentials."


def test_a_host_with_no_credential_says_so_and_names_no_provider(failing_git):
    """CORE-23 (R11-1): no provider's credential applies to this host: say that, with git's reason."""
    assert _clone_error(failing_git, "https://git.example.invalid/o/r.git") == (
        f"{PREFIX}: the server wants a credential and the worker has none for this host (no provider token "
        "or password in its environment applies to it) (git: fatal: Authentication failed for "
        "'https://git.corp/o/r.git/')")


async def test_the_activity_says_the_prefix_once_for_the_git_managers_errors(failing_git):
    """R9-1: the activity added its prefix to the git manager's, which already has it."""
    with pytest.raises(Exception) as e:
        await ia.clone_repository_activity(f"https://x-access-token:{PW}@git.corp/o/r.git", "r")

    assert str(e.value).count(PREFIX) == 1 and str(e.value).startswith(f"{PREFIX}: Authentication failed")
    assert PW not in str(e.value)


async def test_the_activity_still_adds_the_prefix_to_other_errors(failing_git, monkeypatch):
    def broken(self, url, target):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", broken)

    with pytest.raises(Exception) as e:
        await ia.clone_repository_activity("https://git.corp/o/r.git", "r")

    assert str(e.value) == f"{PREFIX}: connection reset"


# ---------- R2-S2: table and SSM calls have client-side timeouts ----------

@pytest.fixture
def aws_env(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKEFAKE", "AWS_SECRET_ACCESS_KEY": "fake-secret",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def test_the_table_client_has_bounded_timeouts_and_tries(aws_env):
    config = dynamodb_client.DynamoDBClient(table_name="t").dynamodb.meta.client.meta.config

    assert (config.connect_timeout, config.read_timeout) == (5, 15)
    assert config.retries == {"total_max_attempts": 2, "mode": "standard"}


def test_the_ssm_lookup_of_the_table_name_has_the_same_timeouts(aws_env, monkeypatch):
    monkeypatch.delenv("DYNAMODB_TABLE_NAME", raising=False)
    monkeypatch.delenv("DYNAMODB_TABLE", raising=False)
    made = []

    class NoParams:
        def get_parameter(self, **kw):
            raise RuntimeError("no SSM here")

    def client(service, **kwargs):
        made.append((service, kwargs.get("config")))
        return NoParams()
    monkeypatch.setattr(dynamodb_client.boto3, "client", client)

    dynamodb_client.DynamoDBClient()

    assert made == [("ssm", dynamodb_client.BOTO_CONFIG)]


@pytest.fixture
def fake_dynamodb(monkeypatch):
    """A local DynamoDB endpoint for Scan: answers after `delay` s, or never (`hang`)."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    state = {"delay": 0.0, "hang": False, "calls": 0}
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["calls"] += 1
            if state["hang"] or stop.wait(state["delay"]):
                stop.wait(300)
                return
            body = json.dumps({"Count": 1, "ScannedCount": 1, "Items": [
                {"repository_name": {"S": "mine"}, "analysis_timestamp": {"N": "0"},
                 "url": {"S": "https://github.com/o/mine"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-amz-json-1.0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("DYNAMODB_ENDPOINT", f"http://127.0.0.1:{server.server_address[1]}")
    yield state
    stop.set()
    server.shutdown()
    server.server_close()


async def test_a_page_that_answers_in_12_s_is_read(aws_env, fake_dynamodb, monkeypatch):
    """On main a 10-20 s page was read; a 10 s read timeout lost the cycle (no repos)."""
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")
    client = dynamodb_client.DynamoDBClient(table_name="t")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: client)
    fake_dynamodb["delay"] = 12

    started = time.monotonic()
    data = await ia.read_repos_config()
    took = time.monotonic() - started

    assert data == {"repositories": {"mine": {"url": "https://github.com/o/mine"}}}
    assert 12 <= took < ia.REPOS_READ_BUDGET_SECONDS
    print(f"12 s page read in {took:.1f} s")


def test_a_hung_endpoint_frees_the_thread_in_about_30_s(aws_env, fake_dynamodb):
    """2 tries of 15 s: well under the 2 min start-to-close of the short single-run steps."""
    fake_dynamodb["hang"] = True
    client = dynamodb_client.DynamoDBClient(table_name="t")

    started = time.monotonic()
    with pytest.raises(Exception) as e:
        client.list_registered_repos()
    took = time.monotonic() - started

    assert "timeout" in type(e.value).__name__.lower() or "timed out" in str(e.value).lower()
    assert fake_dynamodb["calls"] == 2
    assert 29 < took < 45
    print(f"hung endpoint: thread free after {took:.1f} s, {fake_dynamodb['calls']} calls")
