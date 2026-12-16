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


class _GitGroups:
    """The process groups of one clone job's git commands, so they can all be killed.

    deadline (time.monotonic()) caps every command of the job: no command runs past it.
    """

    def __init__(self, deadline: Optional[float] = None) -> None:
        self.lock = threading.Lock()
        self.pgids = set()
        self.stopped = False
        self.deadline = deadline

    def kill(self) -> None:
        with self.lock:
            self.stopped = True
            pgids = list(self.pgids)
        for pgid in pgids:
            _kill_group(pgid)


def _kill_group(pgid: int) -> None:
    """SIGKILL a process group (git and the transport, pack and hook children it started); wait for it to go."""
    import signal
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return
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
    """
    groups = groups or _GitGroups()
    if groups.deadline is not None:
        timeout = min(timeout, groups.deadline - time.monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(cmd, 0)
    with groups.lock:
        if groups.stopped:
            raise RuntimeError("The clone was abandoned; no more git commands are run")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=text,
                                start_new_session=True)
        groups.pgids.add(proc.pid)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            # A timeout, or anything else (OverflowError for a huge timeout, a signal): git must
            # not keep running while the caller removes its dir.
            _kill_group(proc.pid)
            try:
                proc.communicate()
            except Exception:
                pass
            raise
    finally:
        with groups.lock:
            groups.pgids.discard(proc.pid)
    if groups.stopped:
        raise RuntimeError("The clone was abandoned; its git command was killed")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
