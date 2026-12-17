"""CORE-24 (R12-2): when a git command of a clone, re-clone, update or hub save fails, the worker's own
error carries git's reason only. A logged traceback of it (the SDK logs a failed activity with
exc_info) and the Temporal failure built from it hold no CalledProcessError: no git command line, no
argv list, no local clone or temp dir. Real git against local file repos only: a global git config
of this test allows no other transport. Fake values only."""

import asyncio
import io
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager as gm  # noqa: E402

REAL_GIT = shutil.which("git")
LOG = logging.getLogger("core24")
COMMAND_SIGNS = ("Command '[", "returned non-zero exit status", "'clone', ", "'--depth'")


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    for name in ("GITHUB_TOKEN", "GITLAB_TOKEN", "GITLAB_HOST", "BITBUCKET_USERNAME", "BITBUCKET_APP_PASSWORD",
                 "BITBUCKET_HOST", "AZURE_DEVOPS_PAT", "CODECOMMIT_USERNAME", "CODECOMMIT_PASSWORD",
                 "GIT_CONFIG_COUNT", "GIT_ASKPASS", "SSH_ASKPASS"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "gitconfig"
    # Only local file repos: any network transport is refused by git itself.
    config.write_text('[protocol]\n\tallow = never\n[protocol "file"]\n\tallow = always\n'
                      '[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Real git, except: OOM=full,shallow kills a clone of that kind (as an OOM kill); FAIL=<sub> makes that
    # local subcommand fail naming the dir it runs in (after SAY, when set, as an error: line); HANG=<sub>
    # makes it hang; DETACHED makes `rev-parse --abbrev-ref` say HEAD.
    (bin_dir / "git").write_text(
        "#!/bin/bash\nkind=\nfor a in \"$@\"; do [ \"$a\" = clone ] && kind=full; done\n"
        "[ \"$kind\" = full ] && case \" $* \" in *' --depth '*) kind=shallow;; esac\n"
        "[ -n \"$kind\" ] && case \",$OOM,\" in *\",$kind,\"*) kill -9 $$;; esac\n"
        "[ \"$1\" = -C ] && { cd \"$2\" || exit 1; shift 2; }\n"
        "[ -n \"$HANG\" ] && [ \"$1\" = \"$HANG\" ] && exec sleep 30\n"
        "[ -n \"$FAIL\" ] && [ \"$1\" = \"$FAIL\" ] && { [ -n \"$SAY\" ] && echo \"error: $SAY\" >&2;"
        " echo \"fatal: Unable to create '$PWD/.git/index.lock'\" >&2; exit 128; }\n"
        "[ -n \"$DETACHED\" ] && [ \"$1 $2\" = 'rev-parse --abbrev-ref' ] && { echo HEAD; exit 0; }\n"
        f"exec {REAL_GIT} \"$@\"\n")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    clones = tmp_path / "clones"
    clones.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(clones))  # the hub save's TemporaryDirectory
    (tmp_path / "o").mkdir()


def _clones(tmp_path):
    return str(tmp_path / "clones")


def _missing(tmp_path):
    return str(tmp_path / "o" / "no-such.git")


def _logged_and_failure(call):
    """The error call raises, as a log line with its traceback (logger.exception) and as the
    Temporal failure the SDK builds from it."""
    from temporalio.api.failure.v1 import Failure
    from temporalio.converter import DefaultFailureConverter, default
    with pytest.raises(BaseException) as raised:
        call()
    stream = io.StringIO()
    logger = logging.Logger("core24-capture")
    logger.addHandler(logging.StreamHandler(stream))
    try:
        raise raised.value
    except BaseException:
        logger.exception("Completing activity as failed")
    failure = Failure()
    DefaultFailureConverter().to_failure(raised.value, default().payload_converter, failure)
    return str(raised.value), stream.getvalue(), str(failure)


def _assert_clean(tmp_path, *texts):
    for text in texts:
        for sign in COMMAND_SIGNS:
            assert sign not in text, sign
        assert _clones(tmp_path) not in text
        assert os.path.realpath(_clones(tmp_path)) not in text


def _manager():
    return gm.GitRepositoryManager(LOG)


# --- git_manager ---------------------------------------------------------------------------------

def test_a_failed_first_clone_logs_no_command_line_or_dir(tmp_path):
    # git_manager._clone_repository: "Failed to clone repository: <reason>" (R12-2's site)
    message, log, failure = _logged_and_failure(
        lambda: _manager()._clone_repository(_missing(tmp_path), os.path.join(_clones(tmp_path), "first")))
    assert message.startswith("Failed to clone repository: fatal: repository ")
    assert "does not exist" in message and "During handling" not in log
    _assert_clean(tmp_path, log, failure)


def test_a_failed_shallow_fallback_logs_no_command_line_or_dir(tmp_path):
    # git_manager._shallow_clone_fallback: "Shallow clone failed: <reason>"
    message, log, failure = _logged_and_failure(
        lambda: _manager()._shallow_clone_fallback(_missing(tmp_path), os.path.join(_clones(tmp_path), "sh")))
    assert message.startswith("Shallow clone failed: fatal: repository ")
    _assert_clean(tmp_path, log, failure)


def test_a_failed_minimal_fallback_logs_no_command_line_or_dir(tmp_path):
    # git_manager._minimal_clone_fallback: "Minimal clone failed: <reason>" (its fetch fails)
    message, log, failure = _logged_and_failure(
        lambda: _manager()._minimal_clone_fallback(_missing(tmp_path), os.path.join(_clones(tmp_path), "mi")))
    assert message.startswith("Minimal clone failed: ")
    _assert_clean(tmp_path, log, failure)


def test_a_shallow_fallback_that_fails_some_other_way_logs_no_command_line_or_dir(tmp_path, monkeypatch):
    # git_manager._clone_repository: "Failed to clone repository even with shallow clone: ...". A cancel
    # while the minimal clone runs raises RuntimeError there, inside the handler of the killed shallow
    # clone's CalledProcessError (the command line with the dir), so only this raise cuts that chain.
    monkeypatch.setenv("OOM", "full,shallow")

    def abandoned(self, url, target):
        raise RuntimeError("The clone was abandoned; its git command was killed")
    monkeypatch.setattr(gm.GitRepositoryManager, "_minimal_clone_fallback", abandoned)
    message, log, failure = _logged_and_failure(
        lambda: _manager()._clone_repository(_missing(tmp_path), os.path.join(_clones(tmp_path), "oom")))
    assert message == ("Failed to clone repository even with shallow clone: "
                       "The clone was abandoned; its git command was killed")
    _assert_clean(tmp_path, log, failure)


def test_a_failed_update_logs_no_command_argv_or_dir(tmp_path):
    # git_manager._update_repository: already cut (from None); its GitCommandError names only `git fetch`.
    repo = os.path.join(_clones(tmp_path), "upd")
    subprocess.run([REAL_GIT, "init", "-q", repo], check=True)
    subprocess.run([REAL_GIT, "-C", repo, "remote", "add", "origin", _missing(tmp_path)], check=True)
    message, log, failure = _logged_and_failure(lambda: _manager().clone_or_update(_missing(tmp_path), repo))
    assert "cmdline: git fetch" in message
    _assert_clean(tmp_path, log, failure)


# --- the activities ------------------------------------------------------------------------------

def test_a_failed_clone_in_the_clone_activity_logs_no_command_line_or_dir(tmp_path):
    # investigate_activities._clone_at_commit -> _clone_repository_sync (already cut, from None)
    message, log, failure = _logged_and_failure(
        lambda: ia._clone_at_commit(_missing(tmp_path), "r", os.path.join(_clones(tmp_path), "act"), "a" * 40))
    assert message.startswith("Failed to clone repository: fatal: repository ")
    _assert_clean(tmp_path, log, failure)


def _hub(url):
    from investigator.core.config import Config
    with patch.object(Config, "ARCH_HUB_MODE", "git"), patch.object(Config, "ARCH_HUB_BASE_URL", "file:///hub-base"), \
            patch.object(Config, "ARCH_HUB_REPO_NAME", "hub"), patch.object(Config, "ARCH_HUB_FILES_DIR", ""), \
            patch.object(Config, "get_arch_hub_repo_url", staticmethod(lambda: url)), \
            patch.object(gm.GitRepositoryManager, "validate_github_token",
                         lambda self: {"status": "no_token", "message": "no token"}), \
            patch.object(ia.activity, "heartbeat", lambda *a: None), \
            patch.object(ia.activity, "in_activity", lambda: False), patch.object(ia.activity, "logger", LOG):
        return asyncio.run(ia.save_to_arch_hub([{"repo_name": "r", "arch_file_content": "x"}]))


def _hub_origin(tmp_path):
    origin = str(tmp_path / "o" / "hub.git")
    subprocess.run([REAL_GIT, "init", "-q", "--bare", origin], check=True)
    return origin


def test_a_failed_hub_clone_logs_no_command_line_or_dir(tmp_path):
    message, log, failure = _logged_and_failure(lambda: _hub(_missing(tmp_path)))
    assert message.startswith("Failed to save architecture files: Failed to clone repository: fatal: repository ")
    _assert_clean(tmp_path, log, failure)


@pytest.mark.parametrize("step, env, said", [
    ("add", {"FAIL": "add"}, "git add failed: "),
    ("checkout -b", {"FAIL": "checkout", "DETACHED": "1"}, "git checkout failed: "),
    ("commit", {"FAIL": "commit"}, "Failed to commit changes: "),
])
def test_a_failed_local_hub_step_says_gits_reason_without_command_line_or_dir(step, env, said, tmp_path, monkeypatch):
    # investigate_activities.save_to_arch_hub: git add, git checkout -b main, git commit in the hub clone
    origin = _hub_origin(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    message, log, failure = _logged_and_failure(lambda: _hub(origin))
    assert message == f"Failed to save architecture files: {said}fatal: Unable to create '<clone dir>/.git/index.lock'"
    _assert_clean(tmp_path, message, log, failure)


def test_the_hub_save_still_pushes_when_no_step_fails(tmp_path):
    origin = _hub_origin(tmp_path)
    assert _hub(origin)["status"] == "success"
    log = subprocess.run([REAL_GIT, "-C", origin, "log", "--format=%s", "main"], capture_output=True, text=True)
    assert log.stdout.strip() == "Update r.arch.md"


# --- round 2: the hub's local steps share _run_git's masking and bound; the two activity cuts ---------

HUB_PW = "FAKEhub/pw+9x7Q"  # fake


def _secret_forms():
    import base64
    from urllib.parse import quote
    return {"plain": HUB_PW, "pct": quote(HUB_PW, safe=""), "b64": base64.b64encode(HUB_PW.encode()).decode()}


def _secret_hub(tmp_path):
    """A hub URL with a (fake) password whose host git never contacts: the global config rewrites it to
    a local bare repo (insteadOf), so git uses the file transport only."""
    from urllib.parse import quote
    origin = _hub_origin(tmp_path)
    url = f"https://hubuser:{quote(HUB_PW, safe='')}@example.invalid/org/hub.git"
    with open(os.environ["GIT_CONFIG_GLOBAL"], "a") as f:
        f.write(f'[url "{origin}"]\n\tinsteadOf = {url}\n')
    return url


def _assert_no_secret(*texts):
    for text in texts:
        for form, value in _secret_forms().items():
            assert value not in text, form


@pytest.mark.parametrize("fail, env, said", [
    ("add", {}, "git add failed: "),
    ("checkout", {"DETACHED": "1"}, "git checkout failed: "),
    ("commit", {}, "Failed to commit changes: "),
])
def test_a_hub_step_masks_the_hub_urls_password_in_gits_text(fail, env, said, tmp_path, monkeypatch):
    url = _secret_hub(tmp_path)
    forms = _secret_forms()
    monkeypatch.setenv("SAY", f"plain {forms['plain']} pct {forms['pct']} b64 {forms['b64']}")
    monkeypatch.setenv("FAIL", fail)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    message, log, failure = _logged_and_failure(lambda: _hub(url))
    assert message.startswith(f"Failed to save architecture files: {said}error: plain ")
    assert "Unable to create '<clone dir>/.git/index.lock'" in message
    _assert_no_secret(message, log, failure)
    _assert_clean(tmp_path, message, log, failure)


def test_a_hub_commit_hook_that_prints_the_password_shows_none_of_it(tmp_path):
    # A real pre-commit hook (core.hooksPath), not the fake git: git's own stderr of the hub commit.
    url = _secret_hub(tmp_path)
    forms = _secret_forms()
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(
        f"#!/bin/sh\necho 'remote: {forms['plain']}' >&2\necho 'remote: {forms['pct']}' >&2\n"
        f"echo 'fatal: hook says {forms['b64']} in '\"$PWD\" >&2\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    with open(os.environ["GIT_CONFIG_GLOBAL"], "a") as f:
        f.write(f"[core]\n\thooksPath = {hooks}\n")
    message, log, failure = _logged_and_failure(lambda: _hub(url))
    assert message.startswith("Failed to save architecture files: Failed to commit changes: remote: ")
    assert message.endswith(" in <clone dir>")
    _assert_no_secret(message, log, failure)
    _assert_clean(tmp_path, message, log, failure)


def test_a_hung_hub_step_ends_at_its_bound_with_no_command_line(tmp_path, monkeypatch):
    monkeypatch.setattr(ia, "GIT_LOCAL_TIMEOUT_SECONDS", 1)
    monkeypatch.setenv("HANG", "add")
    message, log, failure = _logged_and_failure(lambda: _hub(_hub_origin(tmp_path)))
    assert message == "Failed to save architecture files: git add failed: git timed out after 1 s; it was killed"
    _assert_clean(tmp_path, log, failure)


def test_a_timed_out_checkout_of_the_runs_commit_logs_no_command_line_or_dir(tmp_path, monkeypatch):
    # investigate_activities._clone_at_commit: its TimeoutExpired is `git -C <dir> checkout ...`
    origin = str(tmp_path / "o" / "src")
    subprocess.run([REAL_GIT, "init", "-q", origin], check=True)
    subprocess.run([REAL_GIT, "-C", origin, "commit", "-q", "--allow-empty", "-m", "c"], check=True)
    commit = subprocess.run([REAL_GIT, "-C", origin, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(ia, "GIT_LOCAL_TIMEOUT_SECONDS", 1)
    monkeypatch.setenv("HANG", "checkout")
    message, log, failure = _logged_and_failure(
        lambda: ia._clone_at_commit(origin, "r", os.path.join(_clones(tmp_path), "pin"), commit))
    assert message == "Failed to clone repository: a git command timed out after 1 s; it was killed"
    _assert_clean(tmp_path, log, failure)


def test_the_clone_activity_cuts_an_inner_error_that_is_not_cut(tmp_path, monkeypatch):
    # investigate_activities._clone_repository_sync: its own from None also covers an inner error that
    # chains a CalledProcessError (none does today; this is the guard for one that would).
    target = os.path.join(_clones(tmp_path), "sync")

    def uncut(self, url, target_dir):
        try:
            raise subprocess.CalledProcessError(128, ["git", "clone", "--", url, target_dir])
        except subprocess.CalledProcessError:
            raise Exception("Failed to clone repository: fatal: no")
    monkeypatch.setattr(gm.GitRepositoryManager, "clone_or_update", uncut)
    message, log, failure = _logged_and_failure(lambda: ia._clone_repository_sync(_missing(tmp_path), "r", target))
    assert message == "Failed to clone repository: fatal: no"
    _assert_clean(tmp_path, log, failure)


def test_a_failed_git_config_logs_gits_reason_not_the_command_line(tmp_path, monkeypatch):
    # git_manager.configure_git_user (the hub save's git config user.name/user.email)
    repo = os.path.join(_clones(tmp_path), "cfg")
    subprocess.run([REAL_GIT, "init", "-q", repo], check=True)
    monkeypatch.setenv("FAIL", "config")
    stream = io.StringIO()
    logger = logging.Logger("core24-config")
    logger.addHandler(logging.StreamHandler(stream))
    assert gm.GitRepositoryManager(logger).configure_git_user(repo, "Hub Bot", "bot@example.invalid") is False
    log = stream.getvalue()
    assert log == ("Failed to configure git user: git config user.name failed: "
                   "fatal: Unable to create '<clone dir>/.git/index.lock'\n")
    _assert_clean(tmp_path, log)
