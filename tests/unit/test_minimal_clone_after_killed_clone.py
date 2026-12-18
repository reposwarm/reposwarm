"""The minimal clone is the last fallback after two killed clones, so it must start from an empty
dir: a killed `git clone` can leave a `.git` that already has `origin` (AUD-CORE-9)."""

import logging
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from investigator.core import git_manager as gm  # noqa: E402


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_the_minimal_clone_works_in_a_dir_a_killed_clone_left_behind(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    git("init", "-q", "-b", "main", cwd=source)
    (source / "app.py").write_text("print('hi')\n")
    git("add", ".", cwd=source)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one", cwd=source)

    # What a killed `git clone` leaves: a repo with `origin` set and a half-written file.
    target = tmp_path / "target"
    target.mkdir()
    git("init", "-q", cwd=target)
    git("remote", "add", "origin", str(source), cwd=target)
    (target / "half-written.txt").write_text("left by the killed clone\n")

    manager = gm.GitRepositoryManager(logging.getLogger("t"))

    assert manager._minimal_clone_fallback(str(source), str(target)) == str(target)
    assert git("rev-parse", "HEAD", cwd=target) == git("rev-parse", "HEAD", cwd=source)
    assert sorted(os.listdir(target)) == [".git", "app.py"]
