"""No log line and no raised error text carries the userinfo of a repo URL (R8-1).

The one rule is utils.log_safety.without_userinfo. Each site test below fails when the
rule is taken out at that site: the fake password appears in caplog (DEBUG and up) or in
the raised error.
"""

import logging
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.testing import ActivityEnvironment  # noqa: E402

from activities import investigate_activities as ia  # noqa: E402
from activities import investigation_cache_activities as ica  # noqa: E402
from models.activities import CacheCheckInput, SaveMetadataInput  # noqa: E402
from utils.log_safety import UserinfoFilter, without_userinfo  # noqa: E402

PW = "Zq9FAKEpw7"  # a fake password; no log line or error text may hold it
URL = f"https://x-access-token:{PW}@git.example.test/o/r.git"


def _leaks(caplog) -> list:
    return [r.getMessage() for r in caplog.records if PW in r.getMessage()]


# ---------- the rule ----------

@pytest.mark.parametrize("text", [
    f"https://u:{PW}@h/o/r.git",
    f"HTTPS://u:{PW}@h/o/r",
    f"Https://u:{PW}@h",
    f"https://{PW}@h/o/r",                       # token as the user, no password
    f"https://u:{PW}@h",                         # no path
    f"https://u:{PW}@h:8443/o/r",                # port
    f"http://u:{PW}@10.0.0.1/r",
    f"https://u:pa'{PW}@h/r",                    # quote
    f'https://u:pa"{PW}@h/r',
    f"https://u:pa {PW}@h/r",                    # space
    f"https://u:pa\t{PW}@h/r",                   # tab
    f"https://u:pa\r{PW}@h/r",                   # carriage return
    f"https://u:pa/{PW}@h/r",                    # slash
    f"https://u:pa@{PW}@h/r",                    # @
    f"https://u:pa%40{PW}%2F@h/r",               # percent-encoding
    f"https://u:<{PW}>@h/r",
    f"https://u:{PW}:more@h/r",                  # colon
    f"https://u:pa\\{PW}@h/r",                   # backslash
    f"https://u:pa#{PW}@h/r",
    f"https://u:pa?{PW}@h/r",
    f"https://u:pa://{PW}@h/r",                  # a second scheme inside
    f"ssh://git:{PW}@h/o/r.git",
    f"git+ssh://git:{PW}@h/o/r.git",
    f"git:{PW}@h:o/r.git",                       # scp-style
    f"{PW}@h:o/r.git",
    f"https:u:{PW}@h/r",                         # no slashes
    f"https:/u:{PW}@h/r",
    f"fatal: unable to access 'https://u:{PW}@h/r/': 403",
    f"x https://h/a and https://u:{PW}@h2/b",    # two URLs on one line
    f"one\nhttps://u:{PW}@h/r\nthree",
    repr({"repo_url": f"https://u:it's{PW}@h/r"}),
    f"repo_url='https://u:{PW}@h/r' repo_name='r'",   # a pydantic repr
    f"input_value='ssh://git:{PW}@h/r.git', input_type=str",
    # The secret before the odd character: a cut at that character would keep it.
    f"https://u:{PW} x@h/r",
    f"https://u:{PW}'x@h/r",
    f'https://u:{PW}"x@h/r',
    f"https://u:{PW}/x@h/r",
    f"https://u:{PW}<x>@h/r",
    f"https://u:{PW}\tx@h/r",
    f"https://u:a@{PW}/b@h/r",                   # the secret between two @ and before a /
    f"https://{PW} x/y@h/r",
    # Cut texts with no `@` left: pydantic's `...` shortening, a newline inside the userinfo.
    f"input_value='HTTPS://bot:{PW}...xample.com/org/repo.git'",
    f"https://{PW}abc...example.com/x",
    f"https://u:{PW}",
    f"https://u:pa\n{PW}@h/r",
])
def test_rule_removes_the_secret(text):
    assert PW not in without_userinfo(text)


