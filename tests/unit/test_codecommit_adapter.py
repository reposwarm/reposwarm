"""
Unit tests for CodeCommit adapter in GitRepositoryManager.
Tests the CodeCommit URL detection, credential helper, and repository listing functionality.
"""

import pytest
import os
from unittest.mock import Mock, patch, MagicMock
import sys

# Add src to path for imports
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'src'))

from investigator.core.git_manager import GitRepositoryManager
from utils.dynamodb_client import FIVE_TRIES_CONFIG


class TestCodeCommitURLDetection:
    """Tests for CodeCommit URL detection."""

    def test_is_codecommit_url_detects_codecommit(self):
        """Test that CodeCommit URLs are correctly detected."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        url = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo"
        assert manager._is_codecommit_url(url) is True

    def test_is_codecommit_url_detects_different_regions(self):
        """Test that CodeCommit URLs from different regions are detected."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        urls = [
            "https://git-codecommit.us-west-2.amazonaws.com/v1/repos/test-repo",
            "https://git-codecommit.eu-west-1.amazonaws.com/v1/repos/test-repo",
            "https://git-codecommit.ap-southeast-1.amazonaws.com/v1/repos/test-repo",
        ]

        for url in urls:
            assert manager._is_codecommit_url(url) is True

    def test_is_codecommit_url_rejects_github(self):
        """Test that GitHub URLs are not detected as CodeCommit."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        url = "https://github.com/user/repo"
        assert manager._is_codecommit_url(url) is False

    def test_is_codecommit_url_rejects_other_aws_services(self):
        """Test that other AWS service URLs are not detected as CodeCommit."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        url = "https://s3.amazonaws.com/bucket/key"
        assert manager._is_codecommit_url(url) is False


class TestCodeCommitCredentialHelper:
    """Tests for CodeCommit credential helper (replaces _add_authentication)."""

    def test_get_credentials_with_codecommit_credentials(self):
        """Test that CodeCommit credentials are returned for CodeCommit URLs."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'CODECOMMIT_USERNAME': 'test-user',
            'CODECOMMIT_PASSWORD': 'test-pass'
        }):
            manager = GitRepositoryManager(mock_logger)
            url = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo"

            creds = manager._get_credentials_for_url(url)

            assert creds == ('test-user', 'test-pass')

    def test_get_credentials_without_codecommit_credentials(self):
        """Test that None is returned for CodeCommit URLs without credentials."""
        mock_logger = Mock()

        with patch.dict(os.environ, {}, clear=True):
            manager = GitRepositoryManager(mock_logger)
            url = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo"

            creds = manager._get_credentials_for_url(url)

            assert creds is None

    def test_get_credentials_github_when_both_present(self):
        """Test that GitHub credentials are returned for GitHub URLs even when CodeCommit creds exist."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'GITHUB_TOKEN': 'github-token',
            'CODECOMMIT_USERNAME': 'cc-user',
            'CODECOMMIT_PASSWORD': 'cc-pass'
        }):
            manager = GitRepositoryManager(mock_logger)
            url = "https://github.com/user/repo"

            creds = manager._get_credentials_for_url(url)

            assert creds == ('x-access-token', 'github-token')

    def test_git_auth_env_carries_credentials_unencoded(self):
        """The helper hands git the raw values; nothing is URL-encoded or written to disk."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'CODECOMMIT_USERNAME': 'test-user',
            'CODECOMMIT_PASSWORD': 'test/pass='
        }):
            manager = GitRepositoryManager(mock_logger)
            url = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo"

            env = manager._git_auth_env(url)

            assert env['REPOSWARM_GIT_USERNAME'] == 'test-user'
            assert env['REPOSWARM_GIT_PASSWORD'] == 'test/pass='
            assert 'credential.https://git-codecommit.us-east-1.amazonaws.com.helper' in env.values()

    def test_git_auth_env_empty_without_creds(self):
        """No credentials -> no extra environment."""
        mock_logger = Mock()

        with patch.dict(os.environ, {}, clear=True):
            manager = GitRepositoryManager(mock_logger)
            url = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo"

            assert manager._git_auth_env(url) == {}


class TestCodeCommitPushAuthentication:
    """Tests for CodeCommit push authentication using credential helper."""

    @patch('subprocess.run')
    def test_push_with_codecommit_credentials(self, mock_run):
        """Test that push uses credential helper (not embedded creds in URL)."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'CODECOMMIT_USERNAME': 'test-user',
            'CODECOMMIT_PASSWORD': 'test-pass'
        }):
            manager = GitRepositoryManager(mock_logger)

            # Mock get-url response
            get_url_result = Mock()
            get_url_result.returncode = 0
            get_url_result.stdout = "https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo\n"

            # Mock push response
            push_result = Mock()
            push_result.returncode = 0
            push_result.stdout = "Success"
            push_result.stderr = ""

            mock_run.side_effect = [get_url_result]

            # The push runs through the killable runner (CORE-23).
            with patch('investigator.core.git_manager._run_git', return_value=push_result) as run_git:
                result = manager.push_with_authentication("/fake/repo", "main")

            assert result['status'] == 'success'
            # Credentials reach git only through the push's environment.
            push_call = run_git.call_args
            assert push_call.args[0] == ["git", "-C", "/fake/repo", "push", "origin", "main"]
            assert push_call.kwargs['env']['REPOSWARM_GIT_PASSWORD'] == 'test-pass'
            assert 'test-pass' not in str(push_call.args)
            # No git config writes, global or local, and no set-url with embedded creds
            assert not any('config' in call.args[0] for call in mock_run.call_args_list)
            assert not any(
                'set-url' in str(call) and '@' in str(call)
                for call in mock_run.call_args_list
            )


