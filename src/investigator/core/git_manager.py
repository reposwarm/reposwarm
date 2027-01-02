"""
Git repository management for the Claude Investigator.
"""

import os
import re
import shutil
import subprocess
import time
from urllib.parse import urlparse, urlunparse
from .utils import Utils
from utils.git_process import _GitGroups, _run_git
from utils.git_secret import git_login
from utils.log_safety import without_userinfo

# A clone command alone (the clone activity's job deadline may cut it shorter): under the
# clone activity's 600 s start-to-close, so a hung git is killed before the server gives up.
GIT_CLONE_TIMEOUT_SECONDS = 540
# The update (fetch, then pull) and the hub push: each call ends within this, cut further by the
# job deadline of the manager's git groups (the hub save's is 540 s, under its 600 s start-to-close).
GIT_PULL_TIMEOUT_SECONDS = 540
GIT_PUSH_TIMEOUT_SECONDS = 540
# One request of a GitLab, Bitbucket or Azure DevOps repo list: the longest wait for the server to
# connect or to send more.
REPO_LIST_TIMEOUT_SECONDS = 30

# git's own reason for a failure: its fatal/error/remote lines and a push's "! [rejected]" lines. Progress and "Cloning into '<dir>'..."
# lines are left out (a local path).
_REASON_LINE = re.compile(r"^(fatal|error|remote):|^! \[", re.IGNORECASE)  # "! [rejected] …" (push)
# git clone's first line, written before any work: it names the clone dir, never a reason.
_CLONING_INTO_LINE = re.compile(r"^Cloning into (bare repository )?'.*'\.\.\.$")
# What git says when the server wanted a credential it did not get, or refused the one it got.
_NEEDS_CREDENTIAL = ("could not read username", "could not read password", "authentication failed",
                     "returned error: 401", "returned error: 403")

_HOST_RE = re.compile(r'^[a-z0-9.-]+$')
_CODECOMMIT_HOST_RE = re.compile(r'^git-codecommit(-fips)?\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$')

# Credential helper for one git command. It reads the secret from the child's
# environment, so the token is never in argv, a config value or a file.
_ENV_USER = 'REPOSWARM_GIT_USERNAME'
_ENV_PASS = 'REPOSWARM_GIT_PASSWORD'
_HELPER = (
    '!f() { test "$1" = get || exit 0; '
    f'printf "username=%s\\npassword=%s\\n" "${_ENV_USER}" "${_ENV_PASS}"; }}; f'
)


