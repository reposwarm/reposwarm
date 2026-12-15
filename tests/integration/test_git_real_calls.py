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


# --- Credentials over a real HTTPS git server (CORE-1: core-3, core-9) -------
#
# A local HTTPS server runs `git http-backend` and requires HTTP basic auth.
# GITLAB_HOST=127.0.0.1 makes the GitLab token belong to that host, so the
# token-for-the-right-host path runs end to end; the same server reached as
# "localhost" is a different host and must never see the token.

import base64
import http.server
import shutil
import ssl
import threading

GOOD = 'glpat-GOOD-0123456789'
OTHER = 'glpat-OTHER-9876543210'


class _GitHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        srv = self.server
        auth = self.headers.get('Authorization', '')
        host = self.headers.get('Host', '')
        srv.seen.append((host.split(':')[0], auth))
        if self.path.startswith('/redirect/'):
            self.send_response(301)
            self.send_header('Location', f'https://localhost:{srv.server_port}/{self.path[len("/redirect/"):]}')
            self.end_headers()
            return
        if auth != 'Basic ' + base64.b64encode(f'oauth2:{srv.token}'.encode()).decode():
            self.send_response(401)
            self.send_header('WWW-Authenticate', 'Basic realm="git"')
            self.end_headers()
            return
        path, _, query = self.path.partition('?')
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        env = {
            'PATH': os.environ['PATH'], 'GIT_PROJECT_ROOT': srv.root, 'GIT_HTTP_EXPORT_ALL': '1',
            'REQUEST_METHOD': self.command, 'PATH_INFO': path, 'QUERY_STRING': query,
            'CONTENT_TYPE': self.headers.get('Content-Type', ''), 'CONTENT_LENGTH': str(len(body)),
            'REMOTE_USER': 'oauth2', 'GIT_CONFIG_NOSYSTEM': '1', 'HOME': srv.root,
        }
        if self.headers.get('Git-Protocol'):
            env['GIT_PROTOCOL'] = self.headers['Git-Protocol']
        out = subprocess.run(['git', 'http-backend'], input=body, env=env, capture_output=True).stdout
        head, _, payload = out.partition(b'\r\n\r\n')
        status = 200
        headers = []
        for line in head.decode().split('\r\n'):
            k, _, v = line.partition(':')
            if k.lower() == 'status':
                status = int(v.split()[0])
            elif k:
                headers.append((k, v.strip()))
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _serve


def _start_server(tmp_path, name, bare, token):
    certdir = tmp_path / f'cert-{name}'
    certdir.mkdir()
    subprocess.run(
        ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost',
         '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
         '-keyout', str(certdir / 'key.pem'), '-out', str(certdir / 'cert.pem')],
        check=True, capture_output=True)
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _GitHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(certdir / 'cert.pem'), str(certdir / 'key.pem'))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    srv.root = os.path.dirname(bare)
    srv.token = token
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, str(certdir / 'cert.pem')


@pytest.fixture
def https_remote(remote, monkeypatch):
    """The bare remote served over HTTPS with basic auth; GitLab token = GOOD for 127.0.0.1."""
    if shutil.which('openssl') is None:
        pytest.skip('openssl not installed')
    _git(remote['bare'], 'config', 'http.receivepack', 'true')
    _git(remote['bare'], 'config', 'uploadpack.allowFilter', 'true')
    srv, cert = _start_server(remote['tmp'], 'a', remote['bare'], GOOD)
    monkeypatch.setenv('GIT_SSL_CAINFO', cert)
    monkeypatch.setenv('GITLAB_HOST', '127.0.0.1')
    monkeypatch.setenv('GITLAB_TOKEN', GOOD)
    # A user helper in the isolated global config: our token must never reach it.
    leak = remote['tmp'] / 'home' / 'user-helper-store'
    _git(remote['tmp'], 'config', '--global', 'credential.helper', f'store --file={leak}')
    remote.update(srv=srv, url=f'https://127.0.0.1:{srv.server_port}/remote.git', leak=leak,
                  gitconfig=remote['tmp'] / 'home' / '.gitconfig')
    yield remote
    srv.shutdown()


def _tokens_seen(srv, host):
    assert any(h == host for h, _ in srv.seen), f'server was never reached as {host}'
    return [a for h, a in srv.seen if h == host and a]


def test_private_clone_sends_token_only_to_its_host(https_remote):
    r = https_remote
    before = r['gitconfig'].read_bytes()
    m = GitRepositoryManager(Mock())
    target = str(r['tmp'] / 'clone')
    assert m.clone_or_update(r['url'], target) == target
    assert _get_latest_commit(target) == r['first']
    assert _tokens_seen(r['srv'], '127.0.0.1')
    # core-9: the user's global git config is byte-identical, and their helper got nothing.
    assert r['gitconfig'].read_bytes() == before
    assert not r['leak'].exists()
    # Nothing about the credential is left in the clone's own config or remote URL.
    cfg = open(os.path.join(target, '.git', 'config')).read()
    assert GOOD not in cfg and 'helper' not in cfg


