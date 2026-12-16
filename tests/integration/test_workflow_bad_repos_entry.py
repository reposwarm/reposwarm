"""A bad repos.json entry costs only that repo, not the whole workflow (CORE-3b, MF-1).

InvestigateReposWorkflow lists pydantic ValidationError as a failure type, so
a ValidationError that escapes workflow code ends the long-running workflow
for good. The per-repo request build must catch it, record that repo as
failed, and go on with the rest.

Real workflows, real sandbox, Temporal's local time-skipping test server. The
two repo-list activities are fakes; the child's own activities are not
registered, so a started child waits on its first activity.
"""

import asyncio
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowExecutionStatus  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from workflows.investigate_repos_workflow import InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"  # the parent starts children on this queue
GOOD = {"url": "https://github.com/example/good"}


def _fake_activities(repositories):
    @activity.defn(name="update_repos_list")
    async def update_repos_list() -> dict:
        return {"status": "success", "message": "fake"}

    @activity.defn(name="read_repos_config")
    async def read_repos_config() -> dict:
        return {"repositories": repositories}

    return [update_repos_list, read_repos_config]


async def _history(handle):
    return [e async for e in handle.fetch_history_events()]


async def _run_until(repositories, done):
    """Start the parent, poll its history until done(events), return the events."""
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE,
                          workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow],
                          activities=_fake_activities(repositories)):
            handle = await env.client.start_workflow(
                "InvestigateReposWorkflow", {}, id=f"repos-{uuid.uuid4()}", task_queue=QUEUE)
            for _ in range(100):
                events = await _history(handle)
                if done(events):
                    break
                await asyncio.sleep(0.1)
            status = (await handle.describe()).status
            await handle.terminate()
    return status, events


def _types(events):
    return [e.event_type for e in events]


def _children(events):
    return [e.start_child_workflow_execution_initiated_event_attributes.workflow_id
            for e in events
            if e.event_type == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED]


@pytest.mark.parametrize("entry", [
    {"url": "git@github.com:example/bad.git"},
    {"url": "ssh://git@github.com/example/bad.git"},
    {"url": 12345},
    {"url": "https://github.com/example/bad", "type": 7},
], ids=["git@", "ssh", "int-url", "int-type"])
async def test_bad_entry_alone_is_skipped_and_the_workflow_goes_on(entry):
    # Reaching the sleep timer before continue-as-new means the cycle finished.
    status, events = await _run_until(
        {"bad": entry}, lambda ev: EventType.EVENT_TYPE_TIMER_STARTED in _types(ev))

    assert status == WorkflowExecutionStatus.RUNNING
    assert EventType.EVENT_TYPE_TIMER_STARTED in _types(events)
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in _types(events)
    assert _children(events) == []


async def test_good_entry_still_runs_after_a_bad_one():
    repositories = {"bad": {"url": "ssh://git@github.com/example/bad.git"}, "good": GOOD}
    status, events = await _run_until(repositories, lambda ev: _children(ev))

    assert status == WorkflowExecutionStatus.RUNNING
    assert _children(events) == ["investigate-single-repo-good"]
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in _types(events)


async def test_bad_entry_log_line_has_no_url_password(caplog):
    # The ValidationError text quotes the URL (input_value=...); the log line must not (R8-1).
    import logging
    fake_pw = "Zq9FAKEpw7"
    caplog.set_level(logging.DEBUG)
    status, events = await _run_until(
        # Long enough (> 50 chars) that pydantic cuts the input in the middle with `...`.
        {"bad": {"url": f"ssh://git:{fake_pw}ABCDEFGHIJKLMNOPQRSTUVWXYZ@github.com/example/bad.git"}},
        lambda ev: EventType.EVENT_TYPE_TIMER_STARTED in _types(ev))

    assert status == WorkflowExecutionStatus.RUNNING
    lines = [r.getMessage() for r in caplog.records if "Invalid repos.json entry" in r.getMessage()]
    assert lines and all("Repository URL must start with" in line for line in lines)
    # The SDK's own DEBUG lines print activity payloads (the repo list): in the worker the
    # log handler's UserinfoFilter scrubs those; caplog's handler has no filter.
    ours = [r for r in caplog.records if not r.name.startswith("temporalio.worker")]
    assert [r.getMessage() for r in ours if fake_pw[:4] in r.getMessage()] == []