def git_reason(stderr, returncode=None) -> str:
    """git's own reason from a failed command's stderr as _run_git returns it (masked and capped by
    _safe_stderr, not masked again here): its fatal/error/remote lines, else its last line. A git
    killed by a signal (an OOM kill is -9) that gave no such line: the signal is named, followed
    by the last line unless that is only git's "Cloning into '<dir>'..." line."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    reasons = [line for line in lines if _REASON_LINE.match(line)]
    if reasons:
        return "; ".join(reasons)
    last = lines[-1] if lines else ""
    if returncode is not None and returncode < 0:
        killed = f"git was killed by signal {-returncode} (an out-of-memory kill is signal 9)"
        if not last or _CLONING_INTO_LINE.match(last):
            return killed
        return f"{killed}; {last}"
    return last or "git gave no reason"


# How a shell reports a signal-9 death ("Killed", "Killed: 9" on macOS): the word by itself, not
# inside a repo or dir name.
_KILLED_WORD = re.compile(r"(?:^|\s)Killed(?:[\s.:]|$)")
# git's own lines, from their start: a URL that holds these words is quoted later in its line.
# unpack-objects takes index-pack's place for a small pack from a v0/v1 server; in a --depth clone
# git names that child by its first argument, "--shallow-file".
_INDEX_PACK_DIED = ("error: index-pack died of signal", "fatal: index-pack failed",
                    "fatal: fetch-pack: invalid index-pack output",
                    "error: unpack-objects died of signal", "error: --shallow-file died of signal",
                    "fatal: unpack-objects failed")


def _index_pack_died(returncode, stderr) -> bool:
    """git's index-pack or unpack-objects child (it takes in the pack) died and gave no reason of
    its own: git exits 128 and its only fatal/error lines say that this child died. An out-of-memory
    kill of the child looks like this; so does any other signal, so this is not proof of a memory kill."""
    reasons = [line for line in (stderr or "").splitlines() if line.startswith(("fatal:", "error:"))]
    return returncode == 128 and bool(reasons) and all(line.startswith(_INDEX_PACK_DIED) for line in reasons)


def _smaller_clone_may_help(returncode, stderr) -> bool:
    """A failed clone that is worth trying again with less history: git was killed by signal 9 (an
    out-of-memory kill), its index-pack or unpack-objects child died, or its output has the word
    "Killed" standing alone (git's "Cloning into '<dir>'..." line and its quoted URLs may hold it in a name)."""
    return returncode == -9 or _index_pack_died(returncode, stderr) or bool(_KILLED_WORD.search(stderr or ""))


def _check_same_server(url: str, host: str, says: str) -> None:
    """Raise unless url is on host itself, over https: no other server may get host's token or password."""
    new = urlparse(url)
    if new.scheme != 'https' or new.netloc.lower() not in (host, f'{host}:443'):
        raise ValueError(f"{host} {says} another server ({new.scheme}://{new.hostname}), "
                         "which does not get the login")


def _same_server_opener(host: str):
    """A urllib opener that follows a redirect only on host: urllib sends the login along on every redirect."""
    # Not at module level: Temporal's workflow sandbox imports this file and refuses urllib.request there.
    import urllib.request

    class SameServerRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _check_same_server(newurl, host, "redirects to")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(SameServerRedirects)


class GitRepositoryManager:
    """Handles Git repository operations."""

    def __init__(self, logger, git_groups=None):
        self.logger = logger
        # The clone commands run in these groups (a clone job's), so its caller can kill them.
        self.git_groups = git_groups or _GitGroups()
        self.github_username, self.github_token = git_login('GITHUB_TOKEN', 'x-access-token')
        self.codecommit_username, self.codecommit_password = git_login(
            'CODECOMMIT_PASSWORD', os.getenv('CODECOMMIT_USERNAME'))

        self.gitlab_username, self.gitlab_token = git_login('GITLAB_TOKEN', 'oauth2')
        self.bitbucket_username, self.bitbucket_app_password = git_login(
            'BITBUCKET_APP_PASSWORD', os.getenv('BITBUCKET_USERNAME'))
        # Azure ignores the user name of a PAT, but git sends nothing with an empty one.
        self.azure_devops_username, self.azure_devops_pat = git_login('AZURE_DEVOPS_PAT', 'pat')
        # Self-hosted GitLab / Bitbucket: the exact host that may get the token.
        self.gitlab_host = (os.getenv('GITLAB_HOST') or '').strip().lower().rstrip('.') or None
        self.bitbucket_host = (os.getenv('BITBUCKET_HOST') or '').strip().lower().rstrip('.') or None

        if self.github_token:
            self.logger.debug("GitHub token found in environment")
        if self.codecommit_username and self.codecommit_password:
            self.logger.debug("CodeCommit credentials found in environment")
        if self.gitlab_token:
            self.logger.debug("GitLab token found in environment")
        if self.bitbucket_username and self.bitbucket_app_password:
            self.logger.debug("Bitbucket credentials found in environment")
        if self.azure_devops_pat:
            self.logger.debug("Azure DevOps PAT found in environment")
    
    @staticmethod
    def _https_host(url: str) -> str | None:
        """
        Return the lower-case host of an https URL, or None.

        Only https gets credentials (no tokens in clear text, none for ssh,
        scp-style or local paths). Hosts with characters outside a DNS name
        are refused so that Python and git cannot disagree about the host;
        so is a URL with a control character anywhere (a tab, a newline), which
        urlparse may silently drop and git would not.
        """
        if not url or any(c < ' ' or c == '\x7f' for c in url):
            return None
        try:
            parsed = urlparse(url or '')
            host = parsed.hostname
            parsed.port  # raises ValueError on a bad port
        except ValueError:
            return None
        if parsed.scheme != 'https' or not host or not _HOST_RE.match(host):
            return None
        return host.rstrip('.')

    def _provider_for_url(self, url: str) -> str | None:
        """Name the provider whose credentials belong to this URL's exact host."""
        host = self._https_host(url)
        if not host:
            return None
        if _CODECOMMIT_HOST_RE.match(host):
            return 'codecommit'
        if host == 'github.com':
            return 'github'
        if host in ('gitlab.com', self.gitlab_host):
            return 'gitlab'
        if host in ('bitbucket.org', self.bitbucket_host):
            return 'bitbucket'
        if host == 'dev.azure.com' or host.endswith('.visualstudio.com'):
            return 'azure'
        return None

    def _is_codecommit_url(self, url: str) -> bool:
        """True if the URL's host is a CodeCommit git endpoint."""
        return self._provider_for_url(url) == 'codecommit'

    def _is_gitlab_url(self, url: str) -> bool:
        """True if the URL's host is gitlab.com or GITLAB_HOST."""
        return self._provider_for_url(url) == 'gitlab'

    def _is_bitbucket_url(self, url: str) -> bool:
        """True if the URL's host is bitbucket.org or BITBUCKET_HOST."""
        return self._provider_for_url(url) == 'bitbucket'

    def _is_azure_devops_url(self, url: str) -> bool:
        """True if the URL's host is dev.azure.com or <org>.visualstudio.com."""
        return self._provider_for_url(url) == 'azure'

    def _sanitize_url_for_logging(self, url: str) -> str:
        """The URL with its userinfo replaced by `***` (utils.log_safety, the one rule) and every git token hidden."""
        if not url:
            return url
        url = without_userinfo(url)
        for token in (self.github_token, self.gitlab_token, self.bitbucket_app_password,
                      self.azure_devops_pat, self.codecommit_password):
            if token:
                url = url.replace(token, '***HIDDEN***')
        return url
    

    def _strip_credentials_from_remote(self, repo_dir: str) -> None:
        """
        Remove embedded credentials from the git remote URL in .git/config.
        
        After clone/update, credentials may persist in the remote URL.
        This strips them to prevent credential leakage via .git/config.
        """
        try:
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=repo_dir, capture_output=True, text=True
            )
            if result.returncode != 0:
                return
            
            current_url = result.stdout.strip()
            parsed = urlparse(current_url)
            
            if parsed.username or parsed.password:
                clean_netloc = parsed.hostname or ''
                if parsed.port:
                    clean_netloc += f":{parsed.port}"
                clean_url = urlunparse((
                    parsed.scheme, clean_netloc, parsed.path,
                    parsed.params, parsed.query, parsed.fragment
                ))
                subprocess.run(
                    ["git", "remote", "set-url", "origin", clean_url],
                    cwd=repo_dir, check=True
                )
                self.logger.debug("Stripped credentials from git remote URL")
        except Exception as e:
            self.logger.debug(f"Could not strip credentials from remote: {without_userinfo(e)}")

    def clone_or_update(self, repo_location: str, target_dir: str) -> str:
        """
        Clone a repository or update it if it already exists.
        
        Credentials are handed to each git command through its environment
        (see _git_auth_env): never in URLs, argv, files or global git config.
        
        Args:
            repo_location: URL or path to the repository
            target_dir: Directory to clone/update the repository
            
        Returns:
            Path to the repository
        """
        if self._is_existing_repo(target_dir):
            return self._update_repository(target_dir, repo_location)
        return self._clone_repository(repo_location, target_dir)
    
    def _get_credentials_for_url(self, repo_url: str) -> tuple[str, str] | None:
        """
        Get the username and password for a repository URL based on provider.

        The provider is chosen from the URL's exact https host only.

        Returns:
            Tuple of (username, password) or None if no credentials available.
        """
        provider = self._provider_for_url(repo_url)
        if provider == 'codecommit':
            if self.codecommit_username and self.codecommit_password:
                return (self.codecommit_username, self.codecommit_password)
        elif provider == 'github':
            if self.github_username and self.github_token:
                return (self.github_username, self.github_token)
        elif provider == 'gitlab':
            if self.gitlab_username and self.gitlab_token:
                return (self.gitlab_username, self.gitlab_token)
        elif provider == 'bitbucket':
            if self.bitbucket_username and self.bitbucket_app_password:
                return (self.bitbucket_username, self.bitbucket_app_password)
        elif provider == 'azure':
            if self.azure_devops_username and self.azure_devops_pat:
                return (self.azure_devops_username, self.azure_devops_pat)
        return None

    def _git_auth_env(self, repo_url: str) -> dict:
        """
        Extra environment for one git command that may need credentials.

        Uses git's GIT_CONFIG_COUNT/KEY/VALUE so nothing is written to any
        config file. The helper is scoped with credential.<origin>.helper to
        the URL's own scheme://host[:port], so git asks it only for that host
        (not after a redirect to another host). An empty helper first resets
        any helper from the user's config for that host, so the token is not
        handed to (or stored by) the user's own credential helpers.

        Returns:
            Dict to merge into the child's environment; empty if no credentials.
        """
        creds = self._get_credentials_for_url(repo_url)
        if not creds:
            return {}
        parsed = urlparse(repo_url)
        origin = f"https://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else '')
        key = f"credential.{origin}.helper"
        base = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
        env = {
            f'GIT_CONFIG_KEY_{base}': key, f'GIT_CONFIG_VALUE_{base}': '',
            f'GIT_CONFIG_KEY_{base + 1}': key, f'GIT_CONFIG_VALUE_{base + 1}': _HELPER,
            'GIT_CONFIG_COUNT': str(base + 2),
            _ENV_USER: creds[0],
            _ENV_PASS: creds[1],
        }
        self.logger.debug(f"Using {self._detect_provider_name(repo_url)} credentials for {origin}")
        return env

    def _detect_provider_name(self, url: str) -> str:
        """Return a human-readable provider name for logging (no secrets)."""
        return {
            'codecommit': "CodeCommit",
            'github': "GitHub",
            'gitlab': "GitLab",
            'bitbucket': "Bitbucket",
            'azure': "Azure DevOps",
        }.get(self._provider_for_url(url) or '', "unknown")

    def clone_failure(self, stderr, repo_url: str, returncode=None, local_dir=None) -> str:
        """The one text for a failed git command of a clone of repo_url, used by every clone path.

        stderr must be _run_git's (secrets and URL passwords masked, its end kept). The text is git's
        own reason (git_reason, through _sanitize_error_message), and when git was refused or could not get a user name: the URL's own
        password, the provider's token, or (the host rule gives no credential for this host) that plainly.
        local_dir (the clone's dir) is shown as `<clone dir>`.
        """
        # _sanitize_error_message also masks the provider user names, as the clone error did before.
        reason = git_reason(stderr, returncode)
        for path in sorted({local_dir, local_dir and os.path.realpath(local_dir)} - {None, ''}, key=len, reverse=True):
            reason = reason.replace(path, '<clone dir>')  # git names the dir in e.g. "Permission denied"
        # After the dir: a user name that is part of the path would otherwise break the replace.
        reason = self._sanitize_error_message(reason)
        low = reason.lower()
        if "authentication failed" in low:
            # A password in the URL is what git sent (it asks no helper then), so the
            # provider's token was not tried: do not send the operator to it.
            if urlparse(repo_url).password is not None:
                return ("Authentication failed: the user and password in the repository URL were refused. "
                        "Check the URL's own credentials.")
            if self._get_credentials_for_url(repo_url):
                return f"Authentication failed for {self._detect_provider_name(repo_url)}. Check credentials."
        if (any(sign in low for sign in _NEEDS_CREDENTIAL) and not self._get_credentials_for_url(repo_url)
                and urlparse(repo_url).password is None):
            return ("the server wants a credential and the worker has none for this host (no provider "
                    f"token or password in its environment applies to it) (git: {reason})")
        return reason

    def _sanitize_error_message(self, error_msg: str) -> str:
        """
        Remove ALL known credentials from an error message.

        Checks all configured tokens/passwords, not just GitHub.
        """
        secrets = [
            self.github_token,
            self.codecommit_password,
            self.codecommit_username,
            self.gitlab_token,
            self.bitbucket_app_password,
            self.bitbucket_username,
            self.azure_devops_pat,
        ]
        for secret in secrets:
            if secret and secret in error_msg:
                error_msg = error_msg.replace(secret, '***')
        return without_userinfo(error_msg)
    
    def _is_existing_repo(self, repo_dir: str) -> bool:
        """Check if a directory contains a valid Git repository."""
        return os.path.exists(repo_dir) and os.path.exists(os.path.join(repo_dir, '.git'))
    
    def _update_repository(self, repo_dir: str, repo_location: str) -> str:
        """Update an existing repository with latest changes.
        
        Credentials, if any, are chosen for the URL git will actually
        contact (the origin remote), not for repo_location.
        """
        self.logger.info(f"Repository already exists at: {repo_dir}")
        try:
            import git
            repo = git.Repo(repo_dir)
            self.logger.info("Pulling latest changes from remote repository")

            # Killable and bounded (_run_git in this manager's groups), as the clone: GitPython's
            # fetch and pull had no timeout. Both commands together end within the bound.
            env = {**os.environ, **self._git_auth_env(repo.remotes.origin.url)}
            end = time.monotonic() + GIT_PULL_TIMEOUT_SECONDS
            for step in ('fetch', 'pull'):
                try:
                    self._git(['git', '-C', repo_dir, step, '-v', '--', 'origin'], end - time.monotonic(), env,
                              url=repo.remotes.origin.url)
                except subprocess.CalledProcessError as e:
                    # git's reason, without the command line and its -C <dir> (as GitPython raised it before)
                    reason = self.clone_failure(e.stderr, repo.remotes.origin.url, e.returncode, repo_dir)
                    raise git.exc.GitCommandError(['git', step], e.returncode, reason) from None

            self.logger.info(f"Repository successfully updated at: {repo_dir}")
            return repo_dir

        except subprocess.TimeoutExpired:
            # Not str(e): it quotes the command. Retryable: a plain Exception.
            raise Exception(f"Git pull timed out (bound {GIT_PULL_TIMEOUT_SECONDS} s, or the job's deadline "
                            "when sooner); its git commands were killed") from None
        except Exception as e:
            import git
            if isinstance(e, git.exc.GitCommandError):
                self.logger.warning(f"Failed to pull latest changes: {self._sanitize_error_message(str(e))}")
                self.logger.info("Falling back to cloning the repository")
                shutil.rmtree(repo_dir)
                raise
            else:
                raise
    
    def _clone_repository(self, repo_location: str, target_dir: str) -> str:
        """Clone a new repository.
        
        Credentials go to git through the child's environment only
        (_git_auth_env); the URL passed here should have none embedded.
        """
        self._ensure_clean_directory(target_dir)
        
        try:
            safe_url = self._sanitize_url_for_logging(repo_location)
            self.logger.info(f"Cloning repository from: {safe_url}")
            
            auth_env = self._git_auth_env(repo_location)
            if auth_env:
                provider = self._detect_provider_name(repo_location)
                self.logger.info(f"Using {provider} authentication via credential helper")
            
            # Not GitPython's clone_from: it has no timeout and cannot be killed (R7-1).
            self._git(['git', 'clone', '-v', '--', repo_location, target_dir], GIT_CLONE_TIMEOUT_SECONDS,
                      {**os.environ, **auth_env})
            self.logger.info(f"Repository successfully cloned to: {target_dir}")
            return target_dir

        except subprocess.CalledProcessError as e:
            # e.stderr is _run_git's (masked, capped); str(e) would show the command line and dir.
            reason = self.clone_failure(e.stderr, repo_location, e.returncode, target_dir)
            self.logger.error(f"Git clone failed: {reason}")

            # A resource issue: git killed (an OOM kill is -9), or its index-pack or unpack-objects child died
            if _smaller_clone_may_help(e.returncode, e.stderr):
                self.logger.warning("Detected potential resource issue, attempting shallow clone")
                if os.path.exists(target_dir):
                    shutil.rmtree(target_dir, ignore_errors=True)

                try:
                    return self._shallow_clone_fallback(repo_location, target_dir)
                except Exception as shallow_error:
                    shallow_msg = self._sanitize_error_message(str(shallow_error))
                    self.logger.error(f"Shallow clone also failed: {shallow_msg}")
                    raise Exception(f"Failed to clone repository even with shallow clone: {shallow_msg}") from None

            # from None: the chained CalledProcessError is the command line with the clone dir, and
            # a logged traceback (the SDK logs failed activities with exc_info) would print it.
            raise Exception(f"Failed to clone repository: {reason}") from None
        except subprocess.TimeoutExpired as e:
            # Not str(e): it quotes the command, whose URL may hold a password.
            raise Exception(f"Git clone timed out after {e.timeout:.0f} s") from None

    def _git(self, cmd: list, timeout: float, env=None, error=subprocess.CalledProcessError, url=None):
        """One clone command in this manager's git groups; a non-zero exit raises error(code, cmd, ., stderr).
        url: the remote's URL when cmd names it only as `origin` (its password is masked too)."""
        result = _run_git(cmd, timeout, self.git_groups, env=env, text=True, url=url)
        if result.returncode != 0:
            if error is subprocess.CalledProcessError:
                raise error(result.returncode, cmd, result.stdout, result.stderr)
            raise error(cmd, result.returncode, result.stderr)
        return result

    def _shallow_clone_fallback(self, repo_location: str, target_dir: str) -> str:
        """
        Perform a shallow clone as a fallback when normal clone fails due to resource constraints.
        
        Credentials go to git through the child's environment only.
        """
        self.logger.info("Attempting shallow clone with depth=1 to reduce memory usage")
        self._ensure_clean_directory(target_dir)
        
        cmd = [
            'git', 'clone',
            '--depth', '1',
            '--single-branch',
            '--no-tags',
            '--', repo_location,
            target_dir
        ]
        
        safe_url = self._sanitize_url_for_logging(repo_location)
        self.logger.debug(f"Shallow clone target: {safe_url}")
        
        try:
            self._git(cmd, 600, {**os.environ, **self._git_auth_env(repo_location)})
            
            self.logger.info(f"Repository successfully shallow cloned to: {target_dir}")
            return target_dir
            
        except subprocess.CalledProcessError as e:
            if _smaller_clone_may_help(e.returncode, e.stderr):
                self.logger.error("Even shallow clone was killed or its index-pack or unpack-objects died - severe resource constraints")
                return self._minimal_clone_fallback(repo_location, target_dir)
            
            raise Exception(f"Shallow clone failed: {self.clone_failure(e.stderr, repo_location, e.returncode, target_dir)}") from None
        except subprocess.TimeoutExpired:
            raise Exception("Shallow clone timed out") from None
    
    def _minimal_clone_fallback(self, repo_location: str, target_dir: str) -> str:
        """
        Perform a minimal clone with aggressive optimizations for constrained environments.
        
        Credentials go to git through the child's environment only.
        """
        self.logger.info("Attempting minimal clone with aggressive optimizations")
        # The killed clone before this one may have left a .git that already has `origin`.
        self._ensure_clean_directory(target_dir)
        # Also needed by checkout: --filter=blob:none fetches the blobs lazily.
        env = {**os.environ, **self._git_auth_env(repo_location)}
        
        try:
            git_c = ['git', '-C', target_dir]
            self._git(git_c + ['init'], 60, url=repo_location)
            
            safe_url = self._sanitize_url_for_logging(repo_location)
            self.logger.debug(f"Adding remote origin: {safe_url}")
            self._git(git_c + ['remote', 'add', '--', 'origin', repo_location], 60, url=repo_location)
            
            # Configure git to minimize memory usage
            self._git(git_c + ['config', 'core.compression', '0'], 60, url=repo_location)
            self._git(git_c + ['config', 'http.postBuffer', '524288000'], 60, url=repo_location)
            self._git(git_c + ['config', 'pack.windowMemory', '10m'], 60, url=repo_location)
            self._git(git_c + ['config', 'pack.packSizeLimit', '100m'], 60, url=repo_location)
            self._git(git_c + ['config', 'core.packedGitLimit', '128m'], 60, url=repo_location)
            self._git(git_c + ['config', 'core.packedGitWindowSize', '128m'], 60, url=repo_location)
            
            # Fetch with minimal data - using blob:none for lazy loading
            fetch_cmd = [
                'git', 'fetch',
                '--depth=1',
                '--no-tags',
                '--filter=blob:none',  # Lazy fetch blobs only when needed
                'origin', 'HEAD'
            ]
            
            self._git(git_c + fetch_cmd[1:], 600, env, url=repo_location)
            
            # Checkout the fetched branch
            self._git(git_c + ['checkout', 'FETCH_HEAD'], 600, env, url=repo_location)
            
            self.logger.info(f"Repository successfully cloned with minimal strategy to: {target_dir}")
            return target_dir
            
        except subprocess.CalledProcessError as e:
            # Not str(e): it is the command line with the clone dir, and drops git's reason.
            raise Exception(f"Minimal clone failed: {self.clone_failure(e.stderr, repo_location, e.returncode, target_dir)}") from None
        except subprocess.TimeoutExpired:
            raise Exception("Minimal clone timed out") from None
    
    def get_current_branch(self, repo_dir: str) -> str:
        """Get the current branch name of a git repository.

        Args:
            repo_dir: Directory containing the git repository

        Returns:
            The current branch name, or "main" as fallback if the command fails.
            Returns "HEAD" for detached HEAD state.
        """
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        # Fallback for detached HEAD or empty repo
        return "main"

    def push_with_authentication(self, repo_dir: str, branch: str = "main") -> dict:
        """
        Push changes to remote repository with proper authentication.

        Credentials go to git through the child's environment only; they are
        never embedded in URLs or written to git config.
        """
        auth_env = {}
        current_url = ''
        try:
            # Get current remote URL
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=repo_dir, capture_output=True, text=True
            )

            if result.returncode == 0:
                current_url = result.stdout.strip()
                safe_url = self._sanitize_url_for_logging(current_url)
                self.logger.info(f"Current remote URL: {safe_url}")

                auth_env = self._git_auth_env(current_url)
                if auth_env:
                    provider = self._detect_provider_name(current_url)
                    self.logger.info(f"Using {provider} authentication via credential helper for push")
            
            # Killable and bounded, as the clone (it had no timeout): in this manager's groups, so
            # their job deadline and kill() apply. stderr comes back masked and capped (_safe_stderr).
            try:
                push_result = _run_git(["git", "-C", repo_dir, "push", "origin", branch], GIT_PUSH_TIMEOUT_SECONDS,
                                       self.git_groups, env={**os.environ, **auth_env}, text=True, url=current_url)
            except subprocess.TimeoutExpired:
                message = (f"Failed to push changes: git push timed out (bound {GIT_PUSH_TIMEOUT_SECONDS} s, or "
                           "the job's deadline when sooner); its git commands were killed")
                return {"status": "failed", "message": message, "error": message}

            if push_result.returncode != 0:
                # The one clone text (git's reason, the credential wordings, the dir as <clone dir>)
                error_msg = self.clone_failure(push_result.stderr, current_url, push_result.returncode, repo_dir)
                return {
                    "status": "failed",
                    "message": f"Failed to push changes: {error_msg}",
                    "stderr": error_msg
                }
            
            self.logger.info(f"Successfully pushed changes to {branch}")
            return {
                "status": "success",
                "message": f"Successfully pushed changes to {branch}",
                "stdout": push_result.stdout
            }
            
        except Exception as e:
            error_msg = str(e)
            for path in sorted({repo_dir, os.path.realpath(repo_dir)} - {''}, key=len, reverse=True):
                error_msg = error_msg.replace(path, '<clone dir>')
            error_msg = self._sanitize_error_message(error_msg)
            return {
                "status": "failed",
                "message": f"Push operation failed: {error_msg}",
                "error": error_msg
            }
    
    def validate_github_token(self) -> dict:
        """
        Validate the GitHub token and return user information.
        
        Returns:
            Dictionary with validation status and user info
        """
        if not self.github_token:
            return {
                "status": "no_token",
                "message": "No GitHub token found in environment"
            }
        
        try:
            import requests
            headers = {
                'Authorization': f'token {self.github_token}',
                'Accept': 'application/vnd.github.v3+json',
                'X-GitHub-Api-Version': '2026-03-10'
            }
            response = requests.get('https://api.github.com/user', headers=headers, timeout=10)
            
            if response.status_code == 200:
                user_info = response.json()
                return {
                    "status": "valid",
                    "message": f"GitHub token authenticated as user: {user_info.get('login', 'unknown')}",
                    "user": user_info.get('login', 'unknown'),
                    "user_info": user_info
                }
            else:
                return {
                    "status": "invalid",
                    "message": f"GitHub token validation failed: HTTP {response.status_code}",
                    "status_code": response.status_code
                }
                
        except Exception as e:
            return {
                "status": "error",
                "message": f"Could not validate GitHub token: {str(e)}",
                "error": str(e)
            }
    
    def configure_git_user(self, repo_dir: str, user_name: str, user_email: str) -> bool:
        """
        Configure git user for commits in the repository.
        
        Args:
            repo_dir: Directory containing the git repository
            user_name: Git user name
            user_email: Git user email
            
        Returns:
            True if configuration was successful, False otherwise
        """
        # _run_git in this manager's groups (bounded, killed on a cancel, stderr masked); the log line
        # says git's reason (clone_failure), not CalledProcessError's text (the command line).
        try:
            for key, value in (("user.name", user_name), ("user.email", user_email)):
                result = _run_git(["git", "-C", repo_dir, "config", key, value], 60, self.git_groups, text=True)
                if result.returncode != 0:
                    reason = self.clone_failure(result.stderr, "", result.returncode, repo_dir)
                    self.logger.error(f"Failed to configure git user: git config {key} failed: {reason}")
                    return False
        except subprocess.TimeoutExpired as e:
            self.logger.error(f"Failed to configure git user: git config timed out after {e.timeout:.0f} s")
            return False
        except Exception as e:
            self.logger.error(f"Failed to configure git user: {without_userinfo(e)}")
            return False

        self.logger.info(f"Git configured with user: {user_name} <{user_email}>")
        return True
    
    def check_repository_permissions(self, repo_url: str) -> dict:
        """
        Check if the current GitHub token has push permissions to the repository.
        
        Args:
            repo_url: Repository URL to check permissions for
            
        Returns:
            Dictionary with permission check results
        """
        if not self.github_token:
            return {
                "status": "no_token",
                "message": "No GitHub token available to check permissions"
            }
        
        # Extract owner and repo from URL
        try:
            if self._provider_for_url(repo_url) != 'github':
                return {
                    "status": "not_github",
                    "message": "Repository is not hosted on GitHub"
                }
            
            # Parse GitHub URL to extract owner/repo
            # Handle both https://github.com/owner/repo and https://github.com/owner/repo.git
            url_path = urlparse(repo_url).path.strip('/').removesuffix('.git')
            if '/' not in url_path:
                return {
                    "status": "invalid_url",
                    "message": "Could not parse repository owner/name from URL"
                }
            
            owner, repo = url_path.split('/', 1)
            
            import requests
            headers = {
                'Authorization': f'token {self.github_token}',
                'Accept': 'application/vnd.github.v3+json',
                'X-GitHub-Api-Version': '2026-03-10'
            }
            
            # Check repository permissions
            api_url = f'https://api.github.com/repos/{owner}/{repo}'
            response = requests.get(api_url, headers=headers, timeout=10)
            
            if response.status_code == 200:
                repo_data = response.json()
                permissions = repo_data.get('permissions', {})
                
                can_push = permissions.get('push', False)
                can_admin = permissions.get('admin', False)
                
                if can_push or can_admin:
                    return {
                        "status": "allowed",
                        "message": f"Token has push permissions to {owner}/{repo}",
                        "permissions": permissions,
                        "owner": owner,
                        "repo": repo
                    }
                else:
                    return {
                        "status": "denied",
                        "message": f"Token does not have push permissions to {owner}/{repo}",
                        "permissions": permissions,
                        "owner": owner,
                        "repo": repo
                    }
            elif response.status_code == 404:
                return {
                    "status": "not_found",
                    "message": f"Repository {owner}/{repo} not found or no access",
                    "owner": owner,
                    "repo": repo
                }
            else:
                return {
                    "status": "error",
                    "message": f"GitHub API returned {response.status_code}",
                    "status_code": response.status_code,
                    "owner": owner,
                    "repo": repo
                }
                
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to check repository permissions: {str(e)}",
                "error": str(e)
            }
    
    def list_codecommit_repositories(self, region: str = None) -> dict:
        """
        List all CodeCommit repositories in the specified AWS region.

        Args:
            region: AWS region (defaults to AWS_DEFAULT_REGION env var or us-east-1)

        Returns:
            Dictionary with status and list of repositories
        """
        try:
            import boto3
            from utils.dynamodb_client import FIVE_TRIES_CONFIG

            # Determine region
            aws_region = region or os.getenv('AWS_DEFAULT_REGION', 'us-east-1')

            self.logger.info(f"Listing CodeCommit repositories in region {aws_region}")

            # Create CodeCommit client
            codecommit = boto3.client('codecommit', region_name=aws_region, config=FIVE_TRIES_CONFIG)

            # List repositories
            response = codecommit.list_repositories()

            repositories = []
            for repo_metadata in response.get('repositories', []):
                repo_name = repo_metadata['repositoryName']

                # Get detailed repository info
                try:
                    repo_detail = codecommit.get_repository(repositoryName=repo_name)
                    repo_info = repo_detail['repositoryMetadata']

                    repositories.append({
                        'name': repo_name,
                        'clone_url_http': repo_info['cloneUrlHttp'],
                        'clone_url_ssh': repo_info.get('cloneUrlSsh', ''),
                        'arn': repo_info.get('Arn', ''),
                        'description': repo_info.get('repositoryDescription', ''),
                        'created_date': repo_info.get('creationDate', ''),
                        'last_modified_date': repo_info.get('lastModifiedDate', '')
                    })
                except Exception as e:
                    self.logger.warning(f"Could not get details for repository {repo_name}: {str(e)}")
                    # Add basic info even if details fail
                    repositories.append({
                        'name': repo_name,
                        'clone_url_http': f"https://git-codecommit.{aws_region}.amazonaws.com/v1/repos/{repo_name}",
                        'error': str(e)
                    })

            self.logger.info(f"Found {len(repositories)} CodeCommit repositories")

            return {
                "status": "success",
                "region": aws_region,
                "count": len(repositories),
                "repositories": repositories
            }

        except Exception as e:
            self.logger.error(f"Failed to list CodeCommit repositories: {str(e)}")
            return {
                "status": "error",
                "message": f"Failed to list CodeCommit repositories: {str(e)}",
                "error": str(e)
            }

    def list_gitlab_repositories(self, token: str = None) -> dict:
        """
        List all GitLab repositories accessible by the token, from GITLAB_HOST when it is set, else gitlab.com.

        Args:
            token: GitLab personal access token (defaults to GITLAB_TOKEN env var)

        Returns:
            Dictionary with status and list of repositories
        """
        try:
            import urllib.request
            import json as json_module

            gitlab_token = token or self.gitlab_token
            if not gitlab_token:
                return {
                    "status": "error",
                    "message": "No GitLab token available. Set GITLAB_TOKEN environment variable.",
                    "error": "No token"
                }

            host = self.gitlab_host or 'gitlab.com'
            base_url = f"https://{host}"
            # A plain host name, and the same host rule as for a clone. The value is not shown: it may hold a password.
            if not (_HOST_RE.match(host) and self._is_gitlab_url(base_url)):
                return {
                    "status": "error",
                    "message": "GITLAB_HOST must be only the GitLab server's host name, for example gitlab.example.com "
                               "(no https://, port or path). No request was sent.",
                    "error": "Bad GITLAB_HOST"
                }

            self.logger.info(f"Listing GitLab repositories from {base_url}")

            opener = _same_server_opener(host)
            repositories = []
            page = 1

            while True:
                api_url = f"{base_url}/api/v4/projects?membership=true&per_page=100&page={page}"
                req = urllib.request.Request(api_url)
                req.add_header('PRIVATE-TOKEN', gitlab_token)

                with opener.open(req, timeout=REPO_LIST_TIMEOUT_SECONDS) as response:
                    data = json_module.loads(response.read().decode('utf-8'))

                if not data:
                    break

                for project in data:
                    repositories.append({
                        'name': project.get('path_with_namespace', project.get('name', '')),
                        'clone_url_http': project.get('http_url_to_repo', ''),
                        'description': project.get('description', '') or ''
                    })

                page += 1

            self.logger.info(f"Found {len(repositories)} GitLab repositories")

            return {
                "status": "success",
                "count": len(repositories),
                "repositories": repositories
            }

        except Exception as e:
            self.logger.error(f"Failed to list GitLab repositories: {str(e)}")
            return {
                "status": "error",
                "message": f"Failed to list GitLab repositories: {str(e)}",
                "error": str(e)
            }

    def list_bitbucket_repositories(self, username: str = None, app_password: str = None, workspace: str = None) -> dict:
        """
        List all Bitbucket repositories in the specified workspace. bitbucket.org only: Bitbucket Server has another API.

        Args:
            username: Bitbucket username (defaults to BITBUCKET_USERNAME env var)
            app_password: Bitbucket app password (defaults to BITBUCKET_APP_PASSWORD env var)
            workspace: Bitbucket workspace slug (defaults to BITBUCKET_WORKSPACE env var or username)

        Returns:
            Dictionary with status and list of repositories
        """
        try:
            import urllib.request
            import json as json_module
            import base64

            if self.bitbucket_host not in (None, 'bitbucket.org'):
                return {
                    "status": "error",
                    "message": "BITBUCKET_HOST is not bitbucket.org, and only bitbucket.org can be listed. Add the "
                               "repositories of an own server to prompts/repos.json by hand. No request was sent.",
                    "error": "Bitbucket Server not supported"
                }

            bb_username = username or self.bitbucket_username
            bb_app_password = app_password or self.bitbucket_app_password
            bb_workspace = workspace or (os.getenv('BITBUCKET_WORKSPACE', bb_username) or '').strip()

            if not bb_username or not bb_app_password:
                return {
                    "status": "error",
                    "message": "No Bitbucket credentials available. Set BITBUCKET_USERNAME and BITBUCKET_APP_PASSWORD.",
                    "error": "No credentials"
                }

            if not bb_workspace:
                return {
                    "status": "error",
                    "message": "No Bitbucket workspace specified. Set BITBUCKET_WORKSPACE environment variable.",
                    "error": "No workspace"
                }

            self.logger.info(f"Listing Bitbucket repositories in workspace {bb_workspace}")

            repositories = []
            host = 'api.bitbucket.org'
            opener = _same_server_opener(host)
            api_url = f"https://{host}/2.0/repositories/{bb_workspace}"

            # Create basic auth header
            credentials = base64.b64encode(f"{bb_username}:{bb_app_password}".encode()).decode()

            while api_url:
                req = urllib.request.Request(api_url)
                req.add_header('Authorization', f'Basic {credentials}')

                with opener.open(req, timeout=REPO_LIST_TIMEOUT_SECONDS) as response:
                    data = json_module.loads(response.read().decode('utf-8'))

                for repo in data.get('values', []):
                    clone_url = ''
                    for link in repo.get('links', {}).get('clone', []):
                        if link.get('name') == 'https':
                            clone_url = link.get('href', '')
                            break

                    repositories.append({
                        'name': repo.get('full_name', repo.get('name', '')),
                        'clone_url_http': clone_url,
                        'description': repo.get('description', '') or ''
                    })

                api_url = data.get('next')
                if api_url:
                    _check_same_server(api_url, host, "says the next page is on")

            self.logger.info(f"Found {len(repositories)} Bitbucket repositories")

            return {
                "status": "success",
                "count": len(repositories),
                "repositories": repositories
            }

        except Exception as e:
            self.logger.error(f"Failed to list Bitbucket repositories: {str(e)}")
            return {
                "status": "error",
                "message": f"Failed to list Bitbucket repositories: {str(e)}",
                "error": str(e)
            }

    def list_azure_devops_repositories(self, pat: str = None, organization: str = None, project: str = None) -> dict:
        """
        List all Azure DevOps repositories in the specified organization and project.

        Args:
            pat: Azure DevOps personal access token (defaults to AZURE_DEVOPS_PAT env var)
            organization: Azure DevOps organization (defaults to AZURE_DEVOPS_ORG env var)
            project: Azure DevOps project (defaults to AZURE_DEVOPS_PROJECT env var)

        Returns:
            Dictionary with status and list of repositories
        """
        try:
            import urllib.request
            import json as json_module
            import base64

            azure_pat = pat or self.azure_devops_pat
            azure_org = organization or (os.getenv('AZURE_DEVOPS_ORG') or '').strip()
            azure_project = project or (os.getenv('AZURE_DEVOPS_PROJECT') or '').strip()

            if not azure_pat:
                return {
                    "status": "error",
                    "message": "No Azure DevOps PAT available. Set AZURE_DEVOPS_PAT environment variable.",
                    "error": "No PAT"
                }

            if not azure_org:
                return {
                    "status": "error",
                    "message": "No Azure DevOps organization specified. Set AZURE_DEVOPS_ORG environment variable.",
                    "error": "No organization"
                }

            if not azure_project:
                return {
                    "status": "error",
                    "message": "No Azure DevOps project specified. Set AZURE_DEVOPS_PROJECT environment variable.",
                    "error": "No project"
                }

            self.logger.info(f"Listing Azure DevOps repositories in {azure_org}/{azure_project}")

            host = 'dev.azure.com'
            api_url = f"https://{host}/{azure_org}/{azure_project}/_apis/git/repositories?api-version=7.1"

            # Create basic auth header (empty username, PAT as password)
            credentials = base64.b64encode(f":{azure_pat}".encode()).decode()

            req = urllib.request.Request(api_url)
            req.add_header('Authorization', f'Basic {credentials}')

            with _same_server_opener(host).open(req, timeout=REPO_LIST_TIMEOUT_SECONDS) as response:
                data = json_module.loads(response.read().decode('utf-8'))

            repositories = []
            for repo in data.get('value', []):
                repositories.append({
                    'name': repo.get('name', ''),
                    'clone_url_http': repo.get('remoteUrl', ''),
                    'description': repo.get('project', {}).get('description', '') or ''
                })

            self.logger.info(f"Found {len(repositories)} Azure DevOps repositories")

            return {
                "status": "success",
                "count": len(repositories),
                "repositories": repositories
            }

        except Exception as e:
            self.logger.error(f"Failed to list Azure DevOps repositories: {str(e)}")
            return {
                "status": "error",
                "message": f"Failed to list Azure DevOps repositories: {str(e)}",
                "error": str(e)
            }

    def _ensure_clean_directory(self, directory: str):
        """Ensure a directory is clean and ready for use."""
        if os.path.exists(directory):
            self.logger.info(f"Cleaning up existing directory: {directory}")
            shutil.rmtree(directory)
        os.makedirs(directory, exist_ok=True) 