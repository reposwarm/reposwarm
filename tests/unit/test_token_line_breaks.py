"""A git token with a line break around it or a second line, as a secret made from a file may have:
it works, and no log line, message or activity result shows it (AUD-CORE-26, AUD-CORE-23, AUD-CORE-29).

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
from requests.auth import _basic_auth_str
from temporalio.testing import ActivityEnvironment

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from activities import investigate_activities  # noqa: E402
from investigator.core.git_manager import GitRepositoryManager  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TOKEN = "FAKE-TOKEN-VALUE"
OLD = "FAKE-OLD-TOKEN"
with_a_line_break = pytest.mark.parametrize("value", [
    f"{TOKEN}\n", f"{TOKEN}\r\n", f"\n{TOKEN}", f" {TOKEN} \n",
    f"{TOKEN}\n{OLD}", f"{TOKEN}\r\n{OLD}\r\n", f"{TOKEN}\n\n{OLD}\n", f"{TOKEN}\n {OLD}", f"{TOKEN}\nowner=me\n{OLD}",
    f"{OLD}\npassword={TOKEN}", f"username=me\r\npassword={TOKEN}\r\n"])  # git takes the `password=` line


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in ("GITHUB_TOKEN", "GITHUB_ADMIN_ORG_READ_TOKEN", "GITLAB_TOKEN", "GITLAB_HOST", "GIT_CONFIG_COUNT",
                 "CODECOMMIT_ENABLED", "BITBUCKET_ENABLED", "AZURE_DEVOPS_ENABLED", "BITBUCKET_HOST",
                 "BITBUCKET_WORKSPACE"):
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


@pytest.fixture
def list_server(monkeypatch, tmp_path):
    """The server of a GitLab, Bitbucket or Azure DevOps repo list: the headers it got. It never answers."""
    seen = []

    def https_open(handler, request):
        # http.client checks the headers, as for a real call, before anything is sent.
        class NoServer(http.client.HTTPSConnection):
            def endheaders(self, *args, **kwargs):
                seen.append(dict(request.header_items()))
                raise ConnectionRefusedError("no server in this test")

        return handler.do_open(NoServer, request)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    monkeypatch.setattr(investigate_activities, "__file__", str(tmp_path / "src" / "activities" / "x.py"))
    monkeypatch.setenv("REPOS_SOURCE", "file")
    return seen


@with_a_line_break
def test_the_hub_checks_work_and_do_not_show_the_github_token(monkeypatch, github, value):
    monkeypatch.setenv("GITHUB_TOKEN", value)
    manager = GitRepositoryManager(logging.getLogger("test"))
    checks = [manager.validate_github_token(), manager.check_repository_permissions("https://github.com/o/hub")]
    assert TOKEN not in str(checks) and OLD not in str(checks)
    assert [check["status"] for check in checks] == ["valid", "allowed"]
    assert github == [f"token {TOKEN}"] * 2


every_provider = pytest.mark.parametrize("name, url", [
    ("GITHUB_TOKEN", "https://github.com/o/r"),
    ("GITLAB_TOKEN", "https://gitlab.com/o/r"),
    ("BITBUCKET_APP_PASSWORD", "https://bitbucket.org/o/r"),
    ("AZURE_DEVOPS_PAT", "https://dev.azure.com/o/p/_git/r"),
    ("CODECOMMIT_PASSWORD", "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/r")])


@with_a_line_break
@every_provider
def test_git_gets_the_token_alone(monkeypatch, name, url, value):
    monkeypatch.setenv("BITBUCKET_USERNAME", "me")
    monkeypatch.setenv("CODECOMMIT_USERNAME", "me")
    monkeypatch.setenv(name, value)
    filled = git_credential_fill(url)
    assert f"password={TOKEN}\n" in filled.stdout
    assert OLD not in filled.stderr  # git warns about a line it cannot read, and shows it


@pytest.mark.parametrize("value", [f"{TOKEN}\nusername=deploy", f"{TOKEN}\r\nusername=deploy\r\n",
                                   f"protocol=https\nhost=h\nusername=deploy\npassword={TOKEN}\n"])
@every_provider
def test_a_user_name_in_the_secret_is_kept(monkeypatch, name, url, value):
    monkeypatch.setenv("BITBUCKET_USERNAME", "me")
    monkeypatch.setenv("CODECOMMIT_USERNAME", "me")
    monkeypatch.setenv(name, value)
    assert f"username=deploy\npassword={TOKEN}\n" in git_credential_fill(url).stdout


@every_provider
def test_an_empty_user_name_in_the_secret_does_not_stop_git(monkeypatch, name, url):
    monkeypatch.setenv("BITBUCKET_USERNAME", "me")
    monkeypatch.setenv("CODECOMMIT_USERNAME", "me")
    monkeypatch.setenv(name, f"{TOKEN}\nusername=")
    git_credential_fill(url)  # no login, so a public repo is cloned without one


def test_only_a_line_break_ends_a_line(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "a\x0bb\x0cc\x85d\u2028e")
    assert "password=a\x0bb\x0cc\x85d\u2028e\n" in git_credential_fill("https://gitlab.com/o/r").stdout


@every_provider
def test_a_token_in_a_repo_address_is_not_logged(monkeypatch, name, url):
    monkeypatch.setenv(name, TOKEN)
    manager = GitRepositoryManager(logging.getLogger("test"))
    assert TOKEN not in manager._sanitize_url_for_logging(f"{url}?private_token={TOKEN}")


@pytest.mark.parametrize("value", ["me\n", "me\r\nold", "me\npassword=old", "old\nusername=me"])
@pytest.mark.parametrize("name, url", [("BITBUCKET", "https://bitbucket.org/o/r"),
                                       ("CODECOMMIT", "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/r")])
def test_git_gets_the_user_name_alone(monkeypatch, name, url, value):
    monkeypatch.setenv(f"{name}_USERNAME", value)
    monkeypatch.setenv("BITBUCKET_APP_PASSWORD", TOKEN)
    monkeypatch.setenv("CODECOMMIT_PASSWORD", TOKEN)
    assert f"username=me\npassword={TOKEN}\n" in git_credential_fill(url).stdout


def git_credential_fill(url):
    """What git takes from the worker's credential helper for url."""
    env = GitRepositoryManager(logging.getLogger("test"))._git_auth_env(url)
    return subprocess.run(["git", "credential", "fill"], input=f"url={url}\n\n", text=True, capture_output=True,
                          env={**os.environ, **env, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull})


@with_a_line_break
@pytest.mark.parametrize("provider, name, header, sent", [
    ("GITLAB", "GITLAB_TOKEN", "Private-token", TOKEN),
    ("BITBUCKET", "BITBUCKET_APP_PASSWORD", "Authorization", _basic_auth_str("me", TOKEN)),
    ("AZURE_DEVOPS", "AZURE_DEVOPS_PAT", "Authorization", _basic_auth_str("", TOKEN))])
async def test_the_repo_list_works_and_does_not_show_the_token(monkeypatch, list_server, caplog,
                                                              provider, name, header, sent, value):
    monkeypatch.setenv(f"{provider}_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_USERNAME", "me")
    monkeypatch.setenv("AZURE_DEVOPS_ORG", "o")
    monkeypatch.setenv("AZURE_DEVOPS_PROJECT", "p")
    monkeypatch.setenv(name, value)
    with caplog.at_level(logging.DEBUG):
        result = await ActivityEnvironment().run(investigate_activities.update_repos_list)
    shown = str(result) + caplog.text
    assert TOKEN not in shown and OLD not in shown
    assert [headers[header] for headers in list_server] == [sent]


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
