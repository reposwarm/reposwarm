"""Input that fails the pydantic request model ends the workflow FAILED once (CORE-3b, R1).

The input is sent as raw JSON, as reposwarm-api sends it. A tuple case sends
both run arguments (request, iteration_count), as continue_as_new does: then
Temporal decodes the input with the type hints, so the error is raised at
input decode, before run starts. Before the fix, the pydantic ValidationError
failed only the workflow task, which Temporal retries without end: the run sat
in RUNNING.

Real workflows, real sandbox, Temporal's local time-skipping test server.
"""

import asyncio
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from workflows.investigate_repos_workflow import InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "core-3b-test"
GOOD_REPO = {"repo_name": "demo", "repo_url": "https://github.com/example/demo"}

BAD_INPUTS = [
    (InvestigateReposWorkflow, {"claude_model": ""}),
    (InvestigateReposWorkflow, {"claude_model": "   "}),
    (InvestigateReposWorkflow, {"claude_model": 42}),
    (InvestigateReposWorkflow, {"claude_model": ["x"]}),
    (InvestigateReposWorkflow, {"max_tokens": 0}),
    (InvestigateReposWorkflow, {"max_tokens": "abc"}),
    (InvestigateReposWorkflow, {"sleep_hours": -1}),
    (InvestigateReposWorkflow, {"chunk_size": 0}),
    (InvestigateReposWorkflow, {"force": "maybe"}),
    (InvestigateReposWorkflow, "not-a-request"),
    (InvestigateReposWorkflow, ["x"]),
    (InvestigateReposWorkflow, ({"max_tokens": 0}, 0)),
    (InvestigateReposWorkflow, ("not-a-request", 0)),
    (InvestigateReposWorkflow, ({}, "not-an-int")),
    (InvestigateSingleRepoWorkflow, {}),
    (InvestigateSingleRepoWorkflow, None),
    (InvestigateSingleRepoWorkflow, ()),  # no argument
    (InvestigateSingleRepoWorkflow, {"repo_name": "", "repo_url": "https://github.com/example/demo"}),
    (InvestigateSingleRepoWorkflow, {**GOOD_REPO, "repo_url": ""}),
    (InvestigateSingleRepoWorkflow, {**GOOD_REPO, "config_overrides": {"max_tokens": 0}}),
    (InvestigateSingleRepoWorkflow, {**GOOD_REPO, "config_overrides": {"claude_model": "  "}}),
]

GOOD_INPUTS = [
    (InvestigateReposWorkflow, {"bogus_field": 1}),
    (InvestigateReposWorkflow, {"claude_model": "claude-sonnet-5-5", "max_tokens": 16000}),
    (InvestigateReposWorkflow, ({"bogus_field": 1}, 0)),
    (InvestigateSingleRepoWorkflow, {**GOOD_REPO, "bogus_field": 1}),
]


def _ids(cases):
    return [f"{wf.__name__}-{arg}" for wf, arg in cases]


async def _env_and_worker():
    env = await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)
    worker = Worker(env.client, task_queue=QUEUE,
                    workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow])
    return env, worker


async def _start(env, workflow_cls, arg, prefix):
    args = list(arg) if isinstance(arg, tuple) else [arg]
    return await env.client.start_workflow(
        workflow_cls.__name__, args=args, id=f"{prefix}-{uuid.uuid4()}", task_queue=QUEUE)


async def _task_failures(handle):
    return [e async for e in handle.fetch_history_events()
            if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED]


@pytest.mark.parametrize("workflow_cls,arg", BAD_INPUTS, ids=_ids(BAD_INPUTS))
async def test_bad_input_fails_the_workflow_once(workflow_cls, arg):
    env, worker = await _env_and_worker()
    async with env, worker:
        handle = await _start(env, workflow_cls, arg, "bad")
        with pytest.raises(WorkflowFailureError) as err:
            await asyncio.wait_for(handle.result(), timeout=15)
        assert await _task_failures(handle) == []

    cause = str(err.value.cause).lower()
    assert "validation error" in cause or "missing request" in cause


@pytest.mark.parametrize("workflow_cls,arg", GOOD_INPUTS, ids=_ids(GOOD_INPUTS))
async def test_valid_input_still_runs(workflow_cls, arg):
    """No activity worker is registered, so a valid run waits on its first activity."""
    env, worker = await _env_and_worker()
    async with env, worker:
        handle = await _start(env, workflow_cls, arg, "good")
        for _ in range(50):
            events = [e async for e in handle.fetch_history_events()]
            if any(e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED for e in events):
                break
            await asyncio.sleep(0.1)
        description = await handle.describe()

        assert description.status == WorkflowExecutionStatus.RUNNING
        assert any(e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED for e in events)
        assert await _task_failures(handle) == []
        await handle.terminate()