@pytest.mark.parametrize("text, want", [
    ("https://github.com/o/r", "https://github.com/o/r"),
    ("git@github.com:o/r.git", "***@github.com:o/r.git"),
    (f"https://u:{PW}@h/o/r", "https://***@h/o/r"),
    (f"see ssh://git:{PW}@github.com/o/r.git now", "see ssh://***@github.com/o/r.git now"),
    ("/tmp/@scope/pkg", "/tmp/@scope/pkg"),
    ("no url here", "no url here"),
    ("https://h:8443/x", "https://h:8443/x"),
    ("name='git@h:o/r'", "name='***@h:o/r'"),            # a quoted repr keeps its quote
    ("http://localhost:7233", "http://localhost:7233"),
    ("must start with http:// or https://", "must start with http:// or https://"),
])


def test_rule_keeps_the_rest(text, want):
    assert without_userinfo(text) == want


def test_rule_on_a_long_validation_error():
    from pydantic import ValidationError
    from models import InvestigateSingleRepoRequest
    long_url = f"HTTPS://bot:{PW}ABCDEFGHIJKLMNOPQRSTUVWXYZ@git.example.test/org/repo.git"
    with pytest.raises(ValidationError) as error:
        InvestigateSingleRepoRequest(repo_name="r", repo_url=long_url)
    assert "..." in str(error.value)          # pydantic cut the input in the middle
    text = without_userinfo(error.value)
    assert PW[:4] not in text
    assert "Repository URL must start with" in text


def test_rule_scrubs_before_it_cuts():
    # Cut first, and the head of a password before its @ would survive.
    text = "x" * 80 + f"https://{PW}{PW}{PW}@h/r"   # the first 100 chars end inside the userinfo
    assert PW in text[:100]
    assert PW not in without_userinfo(text, 100)
    assert len(without_userinfo(text, 100)) <= 100


@pytest.mark.parametrize("family", ["://", "a://b", "x" * 50 + "@", "@", "a", "://a@\n", "/", " a", "a:", "https://u:p@",
                                    "://a:b", "://...", ":1"])
