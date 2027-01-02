"""The git tokens, passwords and user names the worker has in its environment."""

import os


def git_secret(name: str, key: str = 'password') -> str | None:
    """The one line of a secret from the environment that git uses as its key, or None.

    A secret made from a file may have more lines (an old token, a note). The HTTP libraries refuse
    a header with a line break, and their error text quotes the whole value.

    git uses the first line, or a later `password=...` line, and stops at a line without `=`.
    """
    lines = (os.getenv(name) or '').strip().splitlines()
    if not lines:
        return None
    value = lines[0]
    for line in lines[1:]:
        if '=' not in line:
            break
        if line.startswith(f'{key}='):
            value = line.removeprefix(f'{key}=')
    return value.strip() or None
