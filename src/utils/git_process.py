"""Git commands that can be killed: each runs in a process group of its own (CORE-13, CORE-18).

Shared by the clone activity and GitRepositoryManager, so the first clone and every
later git step of a clone job are cut short the same way.
"""

import os
import subprocess
import threading
import time
from typing import Optional

GIT_GROUP_EXIT_WAIT_SECONDS = 5  # after a kill, wait this long for the group's processes to go
# The most of a git command's stderr kept (its end, where git's fatal line is): error text and logs
# carry it, and Temporal stores it as the failure (CORE-19).
GIT_STDERR_KEEP_CHARS = 4000
# The env vars whose values a git command's stderr must not show. REPOSWARM_GIT_PASSWORD is
# git_manager's credential-helper secret; the rest are the provider secrets git_manager reads.
GIT_SECRET_ENV_NAMES = ("REPOSWARM_GIT_PASSWORD", "GITHUB_TOKEN", "GITLAB_TOKEN", "CODECOMMIT_PASSWORD",
                        "BITBUCKET_APP_PASSWORD", "AZURE_DEVOPS_PAT")


class _GitGroups:
    """The process groups of one clone job's git commands, so they can all be killed.

    deadline (time.monotonic()) caps every command of the job: no command runs past it.
    """

    def __init__(self, deadline: Optional[float] = None) -> None:
        self.lock = threading.Lock()
        self.procs = {}  # pid (= pgid) -> Popen, while its git command runs
        self.stopped = False
        self.deadline = deadline

    def kill(self) -> None:
        with self.lock:
            self.stopped = True
            signalled = [proc.pid for proc in self.procs.values() if _signal_group(proc)]
        for pgid in signalled:
            _wait_group_gone(pgid)


def _signal_group(proc: subprocess.Popen) -> bool:
    """SIGKILL proc's process group (git and the transport, pack and hook children it started), only
    while proc, the group's leader, is not reaped (CORE-19).

    An unreaped leader (running or a zombie) holds its pid, so the pgid is still this git's group.
    Once reaped, the number may be reused, so nothing is sent. Popen reaps only while it holds its
    own _waitpid_lock (wait() and poll(), as communicate() uses them), so the check and the signal
    hold it too: no reap can land between them. False if nothing was sent.
    """
    import signal
    lock = proc._waitpid_lock
    # The lock is held for long only by a wait() with no timeout, which ends when the leader exits
    # (the except path of _run_git, after its own kill). If it is still held, nothing is sent.
    if not lock.acquire(timeout=GIT_GROUP_EXIT_WAIT_SECONDS):
        return False
    try:
        if proc.returncode is not None:
            return False
        os.killpg(proc.pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    finally:
        lock.release()


def _kill_group(proc: subprocess.Popen) -> None:
    """_signal_group, then wait for the group's processes to go."""
    if _signal_group(proc):
        _wait_group_gone(proc.pid)


def _wait_group_gone(pgid: int) -> None:
    deadline = time.monotonic() + GIT_GROUP_EXIT_WAIT_SECONDS
    while time.monotonic() < deadline and _group_alive(pgid):
        time.sleep(0.05)


def _group_alive(pgid: int) -> bool:
    """Whether a process of the group still runs. A killed child of git is re-parented and may stay
    a zombie until its new parent reaps it; it no longer runs, so /proc (Linux) skips zombies."""
    if not os.path.isdir("/proc/self"):
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if fields[2] == str(pgid) and fields[0] != "Z":  # state, ppid, pgrp
            return True
    return False


def _run_git(cmd: list, timeout: float, groups: Optional[_GitGroups] = None, env=None,
             text: bool = False) -> subprocess.CompletedProcess:
    """subprocess.run in a process group of its own: a timeout kills the whole group, not only git.

    The timeout is cut to the job's deadline. A command killed by groups.kill() raises
    RuntimeError, so a caller never reads that kill as git's own failure (an OOM kill is -9 too).
    git gets no stdin (/dev/null) and runs with LC_ALL=C and LANGUAGE=C, so callers' checks of
    git's English text ("Authentication failed", "Killed") match on any locale. The stderr
    returned is _safe_stderr's: secrets and URL passwords masked, then only its end kept.
    """
    groups = groups or _GitGroups()
    if groups.deadline is not None:
        timeout = min(timeout, groups.deadline - time.monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(cmd, 0)
    with groups.lock:
        if groups.stopped:
            raise RuntimeError("The clone was abandoned; no more git commands are run")
        env = {**(os.environ if env is None else env), "LC_ALL": "C", "LANGUAGE": "C"}
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, text=text, start_new_session=True)
        groups.procs[proc.pid] = proc
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            # A timeout, or anything else (OverflowError for a huge timeout, a signal): git must
            # not keep running while the caller removes its dir. If communicate() raised after it
            # reaped git (a decode error), _kill_group sends nothing.
            _kill_group(proc)
            try:
                # Bounded: a process that left the group (setsid) may hold git's pipes open.
                proc.communicate(timeout=GIT_GROUP_EXIT_WAIT_SECONDS)
            except Exception:
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        pipe.close()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=GIT_GROUP_EXIT_WAIT_SECONDS)  # the killed leader
                except Exception:
                    pass
            raise
    finally:
        with groups.lock:
            groups.procs.pop(proc.pid, None)
    if groups.stopped:
        raise RuntimeError("The clone was abandoned; its git command was killed")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, _safe_stderr(err, env))


def _safe_stderr(err, env: dict):
    """git's stderr with the secret values of env masked, then every URL userinfo (user:password@)
    masked by log_safety (the repo's one rule), then cut to its last GIT_STDERR_KEEP_CHARS characters.

    The env secrets are masked before the cut, so a cut never leaves part of one; longest first,
    so a secret inside another hides none of it; and each also without surrounding whitespace (a
    value read from a file may end in a newline). The userinfo rule (log_safety.tail_without_userinfo)
    reads only the kept tail and masks its cut first line up to its last `@`, so a cut never
    leaves the head of a password and long stderr costs no more than short. The result, with its cut line, is at most
    GIT_STDERR_KEEP_CHARS plus that line.
    """
    from utils.log_safety import tail_without_userinfo
    if not err:
        return err
    raw = isinstance(err, bytes)
    text = err.decode("utf-8", "surrogateescape") if raw else err
    secrets = set()
    for name in GIT_SECRET_ENV_NAMES:
        value = env.get(name) or ""
        secrets.update(v for v in (value, value.strip()) if v)
    secrets = sorted(secrets, key=len, reverse=True)

    def mask(t: str) -> str:
        for secret in secrets:
            t = t.replace(secret, "***")
        return t
    text = mask(text)
    total = len(text)
    text = tail_without_userinfo(text, GIT_STDERR_KEEP_CHARS)
    if total > GIT_STDERR_KEEP_CHARS:
        # Masked again: a secret may match the cut line's own words or count.
        text = mask(f"[{total - GIT_STDERR_KEEP_CHARS} earlier characters cut]\n") + text
    return text.encode("utf-8", "surrogateescape") if raw else text
