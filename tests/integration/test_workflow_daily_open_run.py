"""The daily run skips a repo that already has an open single run (CORE-21).

The API refuses a single run while the daily's child of that repo runs, but the
daily parent started its child whatever was open: an API or CLI run of the same
repo, or another daily run's child (same child id). Both runs then write the
same docs. Real InvestigateReposWorkflow, real read_repos_config and
list_open_single_runs, Temporal's local dev server (the time-skipping server has
no workflow list); the table and the child are stubs.
"""

import asyncio
import json
import logging
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import workflow  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowExecutionStatus  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import UnsandboxedWorkflowRunner, Worker  # noqa: E402

from activities import investigate_activities as ia  # noqa: E402
from activities.investigate_activities import list_open_single_runs, read_repos_config, update_repos_list  # noqa: E402
from utils import dynamodb_client  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402
from workflows.investigate_repos_workflow import SKIP_OPEN_RUN_PATCH, InvestigateReposWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"
ACTIVITIES = [update_repos_list, read_repos_config, list_open_single_runs]


class FakeTable:
    def __init__(self, items):
        self.items = items

    def scan(self, FilterExpression, ExclusiveStartKey=None, **projection):
        attr, value = FilterExpression.get_expression()["values"]
        return {"Items": [i for i in self.items if i.get(attr.name) == value]}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")

    def use(names):
        client = DynamoDBClient.__new__(DynamoDBClient)
        client.table_name = "test"
        client.table = FakeTable([{"repository_name": n, "analysis_timestamp": 0,
                                   "url": f"https://github.com/o/{n.strip()}"} for n in names])
        monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: client)
    return use


@workflow.defn(name="InvestigateSingleRepoWorkflow")
class StubSingleRun:
    """A daily child ends at once; a run started on its own (API, CLI) stays open until terminated."""

    @workflow.run
    async def run(self, request: dict) -> dict:
        if workflow.info().parent is None:
            await workflow.wait_condition(lambda: False)
        return {"status": "success", "repo_name": request["repo_name"], "repo_url": request["repo_url"],
                "latest_commit": "a" * 40, "message": "stub"}


@pytest.fixture
async def server():
    env = await WorkflowEnvironment.start_local(data_converter=pydantic_data_converter, dev_server_log_level="error")
    try:
        yield env
    finally:
        await env.shutdown()


def _children(events):
    return sorted(e.start_child_workflow_execution_initiated_event_attributes.workflow_id
                  for e in events
                  if e.event_type == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED)


def _cycle_sleep_started(events):
    return any(e.event_type == EventType.EVENT_TYPE_TIMER_STARTED
               and e.timer_started_event_attributes.start_to_fire_timeout.seconds >= 3600 for e in events)


def _markers(events):
    return {json.loads(e.marker_recorded_event_attributes.details["patch-data"].payloads[0].data)["id"]
            for e in events if e.event_type == EventType.EVENT_TYPE_MARKER_RECORDED}


async def _open_single_run(client, workflow_id, repo_name):
    return await client.start_workflow(
        "InvestigateSingleRepoWorkflow",
        {"repo_name": repo_name, "repo_url": f"https://github.com/o/{repo_name}", "repo_type": "generic"},
        id=workflow_id, task_queue=QUEUE)


async def _wait_visible(client, workflow_ids):
    """The dev server's list follows a start closely, but not in the same instant."""
    for _ in range(100):
        listed = {w.id async for w in client.list_workflows(ia._OPEN_RUNS_QUERY)}
        if set(workflow_ids) <= listed:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{workflow_ids} not listed")


async def _one_cycle(client, record=None):
    """Run the daily parent until its after-cycle sleep; return (status, events, result of the cycle)."""
    async with Worker(client, task_queue=QUEUE, workflows=[InvestigateReposWorkflow, StubSingleRun],
                      activities=ACTIVITIES, workflow_runner=UnsandboxedWorkflowRunner()):
        handle = await client.start_workflow("InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}",
                                             task_queue=QUEUE)
        events = []
        for _ in range(300):
            events = [e async for e in handle.fetch_history_events()]
            if _cycle_sleep_started(events):
                break
            await asyncio.sleep(0.1)
        if record:
            with open(record, "w") as f:
                f.write((await handle.fetch_history()).to_json())
        status = (await handle.describe()).status
        await handle.terminate("test done")
    return status, events


