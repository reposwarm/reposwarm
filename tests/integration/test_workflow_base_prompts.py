"""The single-repo workflow reads no file itself; base prompts arrive from an activity (CORE-9).

Before the fix, InvestigateSingleRepoWorkflow opened prompts/base_prompts.json in
workflow code. The Temporal sandbox refused it ("Cannot access
__builtins__.open from inside a workflow"), so every run logged a warning and
the section validation never had its base list.

Real workflow, real sandbox, Temporal's local time-skipping test server. The
real get_prompts_config_activity runs; the rest are stubs with the real names.
A history recorded on main before the change (tests/integration/data/) is
replayed against the current code to show old and in-flight runs still replay.
"""

import asyncio
import json
import logging
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowFailureError, WorkflowHistory  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from activities.investigate_activities import get_prompts_config_activity  # noqa: E402
from models.activities import (  # noqa: E402
    AnalyzeWithClaudeInput, AnalyzeWithClaudeOutput, CacheCheckInput, CacheCheckOutput,
    SaveMetadataInput, SaveMetadataOutput,
)
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"  # save_to_arch_hub is pinned to this queue
ROOT = Path(__file__).resolve().parents[2]
BASE_STEPS = [s["name"] for s in json.loads((ROOT / "prompts" / "base_prompts.json").read_text())["processing_order"]]
OLD_HISTORY = Path(__file__).parent / "data" / "single_repo_history_before_core9.json"

written = {}


@activity.defn(name="check_dynamodb_health")
async def health() -> dict:
    return {"status": "healthy", "message": "stub"}


@activity.defn(name="clone_repository_activity")
async def clone(repo_url: str, repo_name: str) -> dict:
    return {"repo_path": "/stub/repo", "temp_dir": "/stub", "status": "success"}


@activity.defn(name="get_prompts_config_activity")
async def prompts_config_before_core9(repo_path: str, repo_type: str, repo_url: str) -> dict:
    """The result shape main returned before CORE-9: no base_prompts_config."""
    order = json.loads((ROOT / "prompts" / "base_prompts.json").read_text())["processing_order"]
    return {"status": "success", "prompts_dir": "/app/prompts/generic", "processing_order": order,
            "prompt_versions": {s["name"]: "1" for s in order}}


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_check(params: CacheCheckInput) -> CacheCheckOutput:
    return CacheCheckOutput(needs_investigation=True, reason="stub: new repo",
                            latest_commit="abc1234def5678", branch_name="main")


@activity.defn(name="analyze_repository_structure_activity")
async def structure(repo_path: str) -> dict:
    return {"repo_structure": "demo/\n  main.py"}


@activity.defn(name="read_dependencies_activity")
async def read_deps(repo_path: str) -> dict:
    return {"status": "success", "message": "stub", "raw_dependencies": {"Python": {}},
            "formatted_content": "deps"}


@activity.defn(name="cache_dependencies_activity")
async def cache_deps(repo_name: str, deps: dict) -> dict:
    return {"status": "success", "deps_reference_key": "deps_stub"}


@activity.defn(name="read_prompt_file_activity")
async def read_prompt(prompts_dir: str, file_name: str) -> dict:
    return {"status": "success", "prompt_content": "version=1\nstub prompt", "prompt_version": "1"}


@activity.defn(name="save_prompt_context_activity")
async def save_ctx(context: dict, prompt: str, structure: str, deps: str = None) -> dict:
    return {"status": "success", "context": {**context, "data_reference_key": f"data_{context['step_name']}"}}


@activity.defn(name="analyze_with_claude_context")
async def analyze(params: AnalyzeWithClaudeInput) -> AnalyzeWithClaudeOutput:
    ctx = params.context_dict.model_dump()
    ctx["result_reference_key"] = f"result_{ctx['step_name']}"
    return AnalyzeWithClaudeOutput(status="success", context=ctx, result_length=10, cached=False)


@activity.defn(name="retrieve_all_results_activity")
async def retrieve(manager: dict) -> dict:
    return {"status": "success", "results": {name: f"content of {name}" for name in manager["step_results"]}}


@activity.defn(name="retrieve_all_results_activity")
async def retrieve_without_monitoring(manager: dict) -> dict:
    """A stored result went missing (empty answer, expired item, lost file)."""
    return {"status": "success",
            "results": {name: f"content of {name}" for name in manager["step_results"] if name != "monitoring"}}


@activity.defn(name="write_analysis_result_activity")
async def write(temp_dir: str, repo_path: str, final_analysis: str) -> dict:
    written["final_analysis"] = final_analysis
    return {"arch_file_path": "/stub/demo.arch.md", "status": "success"}


@activity.defn(name="save_to_arch_hub")
async def hub(files: list) -> dict:
    return {"status": "skipped", "message": "stub"}


