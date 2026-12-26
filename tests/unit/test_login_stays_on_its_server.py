"""The Bitbucket and Azure DevOps repo lists send their login to api.bitbucket.org / dev.azure.com only (AUD-CORE-24).

One server on 127.0.0.1 stands in for every host: a request to any host connects to it, and it keeps
the Host and Authorization headers it got. No request leaves the machine, and the logins are fake.
"""

import base64
import http.client
import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from investigator.core.git_manager import GitRepositoryManager  # noqa: E402


def basic(login):
    return "Basic " + base64.b64encode(login.encode()).decode()


HOST = {"bitbucket": "api.bitbucket.org", "azure_devops": "dev.azure.com"}
LOGIN = {"bitbucket": basic("user:FAKE-PASSWORD"), "azure_devops": basic(":FAKE-PAT")}
PATH = {"bitbucket": "/2.0/repositories/team", "azure_devops": "/org/project/_apis/git/repositories?api-version=7.1"}
SETTINGS = {"BITBUCKET_USERNAME": "user", "BITBUCKET_APP_PASSWORD": "FAKE-PASSWORD", "BITBUCKET_WORKSPACE": "team",
            "AZURE_DEVOPS_PAT": "FAKE-PAT", "AZURE_DEVOPS_ORG": "org", "AZURE_DEVOPS_PROJECT": "project"}
each_provider = pytest.mark.parametrize("provider", ["bitbucket", "azure_devops"])


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.delenv("BITBUCKET_HOST", raising=False)
    monkeypatch.setenv("no_proxy", "*")
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def server(monkeypatch):
    """.answers: what each request gets, in order: a redirect's address (text) or a page (dict). .seen: the requests."""
    class Handler(BaseHTTPRequestHandler):
        answers, seen = [], []

        def do_GET(self):
            self.seen.append((self.headers["Host"], self.path, self.headers["Authorization"]))
            answer = self.answers.pop(0)
            body = b"" if isinstance(answer, str) else json.dumps(answer).encode()
            self.send_response(302 if isinstance(answer, str) else 200)
            if isinstance(answer, str):
                self.send_header("Location", answer)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    local = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=local.serve_forever, daemon=True).start()

    class ToTheLocalServer(http.client.HTTPConnection):
        def connect(self):
            self.host, self.port = local.server_address
            super().connect()

    def local_open(handler, request):
        return handler.do_open(ToTheLocalServer, request)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", local_open)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", local_open)
    monkeypatch.setattr(urllib.request, "_opener", None)
    yield Handler
    local.shutdown()
    local.server_close()


def page(provider, name, **more):
    return {"values" if provider == "bitbucket" else "value": [{"name": name}], **more}


def list_repositories(provider):
    return getattr(GitRepositoryManager(Mock()), f"list_{provider}_repositories")()


@each_provider
@pytest.mark.parametrize("location", ["https://other.example/x", "http://{host}/x", "https://{host}:8443/x",
                                      "https://{host}.other.example/x", "https://{host}@other.example/x"])
def test_the_list_stops_at_a_redirect_to_another_server(server, provider, location):
    server.answers += [location.format(host=HOST[provider]), page(provider, "r")]
    result = list_repositories(provider)
    assert result["status"] == "error" and f"{HOST[provider]} redirects to another server" in result["message"]
    assert "FAKE" not in str(result)
    assert server.seen == [(HOST[provider], PATH[provider], LOGIN[provider])]


@each_provider
@pytest.mark.parametrize("location", ["/moved", "https://{host}/moved", "https://{host}:443/moved"])
def test_the_list_follows_a_redirect_on_the_same_server(server, provider, location):
    server.answers += [location.format(host=HOST[provider]), page(provider, "r")]
    result = list_repositories(provider)
    assert [r["name"] for r in result["repositories"]] == ["r"]
    assert [(path, login) for _, path, login in server.seen] == [
        (PATH[provider], LOGIN[provider]), ("/moved", LOGIN[provider])]


@pytest.mark.parametrize("next_page", ["https://other.example/2.0/repositories/team?page=2",
                                       "http://api.bitbucket.org/2.0/repositories/team?page=2"])
def test_the_bitbucket_list_stops_at_a_next_page_on_another_server(server, next_page):
    server.answers += [page("bitbucket", "one", next=next_page), page("bitbucket", "two")]
    result = list_repositories("bitbucket")
    assert result["status"] == "error" and "the next page is on another server" in result["message"]
    assert len(server.seen) == 1


def test_the_bitbucket_list_reads_every_page(server):
    next_page = "https://api.bitbucket.org/2.0/repositories/team?page=2"
    server.answers += [page("bitbucket", "one", next=next_page), page("bitbucket", "two")]
    assert [r["name"] for r in list_repositories("bitbucket")["repositories"]] == ["one", "two"]
    assert server.seen[1] == (HOST["bitbucket"], "/2.0/repositories/team?page=2", LOGIN["bitbucket"])


@each_provider
@pytest.mark.parametrize("around", ["{}\n", "{}\r\n", "\n{}", " {} \n"])
def test_values_with_a_line_break_around_them_work(server, monkeypatch, provider, around):
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, around.format(value))
    server.answers.append(page(provider, "r"))
    assert list_repositories(provider)["status"] == "success"
    assert server.seen == [(HOST[provider], PATH[provider], LOGIN[provider])]
    credentials = GitRepositoryManager(Mock())._get_credentials_for_url
    assert credentials("https://bitbucket.org/team/r") == ("user", "FAKE-PASSWORD")
    assert credentials("https://dev.azure.com/org/project/_git/r") == ("pat", "FAKE-PAT")


@each_provider
def test_blank_values_are_no_login(server, monkeypatch, provider):
    monkeypatch.setenv("BITBUCKET_APP_PASSWORD", "\n")
    monkeypatch.setenv("AZURE_DEVOPS_PAT", "\n")
    assert list_repositories(provider)["error"] in ("No credentials", "No PAT")
    assert server.seen == []


def test_the_bitbucket_workspace_is_the_user_name_when_it_is_not_set(server, monkeypatch):
    monkeypatch.delenv("BITBUCKET_WORKSPACE")
    monkeypatch.setenv("BITBUCKET_USERNAME", "user\n")
    server.answers.append(page("bitbucket", "r"))
    assert list_repositories("bitbucket")["status"] == "success"
    assert server.seen[0][1] == "/2.0/repositories/user"
