"""A bad override fails InvestigateReposWorkflow once instead of hanging (CORE-3, M1).

A plain ValueError in workflow code fails only the workflow task, which
Temporal retries without end, so the run stayed RUNNING. The workflow now
raises a non-retryable ApplicationError.

Runs the real workflow, in the real sandbox, on Temporal's local
time-skipping test server (downloaded by temporalio on first use).
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.client import WorkflowFailureError  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from models import InvestigateReposRequest  # noqa: E402
from workflows.investigate_repos_workflow import InvestigateReposWorkflow  # noqa: E402


@pytest.mark.parametrize("field,value", [
    ("claude_model", "us.anthropic.claude-sonnet-4-20250514-v1:0"),  # retired, offered by reposwarm-ui
    ("claude_model", "us.anthropic.claude-garbage"),
    ("max_tokens", 50000),
])
async def test_bad_override_fails_the_workflow(field, value):
    async with await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter) as env:
        async with Worker(env.client, task_queue="core-3-test", workflows=[InvestigateReposWorkflow]):
            with pytest.raises(WorkflowFailureError) as err:
                await asyncio.wait_for(env.client.execute_workflow(
                    InvestigateReposWorkflow.run,
                    InvestigateReposRequest(**{field: value}),
                    id=f"core-3-{field}-{value}", task_queue="core-3-test",
                ), timeout=60)

    cause = err.value.cause
    assert isinstance(cause, ApplicationError)
    assert cause.non_retryable
    assert f"Invalid {field} in request" in cause.message
