from temporalio import activity
import os
import re
import stat
import sys
import json
import asyncio
import concurrent.futures
import functools
import shutil
import subprocess
import time
from typing import Optional

# Import Pydantic models for type safety
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from models import AnalyzeWithClaudeInput, AnalyzeWithClaudeOutput, PromptContextDict
from activities import clone_location
from activities.clone_location import require_clone
from utils.log_safety import without_userinfo
# One kill path for every git command of a clone job, the first clone included (CORE-18).
from utils.git_process import _GitGroups, _group_alive, _kill_group, _run_git  # noqa: F401

# Add parent directory to path to import investigator
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

@activity.defn
async def update_repos_list() -> dict:
    """
    Update the repos.json file by fetching repositories from GitHub or CodeCommit.
    When CODECOMMIT_ENABLED=true, lists repos from CodeCommit via boto3.
    Otherwise, runs the update_repos.py script for GitHub.

    Only the provider's list runs in a thread, not the reading and writing of repos.json: a thread
    outlives an activity that timed out, and a late write could replace the retry's file (AUD-CORE-19).
    The GitHub script writes the file itself; its 5 minute limit ends it before this activity's 10.
    A table thread, not a default one: model calls and clones hold those for minutes.

    Returns:
        Dictionary containing the update status and summary
    """
    import subprocess
    import json

    activity.logger.info("Starting repository list update")

    if _repos_source() != "file":
        # The daily list is the registered repos (or a bad REPOS_SOURCE, which read_repos_config
        # reports): repos.json is not read, so do not spend minutes and API calls refreshing it.
        return {"status": "skipped", "message": "REPOS_SOURCE is not 'file': the daily list comes from the "
                                                "registered repos, repos.json is not refreshed"}

    # Check if CodeCommit is enabled
    codecommit_enabled = os.getenv('CODECOMMIT_ENABLED', '').lower() == 'true'

    if codecommit_enabled:
        activity.logger.info("CodeCommit mode enabled, listing repositories from AWS CodeCommit")
        return await _update_repos_from_codecommit()

    gitlab_enabled = os.getenv('GITLAB_ENABLED', '').lower() == 'true'
    bitbucket_enabled = os.getenv('BITBUCKET_ENABLED', '').lower() == 'true'
    azure_devops_enabled = os.getenv('AZURE_DEVOPS_ENABLED', '').lower() == 'true'

    if gitlab_enabled:
        activity.logger.info("GitLab mode enabled, listing repositories from GitLab")
        return await _update_repos_from_gitlab()
    elif bitbucket_enabled:
        activity.logger.info("Bitbucket mode enabled, listing repositories from Bitbucket")
        return await _update_repos_from_bitbucket()
    elif azure_devops_enabled:
        activity.logger.info("Azure DevOps mode enabled, listing repositories from Azure DevOps")
        return await _update_repos_from_azure_devops()
    else:
        activity.logger.info("GitHub mode, running update_repos.py script")
        return await _update_repos_from_github()


async def _update_repos_from_github() -> dict:
    """
    Update repos.json by running the update_repos.py script for GitHub.

    Returns:
        Dictionary containing the update status and summary
    """
    import subprocess
    import json
    from utils.dynamodb_client import in_table_thread

    try:
        # Get the path to the update_repos.py script
        script_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "scripts", "update_repos.py"
        )

        activity.logger.info(f"Running update_repos.py script at: {script_path}")

        # Run the script using the same Python interpreter
        result = await in_table_thread(functools.partial(
            subprocess.run,
            [sys.executable, script_path],
            capture_output=True,
            text=True,
            timeout=300  # 5 minute timeout for the update process
        ))

        if result.returncode != 0:
            error_msg = f"Update repos script failed with exit code {result.returncode}. Error: {result.stderr}"
            activity.logger.error(error_msg)
            return {
                "status": "failed",
                "error": error_msg,
                "stdout": result.stdout,
                "stderr": result.stderr
            }

        # Parse the output to get summary information
        lines = result.stdout.split('\n')
        summary = {
            "status": "success",
            "message": "Repository list updated successfully from GitHub",
            "output": result.stdout
        }

        # Try to extract key metrics from output
        for line in lines:
            if "Successfully fetched" in line:
                summary["fetched_repos"] = line
            elif "repositories already in repos.json" in line:
                summary["existing_repos"] = line
            elif "repositories from skip list" in line:
                summary["skipped_repos"] = line
            elif "new active repositories to add" in line:
                summary["new_repos"] = line
            elif "Total repositories:" in line:
                summary["total_repos"] = line

        activity.logger.info(f"Update repos completed: {summary.get('total_repos', 'Unknown total')}")
        return summary

    except subprocess.TimeoutExpired:
        error_msg = "Update repos script timed out after 5 minutes"
        activity.logger.error(error_msg)
        return {"status": "failed", "error": error_msg}
    except Exception as e:
        error_msg = f"Failed to run update repos script: {str(e)}"
        activity.logger.error(error_msg)
        return {"status": "failed", "error": error_msg}


async def _update_repos_from_codecommit() -> dict:
    """
    Update repos.json by fetching repositories from AWS CodeCommit.

    Returns:
        Dictionary containing the update status and summary
    """
    import json
    from investigator.core.git_manager import GitRepositoryManager
    from utils.dynamodb_client import in_table_thread
    import logging

    try:
        # Create a logger and GitRepositoryManager
        logger = logging.getLogger("codecommit_sync")
        git_manager = GitRepositoryManager(logger)

        # List CodeCommit repositories
        result = await in_table_thread(git_manager.list_codecommit_repositories)

        if result['status'] != 'success':
            error_msg = f"Failed to list CodeCommit repositories: {result.get('message', 'Unknown error')}"
            activity.logger.error(error_msg)
            return {
                "status": "failed",
                "error": error_msg
            }

        codecommit_repos = result['repositories']
        activity.logger.info(f"Found {len(codecommit_repos)} CodeCommit repositories")

        # Load existing repos.json
        repos_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "prompts", "repos.json"
        )

        try:
            with open(repos_file, 'r') as f:
                repos_data = json.load(f)
        except FileNotFoundError:
            # Create new structure if file doesn't exist
            repos_data = {
                "default": "",
                "_comment": "CodeCommit repositories",
                "repositories": {}
            }

        existing_repos = repos_data.get("repositories", {})

        # Build fresh repo map from CodeCommit — replaces hardcoded/stale
        # entries that don't belong. Preserves type/description from existing
        # entries if the repo name matches (user customizations).
        fresh_repos = {}
        new_repos_added = 0
        updated_existing = 0

        for repo in codecommit_repos:
            repo_name = repo['name']

            if repo_name in existing_repos and isinstance(existing_repos[repo_name], dict):
                # Preserve user customizations (type, description) but update URL
                entry = existing_repos[repo_name].copy()
                entry["url"] = repo['clone_url_http']
                fresh_repos[repo_name] = entry
                updated_existing += 1
            else:
                # New repository
                fresh_repos[repo_name] = {
                    "url": repo['clone_url_http'],
                    "description": repo.get('description', 'CodeCommit repository'),
                    "type": "generic"
                }
                new_repos_added += 1

        removed_count = len([k for k, v in existing_repos.items()
                            if isinstance(v, dict) and k not in fresh_repos])

        # Replace entire repositories section with CodeCommit repos only
        repos_data['repositories'] = fresh_repos

        # Write back to file
        with open(repos_file, 'w') as f:
            json.dump(repos_data, f, indent=2)

        summary = {
            "status": "success",
            "message": "Repository list updated successfully from CodeCommit",
            "region": result['region'],
            "total_codecommit_repos": len(codecommit_repos),
            "new_repos_added": new_repos_added,
            "updated_existing": updated_existing,
            "removed_stale": removed_count,
            "total_repos_in_json": len(fresh_repos)
        }

        activity.logger.info(
            f"CodeCommit sync completed: {new_repos_added} new, "
            f"{updated_existing} updated, {removed_count} removed, "
            f"total: {len(fresh_repos)}"
        )

        return summary

    except Exception as e:
        error_msg = f"Failed to update repos from CodeCommit: {str(e)}"
        activity.logger.error(error_msg)
        return {
            "status": "failed",
            "error": error_msg
        }


async def _update_repos_from_gitlab() -> dict:
    """
    Update repos.json by fetching repositories from GitLab.

    Returns:
        Dictionary containing the update status and summary
    """
    import json
    from investigator.core.git_manager import GitRepositoryManager
    from utils.dynamodb_client import in_table_thread
    import logging

    try:
        logger = logging.getLogger("gitlab_sync")
        git_manager = GitRepositoryManager(logger)

        result = await in_table_thread(git_manager.list_gitlab_repositories)

        if result['status'] != 'success':
            error_msg = f"Failed to list GitLab repositories: {result.get('message', 'Unknown error')}"
            activity.logger.error(error_msg)
            return {
                "status": "failed",
                "error": error_msg
            }

        gitlab_repos = result['repositories']
        activity.logger.info(f"Found {len(gitlab_repos)} GitLab repositories")

        repos_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "prompts", "repos.json"
        )

        try:
            with open(repos_file, 'r') as f:
                repos_data = json.load(f)
        except FileNotFoundError:
            repos_data = {
                "default": "",
                "_comment": "GitLab repositories",
                "repositories": {}
            }

        existing_repos = repos_data.get("repositories", {})
        new_repos_added = 0
        skipped_existing = 0

        for repo in gitlab_repos:
            repo_name = repo['name']

            if repo_name in existing_repos:
                skipped_existing += 1
                continue

            existing_repos[repo_name] = {
                "url": repo['clone_url_http'],
                "description": repo.get('description', 'GitLab repository'),
                "type": "generic"
            }
            new_repos_added += 1

        repos_data['repositories'] = existing_repos

        with open(repos_file, 'w') as f:
            json.dump(repos_data, f, indent=2)

        summary = {
            "status": "success",
            "message": "Repository list updated successfully from GitLab",
            "total_gitlab_repos": len(gitlab_repos),
            "new_repos_added": new_repos_added,
            "skipped_existing": skipped_existing,
            "total_repos_in_json": len(existing_repos)
        }

        activity.logger.info(
            f"GitLab sync completed: {new_repos_added} new repos added, "
            f"{skipped_existing} already existed, total: {len(existing_repos)}"
        )

        return summary

    except Exception as e:
        error_msg = f"Failed to update repos from GitLab: {str(e)}"
        activity.logger.error(error_msg)
        return {
            "status": "failed",
            "error": error_msg
        }


async def _update_repos_from_bitbucket() -> dict:
    """
    Update repos.json by fetching repositories from Bitbucket.

    Returns:
        Dictionary containing the update status and summary
    """
    import json
    from investigator.core.git_manager import GitRepositoryManager
    from utils.dynamodb_client import in_table_thread
    import logging

    try:
        logger = logging.getLogger("bitbucket_sync")
        git_manager = GitRepositoryManager(logger)

        result = await in_table_thread(git_manager.list_bitbucket_repositories)

        if result['status'] != 'success':
            error_msg = f"Failed to list Bitbucket repositories: {result.get('message', 'Unknown error')}"
            activity.logger.error(error_msg)
            return {
                "status": "failed",
                "error": error_msg
            }

        bitbucket_repos = result['repositories']
        activity.logger.info(f"Found {len(bitbucket_repos)} Bitbucket repositories")

        repos_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "prompts", "repos.json"
        )

        try:
            with open(repos_file, 'r') as f:
                repos_data = json.load(f)
        except FileNotFoundError:
            repos_data = {
                "default": "",
                "_comment": "Bitbucket repositories",
                "repositories": {}
            }

        existing_repos = repos_data.get("repositories", {})
        new_repos_added = 0
        skipped_existing = 0

        for repo in bitbucket_repos:
            repo_name = repo['name']

            if repo_name in existing_repos:
                skipped_existing += 1
                continue

            existing_repos[repo_name] = {
                "url": repo['clone_url_http'],
                "description": repo.get('description', 'Bitbucket repository'),
                "type": "generic"
            }
            new_repos_added += 1

        repos_data['repositories'] = existing_repos

        with open(repos_file, 'w') as f:
            json.dump(repos_data, f, indent=2)

        summary = {
            "status": "success",
            "message": "Repository list updated successfully from Bitbucket",
            "total_bitbucket_repos": len(bitbucket_repos),
            "new_repos_added": new_repos_added,
            "skipped_existing": skipped_existing,
            "total_repos_in_json": len(existing_repos)
        }

        activity.logger.info(
            f"Bitbucket sync completed: {new_repos_added} new repos added, "
            f"{skipped_existing} already existed, total: {len(existing_repos)}"
        )

        return summary

    except Exception as e:
        error_msg = f"Failed to update repos from Bitbucket: {str(e)}"
        activity.logger.error(error_msg)
        return {
            "status": "failed",
            "error": error_msg
        }