def test_rule_time_on_bad_input(family):
    hostile = family * (1_000_000 // len(family))
    started = time.perf_counter()
    without_userinfo(hostile)
    took = time.perf_counter() - started
    print(f"{family!r}: {len(hostile)} chars in {took:.3f} s")
    assert took < 2.0


def test_filter_scrubs_message_args_and_traceback():
    record = logging.LogRecord("t", logging.ERROR, __file__, 1, "clone %s failed", (URL,), None)
    try:
        raise RuntimeError(f"git said {URL}")
    except RuntimeError:
        record.exc_info = sys.exc_info()
    assert UserinfoFilter().filter(record)
    text = logging.Formatter().format(record)
    assert PW not in text
    assert "clone https://***@git.example.test/o/r.git failed" in text


def test_the_worker_log_handler_has_the_filter():
    src = os.path.join(os.path.dirname(__file__), '..', '..', 'src')
    code = ("import logging, investigate_worker; from utils.log_safety import UserinfoFilter; "
            "print(any(isinstance(f, UserinfoFilter) for h in logging.getLogger().handlers for f in h.filters))")
    out = subprocess.run([sys.executable, "-c", code], cwd=src, capture_output=True, text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": src})
    assert out.stdout.strip().splitlines()[-1] == "True", out.stderr[-2000:]


# ---------- the sites ----------

async def test_site_workflow_cache_check_log(monkeypatch, caplog):
    from workflows import investigate_single_repo_workflow as w
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(w.workflow, "logger", logging.getLogger("wf-test"))
    monkeypatch.setattr(w.workflow, "now", lambda: None)

    async def stop(*_a, **_k):
        raise RuntimeError("stop")
    wf = w.InvestigateSingleRepoWorkflow()
    monkeypatch.setattr(wf, "_repo_activity", stop)
    with pytest.raises(RuntimeError):
        await wf._check_cache("r", URL, "/nope", {"a": "1"})
    assert any("repo_url: https://***@" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


async def test_site_cache_check_activity_log(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(Exception) as error:
        await ActivityEnvironment().run(ica.check_if_repo_needs_investigation,
                                        CacheCheckInput(repo_name="r", repo_url=URL, repo_path="/nonexistent/r_1"))
    assert any("repo_url: https://***@" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []
    assert PW not in str(error.value)


async def test_site_save_metadata_activity_log(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    class Boom:
        def __init__(self, *_a, **_k):
            raise RuntimeError(f"no storage for {URL}")
    monkeypatch.setattr(ica, "InvestigationCache", Boom)
    from utils import dynamodb_client
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda *a, **k: None)
    try:
        await ActivityEnvironment().run(ica.save_investigation_metadata,
                                        SaveMetadataInput(repo_name="r", repo_url=URL, latest_commit="a" * 40))
    except Exception as e:
        assert PW not in str(e)
    assert any("repo_url: https://***@" in r.getMessage() for r in caplog.records)
    assert any("Failed to save investigation metadata" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


async def test_site_cache_check_activity_error_log(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)

    def boom(_path):
        raise RuntimeError(f"cannot read {URL}")
    monkeypatch.setattr(ica, "_get_latest_commit", boom)
    try:
        await ActivityEnvironment().run(ica.check_if_repo_needs_investigation,
                                        CacheCheckInput(repo_name="r", repo_url="https://h/o/r", repo_path=str(tmp_path)))
    except Exception as e:
        assert PW not in str(e)
    assert any("Error checking if repo needs investigation" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


async def test_site_arch_hub_clone_log(monkeypatch, caplog):
    from investigator.core import config as cfg
    from investigator.core import git_manager as gm
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(cfg.Config, "ARCH_HUB_MODE", "git")
    monkeypatch.setattr(cfg.Config, "ARCH_HUB_BASE_URL", "https://git.example.test/o")
    monkeypatch.setattr(cfg.Config, "get_arch_hub_repo_url", staticmethod(lambda: URL))

    def stop(self, url, target):
        raise RuntimeError("stop")
    monkeypatch.setattr(gm.GitRepositoryManager, "clone_or_update", stop)
    with pytest.raises(Exception):
        await ActivityEnvironment().run(ia.save_to_arch_hub, [{"repo_name": "r", "arch_file_content": "# r"}])
    assert any("Cloning repository: https://***@" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


def test_site_repo_name_for_log_on_a_url_with_no_path():
    assert PW not in ia.repo_name_for_log(f"https://u:{PW}@git.example.test")


def test_site_clone_dir_name_on_a_url_with_no_path():
    assert PW not in ia._new_clone_dir(f"https://u:{PW}@git.example.test")


def _clone_sync_with(monkeypatch, first_error, shallow_error=None, minimal_error=None):
    from investigator.core import git_manager as gm

    def first(self, url, target):
        raise first_error
    monkeypatch.setattr(gm.GitRepositoryManager, "clone_or_update", first)

    def fail(error):
        def run(*_a, **_k):
            raise error
        return run
    if shallow_error:
        monkeypatch.setattr(ia, "_shallow_clone_repository", fail(shallow_error))
    if minimal_error:
        monkeypatch.setattr(ia, "_minimal_clone_repository", fail(minimal_error))
    with pytest.raises(Exception) as error:
        ActivityEnvironment().run(ia._clone_repository_sync, URL, "r", "/nonexistent/clone/r_1")
    return error.value


def test_site_clone_failure_log_and_error(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    error = _clone_sync_with(monkeypatch, RuntimeError(f"git clone {URL} failed"))
    assert _leaks(caplog) == []
    assert PW not in str(error)
    assert error.__cause__ is None and error.__suppress_context__


def test_site_clone_fallback_logs(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    error = _clone_sync_with(monkeypatch, RuntimeError(f"exit code(-9) {URL}"),
                             shallow_error=RuntimeError(f"shallow {URL}"),
                             minimal_error=RuntimeError(f"minimal {URL}"))
    assert any("Shallow clone with depth=1 failed" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []
    assert PW not in str(error)


def _git_result(returncode, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)


def test_site_shallow_clone_command_log_and_error(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(ia, "_run_git", lambda *a, **k: _git_result(128, f"fatal: could not read {URL}"))
    with pytest.raises(Exception) as error:
        ia._shallow_clone_repository(URL, str(tmp_path / "r"), logger=logging.getLogger("shallow-test"))
    assert any("Clone command:" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []
    assert PW not in str(error.value)


def test_site_minimal_clone_remote_log_and_error(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def run_git(cmd, *_a, **_k):
        return _git_result(128, f"fatal: could not read {URL}") if "fetch" in cmd else _git_result(0)
    monkeypatch.setattr(ia, "_run_git", run_git)
    with pytest.raises(Exception) as error:
        ia._minimal_clone_repository(URL, str(tmp_path / "r"), logger=logging.getLogger("minimal-test"))
    assert any("Adding remote origin:" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []
    assert PW not in str(error.value)


def _manager(monkeypatch):
    from investigator.core.git_manager import GitRepositoryManager
    for name in ("GITHUB_TOKEN", "GITLAB_TOKEN", "CODECOMMIT_USERNAME", "CODECOMMIT_PASSWORD",
                 "BITBUCKET_USERNAME", "BITBUCKET_APP_PASSWORD", "AZURE_DEVOPS_PAT"):
        monkeypatch.delenv(name, raising=False)
    return GitRepositoryManager(logging.getLogger("gm-test"))


def test_site_git_manager_clone_logs_and_error(monkeypatch, caplog, tmp_path):
    import git
    caplog.set_level(logging.DEBUG)
    manager = _manager(monkeypatch)

    def fail(cmd, *_a, **_k):
        raise subprocess.CalledProcessError(128, ["git", "clone", "--", "<url>"], "", f"fatal: could not read {URL}")
    monkeypatch.setattr(manager, "_git", fail)
    with pytest.raises(Exception) as error:
        manager._clone_repository(URL, str(tmp_path / "r"))
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Cloning repository from: https://***@") for m in messages)
    assert any(m.startswith("Git clone failed:") for m in messages)
    assert _leaks(caplog) == []
    assert PW not in str(error.value)


def test_site_git_manager_fallback_logs_and_errors(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    manager = _manager(monkeypatch)

    def fail(cmd, *_a, **_k):
        if "init" in cmd:
            return _git_result(0)
        raise subprocess.CalledProcessError(128, cmd, "", f"fatal: could not read {URL}")
    monkeypatch.setattr(manager, "_git", fail)
    with pytest.raises(Exception) as shallow:
        manager._shallow_clone_fallback(URL, str(tmp_path / "s"))
    with pytest.raises(Exception) as minimal:
        manager._minimal_clone_fallback(URL, str(tmp_path / "m"))
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Shallow clone target: https://***@") for m in messages)
    assert any(m.startswith("Adding remote origin: https://***@") for m in messages)
    assert _leaks(caplog) == []
    assert PW not in str(shallow.value) and PW not in str(minimal.value)


def test_site_git_manager_push_log_and_result(monkeypatch, caplog, tmp_path):
    from investigator.core import git_manager as gm
    caplog.set_level(logging.DEBUG)
    manager = _manager(monkeypatch)

    def run(cmd, *_a, **_k):
        if cmd[:3] == ["git", "remote", "get-url"]:
            return SimpleNamespace(returncode=0, stdout=URL + "\n", stderr="")
        return _git_result(1, f"fatal: push to {URL} refused")
    monkeypatch.setattr(gm.subprocess, "run", run)
    result = manager.push_with_authentication(str(tmp_path))
    assert any(r.getMessage().startswith("Current remote URL: https://***@") for r in caplog.records)
    assert _leaks(caplog) == []
    assert PW not in str(result)


def test_site_git_manager_strip_remote_debug(monkeypatch, caplog, tmp_path):
    from investigator.core import git_manager as gm
    caplog.set_level(logging.DEBUG)
    manager = _manager(monkeypatch)

    def run(cmd, *_a, **_k):
        if cmd[:3] == ["git", "remote", "get-url"]:
            return SimpleNamespace(returncode=0, stdout=URL + "\n", stderr="")
        raise subprocess.CalledProcessError(1, cmd + [URL])
    monkeypatch.setattr(gm.subprocess, "run", run)
    manager._strip_credentials_from_remote(str(tmp_path))
    assert any("Could not strip credentials" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


def test_site_git_manager_update_warning(monkeypatch, caplog, tmp_path):
    import git
    caplog.set_level(logging.DEBUG)
    manager = _manager(monkeypatch)
    (tmp_path / ".git").mkdir()

    def repo(_path):
        raise git.exc.GitCommandError(["git", "fetch"], 128, f"fatal: could not read {URL}")
    monkeypatch.setattr(git, "Repo", repo)
    with pytest.raises(git.exc.GitCommandError):
        manager._update_repository(str(tmp_path), URL)
    assert any("Failed to pull latest changes" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


async def test_site_client_single_run_logs(monkeypatch, caplog):
    import client
    caplog.set_level(logging.DEBUG)
    bare = f"https://u:{PW}@git.example.test"   # no path: the name and workflow id hold the userinfo

    class FakeClient:
        async def execute_workflow(self, *_a, **_k):
            return {"status": "completed", "repo_url": bare}
    await client.run_investigate_single_repo_workflow(FakeClient(), bare)
    assert any(r.getMessage().startswith("URL: https://***@") for r in caplog.records)
    assert _leaks(caplog) == []


def test_filter_on_a_handler_scrubs_an_sdk_payload_line():
    import io
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(UserinfoFilter())
    sdk = logging.getLogger("temporalio.worker._activity.payload-test")
    sdk.addHandler(handler)
    sdk.setLevel(logging.DEBUG)
    try:
        sdk.debug('Completing activity with completion: data: "{\\"url\\":\\"ssh://git:%s@h/o/r.git\\"}"', PW)
    finally:
        sdk.removeHandler(handler)
    assert "Completing activity" in stream.getvalue()
    assert PW not in stream.getvalue()


async def test_site_client_daily_result_log(caplog):
    import client
    caplog.set_level(logging.DEBUG)

    class FakeClient:
        async def execute_workflow(self, *_a, **_k):
            return {"investigated_repos": [{"repo_url": URL}]}
    await client.run_investigate_repos_workflow(FakeClient())
    assert any("InvestigateReposWorkflow result:" in r.getMessage() for r in caplog.records)
    assert _leaks(caplog) == []


def test_site_git_stderr_is_scrubbed_before_its_cut():
    from utils.git_process import GIT_STDERR_KEEP_CHARS, _safe_stderr
    url = f"https://u:{PW} zz@git.example.test/o/r.git"
    first = f"{PW} zz@git.example.test/o/r.git\n"
    tail = first + "y" * (GIT_STDERR_KEEP_CHARS - len(first))
    err = "x" * 5000 + url[: url.index(PW)] + tail
    assert err[-GIT_STDERR_KEEP_CHARS:].startswith(PW)  # the kept tail starts inside the userinfo
    assert PW not in _safe_stderr(err, {})
    assert PW not in _safe_stderr(err.encode(), {}).decode()


@pytest.mark.parametrize("password", [f"{PW} zz", f"{PW}'zz", f'{PW}"zz'])
@pytest.mark.parametrize("cut_in", range(len("https://user:") + 1))
def test_git_stderr_cut_inside_the_scheme_or_user_keeps_no_password(password, cut_in):
    # The kept tail starts cut_in chars into `https://user:`: cut first and scrub after, and the
    # password (a space or quote stops the bare rule) is kept.
    from utils.git_process import GIT_STDERR_KEEP_CHARS, _safe_stderr
    url = f"https://user:{password}@git.example.test/o/r.git\n"
    filler = "y" * (GIT_STDERR_KEEP_CHARS - (len(url) - cut_in))
    err = "fatal: could not read " + url + filler
    assert err[-GIT_STDERR_KEEP_CHARS:].startswith(url[cut_in:])
    assert PW not in _safe_stderr(err, {})


@pytest.mark.parametrize("before", ["", "x@y "])
def test_git_stderr_cut_inside_a_long_password_keeps_none_of_it(before):
    # The userinfo is longer than what is kept, so the tail has neither its `://` nor its start;
    # a space stops the bare rule, and an `@` inside the password must not end the mask.
    from utils.git_process import GIT_STDERR_KEEP_CHARS, _safe_stderr
    url = f"https://user:{'k' * 5000}{before}{PW} zz@git.example.test/o/r.git\n"
    tail = url[url.index(PW) - 10:] + "y" * 50
    err = "fatal: could not read " + url + "y" * 50
    assert err[-len(tail):] == tail
    out = _safe_stderr(err, {})
    assert PW not in out and len(out) < GIT_STDERR_KEEP_CHARS + 100


def test_git_stderr_env_secret_cut_in_half_leaves_no_part():
    from utils.git_process import GIT_STDERR_KEEP_CHARS, _safe_stderr
    secret = "QZXJenvSECRET77"
    filler = "y" * (GIT_STDERR_KEEP_CHARS - 7)
    err = "z" * 50_000 + secret + filler                    # the 4000-char cut lands inside the secret
    assert err[-GIT_STDERR_KEEP_CHARS:].startswith(secret[-7:])
    out = _safe_stderr(err, {"GITHUB_TOKEN": secret})
    assert all(secret[k:k + 4] not in out for k in range(len(secret) - 3))


@pytest.mark.parametrize("family", ["\n", "://\n", "://a@\n", "://", "a", "Receiving objects:  12% (1/9)\r"])
def test_git_stderr_time_on_30_mb(family):
    from utils.git_process import _safe_stderr
    err = family * (30_000_000 // len(family))
    started = time.perf_counter()
    _safe_stderr(err, {"GITHUB_TOKEN": "QZXJWVKYtoken1"})
    took = time.perf_counter() - started
    print(f"{family!r}: {len(err)} chars of stderr in {took:.3f} s")
    assert took < 0.5


_FILTER_SHAPES = {
    "too few args": f"log.warning('clone %s of %s failed', '{URL}')",
    "%d with a string": f"log.warning('%d tries for {URL}', 'x')",
    "__str__ raises": "log.warning(Bad())",
    "__str__ raises in an arg": f"log.warning('%s and %s', '{URL}', Bad())",
}


@pytest.mark.parametrize("shape", sorted(_FILTER_SHAPES))
def test_filter_never_raises_into_the_caller(shape):
    # The worker's real handler setup: a child process that imports investigate_worker.
    src = os.path.join(os.path.dirname(__file__), '..', '..', 'src')
    code = ("import logging, investigate_worker\n"
            "class Bad:\n    def __str__(self): raise ValueError('cannot show " + URL + "')\n"
            "log = logging.getLogger('shape-test')\n"
            + _FILTER_SHAPES[shape] + "\nprint('CALLER-GOES-ON', flush=True)\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=src, capture_output=True, text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": src})
    text = out.stdout + out.stderr
    assert out.returncode == 0 and "CALLER-GOES-ON" in out.stdout, text[-2000:]
    assert "Logging error" not in text
    assert PW not in text
    line = [ln for ln in out.stdout.splitlines() if "shape-test" in ln]
    assert line, out.stdout[-2000:]                              # the record is kept
    if URL in _FILTER_SHAPES[shape]:
        assert "https://***@git.example.test" in line[0]
