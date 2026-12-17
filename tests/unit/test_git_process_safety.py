"""The small gaps of the killable git runner (CORE-19).

S1: no signal to a process group whose leader was already reaped. S2: a clone job stopped before
or while its thread runs leaves no dir. S4: git gets no inherited stdin. S5: git runs with
LC_ALL=C and LANGUAGE=C. S6: the stderr kept is capped and shows no secret or URL password.

Every stand-in for git is a shell that writes its own pid ($$) to a file first, so a test (and its
teardown) only ever touches the processes it started, by exact pid.
"""

import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from investigator.core import git_manager  # noqa: E402
from utils import git_process  # noqa: E402


@pytest.fixture
def pids(tmp_path):
    """A file each stand-in writes its pid to; at teardown any of them still alive is killed by pid."""
    path = tmp_path / "pids"
    path.write_text("")
    yield path
    for line in path.read_text().split():
        try:
            os.kill(int(line), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def sh(pids, body):
    return ["/bin/sh", "-c", f'echo $$ >> "{pids}"; {body}']


@pytest.fixture
def killpg_calls(monkeypatch):
    """Every os.killpg the runner sends (passed through), with whether the leader was reaped then."""
    calls = []
    real = os.killpg

    def spy(pgid, sig):
        calls.append((pgid, sig))
        return real(pgid, sig)
    monkeypatch.setattr(git_process.os, "killpg", spy)
    return calls


# --- S1: no signal after reap -------------------------------------------------------------------

def test_a_kill_landing_after_git_was_reaped_sends_no_signal(pids, killpg_calls, monkeypatch):
    """groups.kill() between communicate() (which reaped git) and the pid's removal: nothing is sent."""
    groups = git_process._GitGroups()
    real = git_process.subprocess.Popen

    class KillAfterReap(real):
        def communicate(self, *a, **kw):
            result = super().communicate(*a, **kw)
            assert self.returncode is not None  # reaped
            groups.kill()
            return result
    monkeypatch.setattr(git_process.subprocess, "Popen", KillAfterReap)
    with pytest.raises(RuntimeError, match="abandoned"):
        git_process._run_git(sh(pids, "exit 0"), 10, groups)
    assert killpg_calls == []


def test_output_that_is_not_utf8_neither_raises_nor_signals(pids, killpg_calls):
    """Text mode decodes with errors="replace" (CORE-23): bytes that are not UTF-8 never raise
    UnicodeDecodeError (before, communicate() raised after its wait()), and nothing is signalled."""
    result = git_process._run_git(sh(pids, r"printf '\377\376'"), 10, text=True)
    assert result.stdout == "\ufffd\ufffd"
    assert killpg_calls == []


def test_the_reap_waits_while_a_kill_checks_and_signals(pids, monkeypatch):
    """The leader exits while kill() is between its check and its signal: it is not reaped meanwhile.

    The signal is slowed by 0.6 s; git exits 0.1 s into that. Popen's reap must wait for kill()
    (both hold Popen's _waitpid_lock), so at the signal the leader still holds its pid.
    """
    groups = git_process._GitGroups()
    reaped_at_signal = []
    real = os.killpg

    def slow_killpg(pgid, sig):
        time.sleep(0.6)
        proc = next(iter(groups.procs.values()))
        reaped_at_signal.append(proc.returncode is not None)
        return real(pgid, sig)
    monkeypatch.setattr(git_process.os, "killpg", slow_killpg)
    errors = []
    t = threading.Thread(target=lambda: errors.append(pytest.raises(
        RuntimeError, git_process._run_git, sh(pids, "sleep 0.1"), 10, groups)))
    t.start()
    end = time.monotonic() + 5
    while not groups.procs and time.monotonic() < end:
        time.sleep(0.01)
    groups.kill()
    t.join(10)
    assert reaped_at_signal == [False]
    assert groups.procs == {}


def test_a_kill_while_git_runs_still_kills_its_whole_group(pids, killpg_calls):
    groups = git_process._GitGroups()
    out = []
    t = threading.Thread(target=lambda: out.append(pytest.raises(
        RuntimeError, git_process._run_git, sh(pids, "sleep 30 & sleep 30; wait"), 60, groups)))
    t.start()
    end = time.monotonic() + 5
    while len(pids.read_text().split()) < 1 and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.1)  # the child sleep has started
    leader = int(pids.read_text().split()[0])
    started = time.monotonic()
    groups.kill()
    t.join(10)
    assert time.monotonic() - started < 3
    assert killpg_calls == [(leader, signal.SIGKILL)]
    assert not git_process._group_alive(leader)


