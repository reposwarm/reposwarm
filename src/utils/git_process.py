"""Git commands that can be killed: each runs in a process group of its own (CORE-13, CORE-18).

Shared by the clone activity and GitRepositoryManager, so the first clone and every
later git step of a clone job are cut short the same way.
"""

import os
import re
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
             text: bool = False, url: Optional[str] = None) -> subprocess.CompletedProcess:
    """subprocess.run in a process group of its own: a timeout kills the whole group, not only git.

    The timeout is cut to the job's deadline. A command killed by groups.kill() raises
    RuntimeError, so a caller never reads that kill as git's own failure (an OOM kill is -9 too).
    git gets no stdin (/dev/null) and runs with LC_ALL=C and LANGUAGE=C, so callers' checks of
    git's English text ("Authentication failed", "Killed") match on any locale. The stderr
    returned is _safe_stderr's: secrets and URL passwords masked, then only its end kept. url: the
    remote's URL when argv names it only as `origin`, so its own password is masked too.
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
        # Bytes always: text mode would turn each CR into a line break before the scrub sees it (a
        # token split by CRs, or a server line made to start a line). Decoded after the scrub, with
        # errors="replace", so a server's non-UTF-8 bytes never raise UnicodeDecodeError.
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, start_new_session=True)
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
    err = _safe_stderr(err, env, list(cmd) + ([url] if url else []))
    if text:
        out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


# ANSI escape sequences (CSI, OSC, other ESC forms) and control bytes other than tab and line feed:
# removed before masking, so a token split by one of them is joined again.
_ANSI = re.compile(r"[\x9b\udc9b][0-?]*[ -/]*[@-~]"          # 8-bit CSI (as text, or a byte that is not UTF-8)
                   r"|\x1b(?:\[[0-?]*[ -/]*[@-~]"          # CSI, any parameter bytes (`:`, `<=>?`)
                   r"|[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC, DCS, SOS, PM, APC strings
                   r"|[ -/]+[0-~]"                         # nF: charset `(B`, `#8`
                   r"|[0-~])?")                            # any other two-byte form
# C0 (not tab or line feed), DEL, C1 (U+0080-U+009F, NEL among them) and the Unicode line and
# paragraph separators (str.splitlines splits on them).
_CONTROL_CHARS = [chr(c) for c in (*range(0x00, 0x09), *range(0x0b, 0x20), *range(0x7f, 0xa0), 0x2028, 0x2029,
                                    *range(0xdc80, 0xdca0))]  # the last: C1 bytes that are not UTF-8
_DROP_CONTROL = {ord(c): None for c in _CONTROL_CHARS}
# Between two characters of a secret, a line break (and git's `remote: ` prefix of the next line)
# is skipped, so a token split across lines is still masked.
_GAP = r"(?:\n(?:remote: ?)?)?"
_B64_MIN_CORE = 8  # an encoded run shorter than this is too common to mask (a short secret)


def _cmd_url_secrets(cmd) -> set:
    """The passwords of the URLs in a git command line (raw and unquoted): the URL's own password,
    which git sends as given and a server can echo."""
    from urllib.parse import unquote, urlsplit
    passwords = set()
    for arg in cmd or ():
        if not isinstance(arg, str) or "://" not in arg:
            continue
        try:
            parts = urlsplit(arg)
            if parts.password:
                passwords.update({parts.password, unquote(parts.password)})
        except ValueError:  # not parseable (e.g. `[h/x`): take `://user:password@` by hand
            for found in re.findall(r"://[^/@:\s]*:([^@\s]*)@", arg):
                passwords.update({found, unquote(found)})
    return passwords


def _percent_or_plain(secret: str) -> str:
    """A regex for secret written plain, %-encoded (either hex case) or any mix, char by char,
    each char allowed to be split from the next by a line break (_GAP)."""
    parts = []
    for ch in secret:
        # A line break may also split one %XX escape.
        alts = [re.escape(ch)] + ["%" + _GAP + _GAP.join(f"[{h.lower()}{h.upper()}]" if h.isalpha() else h
                                                         for h in f"{b:02X}")
                                  for b in ch.encode("utf-8", "surrogateescape")]
        parts.append("(?:" + "|".join(alts) + ")" if len(alts) > 1 else alts[0])
    return _GAP.join(parts)


def _base64_cores(raw: bytes) -> set:
    """The base64 runs (standard and URL-safe) that only raw's own bits decide, at each of the three
    byte alignments raw can sit at inside a longer encoded string; padding falls outside them."""
    import base64
    cores = set()
    n = len(raw)
    for k in range(3):
        enc = base64.b64encode(b"\0" * k + raw).decode()
        first, end = -(-8 * k // 6), (8 * (k + n)) // 6
        core = enc[first:end]
        if len(core) >= _B64_MIN_CORE:
            cores.update({core, core.translate(str.maketrans("+/", "-_"))})
    return cores


def _secret_patterns(env: dict, cmd) -> list:
    secrets = set()
    for name in GIT_SECRET_ENV_NAMES:
        value = env.get(name) or ""
        secrets.update(v for v in (value, value.strip()) if v)
    secrets.update(v for v in _cmd_url_secrets(cmd) if v)
    texts = set()
    for secret in secrets:
        raw = secret.encode("utf-8", "surrogateescape")
        # The bare secret's cores at the three byte alignments are also the secret's part of any
        # `user:secret` encoding (its bytes sit at one of the three alignments there), so masking them
        # masks the secret inside a header value too; the user part stays readable.
        texts.update(_base64_cores(raw))
    # Longest first, so a secret inside another hides none of it. Each with the short strings one of
    # which a match must start with: a text holding none of them is not scanned (fast `in` tests).
    patterns = [(_percent_or_plain(s), _starts(s, True)) for s in sorted(secrets, key=len, reverse=True)]
    patterns += [(_GAP.join(map(re.escape, t)), _starts(t, False)) for t in sorted(texts, key=len, reverse=True)]
    return [(re.compile(p), starts) for p, starts in patterns]


def _starts(secret: str, percent: bool) -> set:
    """What a match of secret's pattern starts with: its first char followed by its second, a line
    break or (percent) a `%`; or (percent) the %-encoded first byte in either hex case."""
    first, second = secret[0], secret[1:2]
    starts = {first + second, first + "\n"} if second else {first}
    if percent:
        starts.update({first + "%", "%\n"})
        code = f"%{first.encode('utf-8', 'surrogateescape')[0]:02X}"
        starts.update({code, code.lower(), code[:2] + code[2].lower(), code[:2].lower() + code[2]})
    return starts


def _safe_stderr(err, env: dict, cmd=None):
    """git's stderr with every secret the worker holds masked, then every URL userinfo (user:password@)
    masked by log_safety (the repo's one rule), then cut to its last GIT_STDERR_KEEP_CHARS characters.

    The secrets are the values of GIT_SECRET_ENV_NAMES in env and the password of any URL in cmd (the
    git command). ANSI escapes and control bytes (NUL, CR, ...; not tab or line feed) are removed
    first. Each secret is masked written plain, %-encoded (either hex case, or a mix), and in base64
    (standard and URL-safe, with or without padding) at each of the three byte alignments, so also
    inside a longer encoded string such as a `user:secret` header value (the user part stays
    readable); any of these may be split across lines. Not covered: other encodings (hex, double %-encoding, base32, JSON
    escapes), a secret split by other text, the last 1-2 base64 chars of an encoded secret (they carry
    a few of its bits), base64 runs shorter than _B64_MIN_CORE.

    The secrets are masked before the cut, so a cut never leaves part of one; longest first, so a
    secret inside another hides none of it; and each also without surrounding whitespace (a value read
    from a file may end in a newline). The userinfo rule (log_safety.tail_without_userinfo) reads only
    the kept tail and masks its cut first line up to its last `@`, so a cut never leaves the head of a
    password. The result, with its cut line, is at most GIT_STDERR_KEEP_CHARS plus that line.
    """
    from utils.log_safety import tail_without_userinfo
    if not err:
        return err
    raw = isinstance(err, bytes)
    text = err.decode("utf-8", "surrogateescape") if raw else err
    patterns = _secret_patterns(env, cmd)

    def mask(t: str) -> str:
        for pattern, starts in patterns:
            # A one-char `in` is a fast scan; the longer starts are tested only when it found one.
            if any(s[0] in t for s in starts) and any(s in t for s in starts):
                t = pattern.sub("***", t)
        return t
    if "\x1b" in text or "\x9b" in text or "\udc9b" in text:
        text = _ANSI.sub("", text)
    text = text.translate(_DROP_CONTROL)
    text = mask(text)
    total = len(text)
    text = tail_without_userinfo(text, GIT_STDERR_KEEP_CHARS)
    if total > GIT_STDERR_KEEP_CHARS:
        # Masked again: a secret may match the cut line's own words or count.
        text = mask(f"[{total - GIT_STDERR_KEEP_CHARS} earlier characters cut]\n") + text
    return text.encode("utf-8", "surrogateescape") if raw else text
