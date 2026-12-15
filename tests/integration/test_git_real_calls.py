"""
Real GitPython calls against a local bare repository (no network, no mocks).

Covers the calls our code makes: git.Repo(), Repo.clone_from(url, dir),
remotes.origin.fetch()/pull(), head.commit, active_branch, is_dirty and
GitCommandError handling. Guards GitPython upgrades (3.2.x hardened clone and
config handling).
"""

import os
import subprocess
import sys
from unittest.mock import Mock

import git
import pytest

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'src'))

from investigator.core.git_manager import GitRepositoryManager
from activities.investigation_cache_activities import (
    _get_current_branch,
    _get_latest_commit,
    _has_uncommitted_changes,
)

TOKEN_ENV = ['GITHUB_TOKEN', 'CODECOMMIT_USERNAME', 'CODECOMMIT_PASSWORD', 'GITLAB_TOKEN',
             'BITBUCKET_USERNAME', 'BITBUCKET_APP_PASSWORD', 'AZURE_DEVOPS_PAT']


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(work, name, text):
    with open(os.path.join(work, name), 'w') as f:
        f.write(text)
    _git(work, 'add', name)
    _git(work, 'commit', '-q', '-m', f'add {name}')
    _git(work, 'push', '-q', 'origin', 'HEAD:main')
    return _git(work, 'rev-parse', 'HEAD')


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A bare 'remote' on main with one commit, plus a work clone to push from."""
    # Isolate git config: never read or write the user's ~/.gitconfig.
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(home / '.gitconfig'))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_TERMINAL_PROMPT', '0')
    for k in TOKEN_ENV:
        monkeypatch.delenv(k, raising=False)
    _git(tmp_path, 'config', '--global', 'user.name', 'test')
    _git(tmp_path, 'config', '--global', 'user.email', 'test@example.com')
    _git(tmp_path, 'config', '--global', 'init.defaultBranch', 'main')

    bare = tmp_path / 'remote.git'
    _git(tmp_path, 'init', '-q', '--bare', str(bare))
    work = tmp_path / 'pusher'
    _git(tmp_path, 'clone', '-q', str(bare), str(work))
    first = _commit(work, 'README.md', 'hello\n')
    return {'bare': str(bare), 'work': str(work), 'first': first, 'tmp': tmp_path}


@pytest.fixture
def manager():
    return GitRepositoryManager(Mock())


def test_clone_from_local_path(remote, manager):
    target = str(remote['tmp'] / 'clone')
    assert manager._clone_repository(remote['bare'], target) == target
    assert _get_latest_commit(target) == remote['first']
    assert _get_current_branch(target) == 'main'
    assert _has_uncommitted_changes(target) is False


def test_clone_from_file_url(remote, manager):
    target = str(remote['tmp'] / 'clone')
    manager._clone_repository('file://' + remote['bare'], target)
    assert git.Repo(target).head.commit.hexsha == remote['first']


def test_clone_into_existing_non_empty_dir_replaces_it(remote, manager):
    target = remote['tmp'] / 'clone'
    target.mkdir()
    (target / 'stale.txt').write_text('old')
    manager._clone_repository(remote['bare'], str(target))
    assert not (target / 'stale.txt').exists()
    assert (target / 'README.md').exists()


def test_update_existing_repo_fetches_and_pulls(remote, manager):
    target = str(remote['tmp'] / 'clone')
    manager.clone_or_update(remote['bare'], target)
    second = _commit(remote['work'], 'b.txt', 'b\n')

    assert manager._is_existing_repo(target)
    manager.clone_or_update(remote['bare'], target)
    assert _get_latest_commit(target) == second


def test_update_shallow_clone_pulls(remote, manager):
    target = str(remote['tmp'] / 'shallow')
    # Our shallow fallback needs a file:// URL for --depth to apply locally.
    manager._shallow_clone_fallback('file://' + remote['bare'], target)
    assert os.path.exists(os.path.join(target, '.git', 'shallow'))
    second = _commit(remote['work'], 'c.txt', 'c\n')
    manager._update_repository(target, remote['bare'])
    assert _get_latest_commit(target) == second


def test_dirty_and_detached_states(remote, manager):
    target = str(remote['tmp'] / 'clone')
    manager._clone_repository(remote['bare'], target)
    with open(os.path.join(target, 'new.txt'), 'w') as f:
        f.write('x')
    assert _has_uncommitted_changes(target) is True
    _git(target, 'checkout', '-q', '--detach')
    assert _get_current_branch(target) == f"detached-{remote['first'][:8]}"


def test_clone_failure_with_credentials_in_url_is_sanitized(remote, manager, monkeypatch):
    secret = 'sekrit-token-123'
    monkeypatch.setattr(manager, 'github_token', secret)
    target = str(remote['tmp'] / 'clone')
    # Port 9 (discard) on loopback: connection refused, no network leaves the host.
    url = f'https://x-access-token:{secret}@127.0.0.1:9/org/repo.git'
    with pytest.raises(Exception) as exc:
        manager._clone_repository(url, target)
    assert 'Failed to clone repository' in str(exc.value)
    assert secret not in str(exc.value)


def test_update_with_missing_remote_raises_git_error_and_removes_dir(remote, manager):
    target = str(remote['tmp'] / 'clone')
    manager._clone_repository(remote['bare'], target)
    _git(target, 'remote', 'set-url', 'origin', str(remote['tmp'] / 'gone.git'))
    with pytest.raises(git.exc.GitCommandError):
        manager._update_repository(target, remote['bare'])
    assert not os.path.exists(target)