async def _update_repos_from_azure_devops() -> dict:
    """
    Update repos.json by fetching repositories from Azure DevOps.

    Returns:
        Dictionary containing the update status and summary
    """
    import json
    from investigator.core.git_manager import GitRepositoryManager
    from utils.dynamodb_client import in_table_thread
    import logging

    try:
        logger = logging.getLogger("azure_devops_sync")
        git_manager = GitRepositoryManager(logger)

        result = await in_table_thread(git_manager.list_azure_devops_repositories)

        if result['status'] != 'success':
            error_msg = f"Failed to list Azure DevOps repositories: {result.get('message', 'Unknown error')}"
            activity.logger.error(error_msg)
            return {
                "status": "failed",
                "error": error_msg
            }

        azure_repos = result['repositories']
        activity.logger.info(f"Found {len(azure_repos)} Azure DevOps repositories")

        repos_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "prompts", "repos.json"
        )

        try:
            with open(repos_file, 'r') as f:
                repos_data = json.load(f)
        except FileNotFoundError:
            repos_data = {
                "default": "",
                "_comment": "Azure DevOps repositories",
                "repositories": {}
            }

        existing_repos = repos_data.get("repositories", {})
        new_repos_added = 0
        skipped_existing = 0

        for repo in azure_repos:
            repo_name = repo['name']

            if repo_name in existing_repos:
                skipped_existing += 1
                continue

            existing_repos[repo_name] = {
                "url": repo['clone_url_http'],
                "description": repo.get('description', 'Azure DevOps repository'),
                "type": "generic"
            }
            new_repos_added += 1

        repos_data['repositories'] = existing_repos

        with open(repos_file, 'w') as f:
            json.dump(repos_data, f, indent=2)

        summary = {
            "status": "success",
            "message": "Repository list updated successfully from Azure DevOps",
            "total_azure_devops_repos": len(azure_repos),
            "new_repos_added": new_repos_added,
            "skipped_existing": skipped_existing,
            "total_repos_in_json": len(existing_repos)
        }

        activity.logger.info(
            f"Azure DevOps sync completed: {new_repos_added} new repos added, "
            f"{skipped_existing} already existed, total: {len(existing_repos)}"
        )

        return summary

    except Exception as e:
        error_msg = f"Failed to update repos from Azure DevOps: {str(e)}"
        activity.logger.error(error_msg)
        return {
            "status": "failed",
            "error": error_msg
        }

def _repos_source() -> Optional[str]:
    """Where the daily run's repo list comes from: REPOS_SOURCE 'table' or 'file'; None if neither.

    Unset or blank: 'file' when prompt context storage is file (local development, so no
    AWS call), else 'table'.
    """
    value = os.environ.get("REPOS_SOURCE", "").strip().lower()
    if not value:
        from utils.prompt_context import get_storage_backend
        return "file" if get_storage_backend() == "file" else "table"
    return value if value in ("table", "file") else None


# The table read must end well inside read_repos_config's 30 s start-to-close timeout: a
# timeout there fails the activity 3 times, and the workflow then ends FAILED for good.
REPOS_READ_BUDGET_SECONDS = 20
_REPOS_READ_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="repos-read")
_URL_PREFIXES = ("http://", "https://")


def _unsafe_text(text: str) -> bool:
    """Control (Cc) or format (Cf: zero-width, bidi overrides, BOM) characters, line/paragraph
    separators, or any space but U+0020 (NBSP and the other Zs)."""
    import unicodedata
    return any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") or (unicodedata.category(c) == "Zs" and c != " ")
               for c in text)


def _daily_refusal(name, info) -> Optional[str]:
    """The one rule for a repo the daily run may start; None = may start, else why not.

    Name: a non-empty string with no control or format characters, no line breaks, no space
    but U+0020 and no '@' (a name may be URL-shaped, and names are logged). URL: a string
    starting http:// or https:// (lower case) with no whitespace or control characters.
    Enabled: unless `enabled` is false-like (false, "false" in any case or spacing, 0, null,
    ""); missing = enabled, as reposwarm-api shows it. Last, the entry must build the very
    InvestigateSingleRepoRequest the workflow builds from it: a model refusal would be logged
    by the workflow with the model's text, which quotes the URL (and any password in it).
    """
    if not isinstance(name, str) or not name.strip():
        return "no name"
    if _unsafe_text(name) or "@" in name:
        return "unsafe name"
    if not isinstance(info, dict):
        return "not an object"
    url = info.get("url")
    if not isinstance(url, str) or not url.startswith(_URL_PREFIXES):
        return "url is not http(s)"
    if _unsafe_text(url) or any(c.isspace() for c in url):
        return "unsafe url"
    if _false_like(info.get("enabled", True)):
        return "not enabled"
    try:
        from models import InvestigateSingleRepoRequest
        InvestigateSingleRepoRequest(repo_name=name, repo_url=url, repo_type=info.get("type", "generic"))
    except Exception:  # the model's text is not used: it quotes the value
        return "not a valid run request"
    return None


def _false_like(value) -> bool:
    """false, null, 0 (a DynamoDB number is a Decimal), or a string that is "" or "false" after strip/lower."""
    from decimal import Decimal
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("", "false")
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) and value == 0


def _daily_repos(entries) -> dict:
    """The daily list from (name, entry) pairs: entries that pass _daily_refusal, url and type only.

    Names starting with '_' (reposwarm-api's own rows, repos.json comments) are left out
    silently; any other refused entry is logged by name only (never its url).
    """
    from utils.log_safety import without_userinfo
    repos = {}
    for name, info in entries:
        if isinstance(name, str) and name.startswith("_"):
            continue
        reason = _daily_refusal(name, info)
        if reason:
            activity.logger.warning(f"Left out of the daily list: {without_userinfo(repr(name), 120)} ({reason})")
            continue
        repos[name] = {k: info[k] for k in ("url", "type") if k in info}
    return dict(sorted(repos.items()))


async def _read_registered_rows() -> list:
    """The table's repo-list rows, or TimeoutError after REPOS_READ_BUDGET_SECONDS."""
    import time
    from utils.dynamodb_client import get_dynamodb_client
    deadline = time.monotonic() + REPOS_READ_BUDGET_SECONDS
    # A thread of its own: the scan blocks, the event loop must keep running other steps, and the
    # default pool may be full of model calls and clones, which would starve the read.
    # shortcut: on overrun the thread is not stopped; it ends after its current page (or
    # SSM/client set-up) returns, at the next deadline check, and until then a next read waits
    # for it (cycles are hours apart). Each call is bounded by dynamodb_client.BOTO_CONFIG
    # (5 s connect, 15 s read per try, 2 tries).
    job = asyncio.get_running_loop().run_in_executor(
        _REPOS_READ_EXECUTOR, lambda: get_dynamodb_client().list_registered_repos(deadline))
    job.add_done_callback(lambda j: j.cancelled() or j.exception())  # a late error is not "never retrieved"
    return await asyncio.wait_for(asyncio.shield(job), REPOS_READ_BUDGET_SECONDS)


@activity.defn
async def read_repos_config() -> dict:
    """
    The daily run's repo list: {"repositories": {name: {"url", ["type"]}}}.

    REPOS_SOURCE=table: the repos registered through reposwarm-api in the DynamoDB table.
    REPOS_SOURCE=file: prompts/repos.json. Both go through _daily_repos.
    """
    from utils.log_safety import without_userinfo

    activity.logger.info("Reading repositories configuration")

    # R4-6: the image's prompts/repos.json is a sample list (react, ...), not the operator's
    # repos. A failure runs no repo this cycle and is reported under "warning", not "error":
    # the workflow's "error" path builds a result that fails validation and so ends the
    # long-running daily workflow for good (failed=1 with total_repos=0).
    def no_repos(warning: str) -> dict:
        warning = without_userinfo(warning, 300)
        activity.logger.error(f"{warning}; no repos run this cycle")
        return {"warning": warning, "repositories": {}}

    source = _repos_source()
    if source is None:
        return no_repos(f"REPOS_SOURCE must be 'table' or 'file', got {os.environ.get('REPOS_SOURCE', '')[:40]!r}")
    if source == "file":
        data = _read_repos_file()
        if "error" in data:
            return data  # as before this change
        repositories = data.get("repositories")
        return {**data, "repositories": _daily_repos(repositories.items() if isinstance(repositories, dict) else [])}
    try:
        rows = await _read_registered_rows()
    except TimeoutError:  # asyncio.wait_for's, or the scan's own deadline check
        return no_repos(f"Reading the registered repos from the table took longer than "
                        f"{REPOS_READ_BUDGET_SECONDS} s")
    except Exception as e:
        # No fallback to repos.json: that would run repos nobody registered.
        return no_repos(f"Could not read the registered repos from the table: {type(e).__name__}: {e}")
    repositories = _daily_repos((row.get("repository_name"), row) for row in rows)
    activity.logger.info(f"Read {len(repositories)} registered repositories from the table ({len(rows)} rows)")
    return {"repositories": repositories}


# The daily parent asks this before each chunk; its start-to-close is 30 s.
OPEN_RUNS_BUDGET_SECONDS = 20
OPEN_RUNS_MAX = 500
_OPEN_RUNS_QUERY = "WorkflowType = 'InvestigateSingleRepoWorkflow' AND ExecutionStatus = 'Running'"


def _start_repo_name(event) -> Optional[str]:
    """repo_name from a run's start event: its first input is a JSON request object."""
    payloads = event.workflow_execution_started_event_attributes.input.payloads
    if not payloads or payloads[0].metadata.get("encoding") != b"json/plain":
        return None
    try:
        request = json.loads(payloads[0].data)
    except ValueError:
        return None
    name = request.get("repo_name") if isinstance(request, dict) else None
    return name if isinstance(name, str) else None


@activity.defn
async def list_open_single_runs(repo_names: list) -> dict:
    """Which of repo_names has an open InvestigateSingleRepoWorkflow run: {"runs": {repo_name: workflow_id}}.

    repo_name is the key a run writes its docs and metadata under, whoever started it (the
    API, the CLI client, another daily run). A run whose input has no repo_name is left out.
    On an error or past OPEN_RUNS_BUDGET_SECONDS it returns what it found with a "warning"; the
    caller then starts the repos it did not find, as before this check.
    """
    import time
    deadline = time.monotonic() + OPEN_RUNS_BUDGET_SECONDS
    client = activity.client()
    wanted = {n for n in repo_names if isinstance(n, str)}
    runs: dict = {}

    async def scan():
        seen = 0
        async for execution in client.list_workflows(_OPEN_RUNS_QUERY, page_size=100):
            seen += 1
            if seen > OPEN_RUNS_MAX:
                return f"more than {OPEN_RUNS_MAX} open runs; only the first {OPEN_RUNS_MAX} were checked"
            handle = client.get_workflow_handle(execution.id, run_id=execution.run_id)
            async for event in handle.fetch_history_events(page_size=1):
                name = _start_repo_name(event)
                if name in wanted:
                    runs.setdefault(name, without_userinfo(execution.id, 300))
                break  # the start event is the first one
            if time.monotonic() > deadline:
                raise TimeoutError
        return None

    try:
        note = await asyncio.wait_for(scan(), OPEN_RUNS_BUDGET_SECONDS)
    except (TimeoutError, asyncio.TimeoutError):
        note = f"listing the open runs took longer than {OPEN_RUNS_BUDGET_SECONDS} s"
    except Exception as e:
        # The type only: an RPC error's text may quote a run's id or input.
        note = f"could not list the open runs: {type(e).__name__}"
    if note:
        activity.logger.warning(f"Open-run check: {note}; repos not found open start as before")
        return {"warning": note, "runs": runs}
    return {"runs": runs}


