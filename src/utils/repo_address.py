"""A repo address taken apart once, for a script that asks its server with a login or shows it."""

import re
from typing import NamedTuple
from urllib.parse import unquote_to_bytes, urlsplit

from utils.log_safety import without_userinfo

NOT_SHOWN = "(not shown: a part of this address may be a password)"

# The http(s) addresses that git, curl and Python all read in the same way. The one `@` ends the
# login: with an `@`, `/`, `?`, `#` or `\` anywhere else, a part of the password may be read as
# the server or the path.
_PLAIN = re.compile(r"https?://([\w.~%!$&'()*+,;=:^|{}<>\"`-]*@)?"        # login
                    r"([\w.-]+|\[[0-9a-fA-F:]+\])(:[1-9]\d{0,4})?"         # server
                    r"(/[\w.~%!$&'()*+,;=:/-]*)?", re.ASCII)               # path
# A local path, or an ssh address with a user name and no password.
_NO_PASSWORD = re.compile(r"[\w./~-]*|(ssh://)?[\w.-]+@[\w.-]+(:\d+)?[:/][\w./~-]*", re.ASCII)


class RepoAddress(NamedTuple):
    url: str                          # without the login
    server: tuple[str, str, int]      # scheme, host and port: a login for one goes to no other
    path: str
    login: tuple[bytes, bytes] | None  # user name and password, as git sends them


def read_address(address: str) -> RepoAddress | None:
    """The parts of an http(s) address, or None when there is doubt about which server git would ask."""
    if not _PLAIN.fullmatch(address):
        return None
    try:
        parts = urlsplit(address)
        port = parts.port or {"http": 80, "https": 443}[parts.scheme]
    except ValueError:
        return None
    if ':' in (parts.password or '') and '%' in parts.password:
        return None  # git leaves a %XX before a `:` as it is
    user, password = (unquote_to_bytes(part or "") for part in (parts.username, parts.password))
    if any(byte < 0x20 or byte == 0x7F for byte in user + password):
        return None  # git refuses a line break in a login
    return RepoAddress(url=f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}",
                       server=(parts.scheme, parts.hostname, port),
                       path=parts.path,
                       login=(user, password) if user or password else None)


def shown_address(address: str) -> str:
    """The address for the screen, with no part of a login in it."""
    if read_address(address) or _NO_PASSWORD.fullmatch(address):
        return without_userinfo(address)
    return NOT_SHOWN