async def test_a_repo_with_an_open_api_run_is_skipped_and_the_others_start(server, table, caplog):
    caplog.set_level(logging.INFO)
    table(["busy", "free"])
    held = await _open_single_run(server.client, "investigate-single-busy-1765000000000", "busy")
    await _wait_visible(server.client, [held.id])

    status, events = await _one_cycle(server.client, os.environ.get("RECORD_CORE21_HISTORY"))
    await held.terminate("test done")

    assert status == WorkflowExecutionStatus.RUNNING
    assert _cycle_sleep_started(events)
    assert _children(events) == ["investigate-single-repo-free"]
    assert SKIP_OPEN_RUN_PATCH in _markers(events)
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in [e.event_type for e in events]
    skipped = [r.getMessage() for r in caplog.records if "a run of this repo is already open" in r.getMessage()]
    assert skipped == ["Chunk 1: ⊘ Skipped busy: a run of this repo is already open "
                       "(investigate-single-busy-1765000000000); the next cycle runs it"]


async def test_another_daily_runs_open_child_is_skipped_not_a_failed_start(server, table):
    """Two daily runs: the second one's child of the same repo has the very same id. On main its start
    raised WorkflowAlreadyStarted in workflow code, which fails the workflow task over and over."""
    table(["dup"])
    held = await _open_single_run(server.client, "investigate-single-repo-dup", "dup")
    await _wait_visible(server.client, [held.id])

    status, events = await _one_cycle(server.client)
    await held.terminate("test done")

    assert status == WorkflowExecutionStatus.RUNNING
    assert _cycle_sleep_started(events) and _children(events) == []
    assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in [e.event_type for e in events]


async def test_only_the_exact_name_of_an_open_run_is_skipped(server, table):
    """A closed run, or an open run of another name (a prefix, other case), does not skip a repo."""
    table(["app", "app-web", "App2"])
    for wid, name in [("investigate-single-app-web-1", "app-we"), ("investigate-single-x-2", "APP"),
                      ("investigate-single-x-3", "app2"), ("investigate-single-x-4", " app")]:
        await _open_single_run(server.client, wid, name)
    closed = await _open_single_run(server.client, "investigate-single-app-5", "app")
    await closed.terminate("closed before the daily")
    await _wait_visible(server.client, ["investigate-single-x-4"])

    status, events = await _one_cycle(server.client)
    for wid in ["investigate-single-app-web-1", "investigate-single-x-2", "investigate-single-x-3",
                "investigate-single-x-4"]:
        await server.client.get_workflow_handle(wid).terminate("test done")

    assert _cycle_sleep_started(events)
    assert _children(events) == ["investigate-single-repo-App2", "investigate-single-repo-app",
                                 "investigate-single-repo-app-web"]


async def test_a_failed_check_starts_the_repos_as_before(table, caplog):
    """The time-skipping server cannot list workflows: the check fails, the cycle runs every repo."""
    caplog.set_level(logging.INFO)
    table(["a", "b"])
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateReposWorkflow, StubSingleRun],
                          activities=ACTIVITIES, workflow_runner=UnsandboxedWorkflowRunner()):
            handle = await env.client.start_workflow("InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}",
                                                     task_queue=QUEUE)
            events = []
            for _ in range(300):
                events = [e async for e in handle.fetch_history_events()]
                if _cycle_sleep_started(events):
                    break
                await asyncio.sleep(0.1)
            await handle.terminate("test done")

    assert _cycle_sleep_started(events)
    assert _children(events) == ["investigate-single-repo-a", "investigate-single-repo-b"]
    assert "Open-run check: could not list the open runs: RPCError" in caplog.text