def _read_repos_file() -> dict:
    """prompts/repos.json (REPOS_SOURCE=file, and the client's lookup of a repo by name)."""
    repos_file_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "prompts",
        "repos.json"
    )
    
    try:
        with open(repos_file_path, 'r') as f:
            repos_data = json.load(f)
            activity.logger.info(f"Successfully read repos.json with {len(repos_data.get('repositories', {}))} repositories")
            return repos_data
    except Exception as e:
        activity.logger.error(f"Failed to read repos.json: {str(e)}")
        return {"error": str(e), "repositories": {}}

def _read_arch_file_content(arch_file_path: str) -> str:
    """
    Read the content of the arch file.
    
    Args:
        arch_file_path: Path to the arch file
        
    Returns:
        Content of the arch file as string, or empty string if file cannot be read
    """
    try:
        if os.path.exists(arch_file_path):
            with open(arch_file_path, 'r', encoding='utf-8') as f:
                return f.read()
        else:
            return ""
    except Exception as e:
        return f"Error reading arch file: {str(e)}"


def _is_inside(root: str, path: str) -> bool:
    """True when path, with every symlink followed, stays inside root."""
    root_real = os.path.realpath(root)
    path_real = os.path.realpath(path)
    return os.path.commonpath([root_real, path_real]) == root_real


def _is_non_retryable_analysis_error(error: Exception) -> bool:
    try:
        from investigator.core.claude_analyzer import NonRetryableAnalysisError
    except ImportError:
        return False
    return isinstance(error, NonRetryableAnalysisError)


def _non_retryable(message: str):
    """An activity error Temporal must not retry: the input will not change on retry."""
    from temporalio.exceptions import ApplicationError
    return ApplicationError(message, non_retryable=True)


def _arch_file_name(repo_name) -> str:
    """Return '<repo_name>.arch.md', or raise if repo_name is not one plain file name."""
    name = repo_name if isinstance(repo_name, str) else ""
    filename = f"{name}.arch.md"
    if (
        not name.strip()
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or len(filename.encode("utf-8")) > 255
    ):
        raise _non_retryable(f"unsafe repo_name for hub file: {repo_name!r}")
    return filename


def _arch_hub_entries(arch_files: list) -> list:
    """Validate every repo_name before anything is written; skip entries with no name or content."""
    entries = []
    for arch_data in arch_files:
        repo_name = arch_data.get("repo_name")
        arch_content = arch_data.get("arch_file_content", "")
        if not repo_name or not arch_content:
            activity.logger.warning(f"Skipping empty architecture data for: {repo_name}")
            continue
        entries.append((_arch_file_name(repo_name), arch_content))
    return entries


def _hub_file_path(target_dir: str, filename: str) -> str:
    """Join filename to target_dir and refuse a path that a symlink sends elsewhere."""
    file_path = os.path.join(target_dir, filename)
    if os.path.dirname(os.path.realpath(file_path)) != os.path.realpath(target_dir):
        raise _non_retryable(f"hub file {filename!r} resolves outside {target_dir}")
    return file_path


def _hub_target_dir(root: str, files_dir: str) -> str:
    """Create and return root/files_dir, refusing a files dir that a symlink sends outside root.

    A link to another directory inside root is allowed.
    """
    target_dir = os.path.join(root, files_dir) if files_dir else root
    if not _is_inside(root, target_dir):
        raise _non_retryable(f"hub files dir {files_dir!r} resolves outside {root}")
    os.makedirs(target_dir, exist_ok=True)
    return target_dir


async def _save_to_arch_hub_local(arch_files: list) -> dict:
    """Save architecture files to a local directory instead of git."""
    from investigator.core.config import Config

    local_path = Config.ARCH_HUB_LOCAL_PATH
    if not local_path:
        return {"status": "error", "message": "ARCH_HUB_LOCAL_PATH not set"}

    entries = _arch_hub_entries(arch_files)

    os.makedirs(local_path, exist_ok=True)

    # Determine target dir (with optional ARCH_HUB_FILES_DIR subdirectory)
    target_dir = _hub_target_dir(local_path, Config.ARCH_HUB_FILES_DIR)

    saved_files = []
    for filename, arch_content in entries:
        file_path = _hub_file_path(target_dir, filename)
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(arch_content)
        saved_files.append(filename)
        activity.logger.info(f"Saved architecture file locally: {file_path}")
        try:
            activity.heartbeat(f"local:saved:{filename}")
        except Exception:
            pass

    if not saved_files:
        return {"status": "completed", "message": "No architecture files to save", "files_saved": []}

    activity.logger.info(f"Saved {len(saved_files)} files to {target_dir}")
    return {
        "status": "success",
        "message": f"Saved {len(saved_files)} architecture files locally",
        "files_saved": saved_files,
        "local_path": local_path
    }


# The hub save's git commands (clone, push) end within this, 60 s under its 600 s start-to-close,
# as the clone job's (CLONE_JOB_TIMEOUT_SECONDS).
HUB_GIT_JOB_TIMEOUT_SECONDS = 540


async def _git_job(groups: "_GitGroups", detail: str, fn, *args):
    """fn(*args) in a thread, as the clone runs: the event loop stays free and the activity
    heartbeats every CLONE_HEARTBEAT_SECONDS, so a cancel reaches it; on a failure or cancel its
    git commands (in groups) are killed and the thread is waited for (bounded) before re-raising."""
    job = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        while not job.done():
            await asyncio.wait([job], timeout=CLONE_HEARTBEAT_SECONDS)
            if activity.in_activity():
                activity.heartbeat(detail)
        return job.result()
    except BaseException:
        groups.kill()
        await _wait_through_cancels(job, CLONE_THREAD_WAIT_SECONDS)
        raise


def _hub_local_git(git_manager, groups: "_GitGroups", repo_url: str, repo_dir: str, args: list, failed: str = None):
    """A local git command in the hub clone, run by _run_git in the hub job's groups (so within
    GIT_LOCAL_TIMEOUT_SECONDS and the job's deadline, killed on a cancel, stderr masked by _safe_stderr
    with repo_url's password). Call it through _git_job: it blocks. On a failure, "<failed>: <git's
    reason>" (clone_failure, the dir as <clone dir>), never a CalledProcessError or TimeoutExpired,
    whose text is the command line and which a logged traceback would print."""
    failed = failed or f"git {args[0]} failed"
    try:
        result = _run_git(["git", "-C", repo_dir, *args], GIT_LOCAL_TIMEOUT_SECONDS, groups,
                          text=True, url=repo_url)
    except subprocess.TimeoutExpired as e:
        raise Exception(f"{failed}: git timed out after {e.timeout:.0f} s; it was killed") from None
    if result.returncode != 0 and not (args[0] == "commit" and "nothing to commit" in result.stdout):
        raise Exception(f"{failed}: {git_manager.clone_failure(result.stderr, repo_url, result.returncode, repo_dir)}")
    return result


@activity.defn
async def save_to_arch_hub(arch_files: list) -> dict:
    """
    Activity that saves architecture files to the results repository.
    
    Args:
        arch_files: List of dictionaries containing repo_name and arch_file_content
    
    Returns:
        Dictionary with the result of the operation
    """
    import tempfile
    import shutil
    from datetime import datetime
    # Import here to avoid workflow sandbox issues
    from investigator.core.config import Config

    # Local file save mode — skip git entirely
    if Config.ARCH_HUB_MODE == "local":
        activity.logger.info("Using local file save mode (ARCH_HUB_MODE=local)")
        try:
            activity.heartbeat("start:save_to_arch_hub_local")
        except Exception:
            pass
        return await _save_to_arch_hub_local(arch_files)
    
    # Skip if arch-hub is not configured (still using default placeholder URL)
    if Config.ARCH_HUB_BASE_URL in ("https://github.com/your-org", ""):
        activity.logger.warning("Architecture hub not configured — skipping save. "
                              "Set up with: reposwarm config arch-hub local <path> "
                              "or: reposwarm config arch-hub github --url <url>")
        return {
            "status": "skipped",
            "message": "Architecture hub not configured (ARCH_HUB_BASE_URL is default placeholder). "
                       "Configure with: reposwarm config arch-hub local <path>",
            "files_saved": []
        }
    
    # Validate every repo_name before cloning, so a bad one fails fast and writes nothing
    entries = _arch_hub_entries(arch_files)

    activity.logger.info(f"Starting to save architecture files to {Config.ARCH_HUB_REPO_NAME}")
    try:
        activity.heartbeat("start:save_to_arch_hub")
    except Exception:
        pass
    
    # Create a temporary directory for cloning
    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            # Clone the results repository using GitRepositoryManager for proper auth
            from investigator.core.git_manager import GitRepositoryManager
            
            repo_url = Config.get_arch_hub_repo_url()
            repo_dir = os.path.join(temp_dir, Config.ARCH_HUB_REPO_NAME)
            
            activity.logger.info(f"Cloning repository: {without_userinfo(repo_url)}")
            
            # Use GitRepositoryManager which handles GitHub token authentication. Its git commands
            # (clone, push) run in these groups: together they end by one deadline (HUB_GIT_JOB_TIMEOUT_SECONDS).
            groups = _GitGroups(deadline=time.monotonic() + HUB_GIT_JOB_TIMEOUT_SECONDS)
            git_manager = GitRepositoryManager(activity.logger, groups)
            cloned_repo_path = await _git_job(groups, "git:cloning", git_manager.clone_or_update, repo_url, repo_dir)
            
            activity.logger.info(f"Repository cloned successfully to: {cloned_repo_path}")
            
            # Send heartbeat after cloning
            try:
                activity.heartbeat("git:cloned")
            except Exception:
                pass
            
            # Determine the target directory for architecture files
            target_dir = _hub_target_dir(repo_dir, Config.ARCH_HUB_FILES_DIR)
            
            # Save each architecture file
            saved_files = []
            for filename, arch_content in entries:
                file_path = _hub_file_path(target_dir, filename)
                
                # Write the architecture content to file
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(arch_content)
                
                # Store relative path if using subdirectory
                if Config.ARCH_HUB_FILES_DIR:
                    saved_files.append(os.path.join(Config.ARCH_HUB_FILES_DIR, filename))
                else:
                    saved_files.append(filename)
                    
                activity.logger.info(f"Saved architecture file: {saved_files[-1]}")
                try:
                    activity.heartbeat(f"saved:{filename}")
                except Exception:
                    pass
            
            if not saved_files:
                return {
                    "status": "completed",
                    "message": "No architecture files to save",
                    "files_saved": []
                }
            
            # Send heartbeat before git configuration
            try:
                activity.heartbeat("git:configuring")
            except Exception:
                pass
            
            # Configure git user (required for commits)
            git_config_success = await _git_job(groups, "git:configuring", git_manager.configure_git_user, repo_dir,
                                                Config.GIT_USER_NAME, Config.GIT_USER_EMAIL)
            if not git_config_success:
                raise Exception("Failed to configure git user")
            
            # Validate GitHub token and log user info. The two checks wait for GitHub (up to 10 s each to
            # connect and per read), so they run as the git commands do: off the event loop, with heartbeats.
            token_validation = await _git_job(groups, "github:checking_token", git_manager.validate_github_token)
            if token_validation["status"] == "valid":
                activity.logger.info(token_validation["message"])
                
                # Check repository permissions
                permission_check = await _git_job(groups, "github:checking_permissions",
                                                  git_manager.check_repository_permissions, repo_url)
                if permission_check["status"] == "allowed":
                    activity.logger.info(permission_check["message"])
                elif permission_check["status"] == "denied":
                    activity.logger.error(permission_check["message"])
                    activity.logger.error("The GitHub token does not have push permissions to the target repository")
                    # Get the authenticated user for better error message
                    user_info = token_validation.get("user", "unknown")
                    raise Exception(
                        f"GitHub token for user '{user_info}' does not have push permissions to "
                        f"{permission_check['owner']}/{permission_check['repo']}. "
                        f"Please ensure the token has write access to the repository or update "
                        f"the ARCH_HUB_REPO_NAME in config.py to point to a repository you can access."
                    )
                else:
                    activity.logger.warning(f"Could not verify repository permissions: {permission_check['message']}")
                    
            elif token_validation["status"] == "no_token":
                activity.logger.warning(token_validation["message"])
            else:
                activity.logger.warning(token_validation["message"])
            
            # Send heartbeat before adding files
            try:
                activity.heartbeat("git:adding_files")
            except Exception:
                pass
            
            # Add all files
            await _git_job(groups, "git:adding_files", _hub_local_git, git_manager, groups, repo_url, repo_dir, ["add", "."])
            
            # Create commit message with document names in title
            # Extract just the filenames for a cleaner commit message
            doc_names = [os.path.basename(f) for f in saved_files]
            
            # Create title with document names (limit to reasonable length)
            if len(doc_names) == 1:
                commit_title = f"Update {doc_names[0]}"
            elif len(doc_names) <= 3:
                commit_title = f"Update {', '.join(doc_names)}"
            else:
                commit_title = f"Update {len(doc_names)} architecture documents"
            
            # Add details in the body
            commit_body = f"\n\nFiles updated:\n" + "\n".join(f"- {name}" for name in doc_names)
            
            commit_message = commit_title + commit_body
            
            # Send heartbeat before committing
            try:
                activity.heartbeat("git:committing")
            except Exception:
                pass
            
            # Commit changes
            await _git_job(groups, "git:committing", _hub_local_git, git_manager, groups, repo_url, repo_dir,
                           ["commit", "-m", commit_message], "Failed to commit changes")
            
            # Send heartbeat before pushing
            try:
                activity.heartbeat("git:pushing")
            except Exception:
                pass
            
            # Detect the current branch (not always "main")
            current_branch = git_manager.get_current_branch(repo_dir)
            if current_branch == "HEAD":  # detached or empty repo
                await _git_job(groups, "git:pushing", _hub_local_git, git_manager, groups, repo_url, repo_dir,
                               ["checkout", "-b", "main"])
                current_branch = "main"
            activity.logger.info(f"Pushing to branch: {current_branch}")

            # Push changes using GitRepositoryManager
            push_result = await _git_job(groups, "git:pushing", git_manager.push_with_authentication, repo_dir,
                                         current_branch)
            
            if push_result["status"] != "success":
                raise Exception(push_result["message"])
            
            # Send heartbeat after successful push
            try:
                activity.heartbeat("git:push_complete")
            except Exception:
                pass
            
            activity.logger.info(f"Successfully saved {len(saved_files)} architecture files to {Config.ARCH_HUB_REPO_NAME}")
            
            return {
                "status": "success",
                "message": f"Successfully saved {len(saved_files)} architecture files",
                "files_saved": saved_files,
                "repository": repo_url
            }
            
        except asyncio.CancelledError:
            activity.logger.warning(f"Save to {Config.ARCH_HUB_REPO_NAME} cancelled")
            raise
        except Exception as e:
            activity.logger.error(f"Failed to save architecture files: {str(e)}")
            if getattr(e, "non_retryable", False):
                raise
            # Raise exception to properly signal activity failure to Temporal
            raise Exception(f"Failed to save architecture files: {str(e)}") from e 



