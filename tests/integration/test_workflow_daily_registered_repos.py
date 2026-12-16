"""The daily run with no list starts only the registered repos (R4-6).

Real InvestigateReposWorkflow, real read_repos_config / update_repos_list,
Temporal's local time-skipping test server; only the DynamoDB table is a
fake. The child's own activities are not registered, so a started child
waits on its first activity.
"""

import asyncio
import os
import sys
import time
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowExecutionStatus  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio import workflow  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.worker import UnsandboxedWorkflowRunner, Worker  # noqa: E402

from activities.investigate_activities import read_repos_config, update_repos_list  # noqa: E402
from utils import dynamodb_client  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402
from workflows.investigate_repos_workflow import CHILD_ONE_ATTEMPT_PATCH, InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"


class FakeTable:
    def __init__(self, items, delay=0.0):
        self.items, self.delay = items, delay

    def scan(self, FilterExpression, ExclusiveStartKey=None, **projection):
        time.sleep(self.delay)
        attr, value = FilterExpression.get_expression()["values"]
        return {"Items": [i for i in self.items if i.get(attr.name) == value]}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")

    def use(items, delay=0.0):
        client = DynamoDBClient.__new__(DynamoDBClient)
        client.table_name, client.table = "test", FakeTable(items, delay)
        monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: client)
    return use


def _types(events):
    return [e.event_type for e in events]


def _cycle_sleep_started(events):
    """The after-cycle sleep (hours); the workflow.sleep(0) after each child start is a timer too."""
    return any(e.event_type == EventType.EVENT_TYPE_TIMER_STARTED
               and e.timer_started_event_attributes.start_to_fire_timeout.seconds >= 3600 for e in events)


def _children(events):
    return sorted(e.start_child_workflow_execution_initiated_event_attributes.workflow_id
                  for e in events
                  if e.event_type == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED)


async def _first_cycle(want=0):
    """Run the parent until its after-cycle sleep timer starts (all children started); return (status, events)."""
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE,
                          workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow],
                          activities=[update_repos_list, read_repos_config]):
            handle = await env.client.start_workflow(
                "InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}", task_queue=QUEUE)
            events = []
            for _ in range(400):
                events = [e async for e in handle.fetch_history_events()]
                # want: children expected; repos start in name order, so decoys named to sort first
                # would already show.
                if _cycle_sleep_started(events) or (want and len(_children(events)) >= want):
                    break
                await asyncio.sleep(0.1)
            status = (await handle.describe()).status
            if status == WorkflowExecutionStatus.RUNNING:
                await handle.terminate()
    return status, events


def _row(name, **extra):
    return {"repository_name": name, "analysis_timestamp": 0, "url": f"https://github.com/o/{name}", **extra}


async def test_daily_run_starts_the_registered_repos_only(table):
    table([_row("mine-a"), _row("mine-b", enabled=True), _row("a-off", enabled=False),
           {"repository_name": "_config", "analysis_timestamp": 0},
           {"repository_name": "react", "analysis_timestamp": 1765000000, "latest_commit": "a" * 40}])

    status, events = await _first_cycle(want=2)

    assert status == WorkflowExecutionStatus.RUNNING
    assert _children(events) == ["investigate-single-repo-mine-a", "investigate-single-repo-mine-b"]
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in _types(events)


async def test_no_registered_repos_starts_nothing(table):
    table([])

    status, events = await _first_cycle()

    assert status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW)
    assert _cycle_sleep_started(events) and _children(events) == []


@pytest.mark.parametrize("url", ["ssh://git@github.com/o/bad", "ext::sh -c id", "file:///etc", "", 7])
async def test_a_bad_registered_url_costs_only_that_repo(table, url):
    table([_row("good"), {"repository_name": "bad", "analysis_timestamp": 0, "url": url}])

    status, events = await _first_cycle(want=1)  # "bad" sorts first

    assert status == WorkflowExecutionStatus.RUNNING
    assert _children(events) == ["investigate-single-repo-good"]


PW = "hunter2-FAKE-pw"  # fake


async def test_upper_or_mixed_case_scheme_with_a_password_never_reaches_a_log_line_or_result(table, caplog):
    """The request model accepts only lower-case http(s); before R2-MF1 such a row passed the rule,
    failed the model in the workflow, and the model text (with the URL) went to the ERROR log and
    to the repo's result."""
    import logging
    caplog.set_level(logging.DEBUG)
    table([{"repository_name": "a-upper", "analysis_timestamp": 0, "url": f"HTTPS://u:{PW}@github.com/o/r"},
           {"repository_name": "b-mixed", "analysis_timestamp": 0, "url": f"Http://u:{PW}@github.com/o/r"},
           {"repository_name": "c-mixed", "analysis_timestamp": 0, "url": f"hTTp://{PW}@github.com/o/r"},
           _row("good")])

    status, events = await _first_cycle(want=1)  # the refused rows sort first

    assert status == WorkflowExecutionStatus.RUNNING
    assert _children(events) == ["investigate-single-repo-good"]
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO and PW in r.getMessage()]
    assert all(PW.encode() not in e.SerializeToString() for e in events)  # activity results, child inputs
    left_out = [r.getMessage() for r in caplog.records if "Left out of the daily list" in r.getMessage()]
    assert len(left_out) == 3 and all("(url is not http(s))" in m for m in left_out)