async def test_a_check_past_its_budget_starts_the_repos_as_before(server, table, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    table(["slow"])
    held = await _open_single_run(server.client, "investigate-single-slow-1", "slow")
    await _wait_visible(server.client, [held.id])
    monkeypatch.setattr(ia, "OPEN_RUNS_BUDGET_SECONDS", 0)

    status, events = await _one_cycle(server.client)
    await held.terminate("test done")

    assert _children(events) == ["investigate-single-repo-slow"]
    assert "Open-run check: listing the open runs took longer than 0 s" in caplog.text


async def test_a_worker_without_the_check_starts_the_repos_as_before(table, caplog):
    """A worker of an older image takes the check and fails it (not registered): the chunk starts."""
    caplog.set_level(logging.INFO)
    table(["a"])
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateReposWorkflow, StubSingleRun],
                          activities=[update_repos_list, read_repos_config],
                          workflow_runner=UnsandboxedWorkflowRunner()):
            handle = await env.client.start_workflow("InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}",
                                                     task_queue=QUEUE)
            events = []
            for _ in range(300):
                events = [e async for e in handle.fetch_history_events()]
                if _cycle_sleep_started(events):
                    break
                await asyncio.sleep(0.1)
            await handle.terminate("test done")

    assert _cycle_sleep_started(events) and _children(events) == ["investigate-single-repo-a"]
    assert "Open-run check failed (ApplicationError); this chunk's repos start as before" in caplog.text


PW = "hunter2-FAKE-pw"  # fake


class _FailingList:
    """A client whose list fails with a text that quotes a run's input (a URL with a password)."""

    def list_workflows(self, query, page_size=None):
        raise RuntimeError(f"bad run input https://u:{PW}@git.corp/o/r")


async def test_a_list_error_is_logged_by_type_only(caplog):
    from temporalio.testing import ActivityEnvironment
    caplog.set_level(logging.DEBUG)

    found = await ActivityEnvironment(client=_FailingList()).run(list_open_single_runs, ["r"])

    assert found == {"warning": "could not list the open runs: RuntimeError", "runs": {}}
    assert PW not in caplog.text and "git.corp" not in caplog.text


async def test_a_same_id_child_the_check_missed_is_skipped_not_a_failed_daily(server, table, monkeypatch, caplog):
    """The check can miss an open run (list lag, overrun, error). Another daily run's child has this
    run's child id: its start fails, and before this change that failure ended the daily for good."""
    caplog.set_level(logging.INFO)
    table(["dup", "other"])
    held = await _open_single_run(server.client, "investigate-single-repo-dup", "dup")
    monkeypatch.setattr(ia, "OPEN_RUNS_BUDGET_SECONDS", 0)  # the check finds nothing

    status, events = await _one_cycle(server.client)
    await held.terminate("test done")

    assert status == WorkflowExecutionStatus.RUNNING
    assert _cycle_sleep_started(events)
    assert EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_FAILED in [e.event_type for e in events]
    assert "Chunk 1: ⊘ Skipped dup: a run of this repo is already open (investigate-single-repo-dup)" in caplog.text
    assert "investigate-single-repo-other" in _children(events)


async def test_a_name_with_outer_spaces_is_matched_as_the_run_writes_it(server, table, caplog):
    caplog.set_level(logging.INFO)
    """The request model strips the name; the docs key and a run's repo_name are the stripped name."""
    table([" sp ", "free"])
    held = await _open_single_run(server.client, "investigate-single-sp-1", "sp")
    await _wait_visible(server.client, [held.id])

    status, events = await _one_cycle(server.client)
    await held.terminate("test done")

    assert _cycle_sleep_started(events)
    assert _children(events) == ["investigate-single-repo-free"]
    assert "Left out of the daily list" not in caplog.text  # the row passed the rule


