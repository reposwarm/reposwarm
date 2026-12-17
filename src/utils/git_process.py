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


# ANSI escape sequences (CSI, OSC, other ESC forms), each removed whole, any length: a CSI to its
# final byte, a string (OSC, DCS, SOS, PM, APC) to BEL, ESC or the text's end, an nF run to its final
# byte, any other ESC with the char after it. Only on the texts the patterns are matched on.
_ANSI = re.compile(r"[\x9b\udc9b][0-?]*[ -/]*[@-~]"          # 8-bit CSI (as text, or a byte that is not UTF-8)
                   r"|\x1b(?:\[[0-?]*[ -/]*[@-~]"          # CSI, any parameter bytes
                   r"|[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC, DCS, SOS, PM, APC strings
                   r"|[ -/]+[0-~]"                         # nF: charset `(B`, `#8`
                   r"|[0-~])?")                            # any other two-byte form
# What a form cut by the window start can leave at the window's start: the rest of a CSI or nF.
_CUT_FORM_REST = re.compile(r"\[?[0-?]*[ -/]*[0-~]")  # the `[` too, when only the ESC was cut
# C0 (not tab or line feed), DEL, C1 (U+0080-U+009F, NEL among them) and the Unicode line and
# paragraph separators (str.splitlines splits on them).
_CONTROL_CHARS = [chr(c) for c in (*range(0x00, 0x09), *range(0x0b, 0x20), *range(0x7f, 0xa0), 0x2028, 0x2029,
                                    *range(0xdc80, 0xdca0))]  # the last: C1 bytes that are not UTF-8
_DROP_CONTROL = {ord(c): None for c in _CONTROL_CHARS}
# The chars that start or end an escape sequence: kept in the shown text until the end (so removing a
# sequence never swallows text there), removed in all three texts the patterns are matched on.
_INTRODUCERS = "\x07\x1b\x9b\udc9b"
_DROP_CONTROL_BUT_INTRODUCERS = {k: v for k, v in _DROP_CONTROL.items() if chr(k) not in _INTRODUCERS}
_DROP_INTRODUCERS = {ord(c): None for c in _INTRODUCERS}
# The three matching texts: every form removed whole (the round-2 order); the same, but a two-byte
# `ESC x` keeps x when x could be a char of a secret (a letter, digit or one of `+/=_%-`), so `ESC`
# before a token never eats its first char; and only the introducers removed.
_ANSI_OR_INTRODUCER = re.compile(_ANSI.pattern + "|[" + _INTRODUCERS + "]")
_ANSI_KEEPING_TOKEN_CHARS = re.compile(_ANSI.pattern.replace("|[0-~])?", "|(?![0-9A-Za-z+/=_%-])[0-~])?")
                                       + "|[" + _INTRODUCERS + "]")
_INTRODUCER = re.compile("[" + _INTRODUCERS + "]")
# Between two characters of a secret, a line break (and git's `remote:` prefix of the next line,
# with up to _GAP_SPACES spaces or tabs: git pads server lines) is skipped, so a token split
# across lines is still masked.
_GAP_SPACES = 64
_GAP = rf"(?:\n(?:remote:[ \t]{{0,{_GAP_SPACES}}})?)?"
_GAP_MAX_LEN = len("\nremote:") + _GAP_SPACES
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
    """A regex for secret written plain, %-encoded (either hex case) or any mix, char by char: each
    char plain, or the %XX escapes of all its UTF-8 bytes in a row (`%C3%A4` for `ä`). A line break
    (_GAP) may sit between two chars, and inside or between the escapes of one char."""
    def esc(b: int) -> str:
        return "%" + _GAP + _GAP.join(f"[{h.lower()}{h.upper()}]" if h.isalpha() else h for h in f"{b:02X}")
    parts = [f"(?:{re.escape(ch)}|{_GAP.join(esc(b) for b in ch.encode('utf-8', 'surrogateescape'))})"
             for ch in secret]
    return _GAP.join(parts)


def _percent_reach(secret: str) -> int:
    """The longest text _percent_or_plain(secret) can match."""
    per_char = [max(len(ch), sum(3 + 2 * _GAP_MAX_LEN for _ in ch.encode("utf-8", "surrogateescape"))
                    + (len(ch.encode("utf-8", "surrogateescape")) - 1) * _GAP_MAX_LEN) for ch in secret]
    return sum(per_char) + (len(secret) - 1) * _GAP_MAX_LEN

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
    # reach: the longest text any pattern can match.
    reach = max([_percent_reach(s) for s in secrets] + [len(t) + (len(t) - 1) * _GAP_MAX_LEN for t in texts] + [0])
    # The SF-A rule below needs to know whether a secret could run on into git's own line words.
    words = any(w in x.lower() for x in secrets | texts for w in ("fatal", "error"))
    return [(re.compile(p), starts) for p, starts in patterns], reach, words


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


