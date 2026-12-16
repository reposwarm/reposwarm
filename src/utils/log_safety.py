"""Text for logs and results with no URL userinfo (`user:password@`)."""

import re

# `scheme://<anything up to the last @ before a space or quote>@`, then any other
# `word@` (scp-style `user:pw@host:path`). Over-redacts e-mail addresses and `/@scope`
# paths, which is fine for a log line.
_SCHEME_USERINFO = re.compile(r"://[^\s'\"<>]*@")
_BARE_USERINFO = re.compile(r"[^\s/'\"<>@]+@")
MAX_LOG_TEXT = 2000  # bounds the scrub (the first pattern backtracks per "://")


def without_userinfo(text: object, limit: int = MAX_LOG_TEXT) -> str:
    """str(text), cut to limit chars, with every URL userinfo replaced by `***`."""
    s = str(text)[:limit]
    return _BARE_USERINFO.sub("***@", _SCHEME_USERINFO.sub("://***@", s))