async def test_the_check_is_bounded_while_it_waits_for_a_worker(monkeypatch):
    """start-to-close starts only when a worker takes the check: with every activity slot busy the
    cycle would wait without end. schedule-to-close bounds the whole wait."""
    from datetime import timedelta
    from workflows import investigate_repos_workflow as wf
    asked = {}

    async def execute_activity(fn, **kwargs):
        asked.update(kwargs)
        return {"runs": {}}
    monkeypatch.setattr(wf.workflow, "patched", lambda patch_id: True)
    monkeypatch.setattr(wf.workflow, "execute_activity", execute_activity)

    assert await InvestigateReposWorkflow()._open_runs(["a"]) == {}
    assert asked["schedule_to_close_timeout"] <= timedelta(seconds=60)
    assert asked["retry_policy"].maximum_attempts == 1


class _Event:
    """A start event whose input is the JSON request {"repo_name": name}."""

    def __init__(self, name):
        from temporalio.api.common.v1 import Payload
        from temporalio.api.history.v1 import HistoryEvent
        self.event = HistoryEvent()
        self.event.workflow_execution_started_event_attributes.input.payloads.append(
            Payload(metadata={"encoding": b"json/plain"}, data=json.dumps({"repo_name": name}).encode()))


class _FakeClient:
    """Lists the given (workflow id, repo_name) runs; records the page size of each history read."""

    def __init__(self, runs):
        self.runs, self.page_sizes = runs, []

    async def _list(self):
        from types import SimpleNamespace
        for wid, _ in self.runs:
            yield SimpleNamespace(id=wid, run_id="r")

    def list_workflows(self, query, page_size=None):
        return self._list()

    def get_workflow_handle(self, wid, run_id=None):
        name = dict(self.runs)[wid]
        client = self

        class Handle:
            async def fetch_history_events(self, page_size=None):
                client.page_sizes.append(page_size)
                yield _Event(name).event
        return Handle()


async def test_another_runs_id_is_returned_without_its_userinfo():
    from temporalio.testing import ActivityEnvironment
    client = _FakeClient([(f"investigate-single-https://u:{PW}@git.corp/o/r-1", "r")])

    found = await ActivityEnvironment(client=client).run(list_open_single_runs, ["r"])

    assert found == {"runs": {"r": "investigate-single-https://***@git.corp/o/r-1"}}
    assert client.page_sizes == [1]  # the start event only, not a page of up to 1000 events


async def test_the_check_reads_at_most_the_capped_number_of_runs(monkeypatch, caplog):
    from temporalio.testing import ActivityEnvironment
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(ia, "OPEN_RUNS_MAX", 2)
    client = _FakeClient([("w1", "a"), ("w2", "b"), ("w3", "c")])

    found = await ActivityEnvironment(client=client).run(list_open_single_runs, ["a", "c"])

    assert found == {"warning": "more than 2 open runs; only the first 2 were checked", "runs": {"a": "w1"}}
    assert len(client.page_sizes) == 2


async def test_the_skip_line_scrubs_an_id_the_check_returns(table, caplog):
    """The workflow scrubs the id itself too: an older or foreign check may return it raw."""
    from temporalio import activity
    caplog.set_level(logging.DEBUG)
    table(["r"])

    @activity.defn(name="list_open_single_runs")
    async def raw_check(names: list) -> dict:
        return {"runs": {"r": f"investigate-single-https://u:{PW}@git.corp/o/r-1"}}

    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateReposWorkflow, StubSingleRun],
                          activities=[update_repos_list, read_repos_config, raw_check],
                          workflow_runner=UnsandboxedWorkflowRunner()):
            handle = await env.client.start_workflow("InvestigateReposWorkflow", {}, id=f"daily-{uuid.uuid4()}",
                                                     task_queue=QUEUE)
            events = []
            for _ in range(300):
                events = [e async for e in handle.fetch_history_events()]
                if _cycle_sleep_started(events):
                    break
                await asyncio.sleep(0.1)
            await handle.terminate("test done")

    assert _children(events) == []
    skipped = [r.getMessage() for r in caplog.records if "Skipped r:" in r.getMessage()]
    assert skipped == ["Chunk 1: ⊘ Skipped r: a run of this repo is already open "
                       "(investigate-single-https://***@git.corp/o/r-1); the next cycle runs it"]
    assert PW not in " ".join(r.getMessage() for r in caplog.records if r.name.startswith("workflows"))