@activity.defn(name="save_investigation_metadata")
async def metadata(params: SaveMetadataInput) -> SaveMetadataOutput:
    return SaveMetadataOutput(status="success", message="stub", timestamp=1.0)


@activity.defn(name="cleanup_repository_activity")
async def cleanup(repo_path: str, temp_dir: str) -> dict:
    return {"status": "success", "message": "stub"}


STUBS = [health, clone, cache_check, structure, read_deps, cache_deps, read_prompt, save_ctx,
         analyze, write, hub, metadata, cleanup]


async def run_workflow(prompts_activity, retrieve_activity=retrieve, timeout=60):
    """Run one full investigation; return (result, history). A failed run returns its error as result."""
    written.clear()
    env = await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)
    async with env:
        activities = [*STUBS, prompts_activity, retrieve_activity]
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateSingleRepoWorkflow],
                          activities=activities), \
                Worker(env.client, task_queue=f"{QUEUE}-clone", activities=activities):  # CORE-12 clone queue
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run,
                {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
                id=f"core9-{uuid.uuid4()}", task_queue=QUEUE)
            try:
                result = await asyncio.wait_for(handle.result(), timeout=timeout)
            except WorkflowFailureError as e:
                result = e
            history = await handle.fetch_history()
    return result, history


def _task_failures(history):
    return [e for e in history.events if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED]


def _sections(final_analysis):
    return [line[2:] for line in final_analysis.splitlines() if line.startswith("# ")]


async def test_workflow_gets_base_prompts_from_the_activity_without_opening_a_file(caplog):
    caplog.set_level(logging.INFO)

    result, history = await run_workflow(get_prompts_config_activity)

    assert result.status == "success"
    assert _task_failures(history) == []
    messages = [r.getMessage() for r in caplog.records]
    assert not [m for m in messages if "Could not load base prompts config" in m]
    assert not [m for m in messages if "from inside a workflow" in m]
    assert f"Extracted {len(BASE_STEPS)} base sections from config" in messages
    assert not [m for m in messages if "No base prompts configuration provided" in m]


async def test_sections_are_the_same_as_before():
    """Same sections, same order, same text as the pre-change result shape gives."""
    await run_workflow(get_prompts_config_activity)
    with_base = written["final_analysis"]
    await run_workflow(prompts_config_before_core9)
    without_base = written["final_analysis"]

    assert _sections(with_base) == BASE_STEPS
    assert with_base == without_base


async def test_missing_monitoring_section_fails_the_run_once():
    """The collector's monitoring tripwire ends the run FAILED; it does not retry the task forever."""
    result, history = await run_workflow(get_prompts_config_activity, retrieve_without_monitoring, timeout=20)

    assert isinstance(result, WorkflowFailureError), result
    assert "Monitoring section missing" in str(result.cause)
    assert _task_failures(history) == []
    assert written == {}  # nothing written, saved to the hub or recorded as investigated
    await Replayer(workflows=[InvestigateSingleRepoWorkflow],
                   data_converter=pydantic_data_converter).replay_workflow(history)


async def test_history_recorded_before_the_change_replays():
    """Runs started (or in flight) on the old worker replay on the new code."""
    history = WorkflowHistory.from_json("core9-old", OLD_HISTORY.read_text())
    replayer = Replayer(workflows=[InvestigateSingleRepoWorkflow], data_converter=pydantic_data_converter)

    await replayer.replay_workflow(history)

    # A run in flight is a prefix of this history: replay every one that ends at a workflow task.
    events = history.events
    cuts = [i + 1 for i, e in enumerate(events) if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED]
    assert len(cuts) > 50
    for cut in cuts:
        await replayer.replay_workflow(WorkflowHistory(history.workflow_id, events[:cut]))


async def test_new_history_replays():
    _, history = await run_workflow(get_prompts_config_activity)
    await Replayer(workflows=[InvestigateSingleRepoWorkflow],
                   data_converter=pydantic_data_converter).replay_workflow(history)


if __name__ == "__main__":
    # Regenerate the old-history fixture. Run this on the commit before CORE-9:
    #   python tests/integration/test_workflow_base_prompts.py
    _, hist = asyncio.run(run_workflow(prompts_config_before_core9))
    OLD_HISTORY.parent.mkdir(exist_ok=True)
    text = hist.to_json()
    for event in json.loads(text)["events"]:  # drop this host's name and pid
        for attrs in event.values():
            if isinstance(attrs, dict) and attrs.get("identity"):
                text = text.replace(attrs["identity"], "test-worker")
    OLD_HISTORY.write_text(text + "\n")
    print(f"wrote {OLD_HISTORY} ({len(hist.events)} events)")
