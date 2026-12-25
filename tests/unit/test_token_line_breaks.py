"""A GitHub or GitLab token with a line break around it, as a secret made from a file has:
it works, and no log line, message or activity result shows it (AUD-CORE-26, AUD-CORE-23).

The HTTP libraries refuse a header value with a line break, and quote the value in their error.
No request leaves the machine.
"""

import http.client
import importlib.util
import io
import logging
import os
import subprocess
import sys
import urllib.request

import pytest
import requests
from temporalio.testing import ActivityEnvironment

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from activities import investigate_activities  # noqa: E402
from investigator.core.git_manager import GitRepositoryManager  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TOKEN = "FAKE-TOKEN-VALUE"
with_a_line_break = pytest.mark.parametrize("value", [f"{TOKEN}\n", f"{TOKEN}\r\n", f"\n{TOKEN}", f" {TOKEN} \n"])


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in ("GITHUB_TOKEN", "GITHUB_ADMIN_ORG_READ_TOKEN", "GITLAB_TOKEN", "GITLAB_HOST", "GIT_CONFIG_COUNT",
                 "CODECOMMIT_ENABLED", "BITBUCKET_ENABLED", "AZURE_DEVOPS_ENABLED"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def github(monkeypatch):
    """GitHub's API: the Authorization headers it got. requests checks each header first, as for a real call."""
    seen = []

    def send(adapter, request, **kwargs):
        seen.append(request.headers["Authorization"])
        response = requests.Response()
        response.status_code, response.request, response.url = 200, request, request.url
        response.raw = io.BytesIO(b'{"login": "me", "type": "User", "permissions": {"push": true}}')
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return seen


@with_a_line_break
def test_the_hub_checks_work_and_do_not_show_the_github_token(monkeypatch, github, value):
    monkeypatch.setenv("GITHUB_TOKEN", value)
    manager = GitRepositoryManager(logging.getLogger("test"))
    checks = [manager.validate_github_token(), manager.check_repository_permissions("https://github.com/o/hub")]
    assert TOKEN not in str(checks)
    assert [check["status"] for check in checks] == ["valid", "allowed"]
    assert github == [f"token {TOKEN}"] * 2


@with_a_line_break
@pytest.mark.parametrize("name, url", [("GITHUB_TOKEN", "https://github.com/o/r"),
                                       ("GITLAB_TOKEN", "https://gitlab.com/o/r")])
def test_git_gets_the_token_alone(monkeypatch, name, url, value):
    monkeypatch.setenv(name, value)
    env = GitRepositoryManager(logging.getLogger("test"))._git_auth_env(url)
    filled = subprocess.run(["git", "credential", "fill"], input=f"url={url}\n\n", text=True, capture_output=True,
                            env={**os.environ, **env, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull})
    assert f"password={TOKEN}\n" in filled.stdout


@with_a_line_break
async def test_the_gitlab_list_works_and_does_not_show_the_token(monkeypatch, tmp_path, caplog, value):
    seen = []

    def https_open(handler, request):
        # http.client checks the header, as for a real call, before anything is sent.
        class NoServer(http.client.HTTPSConnection):
            def endheaders(self, *args, **kwargs):
                seen.append(request.get_header("Private-token"))
                raise ConnectionRefusedError("no server in this test")

        return handler.do_open(NoServer, request)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    monkeypatch.setattr(investigate_activities, "__file__", str(tmp_path / "src" / "activities" / "x.py"))
    monkeypatch.setenv("REPOS_SOURCE", "file")
    monkeypatch.setenv("GITLAB_ENABLED", "true")
    monkeypatch.setenv("GITLAB_TOKEN", value)
    with caplog.at_level(logging.DEBUG):
        result = await ActivityEnvironment().run(investigate_activities.update_repos_list)
    assert TOKEN not in str(result) + caplog.text
    assert seen == [TOKEN]


@with_a_line_break
@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "GITHUB_ADMIN_ORG_READ_TOKEN"])
def test_the_github_list_script_reads_the_token_alone(monkeypatch, name, value):
    spec = importlib.util.spec_from_file_location("update_repos", os.path.join(ROOT, "scripts", "update_repos.py"))
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setenv(name, value)
    assert script.get_github_token() == TOKEN


@pytest.mark.parametrize("value", ["\n", "  ", ""])
def test_a_blank_token_is_no_token(monkeypatch, value):
    monkeypatch.setenv("GITHUB_TOKEN", value)
    monkeypatch.setenv("GITLAB_TOKEN", value)
    manager = GitRepositoryManager(logging.getLogger("test"))
    assert manager.validate_github_token()["status"] == "no_token"
    assert manager.list_gitlab_repositories()["error"] == "No token"
