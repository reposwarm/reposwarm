"""The git logins the worker has in its environment."""

import os
import re


def git_login(secret_name: str, username: str | None = None) -> tuple[str | None, str | None]:
    """The user name and the token or password that git uses for the secret in secret_name.

    A secret made from a file may have more lines (an old token, a note). The HTTP libraries refuse
    a header with a line break, and their error text quotes the whole value.

    This reads the lines as git reads a credential helper's answer: the first line is the value,
    a later `username=...` or `password=...` line replaces it, and a line without `=` ends it.
    """
    login = {}
    for key, secret in (('username', username), ('password', os.getenv(secret_name))):
        for line in re.split(r'\r*\n|\r', f"{key}={(secret or '').strip()}"):
            field, equals, value = line.partition('=')
            if not equals:
                break
            login[field] = value.strip()
    return login['username'] or None, login['password'] or None