def test_a_timeout_still_kills_the_group(pids, killpg_calls):
    with pytest.raises(subprocess.TimeoutExpired):
        git_process._run_git(sh(pids, "sleep 30"), 0.3)
    leader = int(pids.read_text().split()[0])
    assert killpg_calls == [(leader, signal.SIGKILL)]
    assert not git_process._group_alive(leader)


# --- S2: no dir when the job was stopped --------------------------------------------------------

def test_a_job_stopped_before_its_thread_starts_makes_no_dir(tmp_path, monkeypatch):
    made = []
    real = git_manager.GitRepositoryManager._ensure_clean_directory
    monkeypatch.setattr(git_manager.GitRepositoryManager, "_ensure_clean_directory",
                        lambda self, d: (made.append(d), real(self, d)))
    groups = git_process._GitGroups()
    groups.kill()
    repo_dir = str(tmp_path / "clones" / "r_1")
    with pytest.raises(RuntimeError, match="abandoned before its thread started"):
        ia._clone_at_commit(str(tmp_path / "nosuch"), "r", repo_dir, None, groups)
    assert made == [] and not os.path.exists(repo_dir)


def test_a_job_stopped_while_its_thread_runs_removes_its_dir(tmp_path, monkeypatch):
    """The stop lands after the dir is made and before git starts (the activity may have stopped waiting)."""
    groups = git_process._GitGroups()
    real = git_manager.GitRepositoryManager._ensure_clean_directory

    def make_then_stop(self, d):
        real(self, d)
        assert os.path.isdir(d)
        groups.kill()
    monkeypatch.setattr(git_manager.GitRepositoryManager, "_ensure_clean_directory", make_then_stop)
    repo_dir = str(tmp_path / "clones" / "r_2")
    with pytest.raises(Exception, match="abandoned"):
        ia._clone_at_commit(str(tmp_path / "nosuch"), "r", repo_dir, None, groups)
    assert not os.path.exists(repo_dir)


def test_a_failed_clone_that_was_not_stopped_is_left_to_the_activity(tmp_path):
    """The thread removes its dir only when the job was stopped; other failures keep today's path."""
    repo_dir = str(tmp_path / "clones" / "r_3")
    with pytest.raises(Exception):
        ia._clone_at_commit(str(tmp_path / "nosuch"), "r", repo_dir, None, git_process._GitGroups())
    assert os.path.isdir(repo_dir)  # clone_repository_activity removes it on this path


# --- S4: no inherited stdin ---------------------------------------------------------------------

def test_git_gets_no_stdin_even_when_the_worker_has_an_open_pipe(pids):
    """fd 0 of this process is an open pipe for the test: a git child reading stdin must see EOF at once."""
    r, w = os.pipe()
    saved = os.dup(0)
    os.dup2(r, 0)
    try:
        started = time.monotonic()
        result = git_process._run_git(sh(pids, "cat; readlink /proc/$$/fd/0"), 5, text=True)
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(r)
        os.close(w)
    assert time.monotonic() - started < 3
    assert result.stdout.strip() == "/dev/null"


# --- S5: C locale -------------------------------------------------------------------------------

@pytest.mark.parametrize("env_given", [True, False])
def test_git_runs_with_the_c_locale(pids, monkeypatch, env_given):
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    env = {**os.environ} if env_given else None
    out = git_process._run_git(sh(pids, 'echo "$LC_ALL|$LANGUAGE|$LANG_KEPT"'), 5,
                               env={**env, "LANG_KEPT": "y"} if env else None, text=True).stdout
    assert out.strip() == ("C|C|y" if env_given else "C|C|")