class TestCodeCommitRepositoryListing:
    """Tests for CodeCommit repository listing via boto3."""

    @patch('boto3.client')
    def test_list_codecommit_repositories_success(self, mock_boto_client):
        """Test successful listing of CodeCommit repositories."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client

        mock_cc_client.list_repositories.return_value = {
            'repositories': [
                {'repositoryName': 'repo1'},
                {'repositoryName': 'repo2'}
            ]
        }

        def mock_get_repo(repositoryName):
            repos = {
                'repo1': {
                    'repositoryMetadata': {
                        'repositoryName': 'repo1',
                        'cloneUrlHttp': 'https://git-codecommit.us-east-1.amazonaws.com/v1/repos/repo1',
                        'cloneUrlSsh': 'ssh://git-codecommit.us-east-1.amazonaws.com/v1/repos/repo1',
                        'Arn': 'arn:aws:codecommit:us-east-1:123456789012:repo1',
                        'repositoryDescription': 'Test repo 1'
                    }
                },
                'repo2': {
                    'repositoryMetadata': {
                        'repositoryName': 'repo2',
                        'cloneUrlHttp': 'https://git-codecommit.us-east-1.amazonaws.com/v1/repos/repo2',
                        'cloneUrlSsh': 'ssh://git-codecommit.us-east-1.amazonaws.com/v1/repos/repo2',
                        'Arn': 'arn:aws:codecommit:us-east-1:123456789012:repo2',
                        'repositoryDescription': 'Test repo 2'
                    }
                }
            }
            return repos[repositoryName]

        mock_cc_client.get_repository.side_effect = mock_get_repo

        result = manager.list_codecommit_repositories(region='us-east-1')

        assert result['status'] == 'success'
        assert result['count'] == 2
        assert result['region'] == 'us-east-1'
        assert len(result['repositories']) == 2

        repo1 = result['repositories'][0]
        assert repo1['name'] == 'repo1'
        assert repo1['clone_url_http'] == 'https://git-codecommit.us-east-1.amazonaws.com/v1/repos/repo1'
        assert repo1['description'] == 'Test repo 1'

    @patch('boto3.client')
    def test_list_codecommit_repositories_uses_default_region(self, mock_boto_client):
        """Test that default region is used when not specified."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client
        mock_cc_client.list_repositories.return_value = {'repositories': []}

        with patch.dict(os.environ, {}, clear=True):
            result = manager.list_codecommit_repositories()

            assert result['region'] == 'us-east-1'
            mock_boto_client.assert_called_once_with('codecommit', region_name='us-east-1', config=FIVE_TRIES_CONFIG)

    @patch('boto3.client')
    def test_list_codecommit_repositories_uses_env_region(self, mock_boto_client):
        """Test that AWS_DEFAULT_REGION environment variable is used."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client
        mock_cc_client.list_repositories.return_value = {'repositories': []}

        with patch.dict(os.environ, {'AWS_DEFAULT_REGION': 'us-west-2'}):
            result = manager.list_codecommit_repositories()

            assert result['region'] == 'us-west-2'
            mock_boto_client.assert_called_once_with('codecommit', region_name='us-west-2', config=FIVE_TRIES_CONFIG)

    @patch('boto3.client')
    def test_list_codecommit_repositories_handles_errors(self, mock_boto_client):
        """Test that errors during repository listing are handled gracefully."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client
        mock_cc_client.list_repositories.side_effect = Exception("AWS API Error")

        result = manager.list_codecommit_repositories()

        assert result['status'] == 'error'
        assert 'AWS API Error' in result['error']
        mock_logger.error.assert_called()

    @patch('boto3.client')
    def test_list_codecommit_repositories_handles_get_repo_failure(self, mock_boto_client):
        """Test that failure to get details for individual repos is handled."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client

        mock_cc_client.list_repositories.return_value = {
            'repositories': [
                {'repositoryName': 'repo1'}
            ]
        }

        mock_cc_client.get_repository.side_effect = Exception("Access denied")

        result = manager.list_codecommit_repositories()

        assert result['status'] == 'success'
        assert result['count'] == 1
        repo = result['repositories'][0]
        assert repo['name'] == 'repo1'
        assert 'clone_url_http' in repo
        assert 'error' in repo
        mock_logger.warning.assert_called()

    @patch('boto3.client')
    def test_list_codecommit_repositories_returns_correct_structure(self, mock_boto_client):
        """Test that repository listing returns correct data structure."""
        mock_logger = Mock()
        manager = GitRepositoryManager(mock_logger)

        mock_cc_client = Mock()
        mock_boto_client.return_value = mock_cc_client

        mock_cc_client.list_repositories.return_value = {
            'repositories': [
                {'repositoryName': 'test-repo'}
            ]
        }

        mock_cc_client.get_repository.return_value = {
            'repositoryMetadata': {
                'repositoryName': 'test-repo',
                'cloneUrlHttp': 'https://git-codecommit.us-east-1.amazonaws.com/v1/repos/test-repo',
                'cloneUrlSsh': 'ssh://...',
                'Arn': 'arn:aws:...',
                'repositoryDescription': 'Test repository'
            }
        }

        result = manager.list_codecommit_repositories()

        assert 'status' in result
        assert 'region' in result
        assert 'count' in result
        assert 'repositories' in result
        assert isinstance(result['repositories'], list)

        repo = result['repositories'][0]
        assert 'name' in repo
        assert 'clone_url_http' in repo
        assert 'description' in repo


class TestCodeCommitInitialization:
    """Tests for CodeCommit credentials initialization."""

    def test_git_manager_loads_codecommit_credentials(self):
        """Test that GitRepositoryManager loads CodeCommit credentials from environment."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'CODECOMMIT_USERNAME': 'test-user',
            'CODECOMMIT_PASSWORD': 'test-pass'
        }):
            manager = GitRepositoryManager(mock_logger)

            assert manager.codecommit_username == 'test-user'
            assert manager.codecommit_password == 'test-pass'
            mock_logger.debug.assert_any_call("CodeCommit credentials found in environment")

    def test_git_manager_handles_missing_codecommit_credentials(self):
        """Test that GitRepositoryManager handles missing CodeCommit credentials."""
        mock_logger = Mock()

        with patch.dict(os.environ, {}, clear=True):
            manager = GitRepositoryManager(mock_logger)

            assert manager.codecommit_username is None
            assert manager.codecommit_password is None

    def test_git_manager_loads_both_github_and_codecommit(self):
        """Test that GitRepositoryManager can load both GitHub and CodeCommit credentials."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'GITHUB_TOKEN': 'github-token',
            'CODECOMMIT_USERNAME': 'cc-user',
            'CODECOMMIT_PASSWORD': 'cc-pass'
        }):
            manager = GitRepositoryManager(mock_logger)

            assert manager.github_token == 'github-token'
            assert manager.codecommit_username == 'cc-user'
            assert manager.codecommit_password == 'cc-pass'
            assert any('GitHub token found' in str(call) for call in mock_logger.debug.call_args_list)
            assert any('CodeCommit credentials found' in str(call) for call in mock_logger.debug.call_args_list)


class TestSanitizeErrorMessage:
    """Tests for universal error message sanitization."""

    def test_sanitize_removes_codecommit_password(self):
        """Test that CodeCommit passwords are removed from error messages."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'CODECOMMIT_USERNAME': 'test-user',
            'CODECOMMIT_PASSWORD': 'secret/pass='
        }):
            manager = GitRepositoryManager(mock_logger)
            msg = "Failed: https://test-user:secret/pass=@git-codecommit.us-east-1.amazonaws.com"
            sanitized = manager._sanitize_error_message(msg)

            assert 'secret/pass=' not in sanitized
            assert '***' in sanitized

    def test_sanitize_removes_github_token(self):
        """Test that GitHub tokens are removed from error messages."""
        mock_logger = Mock()

        with patch.dict(os.environ, {
            'GITHUB_TOKEN': 'ghp_abc123secret'
        }):
            manager = GitRepositoryManager(mock_logger)
            msg = "Auth failed with token ghp_abc123secret"
            sanitized = manager._sanitize_error_message(msg)

            assert 'ghp_abc123secret' not in sanitized
            assert '***' in sanitized

    def test_sanitize_handles_no_secrets(self):
        """Test that messages without secrets are returned unchanged."""
        mock_logger = Mock()

        with patch.dict(os.environ, {}, clear=True):
            manager = GitRepositoryManager(mock_logger)
            msg = "Regular error message"
            sanitized = manager._sanitize_error_message(msg)

            assert sanitized == msg
