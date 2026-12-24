"""No branch_name means the default branch, and a failed step ends the run (CORE-11).

R3-7: a repo added through reposwarm-api has a row in the investigations
table with no commit and no branch_name (analysis_timestamp 0). The worker
parsed that row as the last investigation and logged 1970. Here the real
cache-check and save-metadata activities run against a fake DynamoDB table
that holds such a row; the clone is a real git repo on a non-"main" default
branch.

Plain exception hang: a plain Exception raised in workflow code fails only
the workflow task, which Temporal retries forever (replay hits the same
recorded activity result), so the run sat in RUNNING. Each of the six
places now raises ApplicationError, which ends the run with its message.

Real workflows, real sandbox, Temporal's local time-skipping test server.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import uuid
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.exceptions import ApplicationError, CancelledError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from activities.investigate_activities import (  # noqa: E402
    analyze_repository_structure_activity, get_prompts_config_activity,
    read_dependencies_activity, read_prompt_file_activity,
)
from activities.investigation_cache_activities import (  # noqa: E402
    check_if_repo_needs_investigation, save_investigation_metadata,
)
from models.activities import (  # noqa: E402
    AnalyzeWithClaudeInput, AnalyzeWithClaudeOutput, CacheCheckInput, CacheCheckOutput, PromptContextDict,
)
from utils.dynamodb_client import DynamoDBClient  # noqa: E402
from workflows.investigate_repos_workflow import InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"
REPO = {"repo_name": "demo", "repo_url": "https://github.com/example/demo"}
fixture = {}


class FakeTable:
    """The investigations table: query returns the newest row, put_item stores one."""

    def __init__(self, rows):
        self.rows = list(rows)

    def query(self, **kwargs):
        rows = sorted(self.rows, key=lambda r: r.get("analysis_timestamp", 0), reverse=True)
        return {"Items": [dict(r) for r in rows[:1]]}

    def put_item(self, Item):
        self.rows.append(dict(Item))


def _client(rows):
    client = DynamoDBClient.__new__(DynamoDBClient)
    client.table = FakeTable(rows)
    return client


# --- stubs for the steps this test does not exercise -------------------------

@activity.defn(name="check_dynamodb_health")
async def health() -> dict:
    return {"status": "healthy", "message": "stub"}


@activity.defn(name="clone_repository_activity")
async def clone(repo_url: str, repo_name: str) -> dict:
    return {"repo_path": fixture["repo"], "temp_dir": fixture["repo"], "status": "success"}


@activity.defn(name="cache_dependencies_activity")
async def cache_deps(repo_name: str, deps: dict) -> dict:
    return {"status": "success", "deps_reference_key": "deps_stub"}


@activity.defn(name="save_prompt_context_activity")
async def save_context(context_dict: dict, prompt_content: str, repo_structure: str,
                       deps_formatted_content: str = None) -> dict:
    return {"status": "success", "context": {**context_dict, "data_reference_key": "data_stub"}}


@activity.defn(name="analyze_with_claude_context")
async def analyze(params: AnalyzeWithClaudeInput) -> AnalyzeWithClaudeOutput:
    ctx = params.context_dict.model_dump()
    ctx["result_reference_key"] = f"result_{ctx['step_name']}"
    return AnalyzeWithClaudeOutput(status="success", context=PromptContextDict(**ctx), result_length=4, cached=False)


@activity.defn(name="retrieve_all_results_activity")
async def retrieve(manager: dict) -> dict:
    return {"status": "success", "results": {name: f"content of {name}" for name in manager["step_results"]}}


@activity.defn(name="write_analysis_result_activity")
async def write(temp_dir: str, repo_path: str, final_analysis: str) -> dict:
    return {"arch_file_path": "/stub/demo.arch.md", "status": "success"}


@activity.defn(name="save_to_arch_hub")
async def hub(files: list) -> dict:
    return {"status": "skipped", "message": "stub"}


@activity.defn(name="cleanup_repository_activity")
async def cleanup(repo_path: str, temp_dir: str) -> dict:
    return {"status": "success", "message": "stub"}


ACTIVITIES = [health, clone, cache_deps, save_context, analyze, retrieve, write, hub, cleanup,
              check_if_repo_needs_investigation, save_investigation_metadata,
              get_prompts_config_activity, read_prompt_file_activity,
              analyze_repository_structure_activity, read_dependencies_activity]


def _replace(*stubs):
    names = {getattr(s, "__temporal_activity_definition").name for s in stubs}
    keep = [a for a in ACTIVITIES if getattr(a, "__temporal_activity_definition").name not in names]
    return keep + list(stubs)


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """A real clone whose default branch is 'trunk', not 'main'."""
    repo = tmp_path / "demo"
    repo.mkdir()
    (repo / "index.js").write_text("module.exports = 1\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "HOME": str(tmp_path)}
    for cmd in (["git", "init", "-q", "-b", "trunk"], ["git", "add", "."], ["git", "commit", "-q", "-m", "x"]):
        subprocess.run(cmd, cwd=repo, check=True, env=env)
    fixture["repo"] = str(repo)
    fixture["commit"] = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                                       capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE_DIR", str(tmp_path / "storage"))
    return repo


def _use_table(monkeypatch, rows):
    client = _client(rows)
    import utils.dynamodb_client as mod
    monkeypatch.setattr(mod, "get_dynamodb_client", lambda: client)
    return client.table


async def _run(activities=None, request=None, timeout=60):
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        activities = activities or ACTIVITIES
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateSingleRepoWorkflow],
                          activities=activities), \
                Worker(env.client, task_queue=f"{QUEUE}-clone", activities=activities):  # CORE-12 clone queue
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run, request or REPO,
                id=f"core11-{uuid.uuid4()}", task_queue=QUEUE)
            try:
                result = await asyncio.wait_for(handle.result(), timeout=timeout)
            finally:
                history = await handle.fetch_history()
    return result, history


def _api_row(branch):
    row = {"repository_name": "demo", "analysis_timestamp": 0, "enabled": True, "source": "GitHub",
           "url": REPO["repo_url"], "status": "active"}
    if branch != "missing":
        row["branch_name"] = branch
    return row


# --- R3-7: the single path, end to end ---------------------------------------

@pytest.mark.parametrize("branch", ["missing", None, "", "   ", "no-such-branch"])
async def test_api_repo_row_runs_on_the_default_branch_and_saves_a_real_date(git_repo, monkeypatch, caplog, branch):
    caplog.set_level(logging.INFO)
    table = _use_table(monkeypatch, [_api_row(branch)])

    result, history = await _run()

    assert result.status == "success"
    assert result.branch_name == "trunk"  # from git on the clone: the remote's default branch
    saved = [r for r in table.rows if r.get("latest_commit")]
    assert len(saved) == 1
    assert saved[0]["branch_name"] == "trunk"
    assert saved[0]["latest_commit"] == fixture["commit"]
    assert saved[0]["analysis_timestamp"] > 1_700_000_000
    assert "Failed to parse investigation metadata" not in caplog.text
    assert "1970-01-01" not in caplog.text
    await Replayer(workflows=[InvestigateSingleRepoWorkflow],
                   data_converter=pydantic_data_converter).replay_workflow(history)


@pytest.mark.parametrize("branch", ["missing", None, "", "   "])
async def test_saved_run_without_branch_is_skipped_on_the_default_branch(git_repo, monkeypatch, caplog, branch):
    """A second run on the same commit: the row without a branch counts as the default branch."""
    caplog.set_level(logging.INFO)
    table = _use_table(monkeypatch, [_api_row("missing")])
    await _run()
    saved = [r for r in table.rows if r.get("latest_commit")][0]
    # shortcut: the save nests prompt_metadata in analysis_data but the check reads it
    # top level (seen on main, not part of CORE-11); lift it so only the branch decides.
    saved["prompt_metadata"] = json.loads(saved["analysis_data"])["prompt_metadata"]
    if branch == "missing":
        saved.pop("branch_name")
    else:
        saved["branch_name"] = branch

    result, _ = await _run()

    assert result.status == "skipped", result.reason
    assert result.branch_name == "trunk"
    # The saved Unix seconds come back as a real ISO date (main failed the run here:
    # last_investigation_timestamp is a str field and got an int).
    assert result.last_investigation_timestamp.startswith(("2026", "2027", "2028"))
    assert "1970-01-01" not in caplog.text


@pytest.mark.parametrize("branch", [None, ""])
async def test_cache_check_payload_without_branch_still_completes(git_repo, monkeypatch, branch):
    """Mixed workers: a cache-check result with no branch_name (or an empty one) reaches the
    new workflow; it saves metadata without a branch instead of failing on SaveMetadataInput."""
    table = _use_table(monkeypatch, [])

    @activity.defn(name="check_if_repo_needs_investigation")
    async def cache_check(params: CacheCheckInput) -> CacheCheckOutput:
        return CacheCheckOutput(needs_investigation=True, reason="stub", latest_commit=fixture["commit"],
                                branch_name=branch)

    result, _ = await _run(_replace(cache_check))

    assert result.status == "success"
    assert result.metadata_saved["status"] == "success"
    saved = [r for r in table.rows if r.get("latest_commit")]
    assert len(saved) == 1 and "branch_name" not in saved[0]
    assert saved[0]["analysis_timestamp"] > 1_700_000_000


# --- R3-7: the daily batch path ------------------------------------------------

async def _run_batch(activities):
    """Start the daily batch workflow on one repo; return its events once the child ended."""
    @activity.defn(name="update_repos_list")
    async def update_repos_list() -> dict:
        return {"status": "success", "message": "fake"}

    @activity.defn(name="read_repos_config")
    async def read_repos_config() -> dict:
        return {"repositories": {"demo": {"url": REPO["repo_url"]}}}

    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE,
                          workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow],
                          activities=activities + [update_repos_list, read_repos_config]), \
                Worker(env.client, task_queue=f"{QUEUE}-clone", activities=activities):  # CORE-12 clone queue
            handle = await env.client.start_workflow(
                "InvestigateReposWorkflow", {}, id=f"core11-batch-{uuid.uuid4()}", task_queue=QUEUE)
            ended = (EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED,
                     EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED)
            for _ in range(300):
                events = [e async for e in handle.fetch_history_events()]
                if any(e.event_type in ended for e in events):
                    break
                await asyncio.sleep(0.1)
            await handle.terminate()
    return events


async def test_batch_path_runs_an_api_repo_row_on_the_default_branch(git_repo, monkeypatch):
    table = _use_table(monkeypatch, [_api_row("missing")])

    events = await _run_batch(ACTIVITIES)

    types = [e.event_type for e in events]
    assert EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED in types
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in types
    saved = [r for r in table.rows if r.get("latest_commit")]
    assert len(saved) == 1 and saved[0]["branch_name"] == "trunk"
    assert saved[0]["analysis_timestamp"] > 1_700_000_000


# --- plain exception hang: each failed step ends the run ---------------------

@activity.defn(name="check_dynamodb_health")
async def unhealthy() -> dict:
    return {"status": "unhealthy", "message": "table missing"}


@activity.defn(name="read_prompt_file_activity")
async def prompt_missing(prompts_dir: str, file_name: str) -> dict:
    return {"status": "not_found"}


@activity.defn(name="save_prompt_context_activity")
async def context_not_saved(context_dict: dict, prompt_content: str, repo_structure: str,
                            deps_formatted_content: str = None) -> dict:
    return {"status": "error"}


@activity.defn(name="analyze_with_claude_context")
async def analysis_error(params: AnalyzeWithClaudeInput) -> AnalyzeWithClaudeOutput:
    return AnalyzeWithClaudeOutput(status="error", context=params.context_dict, result_length=0, cached=False)


@activity.defn(name="retrieve_all_results_activity")
async def retrieve_error(manager: dict) -> dict:
    return {"status": "error"}


@activity.defn(name="save_to_arch_hub")
async def hub_failed(files: list) -> dict:
    return {"status": "failed", "message": "push rejected"}


@pytest.mark.parametrize("stub,error_type,permanent,text", [
    (unhealthy, "HealthCheckFailed", False, "DynamoDB health check failed: table missing"),
    (prompt_missing, "MissingPrompt", True, "Required prompt file not found"),
    (context_not_saved, "PromptContextSaveFailed", False, "Failed to save prompt context for step"),
    (analysis_error, "AnalysisFailed", False, "Claude analysis failed for step"),
    (retrieve_error, "RetrieveResultsFailed", False, "Failed to retrieve analysis results"),
    (hub_failed, "HubSaveFailed", False, "Architecture hub save failed: push rejected"),
], ids=["health", "prompt", "context", "analysis", "retrieve", "hub"])
async def test_failed_step_ends_the_run_with_its_message(git_repo, monkeypatch, stub, error_type, permanent, text):
    _use_table(monkeypatch, [])

    with pytest.raises(WorkflowFailureError) as err:
        await _run(_replace(stub), timeout=30)

    cause = err.value.cause
    assert isinstance(cause, ApplicationError)
    assert cause.type == error_type
    assert cause.non_retryable is permanent
    assert text in cause.message


def _failing_health_check(failures):
    """A health check whose first attempts fail, and the attempts made."""
    attempts = []

    @activity.defn(name="check_dynamodb_health")
    async def check() -> dict:
        attempts.append(activity.info().attempt)
        if len(attempts) <= failures:
            raise ValueError("table does not answer")
        return {"status": "healthy", "message": "fake"}

    return check, attempts


async def test_a_run_goes_on_when_the_table_answers_the_third_health_check(git_repo, monkeypatch):
    _use_table(monkeypatch, [])
    check, attempts = _failing_health_check(failures=2)

    result, _ = await _run(_replace(check))

    assert result.status == "success"
    assert attempts == [1, 2, 3]


async def test_a_lasting_table_fault_ends_the_run_with_its_cause(git_repo, monkeypatch):
    _use_table(monkeypatch, [])
    check, attempts = _failing_health_check(failures=99)

    with pytest.raises(WorkflowFailureError) as err:
        await _run(_replace(check), timeout=30)

    assert attempts == [1, 2, 3]
    assert err.value.cause.type == "HealthCheckFailed"
    assert err.value.cause.message == "DynamoDB health check failed: ValueError: table does not answer"


async def test_a_cancel_during_the_health_check_ends_the_run_cancelled():
    started = asyncio.Event()

    @activity.defn(name="check_dynamodb_health")
    async def check_waits() -> dict:
        started.set()
        await asyncio.sleep(3600)

    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateSingleRepoWorkflow],
                          activities=[check_waits], graceful_shutdown_timeout=timedelta(0)):
            handle = await env.client.start_workflow(InvestigateSingleRepoWorkflow.run, REPO,
                                                     id=f"cancel-{uuid.uuid4()}", task_queue=QUEUE)
            await asyncio.wait_for(started.wait(), 30)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as err:
                await asyncio.wait_for(handle.result(), 30)
            assert (await handle.describe()).status == WorkflowExecutionStatus.CANCELED
    assert isinstance(err.value.cause, CancelledError)


async def test_batch_path_records_a_permanently_failed_child_and_goes_on(git_repo, monkeypatch):
    """Daily batch: the child fails once with its message; the parent does not hang on it."""
    _use_table(monkeypatch, [])

    events = await _run_batch(_replace(prompt_missing))

    failed = [e for e in events if e.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED]
    assert len(failed) == 1
    assert "Required prompt file not found" in failed[0].child_workflow_execution_failed_event_attributes.failure.message
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in [e.event_type for e in events]