@pytest.fixture
def fake_git(tmp_path, monkeypatch, pids):
    """`git` on PATH: a shell that records its pid, prints $FAKE_BULK x's and its auth failure to stderr,
    and exits 128."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f'#!/bin/sh\necho $$ >> "{pids}"\nhead -c "${{FAKE_BULK:-0}}" /dev/zero | tr "\\0" x >&2\n'
                                 '[ "$LC_ALL" = C ] || printf "Authentifizierung fehlgeschlagen\\n" >&2\n'
                                 '[ "$LC_ALL" = C ] && printf "fatal: Authentication failed for x\\n" >&2\n'
                                 'exit 128\n')
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return monkeypatch


def test_the_first_clone_reads_git_auth_failure_on_any_locale(tmp_path, fake_git):
    fake_git.setenv("LC_ALL", "de_DE.UTF-8")
    manager = git_manager.GitRepositoryManager(__import__("logging").getLogger("t"))
    with pytest.raises(Exception, match=r"the worker has none for this host .* \(git: fatal: Authentication failed"):
        manager._clone_repository("https://git.example.invalid/o/r.git", str(tmp_path / "c"))


def _git_speaks_german():
    try:
        out = subprocess.run(["git", "clone", "-q", "/nonexistent/x", "/nonexistent/y"], capture_output=True,
                             text=True, env={**os.environ, "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de"}).stderr
    except OSError:
        return False
    return "does not exist" not in out and bool(out)


@pytest.mark.skipif(not _git_speaks_german(), reason="no German locale or git translation on this host")
def test_real_git_speaks_english_under_a_german_locale(tmp_path, monkeypatch):
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    result = git_process._run_git(["git", "clone", "-q", str(tmp_path / "nosuch"), str(tmp_path / "c")], 10,
                                  text=True)
    assert result.returncode != 0 and "does not exist" in result.stderr


# --- S6: capped, masked stderr ------------------------------------------------------------------

def test_huge_stderr_is_cut_to_its_end(pids):
    body = ("head -c 30000000 /dev/zero | tr '\\0' x >&2; "
            "echo 'fatal: Authentication failed for x' >&2; exit 128")
    started = time.monotonic()
    err = git_process._run_git(sh(pids, body), 60, text=True).stderr
    assert len(err) < git_process.GIT_STDERR_KEEP_CHARS + 100
    assert err.startswith(f"[{30_000_035 - git_process.GIT_STDERR_KEEP_CHARS} earlier characters cut] ")  # the cut first line follows on the notice line
    assert err.endswith("fatal: Authentication failed for x\n")
    assert time.monotonic() - started < 20


def test_the_first_clone_error_text_is_capped(tmp_path, fake_git):
    fake_git.setenv("FAKE_BULK", "2000000")
    manager = git_manager.GitRepositoryManager(__import__("logging").getLogger("t"))
    with pytest.raises(Exception) as e:
        manager._clone_repository("https://git.example.invalid/o/r.git", str(tmp_path / "c"))
    assert len(str(e.value)) < 10_000
    assert "Authentication failed" in str(e.value)  # the end of stderr is kept


SECRET = "S3cr3tValue0123456789abcdef"


@pytest.mark.parametrize("name", git_process.GIT_SECRET_ENV_NAMES)
def test_no_secret_env_value_is_in_stderr(pids, name):
    err = git_process._run_git(sh(pids, f'echo "token is ${name}" >&2'), 5, env={**os.environ, name: SECRET},
                               text=True).stderr
    assert SECRET not in err and "token is ***" in err


def test_a_secret_from_the_worker_env_is_masked_too(pids, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SECRET)
    err = git_process._run_git(sh(pids, 'echo "$GITHUB_TOKEN" >&2'), 5, text=True).stderr
    assert SECRET not in err


@pytest.mark.parametrize("cut_inside", range(1, len(SECRET)))
def test_a_secret_cut_by_the_cap_leaves_no_part(cut_inside):
    """The cap lands inside the secret: no tail of it survives (masking runs before the cut)."""
    keep = git_process.GIT_STDERR_KEEP_CHARS
    text = "a" * 10 + SECRET + "b" * (keep - (len(SECRET) - cut_inside))
    out = git_process._safe_stderr(text, {"REPOSWARM_GIT_PASSWORD": SECRET})
    assert SECRET[cut_inside:] not in out


@pytest.mark.parametrize("url", ["https://user:pw-9f8e7d@host.example/o/r.git",
                                 "http://pw-9f8e7d@127.0.0.1:8080/r.git",
                                 "ssh://git:pw-9f8e7d@host.example:22/r.git"])
def test_no_url_password_is_in_stderr(pids, url):
    err = git_process._run_git(sh(pids, f"echo \"fatal: unable to access '{url}'\" >&2"), 5, text=True).stderr
    assert "pw-9f8e7d" not in err


@pytest.mark.parametrize("cut_inside", [1, 3, 6, 8, 10, 14])
def test_a_url_whose_scheme_the_cap_cut_still_loses_its_password(cut_inside):
    url = "https://user:pw-9f8e7d@host.example/o/r.git"
    keep = git_process.GIT_STDERR_KEEP_CHARS
    text = "a" * 10 + url + "b" * (keep - (len(url) - cut_inside))
    assert "pw-9f8e7d" not in git_process._safe_stderr(text, {})


def test_bytes_stderr_is_capped_and_masked_too(pids):
    err = git_process._run_git(sh(pids, f"head -c 100000 /dev/zero >&2; echo https://u:{SECRET}@h/ >&2; "
                                        f"echo $REPOSWARM_GIT_PASSWORD >&2"), 5,
                               env={**os.environ, "REPOSWARM_GIT_PASSWORD": SECRET + "x"}).stderr
    assert isinstance(err, bytes) and len(err) < git_process.GIT_STDERR_KEEP_CHARS + 100
    assert SECRET.encode() not in err


def test_the_helper_password_env_name_is_masked():
    """git_manager hands the password to git in this env var: the runner must mask its value."""
    assert git_manager._ENV_PASS in git_process.GIT_SECRET_ENV_NAMES


def test_stdout_is_not_cut(pids):
    out = git_process._run_git(sh(pids, "head -c 10000 /dev/zero | tr '\\0' x"), 5, text=True).stdout
    assert out == "x" * 10000


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_rev_parse_through_the_runner_still_works(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    result = git_process._run_git(["git", "-C", str(tmp_path / "r"), "rev-parse", "--git-dir"], 5, text=True)
    assert result.returncode == 0 and result.stdout.strip() == ".git"


# --- found by a blind review of the first head ---------------------------------------------------

def test_a_secret_inside_a_longer_one_hides_none_of_the_longer():
    env = {"REPOSWARM_GIT_PASSWORD": "abcdefgh", "GITHUB_TOKEN": "abcdefgh-XYZ12345"}
    assert "XYZ12345" not in git_process._safe_stderr("fatal: abcdefgh-XYZ12345\n", env)


def test_a_secret_read_with_a_trailing_newline_is_masked():
    out = git_process._safe_stderr("fatal: ghp_SECRET123 bad\n", {"GITHUB_TOKEN": "ghp_SECRET123\n"})
    assert "ghp_SECRET123" not in out


def test_a_secret_that_matches_the_cut_line_is_masked_there_too():
    out = git_process._safe_stderr("x" * 5000, {"GITHUB_TOKEN": "earlier", "GITLAB_TOKEN": "1000"})
    assert "earlier" not in out and "1000" not in out


def test_masking_does_not_widen_the_text_past_the_cap():
    keep = git_process.GIT_STDERR_KEEP_CHARS
    for text in ("a@" * 3000, "a@" * (keep // 2), "x" * keep):
        out = git_process._safe_stderr(text, {})
        assert len(out) <= keep + 40 and "a@" not in out


def test_a_process_that_left_the_group_and_holds_stderr_does_not_hold_the_timeout(pids):
    """setsid escapes the group (it is not killed, see CLAUDE.md), but the runner still returns in its bound."""
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        git_process._run_git(sh(pids, f"setsid sh -c 'echo $$ >> \"{pids}\"; exec sleep 20' & sleep 30"), 0.5)
    assert time.monotonic() - started < 0.5 + 2 * git_process.GIT_GROUP_EXIT_WAIT_SECONDS + 1
