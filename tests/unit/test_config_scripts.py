"""scripts/verify_config.py checks a private hub (AUD-CORE-28), and no script shows a part of a token (AUD-CORE-27).
It needs no Anthropic key on Bedrock (AUD-CORE-30).

GitHub, AWS and the aws command are stubs, and the tokens are fake. No request leaves the machine.
"""

import asyncio
import base64
import importlib.util
import io
import os
import subprocess
import sys
from types import SimpleNamespace

import boto3
import pytest
import requests
from botocore.exceptions import NoCredentialsError
from requests.auth import _basic_auth_str

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.append(os.path.join(ROOT, "src"))

from investigator.core.config import Config  # noqa: E402

TOKEN = "ghp_FAKEFAKEFAKEFAKE"


def assert_no_part_of(secret, output):
    parts = {secret[i:i + 4] for i in range(len(secret) - 3)}
    assert not [part for part in parts if part in output]


# ---------- mise verify-config ----------

@pytest.fixture
def github(monkeypatch):
    """GitHub with one private repo, acme/design-digit. Returns the (address, Authorization header) it got."""
    seen = []
    logins = {"https://api.github.com/user": f"token {TOKEN}",
              "https://api.github.com/repos/acme/design-digit": f"token {TOKEN}",
              "https://github.com/acme/design-digit/info/refs?service=git-upload-pack":
                  _basic_auth_str("x-access-token", TOKEN),  # what the worker's git sends
              "https://git.example/acme/hub/info/refs?service=git-upload-pack": _basic_auth_str("me", "QQ11WW22")}

    def send(adapter, request, **kwargs):
        login = request.headers.get("Authorization")
        seen.append((request.url, login))
        response = requests.Response()
        response.request, response.url = request, request.url
        response.status_code = 200 if login and login == logins.get(request.url) else 401
        response.raw = io.BytesIO(b'{"login": "me", "name": "design-digit", "permissions": {"push": true}}')
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setenv("NETRC", os.devnull)
    for name in ("GIT_USER_EMAIL", "GITLAB_HOST", "GITLAB_TOKEN", "BITBUCKET_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("DEFAULT_REPO_URL", "https://git.example/o/r")
    return seen


@pytest.fixture
def verify_config(monkeypatch, capfd):
    """Runs the script for a hub address and returns all it prints. run.passed: it found no error."""
    def run(hub):
        monkeypatch.setenv("ARCH_HUB_BASE_URL", hub)
        monkeypatch.setattr(Config, "ARCH_HUB_BASE_URL", hub)
        spec = importlib.util.spec_from_file_location("verify_config", os.path.join(ROOT, "scripts", "verify_config.py"))
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        verifier = script.ConfigVerifier()
        verifier.console = None  # plain text: a rich table cuts long values
        run.passed = verifier.verify()
        return "".join(capfd.readouterr())
    return run


@pytest.fixture
def aws(monkeypatch):
    """AWS with a login that works, and no provider chosen yet.

    aws.error: what the login check raises. aws.region: the region the login client was given.
    """
    def get_caller_identity():
        if answer.error:
            raise answer.error
        return {"Arn": "arn:aws:iam::123456789012:role/worker"}

    def client(service, region_name=None, config=None):
        answer.region = region_name
        return SimpleNamespace(get_caller_identity=get_caller_identity)

    answer = SimpleNamespace(error=None, region=None)
    monkeypatch.setattr(boto3, "client", client)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "AWS_BEARER_TOKEN_BEDROCK", "CLAUDE_PROVIDER",
                 "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    return answer


GITHUB_HUB = "https://github.com/acme/design-digit"
on_bedrock = pytest.mark.parametrize("name, value", [("CLAUDE_CODE_USE_BEDROCK", "1"), ("CLAUDE_PROVIDER", "bedrock")])


@on_bedrock
def test_bedrock_passes_without_an_anthropic_key(github, aws, verify_config, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    output = verify_config(GITHUB_HUB)
    assert verify_config.passed, output


@on_bedrock
def test_bedrock_without_an_aws_login_fails(github, aws, verify_config, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    aws.error = NoCredentialsError()
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "AWS credentials not available" in output and "ANTHROPIC_API_KEY" not in output


def test_on_bedrock_an_anthropic_key_is_no_login(github, aws, verify_config, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "RR44TT55YY66")
    aws.error = NoCredentialsError()
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "AWS credentials not available" in output
    assert_no_part_of("RR44TT55YY66", output)


BEDROCK_KEY = "QQ11WW22EE33"


@on_bedrock
@pytest.mark.parametrize("anthropic_key", [None, "your-api-key-here"])  # the text env.example ships
def test_bedrock_passes_with_a_bedrock_api_key_as_the_only_login(github, aws, verify_config, monkeypatch, name, value,
                                                                 anthropic_key):
    monkeypatch.setenv(name, value)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY)
    if anthropic_key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", anthropic_key)
    aws.error = NoCredentialsError()
    output = verify_config(GITHUB_HUB)
    assert verify_config.passed, output
    assert_no_part_of(BEDROCK_KEY, output)


@pytest.mark.parametrize("region, model, message", [
    ("", "claude-sonnet-5-5", "The AWS region is set but empty"),
    ("eu-west-1", "claude-opus-4-1-20250805", "Invalid Claude model"),
])
def test_a_bedrock_api_key_does_not_hide_a_wrong_region_or_model(github, aws, verify_config, monkeypatch, region, model,
                                                                 message):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY)
    monkeypatch.setenv("AWS_REGION", region)
    monkeypatch.setattr(Config, "CLAUDE_MODEL", model)
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert message in output
    assert_no_part_of(BEDROCK_KEY, output)


@pytest.mark.parametrize("key", ["", " ", BEDROCK_KEY + " ", BEDROCK_KEY + " " + BEDROCK_KEY, BEDROCK_KEY + "\n",
                                 BEDROCK_KEY + "\n" + BEDROCK_KEY, BEDROCK_KEY + "\u00e9", BEDROCK_KEY + "\u200b"])
def test_a_damaged_bedrock_api_key_fails(github, aws, verify_config, monkeypatch, key):
    """Also when the AWS login works: the Anthropic library prefers the key, even an empty one."""
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", key)
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "AWS_BEARER_TOKEN_BEDROCK is empty or damaged" in output
    assert_no_part_of(BEDROCK_KEY, output)


def test_without_bedrock_a_bedrock_api_key_is_no_login(github, aws, verify_config, monkeypatch):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_KEY)
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "ANTHROPIC_API_KEY not found" in output