_WINDOW_MAX = 1 << 18  # the most raw text the scrub reads (256 KB), however much git wrote


def _strip(text: str, rx) -> tuple:
    """text without rx's matches, and the segment starts (in the result, in text) to map back."""
    out, res_at, src_at, pos, n = [], [], [], 0, 0
    for m in rx.finditer(text):
        if m.start() > pos:
            res_at.append(n)
            src_at.append(pos)
            out.append(text[pos:m.start()])
            n += m.start() - pos
        pos = m.end()
    if pos < len(text):
        res_at.append(n)
        src_at.append(pos)
        out.append(text[pos:])
    return "".join(out), res_at, src_at


def _back(i: int, res_at: list, src_at: list, end: int) -> int:
    """Where char i of a _strip result sits in its source; end for i past the result."""
    import bisect
    k = bisect.bisect_right(res_at, i) - 1
    if k < 0:
        return 0
    if k == len(res_at) - 1 and i >= res_at[k] + (end - src_at[k]):
        return end
    return src_at[k] + (i - res_at[k])


def _safe_stderr(err, env: dict, cmd=None):
    """git's stderr cut to its last GIT_STDERR_KEEP_CHARS characters, with every secret the worker
    holds masked and every URL userinfo (user:password@) masked by log_safety.without_userinfo (the
    repo's one rule).

    The secrets are the values of GIT_SECRET_ENV_NAMES in env (also without surrounding whitespace:
    a value read from a file may end in a newline) and the password of any URL in cmd. Each secret is
    masked written plain, %-encoded (either hex case or a mix; a char of several UTF-8 bytes as one
    run of escapes), and in base64 (standard and URL-safe, padded or not) at each of the three byte
    alignments, so also inside a longer encoded string such as a `user:secret` header value (the user
    part stays readable); any of these may be split by line breaks (_GAP), ANSI escapes or control
    chars. Not covered: other encodings (hex, double %-encoding, base32, JSON escapes, HTML entities),
    a secret split by other text, the last 1-2 base64 chars of an encoded secret (they carry a few of
    its bits), base64 runs shorter than _B64_MIN_CORE.

    Texts. Control chars (C0 but tab and line feed, DEL, C1, U+2028/9) other than the escape
    introducers (BEL, ESC, 8-bit CSI) are removed: the shown text, t0. The patterns run on three texts
    made from t0, and their match spans are mapped back to t0 and joined (so masking one secret never
    breaks the match of another):
    - every escape form removed whole, any length (_ANSI: a CSI to its final byte, a string to BEL,
      ESC or the end, `ESC x` with x), then the introducers: the round-2 order;
    - the same, but `ESC x` keeps x when x could be a char of a secret (`ESC` right before a token);
    - only the introducers removed (an escape whose last char is the secret's next char).
    Escape bodies are not removed from the shown text (only the introducers are, at the end), so an
    escape never swallows text there, a sign line included.

    Cost is bounded by the kept size, not by what a server sends: only a tail window is read.
    - reach: the longest text any secret pattern can match.
    - When the window cuts err, a zone at its start is dropped: the rest of a CSI or nF form
      (_CUT_FORM_REST), and all up to the window's first BEL or ESC (a cut OSC/DCS string runs to
      there). After the zone, each matching text reads as it would
      in the whole err. A match that began earlier ends within reach + 4 chars (4: a UTF-8 char the
      byte slice cut) of the zone's end in each matching text; start = the latest of those points
      in t0. Nothing before start is kept.
    - The window is the last reach + GIT_STDERR_KEEP_CHARS + 72 units of err (bytes or chars) at
      first. If less than GIT_STDERR_KEEP_CHARS of t0 lies after start, it grows 4x (straight to
      _WINDOW_MAX when nothing is kept), up to _WINDOW_MAX.
    - At the cap, with less than GIT_STDERR_KEEP_CHARS after start (the window is mostly escape or
      control text, or the zone took most of it): when no secret form holds `fatal` or `error`, the
      kept text starts at the first line of git's own that starts with `fatal: ` or `error: `, if
      that is earlier (a match runs past a line break only into chars of the secret). Otherwise fewer
      chars are kept, maybe none.
    - When the kept text does not begin at a line start, its first (partial) line follows the cut
      notice on the same line, masked up to its last `@` (the head of a cut password): it never
      starts a line, so it cannot pose as one of git's own `fatal:` lines.
    """
    from utils.log_safety import without_userinfo
    if not err:
        return err
    raw = isinstance(err, bytes)
    patterns, reach, words = _secret_patterns(env, cmd)
    size = reach + 8 + GIT_STDERR_KEEP_CHARS + 64
    while True:
        cut = len(err) > size
        piece = err[-size:] if cut else err
        t0 = (piece.decode("utf-8", "surrogateescape") if raw else piece).translate(_DROP_CONTROL_BUT_INTRODUCERS)
        if cut:
            # The zone a form cut by the window start can reach: the rest of a CSI or nF at the very
            # start, and, since a cut OSC/DCS/PM/APC body runs to the first BEL or ESC (as in _ANSI),
            # all up to the first BEL or ESC. Not kept, not matched on; matches across its end are
            # handled by `start`.
            m = _CUT_FORM_REST.match(t0)
            zone = m.end() if m else 0
            first = min((i for i in (t0.find(c, zone) for c in "\x07\x1b") if i >= 0), default=-1)
            if first >= 0:
                zone = first
            t0 = t0[zone:]
        texts = [_strip(t0, _ANSI_OR_INTRODUCER), _strip(t0, _ANSI_KEEPING_TOKEN_CHARS), _strip(t0, _INTRODUCER)]
        start = 0
        if cut:
            # A match that began before the zone's end ends within reach + 4 chars of it in each
            # matching text (4: a UTF-8 char the byte slice cut); nothing before that is kept.
            start = max(_back(reach + 4, r, src, len(t0)) for _, r, src in texts)
        if not cut or len(t0) - start >= GIT_STDERR_KEEP_CHARS or size >= _WINDOW_MAX:
            break
        # Nothing kept at all (the window is all escape or control text): go to the cap at once.
        size = _WINDOW_MAX if len(t0) <= start else min(size * 4, _WINDOW_MAX)
    if cut and len(t0) - start < GIT_STDERR_KEEP_CHARS and not words:
        # SF-A: the window is at its cap and holds little but escape or control text. A match can only
        # run past a line break into the next line's text, so if no secret holds `fatal` or `error`,
        # none runs into a line of git's own that starts with `fatal: ` or `error: `: keep from there.
        line = re.search(r"\n(?:fatal|error): ", t0)
        if line and line.start() + 1 < start:
            start = line.start() + 1

    def spans(t: str) -> list:
        found = []
        for pattern, starts in patterns:
            # A one-char `in` is a fast scan; the longer starts are tested only when it found one.
            if any(s[0] in t for s in starts) and any(s in t for s in starts):
                found += [m.span() for m in pattern.finditer(t) if m.end() > m.start()]
        return found

    def mask(t: str, texts: list, start: int = 0) -> str:
        """t with every match (in any of texts, mapped back to t) masked, from index start on."""
        found = sorted((_back(a, r, src, len(t)), _back(b - 1, r, src, len(t)) + 1)
                       for x, r, src in texts for a, b in spans(x))
        out, at = [], start
        for a, b in found:  # a match across start: nothing of it is kept
            if a < start < b:
                at = max(at, b)
        mask.begin = at
        for a, b in found:
            if b <= at:
                continue
            if a < at:  # overlaps the span just masked: widen it
                at = b
                continue
            out += [t[at:a], "***"]
            at = b
        return "".join(out) + t[at:]
    shown = mask(t0, texts, start)
    trimmed = cut or len(shown) > GIT_STDERR_KEEP_CHARS
    tail = shown[-GIT_STDERR_KEEP_CHARS:]
    if len(shown) > GIT_STDERR_KEEP_CHARS:
        at_line_start = shown[-GIT_STDERR_KEEP_CHARS - 1] == "\n"
    else:
        begin = mask.begin  # where the kept text really begins (after a match across start)
        at_line_start = not cut or (begin > 0 and t0[begin - 1] == "\n")
    if not trimmed:
        text = without_userinfo(tail)[-GIT_STDERR_KEEP_CHARS:]  # masking can widen the text
    else:
        sep = "\n"
        if not at_line_start:
            end = tail.find("\n")
            first, rest = (tail, "") if end < 0 else (tail[:end], tail[end:])
            at = first.rfind("@")
            tail, sep = ("***" + first[at:] if at >= 0 else first) + rest, " "
        body = without_userinfo(tail)
        if len(body) > GIT_STDERR_KEEP_CHARS:  # masking widened it: cut again, again mid-line
            body, sep = body[-GIT_STDERR_KEEP_CHARS:], " "
        # Masked again: a secret may match the cut line's own words or count.
        notice = f"[{len(err) - len(body)} earlier characters cut]"
        text = mask(notice, [(notice, [0], [0])]) + sep + body
    text = text.translate(_DROP_INTRODUCERS)
    return text.encode("utf-8", "surrogateescape") if raw else text
