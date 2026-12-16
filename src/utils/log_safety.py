"""Text for logs and errors with no URL userinfo (`user:password@`)."""

import logging
import re

# A bare `word@` (scp-style `user:pw@host:path`, or `user:pw@host` with no scheme); a word has
# no whitespace, `/`, `@` or quote, so a quoted repr keeps its quote. It starts only where such
# a run starts, so the scan stays one pass.
# Over-redacts e-mail addresses, which is fine for a log line.
_BARE_USERINFO = re.compile(r"(?<![^\s/@'\"])[^\s/@'\"]+@")
# What follows a `://` up to a space, `/`, quote or `<>`. With no `@` left in it, a cut text
# (pydantic's `HTTPS://u:pass...host`, a URL broken by a newline) may still hold a password:
# such a run with `...` in it, or a `:` not followed by digits only (a port), becomes `***`.
_AUTHORITY = re.compile(r"://([^\s/'\"<>]*)")
_PORT_ONLY = re.compile(r"[^:]*(:\d*)?")


def _cut_authority(m: "re.Match[str]") -> str:
    run = m.group(1)
    if "@" in run or ("..." not in run and _PORT_ONLY.fullmatch(run)):
        return m.group(0)
    return "://***"


def _line_without_scheme_userinfo(line: str) -> str:
    """From the first `://` to the last `@` of the line becomes `***`.

    The userinfo of a URL may hold quotes, spaces, `<>`, `/` or `@` when it was typed
    raw, so the cut does not stop at any of them. Over-redacts text between two URLs
    on one line, which is fine for a log line.
    """
    at = line.rfind("@")
    start = line.find("://")
    if at < 0 or start < 0 or start > at:
        return line
    return f"{line[:start + 3]}***{line[at:]}"


def without_userinfo(text: object, limit: int | None = None) -> str:
    """str(text) with every URL userinfo replaced by `***`, then cut to limit chars.

    The one rule for any text the worker logs or raises that may hold a repo URL.
    """
    s = "\n".join(_line_without_scheme_userinfo(line) for line in str(text).split("\n"))
    s = _AUTHORITY.sub(_cut_authority, s)
    s = _BARE_USERINFO.sub("***@", s)
    return s if limit is None else s[:limit]


def tail_without_userinfo(text: str, keep: int) -> str:
    """The last keep chars of text after without_userinfo, in time bounded by keep (not by
    len(text)): only those chars are read.

    The cut may land inside a userinfo whose `://` is cut away, so the first (partial) line of
    the tail is masked up to its last `@` before the rule runs: no head of a password is kept.
    That over-masks the cut line when it is a plain line with an `@`.
    """
    if len(text) <= keep:
        return without_userinfo(text)[-keep:]   # masking can widen the text
    tail = text[-keep:]
    end = tail.find("\n")
    first, rest = (tail, "") if end < 0 else (tail[:end], tail[end:])
    at = first.rfind("@")
    if at >= 0:
        first = "***" + first[at:]
    return without_userinfo(first + rest)[-keep:]


def _plain(value: object) -> str:
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__} that cannot be shown>"


class UserinfoFilter(logging.Filter):
    """Backstop on a log handler: the whole formatted record, traceback included, goes
    through without_userinfo, for values that are not URLs by design but can hold one
    (a repo name typed as a URL, a workflow id built from it, a library's traceback)."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Never raises into the logging caller (in workflow code that would fail the task): a
        # record that does not format (wrong %-args, a __str__ that raises) is logged as its
        # msg and each arg read on its own, through the same rule.
        try:
            message = record.getMessage()
        except Exception:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            message = " ".join([_plain(record.msg), "[log args did not format:"]
                               + [_plain(arg) for arg in args if arg is not None]) + "]"
        record.msg = without_userinfo(message)
        record.args = None
        try:
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = without_userinfo(record.exc_text)
        except Exception:
            record.exc_info, record.exc_text = None, "[traceback could not be shown]"
        try:
            if record.stack_info:
                record.stack_info = without_userinfo(record.stack_info)
        except Exception:
            record.stack_info = None
        return True