@activity.defn
async def save_prompt_context_activity(context_dict: dict, 
                                      prompt_content: str, 
                                      repo_structure: str,
                                      deps_formatted_content: str = None) -> dict:
    """
    Activity to save prompt data using PromptContext.
    
    Args:
        context_dict: Dictionary representation of PromptContext
        prompt_content: The prompt template content
        repo_structure: Repository structure string
        deps_formatted_content: Optional formatted dependencies content

    context_dict["repo_path"] is the clone. Selected file contents for this step
    are read here and stored with the structure (never returned), so the text
    stays out of workflow history. It rides in context_dict, not as a new
    argument, so an older worker's activity (four parameters) still accepts the
    call during a rolling deploy or rollback; it ignores the key and sends the
    tree only. A run scheduled before CORE-10 has no key: tree only.
        
    Returns:
        Updated context dictionary with data reference key
    """
    activity.logger.info(f"Saving prompt data for step: {context_dict.get('step_name')}")
    # No repo_path: a run scheduled before CORE-10 (tree only). With one, the
    # clone must be here, or the model would get the bare repo name.
    if 'repo_path' in context_dict:
        require_clone(context_dict.get('repo_path'))

    try:
        # Import here to avoid workflow sandbox issues
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from utils.prompt_context import create_prompt_context_from_dict
        from utils.dynamodb_client import in_table_thread
        
        # Create PromptContext from dictionary using factory (this may make the table client, which calls SSM)
        context = await in_table_thread(create_prompt_context_from_dict, context_dict)
        
        # Check if prompt needs dependencies and replace placeholder
        if deps_formatted_content:
            # Define dependency keywords to check for
            DEPENDENCY_KEYWORDS = [
                'dependencies', 'packages', 'requirements', 'libraries',
                'npm', 'pip', 'gem', 'cargo', 'maven', 'gradle', 'nuget',
                'pyproject', 'package.json', 'gemfile', '{repo_deps}'
            ]
            
            # Check if prompt contains dependency keywords
            needs_deps = any(keyword.lower() in prompt_content.lower() for keyword in DEPENDENCY_KEYWORDS)
            
            if needs_deps:
                activity.logger.info(f"Prompt contains dependency keywords - including dependencies")
                # Replace the placeholder with formatted dependencies
                prompt_content = prompt_content.replace('{repo_deps}', deps_formatted_content)
            else:
                activity.logger.debug(f"Prompt does not contain dependency keywords - skipping dependencies")
        else:
            # Replace with "not found" message if prompt expects dependencies
            if '{repo_deps}' in prompt_content:
                activity.logger.info(f"Prompt expects dependencies but none were provided")
                prompt_content = prompt_content.replace('{repo_deps}', 'No dependency files found!')
        
        # Real file text for this step, under the PROMPT_FILES_MAX_CHARS budget
        from investigator.core.file_contents import build_files_section
        repo_path = context_dict.get('repo_path')
        # A worker thread, not the event loop: reading and masking files is CPU and
        # disk work, and other runs on this worker must not wait for it.
        files_section = (await asyncio.to_thread(build_files_section, repo_path, context_dict.get('step_name', ''))
                         if repo_path else "")
        if files_section:
            activity.logger.info(f"Adding {len(files_section)} characters of file contents for step "
                                 f"{context_dict.get('step_name')}")
        elif repo_path:
            activity.logger.info("No file contents added (PROMPT_FILES_MAX_CHARS=0 or no readable files)")

        # Save the prompt data
        data_key = await in_table_thread(context.save_prompt_data, prompt_content, repo_structure + files_section)
        
        activity.logger.info(f"Successfully saved prompt data with key: {data_key}")
        
        # Return updated context as dictionary
        return {
            "status": "success",
            "context": context.to_dict()
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to save prompt context: {str(e)}")
        raise Exception(f"Failed to save prompt context: {str(e)}") from e


@activity.defn
async def retrieve_all_results_activity(manager_dict: dict) -> dict:
    """
    Activity to retrieve all analysis results using PromptContextManager.
    
    Args:
        manager_dict: Dictionary containing repo_name and step_results mapping
        
    Returns:
        Dictionary with all results content
    """
    activity.logger.info(f"Retrieving all results for repo: {manager_dict.get('repo_name')}")
    
    try:
        # Import here to avoid workflow sandbox issues
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from utils.prompt_context import create_prompt_context_manager
        from utils.dynamodb_client import in_table_thread
        
        # Create manager using factory and populate with step results
        manager = create_prompt_context_manager(manager_dict['repo_name'])
        manager.step_results = manager_dict.get('step_results', {})
        
        # Retrieve all results
        results = await in_table_thread(manager.retrieve_all_results)
        
        activity.logger.info(f"Successfully retrieved {len(results)} results")
        return {
            "status": "success",
            "results": results
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to retrieve analysis results: {str(e)}")
        raise Exception(f"Failed to retrieve analysis results: {str(e)}") from e


@activity.defn
async def cleanup_temporary_analysis_data_activity(reference_key: str) -> dict:
    """
    Activity to cleanup temporary analysis data from DynamoDB.
    
    Args:
        reference_key: The reference key of the data to cleanup
        
    Returns:
        Dictionary with cleanup status
    """
    activity.logger.info(f"Cleaning up temporary analysis data with key: {reference_key}")
    
    try:
        # Import here to avoid workflow sandbox issues
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from utils.dynamodb_client import get_dynamodb_client
        
        # Get DynamoDB client
        dynamodb_client = get_dynamodb_client()
        
        # Delete the temporary data
        success = dynamodb_client.delete_temporary_analysis_data(reference_key)
        
        if success:
            activity.logger.info(f"Successfully cleaned up temporary data with key: {reference_key}")
            return {"status": "success", "message": f"Cleaned up data for key: {reference_key}"}
        else:
            return {"status": "not_found", "message": f"No data found for key: {reference_key}"}
        
    except Exception as e:
        activity.logger.error(f"Failed to cleanup temporary analysis data: {str(e)}")
        # Don't raise exception for cleanup failures
        return {"status": "failed", "error": str(e)}


@activity.defn
async def analyze_with_claude_context(input_params: AnalyzeWithClaudeInput) -> AnalyzeWithClaudeOutput:
    """
    Activity to analyze repository content using Claude API with PromptContext.
    Includes prompt-level caching to avoid re-running the same analysis for unchanged commits.
    
    Args:
        input_params: AnalyzeWithClaudeInput containing context_dict, config_overrides, and latest_commit
        
    Returns:
        AnalyzeWithClaudeOutput with status, updated context, result length, and cache info
    """
    # Extract parameters from the input model
    context_dict = input_params.context_dict.model_dump()
    config_overrides = input_params.config_overrides.model_dump() if input_params.config_overrides else {}
    latest_commit = input_params.latest_commit
    
    repo_name = context_dict.get('repo_name')
    step_name = context_dict.get('step_name')
    
    activity.logger.info(f"Starting Claude analysis for step: {step_name}")
    
    try:
        # Import here to avoid workflow sandbox issues
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from utils.prompt_context import create_prompt_context_from_dict
        from investigator.core.claude_analyzer import ClaudeAnalyzer
        from investigator.core.config import Config
        from utils.dynamodb_client import get_dynamodb_client, in_table_thread
        from activities.investigation_cache import InvestigationCache
        import logging
        
        # Check prompt-level cache if commit SHA is provided
        if latest_commit and repo_name and step_name:
            # Extract version from context
            prompt_version = context_dict.get('prompt_version', '1')
            
            activity.logger.info(f"Checking prompt cache for {repo_name}/{step_name} at commit {latest_commit[:8]} version={prompt_version}")
            activity.logger.info(f"DEBUG: Full context_dict = {context_dict}")
            
            # Check if this step should be forced (bypass cache)
            force_section = config_overrides.get('force_section')
            should_force_this_step = force_section and (force_section == step_name or force_section == "__all__")
            
            if should_force_this_step:
                activity.logger.info(f"🚀 Force section enabled for {step_name} - skipping cache check")
                cache_check = {
                    "needs_analysis": True,
                    "cached_result": None,
                    "reason": f"Force section override for {step_name}"
                }
            else:
                # Get appropriate storage client and create cache instance
                if os.environ.get('PROMPT_CONTEXT_STORAGE') == 'file':
                    from utils.prompt_context import create_prompt_context_manager
                    storage_client = create_prompt_context_manager(repo_name)
                else:
                    from utils.dynamodb_client import get_dynamodb_client
                    storage_client = await in_table_thread(get_dynamodb_client)
                cache = InvestigationCache(storage_client)
                
                # Check if this prompt needs analysis for this commit AND version
                cache_check = await in_table_thread(
                    cache.check_prompt_needs_analysis, repo_name, step_name, latest_commit, prompt_version)
            
            if cache_check["cached_result"]:
                # We have a cached result, use it
                cached_result = cache_check["cached_result"]
                activity.logger.info(
                    f"Using cached result for {repo_name}/{step_name} - {cache_check['reason']}"
                )
                
                # Use the cache key directly as the result key
                result_key = cache_check.get("cached_result_key")
                if not result_key:
                    # Generate the cache key if not provided
                    from utils.storage_keys import KeyNameCreator
                    cache_key_obj = KeyNameCreator.create_prompt_cache_key(
                        repo_name=repo_name,
                        step_name=step_name,
                        commit_sha=latest_commit,
                        prompt_version=context_dict.get('prompt_version', '1')
                    )
                    result_key = cache_key_obj.to_storage_key()
                
                activity.logger.info(f"Using cached result with key: {result_key}")
                
                # Update context with the result reference key
                context_dict_with_result = context_dict.copy()
                context_dict_with_result['result_reference_key'] = result_key
                
                # Return success with cached result
                return AnalyzeWithClaudeOutput(
                    status="success",
                    context=PromptContextDict(**context_dict_with_result),
                    result_length=len(cached_result),
                    cached=True,
                    cache_reason=cache_check["reason"]
                )
            else:
                activity.logger.info(
                    f"No cache hit for {repo_name}/{step_name} - {cache_check['reason']}"
                )
        
        # Create PromptContext from dictionary using factory
        context = await in_table_thread(create_prompt_context_from_dict, context_dict)
        
        # Get prompt data and context from DynamoDB
        activity.logger.info(f"Retrieving prompt and context data")
        data = await in_table_thread(context.get_prompt_and_context)
        
        prompt_content = data["prompt_content"]
        repo_structure = data["repo_structure"]
        context_to_use = data["context"]
        
        if not prompt_content or not repo_structure:
            raise Exception(f"Invalid data: missing prompt_content or repo_structure")
        
        activity.logger.info(f"Successfully prepared data for Claude analysis")
        
        # Create a logger for the ClaudeAnalyzer
        logger = logging.getLogger(__name__)
        
        # Initialize Claude analyzer
        use_bedrock = os.getenv('CLAUDE_PROVIDER') == 'bedrock' or os.getenv('CLAUDE_CODE_USE_BEDROCK') == '1'
        api_key = os.getenv('ANTHROPIC_API_KEY', '')
        if not api_key and not use_bedrock:
            # Missing config: a retry reads the same environment, so fail the step now.
            raise _non_retryable("Claude API key not configured. Set ANTHROPIC_API_KEY or CLAUDE_PROVIDER=bedrock.")
            
        claude_analyzer = ClaudeAnalyzer(api_key, logger)
        
        # Perform the analysis
        activity.logger.info("Calling Claude API for analysis")
        # A worker thread, not the event loop: a model call takes up to minutes,
        # and this process must keep taking its own queue's steps meanwhile (CORE-12).
        result = await asyncio.to_thread(
            claude_analyzer.analyze_with_context,
            prompt_content,
            repo_structure,
            context_to_use,
            config_overrides=config_overrides
        )
        
        activity.logger.info(f"Claude analysis completed successfully ({len(result)} characters)")
        
        # Save the result as a cache entry (this is the ONLY save we need)
        result_key = None
        try:
            # Get version from context
            prompt_version = context_dict.get('prompt_version', '1')
            
            # Get appropriate storage client and create cache instance
            if os.environ.get('PROMPT_CONTEXT_STORAGE') == 'file':
                from utils.prompt_context import create_prompt_context_manager
                storage_client = create_prompt_context_manager(repo_name)
            else:
                from utils.dynamodb_client import get_dynamodb_client
                storage_client = await in_table_thread(get_dynamodb_client)
            cache = InvestigationCache(storage_client)
            
            # Use commit SHA if available, otherwise use a placeholder
            commit_to_use = latest_commit if latest_commit else "no-commit"
            
            # Save with cache key format (includes version and commit)
            save = functools.partial(
                cache.save_prompt_result,
                repo_name=repo_name,
                step_name=step_name,
                commit_sha=commit_to_use,
                result_content=result,
                prompt_version=prompt_version,
                ttl_days=90
            )
            if os.environ.get('PROMPT_CONTEXT_STORAGE') == 'file':
                # Not in a thread: a result has one file, so a late write would replace the retry's.
                cache_save_result = save()
            else:
                cache_save_result = await in_table_thread(save)
            
            if cache_save_result["status"] == "success":
                # Use the cache key as the result key
                result_key = cache_save_result["cache_key"]
                activity.logger.info(
                    f"Successfully saved and cached prompt result with key: {result_key}"
                )
            else:
                # This should not happen, but log it
                activity.logger.error(
                    f"Failed to save prompt result: {cache_save_result.get('message', 'Unknown error')}"
                )
                raise Exception(f"Failed to save result: {cache_save_result.get('message')}")
        except Exception as e:
            activity.logger.error(f"Failed to save result: {str(e)}")
            raise
        
        activity.logger.info(f"Result saved with key: {result_key}")
        
        # Debug: Verify the context has the result key
        context_dict_after_save = context.to_dict()
        # Update the result reference key in the context
        context_dict_after_save['result_reference_key'] = result_key
        activity.logger.info(f"Context after save - result_reference_key: {context_dict_after_save.get('result_reference_key')}")
        
        # Return updated context
        return AnalyzeWithClaudeOutput(
            status="success",
            context=PromptContextDict(**context_dict_after_save),
            result_length=len(result),
            cached=False
        )
        
    except Exception as e:
        activity.logger.error(f"Claude analysis failed: {str(e)}")
        if getattr(e, "non_retryable", False):
            raise
        if _is_non_retryable_analysis_error(e):
            # The same request would fail the same way: fail the step, do not retry.
            raise _non_retryable(f"Failed to analyze with Claude: {str(e)}") from e
        raise Exception(f"Failed to analyze with Claude: {str(e)}") from e


@activity.defn
async def clone_repository_activity(repo_url: str, repo_name: str, commit: Optional[str] = None) -> dict:
    """
    Activity to clone a repository and return basic info.
    
    Args:
        repo_url: Repository URL to clone
        repo_name: Name of the repository
        commit: Check out this commit after the clone. A run that clones again
            mid-run passes the commit it already read, so later steps read
            the same files (CORE-12). Only sent on the clone queue, which
            only workers with this parameter poll.
        
    Returns:
        Dictionary with clone results including temp_dir and repo_path
    """
    # A worker thread: a clone can take minutes, and this process must keep
    # taking the steps of its own queue meanwhile (they wait at most 30 s).
    import time
    repo_dir = _new_clone_dir(repo_url)
    # Every git command of this job (clone, fallbacks, fetch, checkout, rev-parse) ends by this deadline.
    groups = _GitGroups(deadline=time.monotonic() + CLONE_JOB_TIMEOUT_SECONDS)
    job = asyncio.ensure_future(asyncio.to_thread(_clone_at_commit, repo_url, repo_name, repo_dir, commit, groups))
    try:
        # The thread goes on when this activity is cancelled (cancel, timeout, worker shutdown),
        # so wait without cancelling it. The heartbeat is how Temporal delivers a cancel to a
        # running activity: without it a cancel waited for the start-to-close timeout (R7-1).
        while not job.done():
            await asyncio.wait([job], timeout=CLONE_HEARTBEAT_SECONDS)
            if activity.in_activity():
                activity.heartbeat("git:cloning")
        result = job.result()
    except BaseException:
        # A failed or cancelled clone leaves no dir of this run behind (CORE-13). Kill its git
        # commands first: a hung git would hold the thread and its dir (R7-1).
        groups.kill()
        done = await _wait_through_cancels(job, CLONE_THREAD_WAIT_SECONDS)
        if done:
            await _wait_through_cancels(asyncio.ensure_future(asyncio.to_thread(shutil.rmtree, repo_dir, True)), None)
        else:
            # Only a thread stuck outside git (its git commands are killed) gets here.
            activity.logger.warning(f"The clone thread for {repo_dir} did not end within "
                                    f"{CLONE_THREAD_WAIT_SECONDS} s of the failure or cancel; its dir is left")
        raise
    if commit and result.get("head") != commit:
        # The workflow stops this run CloneWrongCommit and never uses this clone: remove it here.
        await asyncio.to_thread(shutil.rmtree, repo_dir, True)
    # The queue only this process polls: the workflow runs the steps that
    # read the clone there (CORE-12). Absent when this process polls none.
    if clone_location.WORKER_TASK_QUEUE:
        result["worker_task_queue"] = clone_location.WORKER_TASK_QUEUE
    return result


# After a failure or cancel (its git commands killed), the most the activity waits for its
# clone thread before it gives up and leaves the dir.
CLONE_THREAD_WAIT_SECONDS = 60
# The clone activity's start-to-close is 10 min (600 s). All git commands of one clone job
# (clone, fallbacks, fetch, checkout, rev-parse) end within 540 s, which leaves 60 s to kill
# git, remove the partial dir and report, before the server times the attempt out (R7-1).
CLONE_JOB_TIMEOUT_SECONDS = 540
# How often the clone activity heartbeats while its thread runs; a cancel reaches it with the
# next heartbeat the worker sends (see CLONE_HEARTBEAT_THROTTLE in investigate_worker).
CLONE_HEARTBEAT_SECONDS = 1


def _seconds_from_env(name: str, default: int, maximum: int) -> int:
    """Whole seconds from env, kept in 1..maximum: not a whole number or below 1 gives default, above gives maximum."""
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    if value < 1:
        return default
    return min(value, maximum)


# The fetch of the run's commit on a re-clone; with the clone before it, also within
# CLONE_JOB_TIMEOUT_SECONDS.
GIT_FETCH_TIMEOUT_SECONDS = _seconds_from_env("GIT_FETCH_TIMEOUT_SECONDS", 540, 540)
GIT_LOCAL_TIMEOUT_SECONDS = 60   # checkout, rev-parse, cat-file
async def _wait_through_cancels(job: "asyncio.Future", bound: Optional[float]) -> bool:
    """Wait for job, also through further cancels of this task. False if bound (s) passed first."""
    loop = asyncio.get_running_loop()
    deadline = None if bound is None else loop.time() + bound
    while not job.done():
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            return False
        try:
            await asyncio.wait([job], timeout=remaining)
        except asyncio.CancelledError:
            continue  # a second cancel (timeout then shutdown): keep waiting, the caller re-raises
    if not job.cancelled():
        job.exception()  # retrieved: the caller raises its own error
    return True


def _clone_at_commit(repo_url: str, repo_name: str, repo_dir: str, commit: Optional[str],
                     groups: Optional["_GitGroups"] = None) -> dict:
    """Clone, check out commit (when given) and read HEAD: one thread job, so a cancel waits for all of it.

    A job stopped (groups.kill()) before this thread starts makes no dir. One stopped while it runs
    removes its dir here as it ends, also when the activity has stopped waiting for it (CORE-19).
    """
    groups = groups or _GitGroups()
    if groups.stopped:  # the thread pool started this thread after the activity gave up
        raise RuntimeError("The clone was abandoned before its thread started; no git command was run")
    try:
        result = _clone_repository_sync(repo_url, repo_name, repo_dir, groups)
        if commit:
            _checkout_commit(repo_url, result["repo_path"], commit, groups)
        # The commit the clone is at: the workflow checks a re-clone against the run's commit.
        head = _run_git(["git", "-C", result["repo_path"], "rev-parse", "HEAD"], GIT_LOCAL_TIMEOUT_SECONDS, groups,
                        text=True)
    except BaseException as e:
        if groups.stopped:
            shutil.rmtree(repo_dir, ignore_errors=True)
        if isinstance(e, subprocess.TimeoutExpired):
            # Not str(e): it is the command line with the clone dir. Retryable.
            raise Exception("Failed to clone repository: a git command timed out "
                            f"after {e.timeout:.0f} s; it was killed") from None
        raise
    if head.returncode == 0:
        result["head"] = head.stdout.strip()
    return result


def _clone_root() -> str:
    """Where this process's clones go (src/temp)."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "temp")


def _new_clone_dir(repo_url: str) -> str:
    """A new dir for one clone; unique, so parallel runs of one repo never share it."""
    import uuid
    from investigator.core.utils import Utils
    # The path is logged: a URL with no path would put its userinfo in the dir name.
    return os.path.join(_clone_root(), f"{Utils.extract_repo_name(without_userinfo(repo_url))}_{str(uuid.uuid4())[:8]}")


def _git_env_for(repo_url: str) -> dict:
    """The environment for a git command that talks to repo_url: os.environ plus the credential the
    git manager's one rule (_get_credentials_for_url, by the URL's exact https host) gives it, if
    any, through its credential helper (never in the URL or argv)."""
    import logging
    from investigator.core.git_manager import GitRepositoryManager
    return {**os.environ, **GitRepositoryManager(logging.getLogger(__name__))._git_auth_env(repo_url)}


def _clone_failure(repo_url: str, stderr, returncode=None, local_dir=None) -> str:
    """git's reason for a failed clone command of repo_url: the git manager's one text (clone_failure)."""
    import logging
    from investigator.core.git_manager import GitRepositoryManager
    return GitRepositoryManager(logging.getLogger(__name__)).clone_failure(stderr, repo_url, returncode, local_dir)


def _checkout_commit(repo_url: str, repo_path: str, commit: str, groups: Optional["_GitGroups"] = None) -> None:
    """Detach the clone at commit; fetch it first if the clone lacks it. Fails the clone if it is gone.

    Every step here can reach the remote: in a partial clone (the minimal fallback's blob:none) a
    checkout fetches the blobs it lacks. So each gets the credential env from the one rule, and
    the checkout keeps its 60 s bound (a lazy blob fetch of a large tree can need more).
    """
    import re
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        raise _non_retryable(f"Not a commit id: {commit!r}")
    env = _git_env_for(repo_url)
    checkout = ["git", "-C", repo_path, "checkout", "-q", "--detach", commit]
    if _run_git(checkout, GIT_LOCAL_TIMEOUT_SECONDS, groups, env=env, url=repo_url).returncode == 0:
        return
    fetch = _run_git(["git", "-C", repo_path, "fetch", "-q", "--depth", "1", "origin", commit],
                     GIT_FETCH_TIMEOUT_SECONDS, groups, env=env, text=True, url=repo_url)
    result = _run_git(checkout, GIT_LOCAL_TIMEOUT_SECONDS, groups, env=env, text=True, url=repo_url)
    if result.returncode != 0:
        # The commit is here but its checkout failed (a refused credential for a lazy blob
        # fetch, a full disk): retryable, and not "gone". GIT_NO_LAZY_FETCH: only look locally.
        here = ["git", "-C", repo_path, "cat-file", "-e", f"{commit}^{{commit}}"]
        if _run_git(here, GIT_LOCAL_TIMEOUT_SECONDS, groups, env={**env, "GIT_NO_LAZY_FETCH": "1"}).returncode == 0:
            raise Exception(f"Checkout of commit {commit} failed: {_clone_failure(repo_url, result.stderr, result.returncode, repo_path)}")
        if not _commit_gone(fetch, commit):
            # Not here, and git did not say the server lacks this commit (a refused or missing
            # credential, no connection, a dropped connection, a 5xx, a killed fetch, a fetch that
            # exited 0): retryable with git's reason. CommitGone is non-retryable.
            raise Exception(f"Failed to clone repository: the fetch of commit {commit} failed: "
                            f"{_clone_failure(repo_url, fetch.stderr, fetch.returncode, repo_path)}")
        from temporalio.exceptions import ApplicationError
        raise ApplicationError(f"Commit {commit} of {repo_name_for_log(repo_url)} is no longer in the repository; "
                               "the run cannot read the same files again", type=COMMIT_GONE, non_retryable=True)


def repo_name_for_log(repo_url: str) -> str:
    return without_userinfo(repo_url.rstrip("/").rsplit("/", 1)[-1])


COMMIT_GONE = "CommitGone"  # a re-clone cannot check out the run's commit (force-push, deleted branch)
# git's own fatal line that the server does not have a commit: `fatal: [remote error: ][git ]upload-pack:
# not our ref <id>` or `fatal: couldn't find remote ref <id>`. A `remote:` line never counts.
_GONE_LINE = re.compile(r"fatal: (?:remote error: )?(?:git )?(?:upload-pack: )?(?:not our ref|couldn't find remote ref) "
                        r"([0-9a-fA-F]{7,64})(?![0-9a-fA-F])")
# Any of these in the same text means the fetch did not get a clean answer: it stays retryable.
_NOT_A_CLEAN_ANSWER = re.compile(
    r"could not read (?:username|password)|authentication failed|unable to access|returned error|rpc failed"
    r"|remote end hung up|early eof|could not resolve|connection (?:refused|reset|timed out)|timed out"
    r"|unable to connect|\bssl\b|\btls\b|\bproxy\b", re.IGNORECASE)


def _commit_gone(fetch, commit: str) -> bool:
    """CommitGone only from a failed fetch whose git `fatal:` line names this run's commit as not on the
    server, with no credential, HTTP-error or network sign anywhere in the text. One exception: git's
    own `fatal: the remote end hung up unexpectedly` line after that gone line is how git ends a gone
    answer over smart-http protocol v0, so it is not counted as a sign; any other sign still wins."""
    text = fetch.stderr or ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if fetch.returncode == 0:
        return False
    lines = text.split("\n")  # git's own line breaks only (not U+2028, NEL, a lone CR)
    gone_at = next((i for i, line in enumerate(lines) if (m := _GONE_LINE.match(line.strip()))
                    and m.group(1).lower() == commit.lower()), None)  # git names the id as the fetch asked for it
    if gone_at is None:
        return False
    signs = [line for i, line in enumerate(lines)
             if not (i > gone_at and line.strip() == "fatal: the remote end hung up unexpectedly")]
    return not _NOT_A_CLEAN_ANSWER.search("\n".join(signs))


def _clone_repository_sync(repo_url: str, repo_name: str, repo_dir: Optional[str] = None,
                           groups: Optional["_GitGroups"] = None) -> dict:
    activity.logger.info(f"Cloning repository: {repo_name}")
    
    try:
        # Import here to avoid workflow sandbox issues
        import sys
        import os
        import uuid
        import subprocess
        import shutil
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from investigator.core.git_manager import GitRepositoryManager
        from investigator.core.utils import Utils
        import logging
        
        logger = logging.getLogger(__name__)
        groups = groups or _GitGroups()
        git_manager = GitRepositoryManager(logger, groups)
        
        # Create unique directory name to prevent conflicts in parallel execution
        repo_dir = repo_dir or _new_clone_dir(repo_url)
        
        # Try to clone the repository with different strategies
        repo_path = None
        last_error = None
        
        # Strategy 1: Try normal clone first
        try:
            activity.logger.info(f"Attempting normal clone for {repo_name}")
            repo_path = git_manager.clone_or_update(repo_url, repo_dir)
            temp_dir = repo_dir
        except Exception as e:
            last_error = e
            activity.logger.warning(f"Normal clone failed: {without_userinfo(e)}")
            
            # Check if it's a resource issue (exit code -9 or similar)
            if "exit code(-9)" in str(e) or "Killed" in str(e):
                activity.logger.info("Detected potential resource issue, trying shallow clone")
                
                # Clean up failed attempt
                if os.path.exists(repo_dir):
                    shutil.rmtree(repo_dir, ignore_errors=True)
                
                # Strategy 2: Try shallow clone with depth=1
                try:
                    activity.logger.info(f"Attempting shallow clone (depth=1) for {repo_name}")
                    repo_path = _shallow_clone_repository(repo_url, repo_dir, depth=1, logger=logger, groups=groups)
                    temp_dir = repo_dir
                except Exception as shallow_error:
                    activity.logger.warning(f"Shallow clone with depth=1 failed: {without_userinfo(shallow_error)}")
                    
                    # Clean up failed attempt
                    if os.path.exists(repo_dir):
                        shutil.rmtree(repo_dir, ignore_errors=True)
                    
                    # Strategy 3: Try minimal clone (single branch, no tags, depth=1)
                    try:
                        activity.logger.info(f"Attempting minimal clone for {repo_name}")
                        repo_path = _minimal_clone_repository(repo_url, repo_dir, logger=logger, groups=groups)
                        temp_dir = repo_dir
                    except Exception as minimal_error:
                        last_error = minimal_error
                        activity.logger.error(f"All clone strategies failed for {repo_name}")
            
            # If not a resource issue, raise the original error
            if repo_path is None and last_error:
                raise last_error
        
        if repo_path is None:
            raise Exception(f"Failed to clone repository after all strategies")
        
        activity.logger.info(f"Repository cloned successfully to: {repo_path}")
        
        return {
            "status": "success",
            "repo_path": str(repo_path),
            "temp_dir": str(temp_dir),
            "repo_name": repo_name
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to clone repository {repo_name}: {without_userinfo(e)}")
        # from None: the chained error's own text (a git command line or stderr) would reach
        # the failure and the SDK's traceback log unscrubbed.
        message = without_userinfo(e)
        # The git manager's own errors already start with the prefix: say it once (R9-1).
        if not message.startswith("Failed to clone repository"):
            message = f"Failed to clone repository: {message}"
        raise Exception(message) from None


def _shallow_clone_repository(repo_url: str, target_dir: str, depth: int = 1, logger=None,
                              groups: Optional["_GitGroups"] = None) -> str:
    """
    Perform a shallow clone with specified depth to reduce memory usage.

    The credential, if any, comes from _git_env_for (the git manager's one host rule), through the
    child's environment: the URL and argv carry none.

    Args:
        repo_url: Repository URL to clone
        target_dir: Target directory for the clone
        depth: Clone depth (default 1 for minimal history)
        logger: Logger instance

    Returns:
        Path to the cloned repository
    """
    # Ensure target directory doesn't exist
    os.makedirs(os.path.dirname(target_dir), exist_ok=True)

    cmd = [
        'git', 'clone',
        '--depth', str(depth),
        '--single-branch',  # Only clone the default branch
        '--no-tags',  # Don't fetch tags
        '--', repo_url,
        target_dir
    ]

    if logger:
        logger.info(f"Running shallow clone: depth={depth}")
        logger.debug(f"Clone command: {without_userinfo(' '.join(cmd))}")

    try:
        # killable, within the clone job's deadline; stderr comes back masked and capped (_safe_stderr)
        result = _run_git(cmd, 600, groups, env=_git_env_for(repo_url), text=True)
    except subprocess.TimeoutExpired:
        raise Exception("Shallow clone timed out") from None  # str(e) would quote the URL

    if result.returncode != 0:
        raise Exception(f"Shallow clone failed: {_clone_failure(repo_url, result.stderr, result.returncode, target_dir)}")

    return target_dir


def _minimal_clone_repository(repo_url: str, target_dir: str, logger=None,
                              groups: Optional["_GitGroups"] = None) -> str:
    """
    Perform a minimal clone with aggressive optimization for low memory environments.

    The credential, if any, comes from _git_env_for (the git manager's one host rule), through the
    child's environment of the fetch and the checkout (blob:none fetches blobs then): the remote
    URL in .git/config and argv carry none.

    Args:
        repo_url: Repository URL to clone
        target_dir: Target directory for the clone
        logger: Logger instance

    Returns:
        Path to the cloned repository
    """
    # Ensure target directory doesn't exist
    os.makedirs(os.path.dirname(target_dir), exist_ok=True)

    # Initialize empty repository first
    os.makedirs(target_dir, exist_ok=True)

    if logger:
        logger.info("Performing minimal clone with aggressive optimizations")

    git_c = ['git', '-C', target_dir]
    auth_env = _git_env_for(repo_url)

    def run(args, timeout=60, env=None):  # killable, within the clone job's deadline; check=True as before
        result = _run_git(git_c + args, timeout, groups, env=env, text=True, url=repo_url)
        if result.returncode != 0:
            # git's reason, not CalledProcessError's text (the command, no reason)
            raise Exception(f"Minimal clone failed at git {args[0]}: {_clone_failure(repo_url, result.stderr, result.returncode, target_dir)}")
        return result

    # Initialize repository
    run(['init'])

    if logger:
        logger.debug(f"Adding remote origin: {without_userinfo(repo_url)}")
    run(['remote', 'add', '--', 'origin', repo_url])

    # Configure to minimize memory usage
    run(['config', 'core.compression', '0'])
    run(['config', 'http.postBuffer', '524288000'])
    run(['config', 'pack.windowMemory', '10m'])
    run(['config', 'pack.packSizeLimit', '100m'])

    # Fetch with minimal data
    fetch_cmd = [
        'git', 'fetch',
        '--depth=1',
        '--no-tags',
        '--filter=blob:none',  # Lazy fetch blobs
        'origin', 'HEAD'
    ]

    try:
        result = _run_git(git_c + fetch_cmd[1:], 600, groups, env=auth_env, text=True, url=repo_url)
    except subprocess.TimeoutExpired:
        raise Exception("Minimal fetch timed out") from None

    if result.returncode != 0:
        raise Exception(f"Minimal fetch failed: {_clone_failure(repo_url, result.stderr, result.returncode, target_dir)}")

    # Checkout the fetched branch
    run(['checkout', 'FETCH_HEAD'], 600, auth_env)

    return target_dir


@activity.defn
async def analyze_repository_structure_activity(repo_path: str) -> dict:
    """
    Activity to analyze repository structure.
    
    Args:
        repo_path: Path to the cloned repository
        
    Returns:
        Dictionary with structure analysis results
    """
    activity.logger.info(f"Analyzing repository structure: {repo_path}")
    require_clone(repo_path)

    try:
        # Import here to avoid workflow sandbox issues
        import sys
        import os
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from investigator.core.repository_analyzer import RepositoryAnalyzer
        import logging
        
        logger = logging.getLogger(__name__)
        repo_analyzer = RepositoryAnalyzer(logger)
        
        # Analyze repository structure
        repo_structure = repo_analyzer.get_structure(repo_path)
        
        activity.logger.info(f"Repository structure captured ({len(repo_structure.split(chr(10)))} lines)")
        
        return {
            "status": "success",
            "repo_structure": repo_structure
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to analyze repository structure: {str(e)}")
        raise Exception(f"Failed to analyze repository structure: {str(e)}") from e


@activity.defn
async def get_prompts_config_activity(repo_path: str, repo_type: str, repo_url: str) -> dict:
    """
    Activity to get prompts configuration for a repository.
    
    Args:
        repo_path: Path to the repository
        repo_type: Repository type
        repo_url: Repository URL
        
    Returns:
        Dictionary with prompts configuration
    """
    activity.logger.info(f"Getting prompts configuration for type: {repo_type}")
    
    try:
        # Import here to avoid workflow sandbox issues
        import sys
        import os
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from investigator.core.repository_type_detector import RepositoryTypeDetector
        from investigator.core.file_manager import FileManager
        import logging
        
        logger = logging.getLogger(__name__)
        type_detector = RepositoryTypeDetector(logger)
        file_manager = FileManager(logger)
        
        # Get prompts directory
        prompts_dir = type_detector.get_prompts_directory(repo_path, repo_type, repo_url)
        
        # Read prompts configuration
        prompts_config = file_manager.read_prompts_config(prompts_dir)
        processing_order = prompts_config.get("processing_order", [])
        
        # Extract prompt versions for cache comparison
        prompt_versions = {}
        activity.logger.info(f"Extracting prompt versions from {len(processing_order)} analysis steps")
        
        # Import AnalysisResultsCollector for version extraction
        from investigator.core.analysis_results_collector import AnalysisResultsCollector
        
        for step in processing_order:
            step_name = step.get("name", "unknown")
            prompt_file = step.get("file", "")
            
            if prompt_file:
                # Construct full path to prompt file
                import os
                if prompt_file.startswith("../"):
                    # Shared prompt - relative to prompts base directory
                    prompt_path = os.path.normpath(os.path.join(prompts_dir, prompt_file))
                else:
                    # Domain-specific prompt
                    prompt_path = os.path.join(prompts_dir, prompt_file)
                
                try:
                    # Read prompt content and extract version
                    with open(prompt_path, 'r', encoding='utf-8') as f:
                        prompt_content = f.read()
                    
                    version = AnalysisResultsCollector.extract_prompt_version(prompt_content)
                    prompt_versions[step_name] = version
                    activity.logger.debug(f"   {step_name}: v{version} from {prompt_file}")
                    
                except Exception as e:
                    activity.logger.warning(f"Failed to read prompt {prompt_file}: {e}")
                    prompt_versions[step_name] = "1"  # Default version
            else:
                activity.logger.warning(f"No file specified for step {step_name}")
                prompt_versions[step_name] = "1"  # Default version
        
        activity.logger.info(f"Found {len(processing_order)} analysis steps with {len(prompt_versions)} prompt versions")
        
        # The workflow validates sections against base_prompts.json. It is
        # read here because workflow code may not open files (Temporal sandbox).
        base_prompts_config = None
        base_prompts_path = os.path.join(os.path.dirname(prompts_dir), "base_prompts.json")
        try:
            import json
            with open(base_prompts_path, 'r', encoding='utf-8') as f:
                base_prompts_config = json.load(f)
        except (OSError, ValueError) as e:
            activity.logger.warning(f"Could not load base prompts config from {base_prompts_path}: {e}")
        
        return {
            "status": "success",
            "prompts_dir": prompts_dir,
            "processing_order": processing_order,
            "prompt_versions": prompt_versions,
            "base_prompts_config": base_prompts_config
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to get prompts configuration: {str(e)}")
        raise Exception(f"Failed to get prompts configuration: {str(e)}") from e


@activity.defn
async def read_prompt_file_activity(prompts_dir: str, file_name: str) -> dict:
    """
    Activity to read a prompt file and extract its version.
    
    Args:
        prompts_dir: Directory containing prompts
        file_name: Name of the prompt file
        
    Returns:
        Dictionary with prompt content and version
    """
    activity.logger.info(f"Reading prompt file: {file_name}")
    
    try:
        # Import here to avoid workflow sandbox issues
        import sys
        import os
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from investigator.core.file_manager import FileManager
        from investigator.core.analysis_results_collector import AnalysisResultsCollector
        import logging
        
        logger = logging.getLogger(__name__)
        file_manager = FileManager(logger)
        
        # Read the prompt file
        prompt_content = file_manager.read_prompt_file(prompts_dir, file_name)
        
        if prompt_content is None:
            return {
                "status": "not_found",
                "prompt_content": None,
                "prompt_version": "1"  # Default version for missing files
            }
        
        # Extract version from prompt content
        prompt_version = AnalysisResultsCollector.extract_prompt_version(prompt_content)
        
        activity.logger.info(f"Successfully read prompt file: {file_name} (version={prompt_version})")
        
        return {
            "status": "success",
            "prompt_content": prompt_content,
            "prompt_version": prompt_version
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to read prompt file {file_name}: {str(e)}")
        raise Exception(f"Failed to read prompt file: {str(e)}") from e


@activity.defn
async def cleanup_repository_activity(repo_path: str, temp_dir: str = None) -> dict:
    """
    Activity to clean up a cloned repository from the filesystem.
    
    Args:
        repo_path: Path to the repository to clean up
        temp_dir: Optional temporary directory to clean up (if different from repo_path)
        
    Returns:
        Dictionary with cleanup results
    """
    activity.logger.info(f"Cleaning up repository at: {repo_path}")
    
    try:
        import shutil
        import os
        
        cleaned_paths = []
        
        # Clean up the repository path
        if repo_path and os.path.exists(repo_path):
            try:
                shutil.rmtree(repo_path, ignore_errors=True)
                cleaned_paths.append(repo_path)
                activity.logger.info(f"Removed repository directory: {repo_path}")
            except Exception as e:
                activity.logger.warning(f"Failed to remove repository directory {repo_path}: {str(e)}")
        
        # Clean up temp directory if it's different from repo_path
        if temp_dir and temp_dir != repo_path and os.path.exists(temp_dir):
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
                cleaned_paths.append(temp_dir)
                activity.logger.info(f"Removed temp directory: {temp_dir}")
            except Exception as e:
                activity.logger.warning(f"Failed to remove temp directory {temp_dir}: {str(e)}")
        
        # Also clean up any .arch.md files that might have been created in the temp directory
        if temp_dir:
            parent_dir = os.path.dirname(temp_dir)
            repo_name = os.path.basename(temp_dir).split('_')[0]  # Remove UUID suffix
            arch_file = os.path.join(parent_dir, f"{repo_name}.arch.md")
            if os.path.exists(arch_file):
                try:
                    os.remove(arch_file)
                    cleaned_paths.append(arch_file)
                    activity.logger.info(f"Removed arch file: {arch_file}")
                except Exception as e:
                    activity.logger.warning(f"Failed to remove arch file {arch_file}: {str(e)}")
        
        if cleaned_paths:
            activity.logger.info(f"Successfully cleaned up {len(cleaned_paths)} paths")
            return {
                "status": "success",
                "message": f"Cleaned up {len(cleaned_paths)} paths",
                "cleaned_paths": cleaned_paths
            }
        else:
            activity.logger.warning("No paths found to clean up")
            return {
                "status": "success",
                "message": "No paths found to clean up",
                "cleaned_paths": []
            }
        
    except Exception as e:
        activity.logger.error(f"Failed to clean up repository: {str(e)}")
        # Don't raise exception - cleanup failures shouldn't fail the workflow
        return {
            "status": "failed",
            "message": f"Cleanup failed: {str(e)}",
            "cleaned_paths": []
        }


@activity.defn
async def write_analysis_result_activity(temp_dir: str, repo_path: str, final_analysis: str) -> dict:
    """
    Activity to write the final analysis result to file.
    
    Args:
        temp_dir: Temporary directory
        repo_path: Repository path
        final_analysis: Final analysis content
        
    Returns:
        Dictionary with write results
    """
    activity.logger.info("Writing final analysis to file")
    require_clone(repo_path)

    try:
        # Import here to avoid workflow sandbox issues
        import sys
        import os
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from investigator.core.file_manager import FileManager
        import logging
        
        logger = logging.getLogger(__name__)
        file_manager = FileManager(logger)

        # The clone is untrusted: a symlinked arch-docs/ or arch file must not redirect the write
        arch_docs = os.path.join(repo_path, "arch-docs")
        arch_name = f"{file_manager.extract_repository_name_from_analysis(final_analysis)}-arch.md"
        for path in (arch_docs, os.path.join(arch_docs, arch_name)):
            if not _is_inside(repo_path, path):
                raise _non_retryable(f"{path} resolves outside the repository; refusing to write the analysis there")

        # Write final analysis to file
        arch_file_path = file_manager.write_analysis(repo_path, final_analysis)
        
        activity.logger.info(f"Analysis written to: {arch_file_path}")
        
        return {
            "status": "success",
            "arch_file_path": arch_file_path
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to write analysis result: {str(e)}")
        if getattr(e, "non_retryable", False):
            raise
        raise Exception(f"Failed to write analysis result: {str(e)}") from e


@activity.defn
async def read_dependencies_activity(repo_path: str) -> dict:
    """
    Activity to read and format all dependency files from a repository.
    
    Args:
        repo_path: Path to the cloned repository
        
    Returns:
        Dictionary with formatted dependency content ready for prompt inclusion
    """
    activity.logger.info(f"Reading dependency files from: {repo_path}")
    require_clone(repo_path)

    try:
        import os
        import glob
        import json
        from pathlib import Path
        
        # Define dependency file patterns
        DEPENDENCY_PATTERNS = {
            "Python": {
                "production": [
                    "requirements.txt", "requirements-prod.txt", "requirements-production.txt",
                    "pyproject.toml", "setup.py", "setup.cfg",
                    "Pipfile", "environment.yml", "environment.yaml",
                    "conda.yml", "conda.yaml"
                ],
                "dev": [
                    "requirements-dev.txt", "requirements-test.txt",
                    "requirements-development.txt", "test-requirements.txt",
                    "dev-requirements.txt"
                ],
                "exclude": ["Pipfile.lock", "poetry.lock"]
            },
            "JavaScript": {
                "production": ["package.json", "bower.json", "lerna.json"],
                "dev": [],  # package.json contains both
                "exclude": ["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "node_modules"]
            },
            "Ruby": {
                "production": ["Gemfile", "*.gemspec"],
                "dev": [],  # Gemfile contains both
                "exclude": ["Gemfile.lock"]
            },
            "Go": {
                "production": ["go.mod", "Gopkg.toml"],
                "dev": [],
                "exclude": ["go.sum", "Gopkg.lock"]
            },
            "Rust": {
                "production": ["Cargo.toml"],
                "dev": [],
                "exclude": ["Cargo.lock"]
            },
            "Java": {
                "production": ["pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"],
                "dev": [],
                "exclude": []
            },
            "CSharp": {
                "production": ["*.csproj", "*.fsproj", "*.vbproj", "packages.config", "Directory.Build.props"],
                "dev": [],
                "exclude": ["packages.lock.json"]
            },
            "PHP": {
                "production": ["composer.json"],
                "dev": [],
                "exclude": ["composer.lock"]
            },
            "Other": {
                "production": ["Dockerfile", "docker-compose.yml", "docker-compose.yaml", ".tool-versions"],
                "dev": [],
                "exclude": []
            }
        }
        
        repo_path_obj = Path(repo_path)
        dependencies_by_language = {}
        
        # Search for dependency files
        for language, patterns in DEPENDENCY_PATTERNS.items():
            production_deps = []
            dev_deps = []
            
            # Search for production dependency files
            for pattern in patterns["production"]:
                found_files = list(repo_path_obj.rglob(pattern))
                for file_path in found_files:
                    # Skip excluded files
                    if any(exclude in file_path.name for exclude in patterns["exclude"]):
                        continue
                    
                    # Read file content
                    try:
                        content = _read_dependency_file(repo_path, file_path)
                        if content is None:
                            continue
                        
                        # Get relative path from repo root
                        relative_path = "/" + str(file_path.relative_to(repo_path_obj))
                        
                        # For JavaScript, parse package.json to separate prod and dev deps
                        if language == "JavaScript" and file_path.name == "package.json":
                            try:
                                package_data = json.loads(content)
                                
                                # Create separate content for production dependencies
                                prod_content = _extract_package_json_section(content, ["dependencies", "peerDependencies"])
                                if prod_content.strip():
                                    production_deps.append({
                                        "full_path": relative_path,
                                        "content": prod_content
                                    })
                                
                                # Create separate content for dev dependencies
                                dev_content = _extract_package_json_section(content, ["devDependencies"])
                                if dev_content.strip():
                                    dev_deps.append({
                                        "full_path": relative_path + " (dev)",
                                        "content": dev_content
                                    })
                                
                            except json.JSONDecodeError:
                                # If JSON parsing fails, treat as production
                                production_deps.append({
                                    "full_path": relative_path,
                                    "content": content
                                })
                        
                        # For Ruby Gemfile, parse groups
                        elif language == "Ruby" and file_path.name == "Gemfile":
                            prod_content, dev_content = _parse_gemfile_groups(content)
                            
                            if prod_content.strip():
                                production_deps.append({
                                    "full_path": relative_path,
                                    "content": prod_content
                                })
                            
                            if dev_content.strip():
                                dev_deps.append({
                                    "full_path": relative_path + " (dev/test)",
                                    "content": dev_content
                                })
                        
                        # For Python pyproject.toml, parse sections
                        elif language == "Python" and file_path.name == "pyproject.toml":
                            prod_content, dev_content = _parse_pyproject_dependencies(content)
                            
                            if prod_content.strip():
                                production_deps.append({
                                    "full_path": relative_path,
                                    "content": prod_content
                                })
                            
                            if dev_content.strip():
                                dev_deps.append({
                                    "full_path": relative_path + " (dev)",
                                    "content": dev_content
                                })
                        
                        else:
                            # Default: treat as production dependency
                            production_deps.append({
                                "full_path": relative_path,
                                "content": content
                            })
                            
                    except Exception as e:
                        activity.logger.warning(f"Failed to read dependency file {file_path}: {e}")
                        continue
            
            # Search for dev dependency files
            for pattern in patterns["dev"]:
                found_files = list(repo_path_obj.rglob(pattern))
                for file_path in found_files:
                    try:
                        content = _read_dependency_file(repo_path, file_path)
                        if content is None:
                            continue
                        
                        relative_path = "/" + str(file_path.relative_to(repo_path_obj))
                        dev_deps.append({
                            "full_path": relative_path,
                            "content": content
                        })
                        
                    except Exception as e:
                        activity.logger.warning(f"Failed to read dev dependency file {file_path}: {e}")
                        continue
            
            # Only add language if we found files
            if production_deps or dev_deps:
                dependencies_by_language[language] = {
                    "production_dependencies": production_deps,
                    "developer_only_dependencies": dev_deps
                }
        
        # Format dependencies for prompts
        formatted_content = _format_dependencies_for_prompt(dependencies_by_language)
        
        total_files = sum(
            len(lang_deps["production_dependencies"]) + len(lang_deps["developer_only_dependencies"])
            for lang_deps in dependencies_by_language.values()
        )
        
        if total_files == 0:
            message = "No dependency files found!"
            activity.logger.info(message)
        else:
            message = f"Found dependency files in {len(dependencies_by_language)} languages ({total_files} files total)"
            activity.logger.info(message)
        
        return {
            "status": "success",
            "formatted_content": formatted_content,
            "raw_dependencies": dependencies_by_language,
            "message": message
        }
        
    except Exception as e:
        activity.logger.error(f"Failed to read dependencies: {str(e)}")
        return {
            "status": "error",
            "formatted_content": "Error reading dependency files!",
            "raw_dependencies": {},
            "message": f"Error: {str(e)}"
        }


def _read_dependency_file(repo_path: str, file_path) -> Optional[str]:
    """Return the text of a regular file inside the clone, or None.

    A symlink in an analysed repo could otherwise point at any file the worker
    can read (credentials, /proc/self/environ) and send it to the model. The
    file is opened first and the open descriptor is checked, so swapping a path
    component for a link between the check and the read does not help.
    """
    root = os.path.realpath(repo_path)
    real = os.path.realpath(file_path)
    if os.path.commonpath([root, real]) != root:
        activity.logger.warning(f"Skipping dependency file that resolves outside the repository: {file_path}")
        return None
    try:
        # O_NOFOLLOW: the resolved path must not have become a link; O_NONBLOCK: never hang on a FIFO
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        activity.logger.warning(f"Skipping dependency file {file_path}: {e}")
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        # shortcut: /proc is Linux-only (the worker image); elsewhere only the last component is guarded by O_NOFOLLOW
        fd_link = f"/proc/self/fd/{fd}"
        if os.path.islink(fd_link) and os.path.commonpath([root, os.readlink(fd_link)]) != root:
            activity.logger.warning(f"Skipping dependency file that resolves outside the repository: {file_path}")
            return None
        with os.fdopen(os.dup(fd), 'r', encoding='utf-8') as f:
            return f.read()
    finally:
        os.close(fd)


def _format_dependencies_for_prompt(dependencies: dict) -> str:
    """Format dependencies for inclusion in prompts."""
    if not dependencies:
        return "No dependency files found!"
    
    output = []
    output.append("## Dependencies\n")
    
    # Sort languages alphabetically
    for language in sorted(dependencies.keys()):
        lang_deps = dependencies[language]
        output.append(f"### {language}\n")
        
        # Production dependencies first
        if lang_deps.get("production_dependencies"):
            output.append("#### Production Dependencies\n")
            # Sort by path for consistency
            sorted_prod = sorted(lang_deps["production_dependencies"], key=lambda x: x["full_path"])
            for dep_file in sorted_prod:
                output.append(f"**File:** `{dep_file['full_path']}`\n")
                output.append("```")
                output.append(dep_file['content'])
                output.append("```\n")
        
        # Developer dependencies second
        if lang_deps.get("developer_only_dependencies"):
            output.append("#### Developer-Only Dependencies\n")
            # Sort by path for consistency
            sorted_dev = sorted(lang_deps["developer_only_dependencies"], key=lambda x: x["full_path"])
            for dep_file in sorted_dev:
                output.append(f"**File:** `{dep_file['full_path']}`\n")
                output.append("```")
                output.append(dep_file['content'])
                output.append("```\n")
    
    return "\n".join(output)


def _extract_package_json_section(content: str, sections: list) -> str:
    """Extract specific sections from package.json content."""
    try:
        import json
        package_data = json.loads(content)
        extracted = {}
        
        for section in sections:
            if section in package_data and package_data[section]:
                extracted[section] = package_data[section]
        
        if extracted:
            return json.dumps(extracted, indent=2)
        return ""
    except:
        return ""


def _parse_gemfile_groups(content: str) -> tuple:
    """Parse Gemfile content to separate production and dev dependencies."""
    lines = content.split('\n')
    prod_lines = []
    dev_lines = []
    current_group = "production"
    
    for line in lines:
        stripped = line.strip()
        
        # Check for group declarations
        if stripped.startswith('group '):
            if ':development' in stripped or ':test' in stripped:
                current_group = "development"
            else:
                current_group = "production"
        elif stripped.startswith('end') and current_group != "production":
            current_group = "production"
        else:
            # Add line to appropriate group
            if current_group == "development":
                dev_lines.append(line)
            else:
                prod_lines.append(line)
    
    return '\n'.join(prod_lines), '\n'.join(dev_lines)


def _parse_pyproject_dependencies(content: str) -> tuple:
    """Parse pyproject.toml to separate production and dev dependencies."""
    try:
        import toml
        data = toml.loads(content)
        
        prod_content = ""
        dev_content = ""
        
        # Extract production dependencies
        if 'project' in data and 'dependencies' in data['project']:
            prod_deps = {"dependencies": data['project']['dependencies']}
            prod_content = toml.dumps(prod_deps)
        
        # Extract dev dependencies (poetry style)
        if 'tool' in data and 'poetry' in data['tool'] and 'dev-dependencies' in data['tool']['poetry']:
            dev_deps = {"dev-dependencies": data['tool']['poetry']['dev-dependencies']}
            dev_content = toml.dumps(dev_deps)
        
        # Extract dev dependencies (PEP 621 style)
        if 'project' in data and 'optional-dependencies' in data['project']:
            opt_deps = {"optional-dependencies": data['project']['optional-dependencies']}
            if dev_content:
                dev_content += "\n" + toml.dumps(opt_deps)
            else:
                dev_content = toml.dumps(opt_deps)
        
        return prod_content, dev_content
    
    except ImportError:
        # If toml module not available, return original content as production
        return content, ""
    except Exception:
        # If parsing fails, return original content as production
        return content, ""


@activity.defn
async def cache_dependencies_activity(repo_name: str, dependencies_data: dict) -> dict:
    """
    Cache dependencies data using the abstracted storage layer.
    
    Args:
        repo_name: Repository name
        dependencies_data: Dependencies data from read_dependencies_activity
        
    Returns:
        dict with deps_reference_key
    """
    from utils.dynamodb_client import in_table_thread
    return await in_table_thread(_cache_dependencies, repo_name, dependencies_data)


def _cache_dependencies(repo_name: str, dependencies_data: dict) -> dict:
    """The storage calls of cache_dependencies_activity."""
    activity.logger.info(f"Caching dependencies for repository: {repo_name}")
    
    try:
        import os
        import sys
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        
        # Use the abstracted storage (file or DynamoDB based on env)
        if os.environ.get('PROMPT_CONTEXT_STORAGE') == 'file':
            from utils.prompt_context import create_prompt_context_manager
            storage_client = create_prompt_context_manager(repo_name)
        else:
            from utils.dynamodb_client import get_dynamodb_client
            storage_client = get_dynamodb_client()
        
        from activities.investigation_cache import InvestigationCache
        from utils.storage_keys import KeyNameCreator
        
        # Create cache instance
        cache = InvestigationCache(storage_client)
        
        # Generate a unique key for dependencies
        deps_key = KeyNameCreator.create_dependencies_key(repo_name)
        reference_key = deps_key.to_storage_key()
        
        # Save using the abstracted method
        result = cache.save_dependencies(
            repo_name=repo_name,
            dependencies_data=dependencies_data,
            reference_key=reference_key
        )
        
        if result["status"] == "success":
            activity.logger.info(f"Successfully cached dependencies for {repo_name}")
            return {
                "status": "success",
                "deps_reference_key": result["reference_key"]
            }
        else:
            activity.logger.error(f"Failed to cache dependencies: {result.get('error', 'Unknown error')}")
            return {
                "status": "failed",
                "deps_reference_key": None,
                "error": result.get("error", "Unknown error")
            }
        
    except Exception as e:
        activity.logger.error(f"Failed to cache dependencies for {repo_name}: {str(e)}")
        return {
            "status": "failed",
            "deps_reference_key": None,
            "error": str(e)
        } 