@pytest.mark.parametrize("source", [None, "bogus"])
async def test_table_error_or_bad_source_starts_nothing_and_keeps_the_daily_workflow(monkeypatch, source):
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")
    if source is None:
        monkeypatch.delenv("REPOS_SOURCE", raising=False)
    else:
        monkeypatch.setenv("REPOS_SOURCE", source)

    def broken():
        raise RuntimeError("table unreachable")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", broken)

    status, events = await _first_cycle()

    # The cycle ends failed and sleeps; the time-skipping server may already be past the sleep.
    assert status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW)
    assert _cycle_sleep_started(events) and _children(events) == []


async def test_a_table_read_slower_than_the_activity_timeout_does_not_end_the_daily_workflow(table):
    """MF1: 33 s per scan is past read_repos_config's 30 s start-to-close; the 20 s budget answers first."""
    table([_row("mine")], delay=33)

    started = time.monotonic()
    status, events = await _first_cycle()

    assert status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW)
    assert _cycle_sleep_started(events) and _children(events) == []
    assert EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT not in _types(events)
    assert time.monotonic() - started < 30


# --- R7-3: a child that fails is started once per cycle ----------------------------------------

CHILD_STARTS = []


@workflow.defn(name="InvestigateSingleRepoWorkflow")
class AlwaysFailingChild:
    """Stands for a repo whose clone always fails: the run ends failed, retryable."""

    @workflow.run
    async def run(self, request: dict) -> dict:
        CHILD_STARTS.append(workflow.info().run_id)
        raise ApplicationError("Failed to clone repository: Authentication failed for GitHub")


async def test_a_child_that_fails_is_started_once_per_cycle(table):
    """R7-3: the parent started each child with maximum_attempts=3, so a repo whose clone always
    fails ran 3 times, ~31 s apart, each run with the URL in its history. Now 1 per cycle."""
    table([_row("fails")])
    CHILD_STARTS.clear()
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateReposWorkflow, AlwaysFailingChild],
                          activities=[update_repos_list, read_repos_config],
                          workflow_runner=UnsandboxedWorkflowRunner()):
            handle = await env.client.start_workflow(
                "InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}", task_queue=QUEUE)
            events = []
            for _ in range(400):
                events = [e async for e in handle.fetch_history_events()]
                if _cycle_sleep_started(events):
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(1)  # a retry, if any, would start within its 1 s backoff
            history = await handle.fetch_history()
            if os.environ.get("RECORD_CORE18_HISTORY"):
                with open(os.environ["RECORD_CORE18_HISTORY"], "w") as f:
                    f.write(history.to_json())
            await handle.terminate()

    assert _cycle_sleep_started(events)
    assert _children(events) == ["investigate-single-repo-fails"]
    assert EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED in _types(events)
    assert len(CHILD_STARTS) == 1, CHILD_STARTS
    import json
    assert CHILD_ONE_ATTEMPT_PATCH in {json.loads(e.marker_recorded_event_attributes.details["patch-data"]
                                                  .payloads[0].data)["id"] for e in events
                                       if e.event_type == EventType.EVENT_TYPE_MARKER_RECORDED}


async def test_scp_and_ssh_rows_get_no_child_and_one_log_line_each_per_cycle(table, caplog):
    """Run 9 saw no child for scp/ssh rows: a skip by rule (the worker clones http(s) only), logged
    once per cycle by name with the reason; the URL and its userinfo are never logged."""
    import logging
    caplog.set_level(logging.DEBUG)
    rows = {"a-scp": "git@github.com:o/scp.git", "b-scp-pw": f"git:{PW}@git.corp:o/r.git",
            "c-ssh": f"ssh://git:{PW}@github.com/o/ssh", "d-ssh-port": "ssh://u@git.corp:2222/o/r.git",
            "e-git": "git://git.corp/o/r.git"}
    table([{"repository_name": n, "analysis_timestamp": 0, "url": u} for n, u in rows.items()] + [_row("good")])

    status, events = await _first_cycle()

    assert status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW)
    assert _children(events) == ["investigate-single-repo-good"]
    left_out = sorted(r.getMessage().split(" ({'activity_id'")[0]  # the SDK appends the activity info
                      for r in caplog.records if "Left out of the daily list" in r.getMessage())
    assert left_out == [f"Left out of the daily list: {n!r} (url is not http(s))" for n in sorted(rows)]
    assert not [r.getMessage() for r in caplog.records if PW in r.getMessage() or "git.corp" in r.getMessage()]
    assert all(PW.encode() not in e.SerializeToString() for e in events)