def test_an_aws_error_that_quotes_a_secret_is_not_shown(github, aws, verify_config, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    aws.error = ValueError("Invalid header value b'QQ11WW22EE33\\n'")  # a session token with a line break
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "AWS credentials not available" in output
    assert_no_part_of("QQ11WW22EE33", output)


@pytest.mark.parametrize("name", ["AWS_REGION", "AWS_DEFAULT_REGION"])
def test_bedrock_without_a_region_fails(github, aws, verify_config, monkeypatch, name):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.setenv(name, "")
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "The AWS region is set but empty" in output


@pytest.mark.parametrize("region, default_region", [("us-east-1", ""), ("us-gov-west-1", None)])
def test_the_aws_login_is_checked_in_the_region_bedrock_uses(github, aws, verify_config, monkeypatch, region,
                                                            default_region):
    """boto3 alone reads only AWS_DEFAULT_REGION, and a GovCloud login works only in GovCloud."""
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_REGION", region)
    if default_region is None:
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    else:
        monkeypatch.setenv("AWS_DEFAULT_REGION", default_region)
    output = verify_config(GITHUB_HUB)
    assert verify_config.passed, output
    assert aws.region == region


def test_bedrock_with_a_model_its_region_does_not_have_fails(github, aws, verify_config, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setattr(Config, "CLAUDE_MODEL", "claude-opus-4-1-20250805")
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "Invalid Claude model" in output


def test_bedrock_with_an_unknown_model_fails(github, aws, verify_config, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setattr(Config, "CLAUDE_MODEL", "us.anthropic.claude-nonsense")
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "Invalid Claude model" in output


@pytest.mark.parametrize("name, value", [("CLAUDE_CODE_USE_BEDROCK", "0"), ("CLAUDE_CODE_USE_BEDROCK", "true"),
                                         ("CLAUDE_PROVIDER", "anthropic")])
def test_without_bedrock_the_anthropic_key_is_needed(github, aws, verify_config, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    output = verify_config(GITHUB_HUB)
    assert not verify_config.passed
    assert "ANTHROPIC_API_KEY not found" in output
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    output = verify_config(GITHUB_HUB)
    assert verify_config.passed, output


@pytest.mark.parametrize("hub", ["https://github.com/acme/design-digit", "https://github.com/acme/design-digit.git"])
def test_a_private_hub_is_checked_with_the_token(github, verify_config, hub):
    output = verify_config(hub)
    assert "Git repository is accessible with authentication" in output
    assert "GitHub API is accessible" in output
    assert "not defined" not in output
    assert_no_part_of(TOKEN, output)


def test_the_github_token_is_not_sent_to_a_hub_on_another_server(github, verify_config):
    output = verify_config("https://git.example/acme/hub")
    assert "no login for this server is set" in output
    assert [login for url, login in github if url.startswith("https://git.example/")] == [None]


def test_a_repo_named_dot_github_is_checked_by_its_own_name(github, verify_config):
    verify_config("https://github.com/acme/.github")
    assert ("https://github.com/acme/.github/info/refs?service=git-upload-pack", None) in github


def test_a_token_in_a_repo_address_is_not_shown(github, verify_config, monkeypatch):
    monkeypatch.setenv("DEFAULT_REPO_URL", f"https://x-access-token:{TOKEN}@github.com/acme/app")
    output = verify_config(f"https://x-access-token:{TOKEN}@github.com/acme/design-digit")
    assert "github.com/acme/design-digit" in output and "github.com/acme/app" in output
    assert "<architecture-bot@your-org.com>" in output
    assert_no_part_of(TOKEN, output)


def test_a_token_in_the_hub_address_is_not_shown_when_github_is_down(github, verify_config, monkeypatch):
    """The error of requests names the address it asked for."""
    def no_server(adapter, request, **kwargs):
        raise requests.ConnectionError(f"no answer from {request.url}")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", no_server)
    output = verify_config(f"https://x-access-token:{TOKEN}@github.com/acme/design-digit")
    assert "Failed to test git URL: no answer from https://github.com/acme/design-digit/info/refs" in output
    assert_no_part_of(TOKEN, output)


def test_a_private_hub_with_a_login_in_its_address_is_not_called_public(github, verify_config):
    output = verify_config(f"https://x-access-token:{TOKEN}@github.com/acme/design-digit")
    assert "Git repository is accessible with authentication" in output


def test_the_login_in_the_address_of_an_own_server_is_used(github, verify_config):
    output = verify_config("https://me:QQ11WW22@git.example/acme/hub")
    assert "Git repository is accessible with authentication" in output
    assert_no_part_of("QQ11WW22", output)


def test_a_damaged_token_is_named_and_not_shown(github, verify_config, monkeypatch):
    """requests refuses a line break inside a header, and quotes the header in its error."""
    monkeypatch.setenv("GITHUB_TOKEN", f"{TOKEN}\n{TOKEN}")
    output = verify_config("https://github.com/acme/design-digit")
    assert "GITHUB_TOKEN has a line break inside" in output
    assert_no_part_of(TOKEN, output)
    assert github == []


# ---------- the hub's login goes to the hub's own server only ----------

PASSWORD = "QQ11WW22"
HUB = "https://git.example/o/hub"


@pytest.fixture
def servers(github, monkeypatch):
    """Every server, each with a private hub: 401 until a login comes. Returns the (server and path, login) each one
    got; GitHub's API is left out. redirects: {(server and path, needs a login first): new address}."""
    seen, redirects = [], {}

    def send(adapter, request, **kwargs):
        sent = request.headers.get("Authorization")
        login = base64.b64decode(sent.removeprefix("Basic ")) if sent and sent.startswith("Basic ") else sent
        address = request.url.removesuffix("/info/refs?service=git-upload-pack")
        response = requests.Response()
        response.request, response.url = request, request.url
        response.status_code = 200 if login else 401
        response.raw = io.BytesIO(f"you sent {sent} {login}".encode())
        if request.url.startswith("https://api.github.com/"):
            return response
        seen.append((address, login))
        target = redirects.get((address, False)) or (login and redirects.get((address, True)))
        if target:
            response.status_code = 302
            response.headers["Location"] = target
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return SimpleNamespace(seen=seen, redirects=redirects)


# What `git ls-remote` asked and sent for the same addresses, seen with a stub proxy (git 2.50)
@pytest.mark.parametrize("address, asked, login", [
    ("https://me:QQ11WW22@git.example/o/hub", HUB, b"me:QQ11WW22"),
    ("http://me:QQ11WW22@git.example/o/hub", "http://git.example/o/hub", b"me:QQ11WW22"),
    ("https://me:QQ11WW22@git.example:8443/o/hub", "https://git.example:8443/o/hub", b"me:QQ11WW22"),
    ("https://me:QQ11WW22@[::1]:8443/o/hub", "https://[::1]:8443/o/hub", b"me:QQ11WW22"),
    ("https://me:QQ11%40WW22@git.example/o/hub", HUB, b"me:QQ11@WW22"),
    ("https://me:QQ11%C3%A9@git.example/o/hub", HUB, "me:QQ11\u00e9".encode()),
    ("https://me:QQ:11+WW'22@git.example/o/hub", HUB, b"me:QQ:11+WW'22"),
    ("https://me:QQ11WW22@git.example/%40team/hub", "https://git.example/%40team/hub", b"me:QQ11WW22"),
    ("https://QQ11WW22@git.example/o/hub", HUB, b"QQ11WW22:"),
    ("https://:QQ11WW22@git.example/o/hub", HUB, b":QQ11WW22"),
    ("https://git.example/o/hub", HUB, None),
])
def test_the_hub_is_asked_where_and_with_what_git_asks(servers, verify_config, address, asked, login):
    output = verify_config(address)
    assert servers.seen == [(asked, None)] + ([(asked, login)] if login else [])
    assert_no_part_of(PASSWORD, output)


def test_a_user_name_alone_is_tried_before_the_login_that_is_set(servers, verify_config, monkeypatch):
    """As git does. A server that takes no user name alone then gets the token."""
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", refuse(servers.seen))
    verify_config("https://me@github.com/o/hub")
    assert servers.seen == [("https://github.com/o/hub", login) for login in
                            (None, _basic_auth_str("me", ""), _basic_auth_str("x-access-token", TOKEN))]


def refuse(seen):
    def send(adapter, request, **kwargs):
        response = requests.Response()
        response.request, response.url, response.status_code, response.raw = request, request.url, 401, io.BytesIO()
        if not request.url.startswith("https://api.github.com/"):
            seen.append((request.url.removesuffix("/info/refs?service=git-upload-pack"),
                         request.headers.get("Authorization")))
        return response
    return send


@pytest.mark.parametrize("address", [
    "https://me:QQ11WW22@git.example/@team/hub",
    "https://org:QQ11WW22@dev.azure.com/org/R@corp.example/_git/hub",
    "https://me:12/QQ11WW22@git.example/o/hub",
    "https://me:12#QQ11WW22@git.example/o/hub",
    "https://me:12?QQ11WW22@git.example/o/hub",
    "https://me:QQ11@WW22@git.example/o/hub",
    "https://me:QQ11\\WW22@git.example/o/hub",
    "https://git.example\\@other.example/QQ11WW22/hub",
    "https://me:QQ11 WW22@git.example/o/hub",
    "https://me:QQ11%0aWW22@git.example/o/hub",
    "https://me:QQ11%2F:WW22@git.example/o/hub",  # git takes the %2F as it is, because of the later `:`
    "https://me:QQ11WW22@git%2eexample/o/hub",
    "https://me:QQ11WW22@git.example:0/o/hub",
    "https://me:QQ11WW22@git.example:99999/o/hub",
    "https://git.example/o/hub?token=QQ11WW22",
    "HTTPS://me:QQ11WW22@git.example/o/hub",
    "https:/me:QQ11WW22@git.example/o/hub",
    "me:QQ11WW22@git.example/o/hub",
    "me:QQ11/WW22@git.example/o/hub",
    "me:QQ11 'WW22@git.example/o/hub",
])
def test_an_address_that_can_be_read_in_two_ways_is_not_asked_and_not_shown(servers, verify_config, monkeypatch, address):
    monkeypatch.setenv("DEFAULT_REPO_URL", address)
    monkeypatch.setattr(Config, "DEFAULT_REPO_URL", address)
    output = verify_config(address)
    assert servers.seen == []
    assert "The hub was not checked" in output
    assert_no_part_of(PASSWORD, output)


def test_an_ssh_hub_is_shown_and_not_asked(servers, verify_config):
    output = verify_config("git@github.com:acme")
    assert "***@github.com:acme/architecture-hub.git" in output
    assert "The hub was not checked" in output
    assert servers.seen == []


@pytest.mark.parametrize("address, login", [("https://git.example/o/hub", b"me:QQ11WW22"),
                                            ("https://me@git.example/o/hub", b"me:QQ11WW22"),
                                            ("https://you@git.example/o/hub", b"you:"),
                                            ("https://you:RR33@git.example/o/hub", b"you:RR33")])
def test_a_login_in_netrc_is_used_as_git_uses_it(servers, verify_config, monkeypatch, tmp_path, address, login):
    (tmp_path / "netrc").write_text("machine git.example login me password QQ11WW22\ndefault login me password QQ11WW22\n")
    monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
    servers.redirects[HUB, True] = "https://other.example/o/hub"
    verify_config(address)
    assert servers.seen == [(HUB, None), (HUB, login), ("https://other.example/o/hub", None)]


@pytest.mark.parametrize("after_login", [False, True])
@pytest.mark.parametrize("target, login", [
    ("https://git.example/new/hub", b"me:QQ11WW22"),
    ("/new/hub", b"me:QQ11WW22"),
    ("https://other.example/o/hub", None),
    ("https://git.example:8443/o/hub", None),
    ("http://git.example/o/hub", None),
])
def test_the_login_stays_on_the_hubs_server_after_a_redirect(servers, verify_config, after_login, target, login):
    servers.redirects[HUB, after_login] = target
    output = verify_config("https://me:QQ11WW22@git.example/o/hub")
    new = target if "://" in target else f"https://git.example{target}"
    assert (new, None if login is None or not after_login else login) in servers.seen
    assert [sent for asked, sent in servers.seen if asked == new][-1] == login
    assert ("accessible with authentication" in output) == (login is not None)
    assert_no_part_of(PASSWORD, output)


@pytest.mark.parametrize("target", ["https://git.example\\@other.example/o/hub", "https://u:p@other.example/o/hub",
                                    "ssh://other.example/o/hub", "https://[QQ11WW22/o/hub", "//git.example:QQ11WW22/",
                                    "http://[QQ11WW22]/", "http://me:QQ11WW22@git.example\u2100/"])
def test_a_redirect_to_an_odd_address_is_not_followed(servers, verify_config, target):
    servers.redirects[HUB, True] = target
    output = verify_config("https://me:QQ11WW22@git.example/o/hub")
    assert servers.seen == [(HUB, None), (HUB, b"me:QQ11WW22")]
    assert_no_part_of(PASSWORD, output)


@pytest.mark.parametrize("hub", ["https://me:QQ11WW22@git.example/o/hub", "https://github.com/o/hub"])
@pytest.mark.parametrize("fails", ["answer", "error"])
def test_a_login_that_the_server_repeats_is_not_shown(servers, verify_config, monkeypatch, hub, fails):
    def repeat(adapter, request, **kwargs):
        sent = request.headers.get("Authorization", "")
        said = f"you sent {sent} {base64.b64decode(sent[6:]) if sent.startswith('Basic ') else ''}"
        if fails == "error" and sent:
            raise requests.ConnectionError(said)
        response = requests.Response()
        response.request, response.url, response.status_code = request, request.url, 403 if sent else 401
        response.raw = io.BytesIO(said.encode())
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", repeat)
    output = verify_config(hub)
    for login in (PASSWORD, TOKEN, _basic_auth_str("me", PASSWORD)[6:], _basic_auth_str("x-access-token", TOKEN)[6:]):
        assert_no_part_of(login, output)


def test_a_public_hub_is_checked_with_a_blank_inside_the_token(github, verify_config, monkeypatch):
    """GitHub refuses such a token, but it can be sent."""
    def public(adapter, request, **kwargs):
        response = requests.Response()
        response.request, response.url = request, request.url
        response.status_code = 200 if "Authorization" not in request.headers else 401
        response.raw = io.BytesIO(b'{"name": "design-digit"}')
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", public)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_FAKE FAKEFAKE")
    output = verify_config("https://github.com/acme/design-digit")
    assert "Repository is public and accessible without authentication" in output
    assert "Git repository is accessible (public repository)" in output
    assert_no_part_of("ghp_FAKE FAKEFAKE", output)


# ---------- scripts/test_arch_hub.py ----------

@pytest.mark.parametrize("mode, status", [("local", "success"), ("git", "skipped")])
def test_the_hub_test_passes_with_a_local_hub_and_with_none(monkeypatch, tmp_path, capfd, mode, status):
    """The save then names no repository."""
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setattr(Config, "ARCH_HUB_MODE", mode)
    monkeypatch.setattr(Config, "ARCH_HUB_LOCAL_PATH", str(tmp_path))
    monkeypatch.setattr(Config, "ARCH_HUB_FILES_DIR", "")
    monkeypatch.setattr(Config, "ARCH_HUB_BASE_URL", "https://github.com/your-org")  # not set
    spec = importlib.util.spec_from_file_location("hub_test", os.path.join(ROOT, "scripts", "test_arch_hub.py"))
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    passed = asyncio.run(script.ArchHubTester().test_save_to_arch_hub())

    output = capfd.readouterr().out
    assert f"Status: {status}" in output
    assert "Repository: None" in output
    assert passed


# ---------- mise deploy-secrets ----------

SECRETS = {"TEMPORAL_API_KEY": "QQ11WW22EE33", "ANTHROPIC_API_KEY": r'RR44$TT 55*YY&66"\ZZ', "GITHUB_TOKEN": TOKEN}


@pytest.mark.parametrize("answer", ["exit 0", 'echo "Value $8 is not valid" >&2; exit 1'])
def test_deploy_secrets_stores_each_secret_and_shows_none(tmp_path, answer):
    aws = tmp_path / "bin" / "aws"
    aws.parent.mkdir()
    aws.write_text(f'#!/bin/bash\n[ "$1" = sts ] && exit 0\necho "$6 $8" >> stored\n{answer}\n')
    aws.chmod(0o755)
    (tmp_path / ".env").write_text("TEMPORAL_SERVER_URL=temporal.example:7233\n"
                                   + "".join(f"{name}={value}\n" for name, value in SECRETS.items()))
    result = subprocess.run(["bash", os.path.abspath(os.path.join(ROOT, "scripts", "secretset.sh"))], cwd=tmp_path,
                            env={"PATH": f"{aws.parent}:{os.environ['PATH']}"}, capture_output=True, text=True)

    assert result.returncode == 0
    stored = (tmp_path / "stored").read_text()
    assert "temporal_host temporal.example" in stored
    output = result.stdout + result.stderr
    assert "temporal_host (temporal.e...)" in output
    for value in SECRETS.values():
        assert value in stored
        assert_no_part_of(value, output)
        assert f"({len(value)} characters)" in output
