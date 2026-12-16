"""Clone failure text says its prefix once and blames the right credential; table calls have
client-side timeouts (CORE-21). Fake secrets only."""

import logging
import os
import socket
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
                                           ("https://oauth2@git.corp/o/r.git", "GitLab"),  # no password: helper asked
                                           ("https://git.example.invalid/o/r.git", "unknown")])
def test_without_a_url_password_the_provider_is_named_as_before(failing_git, url, provider):
    assert _clone_error(failing_git, url) == f"{PREFIX}: Authentication failed for {provider}. Check credentials."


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


def test_the_table_client_has_timeouts_well_under_the_daily_reads_bound(aws_env):
    config = dynamodb_client.DynamoDBClient(table_name="t").dynamodb.meta.client.meta.config

    assert (config.connect_timeout, config.read_timeout) == (5, 10)
    assert config.connect_timeout + config.read_timeout < ia.REPOS_READ_BUDGET_SECONDS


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
def silent_endpoint():
    """A TCP server that takes connections and never answers (a hung DynamoDB endpoint)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    held, stop = [], threading.Event()

    def accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(server.accept()[0])
            except OSError:
                pass
    t = threading.Thread(target=accept, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    stop.set()
    t.join()
    for c in held:
        c.close()
    server.close()


def test_a_hung_endpoint_ends_the_scan_by_the_read_timeout(aws_env, monkeypatch, silent_endpoint):
    """The thread of an overrun read ends by the client's own timeout, not botocore's 60 s default."""
    monkeypatch.setenv("DYNAMODB_ENDPOINT", silent_endpoint)
    monkeypatch.setattr(dynamodb_client, "BOTO_CONFIG",
                        dynamodb_client.BOTO_CONFIG.merge(dynamodb_client.BotoConfig(
                            read_timeout=0.5, retries={"max_attempts": 1, "mode": "standard"})))
    client = dynamodb_client.DynamoDBClient(table_name="t")

    started = time.monotonic()
    with pytest.raises(Exception) as e:
        client.list_registered_repos()

    assert "timeout" in type(e.value).__name__.lower() or "timed out" in str(e.value).lower()
    assert time.monotonic() - started < 5
