"""The repo list of a self-hosted GitLab or Bitbucket: its token goes to that server only (AUD-CORE-20).

OpenerDirector.open, which urlopen also uses, is replaced in every test: no request leaves the machine.
"""

import io
import json
import os
import sys
import urllib.request
import urllib.response
from email.message import Message
from unittest.mock import Mock

import pytest

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from investigator.core.git_manager import GitRepositoryManager  # noqa: E402

GITLAB_PROJECT = {"path_with_namespace": "g/r", "http_url_to_repo": "https://git.corp.example/g/r.git"}


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    for name in ("GITLAB_HOST", "BITBUCKET_HOST", "BITBUCKET_WORKSPACE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITLAB_TOKEN", "FAKE")
    monkeypatch.setenv("BITBUCKET_USERNAME", "user")
    monkeypatch.setenv("BITBUCKET_APP_PASSWORD", "FAKE")


@pytest.fixture
def requests(monkeypatch):
    """The requests made. The first gets one GitLab project (which Bitbucket's reader ignores), the next none."""
    made = []

    def answer(opener, request, *args, **kwargs):
        made.append(request)
        if "gitlab" in request.full_url or "/api/v4/" in request.full_url:
            return io.BytesIO(json.dumps([GITLAB_PROJECT] if len(made) == 1 else []).encode())
        return io.BytesIO(b'{"values": []}')

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", answer)
    return made


def test_gitlab_list_asks_the_own_server(monkeypatch, requests):
    monkeypatch.setenv("GITLAB_HOST", "Git.Corp.example")
    result = GitRepositoryManager(Mock()).list_gitlab_repositories()
    assert [r["name"] for r in result["repositories"]] == ["g/r"]
    assert len(requests) == 2
    assert all(r.full_url.startswith("https://git.corp.example/api/v4/projects?") for r in requests)


@pytest.mark.parametrize("host", [None, "", "gitlab.com"])
def test_gitlab_list_asks_gitlab_com_without_an_own_server(monkeypatch, requests, host):
    if host is not None:
        monkeypatch.setenv("GITLAB_HOST", host)
    assert GitRepositoryManager(Mock()).list_gitlab_repositories()["status"] == "success"
    assert len(requests) == 2
    assert all(r.full_url.startswith("https://gitlab.com/api/v4/projects?") for r in requests)


@pytest.mark.parametrize("host", ["https://git.corp.example", "http://git.corp.example/", "git.corp.example:8443",
                                  "git.corp.example/gitlab", "user:SECRET@git.corp.example", "git corp",
                                  "user:SECRET@gitlab.com", "gitlab.com:8443", "gitlab.com/x", "github.com"])
def test_gitlab_list_sends_nothing_when_the_host_is_not_a_plain_host_name(monkeypatch, requests, host):
    monkeypatch.setenv("GITLAB_HOST", host)
    result = GitRepositoryManager(Mock()).list_gitlab_repositories()
    assert result["status"] == "error"
    assert "GITLAB_HOST" in result["message"] and "SECRET" not in str(result)
    assert requests == []


@pytest.fixture
def redirecting_server(monkeypatch):
    """https servers that answer the first request with a redirect to .location, and then one empty page."""
    class Server:
        location = ""

        def __init__(self):
            self.seen = []

        def answer(self, request):
            self.seen.append((request.host, request.get_header("Private-token")))
            first = len(self.seen) == 1
            headers = Message()
            if first:
                headers["Location"] = self.location
            response = urllib.response.addinfourl(io.BytesIO(b"[]"), headers, request.full_url, 302 if first else 200)
            response.msg = ""
            return response

    server = Server()
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", lambda handler, request: server.answer(request))
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", lambda handler, request: server.answer(request))
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setenv("GITLAB_HOST", "git.corp.example")
    return server


@pytest.mark.parametrize("location", ["https://other.example/api", "http://git.corp.example/api",
                                      "https://git.corp.example:8443/api"])
def test_gitlab_list_stops_at_a_redirect_to_another_server(redirecting_server, location):
    """Without the token GitLab would answer with everyone's public projects, so the list must fail."""
    redirecting_server.location = location
    result = GitRepositoryManager(Mock()).list_gitlab_repositories()
    assert result["status"] == "error" and "redirect" in result["message"]
    assert redirecting_server.seen == [("git.corp.example", "FAKE")]


def test_gitlab_list_follows_a_redirect_on_the_same_server(redirecting_server):
    redirecting_server.location = "https://git.corp.example/moved"
    assert GitRepositoryManager(Mock()).list_gitlab_repositories()["status"] == "success"
    assert redirecting_server.seen == [("git.corp.example", "FAKE")] * 2


def test_bitbucket_server_list_is_refused_and_sends_nothing(monkeypatch, requests):
    monkeypatch.setenv("BITBUCKET_HOST", "bitbucket.corp.example")
    result = GitRepositoryManager(Mock()).list_bitbucket_repositories()
    assert result["status"] == "error"
    assert "BITBUCKET_HOST" in result["message"] and "prompts/repos.json" in result["message"]
    assert requests == []


@pytest.mark.parametrize("host", [None, "", "bitbucket.org"])
def test_bitbucket_list_asks_bitbucket_org_without_an_own_server(monkeypatch, requests, host):
    if host is not None:
        monkeypatch.setenv("BITBUCKET_HOST", host)
    assert GitRepositoryManager(Mock()).list_bitbucket_repositories()["status"] == "success"
    assert [r.full_url for r in requests] == ["https://api.bitbucket.org/2.0/repositories/user"]


@pytest.mark.parametrize("provider", ["gitlab", "bitbucket", "azure_devops"])
def test_each_list_request_has_a_time_limit(monkeypatch, provider):
    """Without one, a server that never answers held the list for ever (AUD-CORE-21)."""
    limits = []

    def no_answer(opener, request, data=None, timeout=None):
        limits.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", no_answer)
    for name in ("AZURE_DEVOPS_PAT", "AZURE_DEVOPS_ORG", "AZURE_DEVOPS_PROJECT"):
        monkeypatch.setenv(name, "FAKE")
    result = getattr(GitRepositoryManager(Mock()), f"list_{provider}_repositories")()
    assert result["status"] == "error" and result["error"] == "timed out"
    assert limits == [30]
