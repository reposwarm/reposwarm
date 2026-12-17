"""
Which URLs get a git credential, and how it is handed to git.

A token is offered only when the URL's parsed host is the provider's own
host, over https. Substring tricks such as github.com.attacker.example or a
path containing github.com must get nothing.
"""

import os
import sys
from unittest.mock import Mock, patch

import pytest

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'src'))

from investigator.core.git_manager import GitRepositoryManager

ALL_CREDS = {
    'GITHUB_TOKEN': 'gh-FAKE',
    'GITLAB_TOKEN': 'gl-FAKE',
    'BITBUCKET_USERNAME': 'bb-user',
    'BITBUCKET_APP_PASSWORD': 'bb-FAKE',
    'AZURE_DEVOPS_PAT': 'az-FAKE',
    'CODECOMMIT_USERNAME': 'cc-user',
    'CODECOMMIT_PASSWORD': 'cc-FAKE',
}


@pytest.fixture
def manager():
    with patch.dict(os.environ, ALL_CREDS, clear=True):
        yield GitRepositoryManager(Mock())


@pytest.mark.parametrize('url', [
    # core-3: substring matches on the host or the path.
    'https://github.com.attacker.example/a/b.git',
    'https://attacker.example/github.com/b.git',
    'https://attacker.example/a/b.git?x=github.com',
    'https://notgithub.com/a/b.git',
    'https://github.com@attacker.example/a/b.git',
    'https://x:y@attacker.example/github.com/b.git',
    'https://gitlab.com.attacker.example/a/b.git',
    'https://attacker.example/gitlab.com/a/b.git',
    'https://gitlab.attacker.example/a/b.git',
    'https://bitbucket.org.attacker.example/a/b.git',
    'https://bitbucket.attacker.example/a/b.git',
    'https://dev.azure.com.attacker.example/o/p/_git/r',
    'https://attacker.example/dev.azure.com/o/p/_git/r',
    'https://visualstudio.com.attacker.example/p/_git/r',
    'https://evilvisualstudio.com/p/_git/r',
    'https://git-codecommit.us-east-1.amazonaws.com.attacker.example/v1/repos/r',
    'https://attacker.example/git-codecommit.us-east-1.amazonaws.com/v1/repos/r',
    'https://git-codecommit.attacker.example/amazonaws.com/v1/repos/r',
    # Not https: no token in clear text, none for ssh/scp-style or local paths.
    'http://github.com/a/b.git',
    'ssh://git@github.com/a/b.git',
    'git@github.com:a/b.git',
    'git://github.com/a/b.git',
    'file:///srv/github.com/a.git',
    '/srv/github.com/a.git',
    # Hosts that Python and git/curl might parse differently.
    'https://github.com\\@attacker.example/a/b.git',
    'https://github.com%2eattacker.example/a/b.git',
    'https:///github.com/a/b.git',
    '',
    # A control character anywhere: urlparse drops a tab or newline that git keeps.
    'https://git\thub.com/a/b.git',
    'https://github.com\n/a/b.git',
    'https://github.com/a/b.git\n',
    'https://github.com\r/a/b.git',
    'https://github.com/a/b\x7f.git',
    'https://github.com/a/b\x00.git',
    # Hosts outside a DNS name that a suffix rule would match: curl may decode them to another host.
    'https://evil.example%2f.visualstudio.com/p/_git/r',
    'https://evil.example\\.visualstudio.com/p/_git/r',
    'https://a_b.visualstudio.com/p/_git/r',
    # A port that does not parse.
    'https://github.com:99999/a/b.git',
    'https://github.com:abc/a/b.git',
    'https://github.com:-1/a/b.git',
])
def test_no_credential_for_other_hosts(manager, url):
    assert manager._get_credentials_for_url(url) is None
    assert manager._git_auth_env(url) == {}


@pytest.mark.parametrize('url,expected', [
    ('https://github.com/a/b.git', ('x-access-token', 'gh-FAKE')),
    ('https://GitHub.COM/a/b.git', ('x-access-token', 'gh-FAKE')),
    ('https://github.com./a/b.git', ('x-access-token', 'gh-FAKE')),
    ('https://github.com:443/a/b.git', ('x-access-token', 'gh-FAKE')),
    ('https://someone@github.com/a/b.git', ('x-access-token', 'gh-FAKE')),
    ('https://gitlab.com/g/r.git', ('oauth2', 'gl-FAKE')),
    ('https://bitbucket.org/w/r.git', ('bb-user', 'bb-FAKE')),
    ('https://dev.azure.com/o/p/_git/r', ('pat', 'az-FAKE')),
    ('https://org.visualstudio.com/p/_git/r', ('pat', 'az-FAKE')),
    ('https://git-codecommit.us-east-1.amazonaws.com/v1/repos/r', ('cc-user', 'cc-FAKE')),
    ('https://git-codecommit-fips.us-gov-west-1.amazonaws.com/v1/repos/r', ('cc-user', 'cc-FAKE')),
    ('https://git-codecommit.cn-north-1.amazonaws.com.cn/v1/repos/r', ('cc-user', 'cc-FAKE')),
])
def test_credential_for_provider_host(manager, url, expected):
    assert manager._get_credentials_for_url(url) == expected


def test_self_hosted_gitlab_and_bitbucket_need_an_explicit_host():
    env = dict(ALL_CREDS, GITLAB_HOST='GitLab.Company.com', BITBUCKET_HOST='bitbucket.company.com')
    with patch.dict(os.environ, env, clear=True):
        m = GitRepositoryManager(Mock())
    assert m._get_credentials_for_url('https://gitlab.company.com/g/r.git') == ('oauth2', 'gl-FAKE')
    assert m._get_credentials_for_url('https://bitbucket.company.com/scm/p/r.git') == ('bb-user', 'bb-FAKE')
    assert m._get_credentials_for_url('https://gitlab.other.com/g/r.git') is None
    assert m._get_credentials_for_url('https://gitlab.company.com.attacker.example/g/r.git') is None


def test_auth_env_scopes_the_helper_to_the_url_host_and_keeps_secret_out_of_config(manager):
    env = manager._git_auth_env('https://GitHub.com:443/a/b.git')
    # Reset any user helper for this host, then add ours, both scoped to the exact origin.
    scoped = [env[k] for k in sorted(env) if k.startswith('GIT_CONFIG_KEY_')]
    assert scoped and all(k == 'credential.https://github.com:443.helper' for k in scoped)
    values = [env[k] for k in sorted(env) if k.startswith('GIT_CONFIG_VALUE_')]
    assert values[0] == ''
    # The secret travels in the child's environment only, never in a config value or argv.
    assert all('gh-FAKE' not in v for v in values)
    assert 'gh-FAKE' in env.values()


def test_auth_env_appends_after_existing_git_config_count(manager):
    with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '2'}):
        env = manager._git_auth_env('https://github.com/a/b.git')
    assert 'GIT_CONFIG_KEY_0' not in env
    assert 'GIT_CONFIG_KEY_2' in env
    assert int(env['GIT_CONFIG_COUNT']) > 2


def test_no_global_git_config_calls(manager, tmp_path):
    import subprocess
    with patch('investigator.core.git_manager.subprocess.run') as run, \
         patch('investigator.core.git_manager._run_git',
               side_effect=lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 0, '', '')) as git:
        manager.clone_or_update('https://github.com/a/b.git', str(tmp_path / 'target'))
    assert git.call_args_list  # the clone itself (killable, CORE-18)
    for call in run.call_args_list + git.call_args_list:
        assert '--global' not in call.args[0]
