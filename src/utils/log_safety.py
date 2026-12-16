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


class UserinfoFilter(logging.Filter):
    """Backstop on a log handler: the whole formatted record, traceback included, goes
    through without_userinfo, for values that are not URLs by design but can hold one
    (a repo name typed as a URL, a workflow id built from it, a library's traceback)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = without_userinfo(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = without_userinfo(record.exc_text)
        if record.stack_info:
            record.stack_info = without_userinfo(record.stack_info)
        return True