def test_wrong_host_gets_no_token(https_remote):
    r = https_remote
    m = GitRepositoryManager(Mock())
    url = r['url'].replace('127.0.0.1', 'localhost')  # same server, different host
    with pytest.raises(Exception) as exc:
        m.clone_or_update(url, str(r['tmp'] / 'clone'))
    assert GOOD not in str(exc.value)
    assert _tokens_seen(r['srv'], 'localhost') == []


def test_redirect_to_other_host_gets_no_token(https_remote):
    r = https_remote
    m = GitRepositoryManager(Mock())
    url = r['url'].replace('/remote.git', '/redirect/remote.git')
    with pytest.raises(Exception):
        m.clone_or_update(url, str(r['tmp'] / 'clone'))
    assert _tokens_seen(r['srv'], 'localhost') == []


def test_wrong_token_error_does_not_contain_token(https_remote, monkeypatch):
    r = https_remote
    monkeypatch.setenv('GITLAB_TOKEN', 'glpat-WRONG-555')
    m = GitRepositoryManager(Mock())
    with pytest.raises(Exception) as exc:
        m.clone_or_update(r['url'], str(r['tmp'] / 'clone'))
    assert 'glpat-WRONG-555' not in str(exc.value)
    assert 'glpat-WRONG-555' not in str(m.logger.mock_calls)


def test_fetch_and_pull_path_uses_token(https_remote):
    r = https_remote
    m = GitRepositoryManager(Mock())
    target = str(r['tmp'] / 'clone')
    m.clone_or_update(r['url'], target)
    second = _commit(r['work'], 'd.txt', 'd\n')
    r['srv'].seen.clear()
    m.clone_or_update(r['url'], target)  # existing repo -> _update_repository
    assert _get_latest_commit(target) == second
    assert _tokens_seen(r['srv'], '127.0.0.1')


def test_shallow_and_minimal_fallbacks_use_token(https_remote):
    r = https_remote
    m = GitRepositoryManager(Mock())
    shallow = str(r['tmp'] / 'shallow')
    m._shallow_clone_fallback(r['url'], shallow)
    assert _get_latest_commit(shallow) == r['first']
    minimal = str(r['tmp'] / 'minimal')
    m._minimal_clone_fallback(r['url'], minimal)
    assert _get_latest_commit(minimal) == r['first']
    assert not r['leak'].exists()


def test_push_uses_token_without_global_config(https_remote):
    r = https_remote
    before = r['gitconfig'].read_bytes()
    m = GitRepositoryManager(Mock())
    target = str(r['tmp'] / 'clone')
    m.clone_or_update(r['url'], target)
    _git(target, 'checkout', '-q', '-B', 'main')
    with open(os.path.join(target, 'e.txt'), 'w') as f:
        f.write('e\n')
    _git(target, 'add', 'e.txt')
    _git(target, 'commit', '-q', '-m', 'e')
    result = m.push_with_authentication(target, 'main')
    assert result['status'] == 'success', result
    assert _git(r['bare'], 'rev-parse', 'main') == _git(target, 'rev-parse', 'HEAD')
    assert r['gitconfig'].read_bytes() == before


def test_concurrent_clones_with_different_tokens(https_remote, monkeypatch):
    """Two clones at once, each with its own token and server: no clobbering, no cross-leak."""
    r = https_remote
    bare2 = r['tmp'] / 'second' / 'remote.git'
    bare2.parent.mkdir()
    _git(r['tmp'], 'clone', '-q', '--bare', r['bare'], str(bare2))
    srv2, cert2 = _start_server(r['tmp'], 'b', str(bare2), OTHER)
    bundle = r['tmp'] / 'ca-bundle.pem'
    bundle.write_text(open(os.environ['GIT_SSL_CAINFO']).read() + open(cert2).read())
    monkeypatch.setenv('GIT_SSL_CAINFO', str(bundle))
    try:
        m1 = GitRepositoryManager(Mock())
        m2 = GitRepositoryManager(Mock())
        m2.gitlab_token = OTHER
        jobs = [(m1, r['url'], str(r['tmp'] / 'c1')),
                (m2, f'https://127.0.0.1:{srv2.server_port}/remote.git', str(r['tmp'] / 'c2'))]
        errors = []

        def run(m, url, target):
            try:
                for i in range(3):
                    m._clone_repository(url, target + str(i))
            except Exception as e:  # surfaced below
                errors.append(e)

        threads = [threading.Thread(target=run, args=j) for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert errors == []
        b64 = lambda t: 'Basic ' + base64.b64encode(f'oauth2:{t}'.encode()).decode()
        assert set(_tokens_seen(r['srv'], '127.0.0.1')) == {b64(GOOD)}
        assert set(_tokens_seen(srv2, '127.0.0.1')) == {b64(OTHER)}
    finally:
        srv2.shutdown()
