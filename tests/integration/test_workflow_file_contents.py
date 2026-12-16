"""Each analysis step's prompt holds real file text from the clone (CORE-10).

Before CORE-10 the model got only the file tree, and the documents said so
("only the file tree, not file contents"). This runs the real
InvestigateSingleRepoWorkflow on Temporal's time-skipping test server against a
small fixture repo. The prompt, structure, save-context and Claude activities
are the real ones, with local file storage and a stubbed Anthropic client that
records each prompt it is sent. Clone, hub, metadata and cleanup are stubs.
"""

import asyncio
import logging
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio import activity  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from activities.investigate_activities import (  # noqa: E402
    analyze_repository_structure_activity, analyze_with_claude_context, get_prompts_config_activity,
    read_dependencies_activity, read_prompt_file_activity, save_prompt_context_activity,
)
from models.activities import (  # noqa: E402
    CacheCheckInput, CacheCheckOutput, SaveMetadataInput, SaveMetadataOutput,
)
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402

QUEUE = "investigate-task-queue"
ROUTE_TEXT = "router.get('/orders/:id', loadOrderWithCustomer)"
MODEL_TEXT = "class OrderLedgerEntry"
SECRET_TEXT = "sk-fixture-must-not-leak"
OUTSIDE_TEXT = "outside-the-clone-must-not-leak"

APIS_PROMPT_LINE = (Path(__file__).resolve().parents[2] / "prompts" / "shared" / "apis.md").read_text().splitlines()[1]

sent_prompts = []
fixture = {}


class FakeMessages:
    def create(self, **kwargs):
        sent_prompts.append(kwargs["messages"][0]["content"])
        block = type("Block", (), {"type": "text", "text": "stub analysis"})()
        return type("Response", (), {"content": [block], "stop_reason": "end_turn"})()


class FakeAnthropic:
    def __init__(self, *args, **kwargs):
        self.messages = FakeMessages()


@activity.defn(name="check_dynamodb_health")
async def health() -> dict:
    return {"status": "healthy", "message": "stub"}


@activity.defn(name="clone_repository_activity")
async def clone(repo_url: str, repo_name: str) -> dict:
    return {"repo_path": fixture["repo"], "temp_dir": fixture["repo"], "status": "success"}


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_check(params: CacheCheckInput) -> CacheCheckOutput:
    return CacheCheckOutput(needs_investigation=True, reason="stub: new repo",
                            latest_commit="abc1234def5678", branch_name="main")


@activity.defn(name="cache_dependencies_activity")
async def cache_deps(repo_name: str, deps: dict) -> dict:
    return {"status": "success", "deps_reference_key": "deps_stub"}


@activity.defn(name="retrieve_all_results_activity")
async def retrieve(manager: dict) -> dict:
    return {"status": "success", "results": {name: f"content of {name}" for name in manager["step_results"]}}


@activity.defn(name="write_analysis_result_activity")
async def write(temp_dir: str, repo_path: str, final_analysis: str) -> dict:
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


ACTIVITIES = [health, clone, cache_check, cache_deps, retrieve, write, hub, metadata, cleanup,
              get_prompts_config_activity, read_prompt_file_activity, analyze_repository_structure_activity,
              read_dependencies_activity, save_prompt_context_activity, analyze_with_claude_context]


@pytest.fixture
def fixture_repo(tmp_path, monkeypatch):
    import anthropic
    outside = tmp_path / "outside.js"
    outside.write_text(f"const leak = '{OUTSIDE_TEXT}'\n")
    repo = tmp_path / "demo"
    (repo / "src" / "routes").mkdir(parents=True)
    (repo / "src" / "models").mkdir()
    (repo / "package.json").write_text('{"name": "demo", "dependencies": {"express": "^5.1.0"}}\n')
    (repo / "src" / "index.js").write_text("const app = require('express')()\nrequire('./routes/orders')(app)\n")
    (repo / "src" / "routes" / "orders.js").write_text(f"module.exports = router => {{\n  {ROUTE_TEXT}\n}}\n")
    (repo / "src" / "models" / "ledger.js").write_text(f"{MODEL_TEXT} {{ constructor(id) {{ this.id = id }} }}\n")
    (repo / ".env").write_text(f"STRIPE_KEY={SECRET_TEXT}\n")
    os.symlink(outside, repo / "src" / "linked.js")
    fixture["repo"] = str(repo)

    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    for name in ("CLAUDE_PROVIDER", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_BASE_URL", "PROMPT_FILES_MAX_CHARS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)
    from investigator.core.config import Config
    monkeypatch.setattr(Config, "CLAUDE_MODEL", "claude-haiku-5-5")  # not this host's ANTHROPIC_MODEL
    sent_prompts.clear()
    return repo


@activity.defn(name="save_prompt_context_activity")
async def save_prompt_context_before_core10(context_dict: dict, prompt_content: str, repo_structure: str,
                                            deps_formatted_content: str = None) -> dict:
    """An older worker's activity: main 053084f's signature and storage calls, four parameters."""
    from utils.prompt_context import create_prompt_context_from_dict
    context = create_prompt_context_from_dict(context_dict)
    prompt_content = prompt_content.replace('{repo_deps}', deps_formatted_content or 'No dependency files found!')
    context.save_prompt_data(prompt_content, repo_structure)
    return {"status": "success", "context": context.to_dict()}


async def _run(activities=None):
    env = await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)
    async with env:
        activities = activities or ACTIVITIES
        async with Worker(env.client, task_queue=QUEUE, workflows=[InvestigateSingleRepoWorkflow],
                          activities=activities), \
                Worker(env.client, task_queue=f"{QUEUE}-clone", activities=activities):  # CORE-12 clone queue
            handle = await env.client.start_workflow(
                InvestigateSingleRepoWorkflow.run,
                {"repo_name": "demo", "repo_url": "https://github.com/example/demo", "force": True},
                id=f"core10-{uuid.uuid4()}", task_queue=QUEUE)
            result = await asyncio.wait_for(handle.result(), timeout=120)
            history = await handle.fetch_history()
    return result, history


async def test_every_step_prompt_holds_real_file_text(fixture_repo):
    result, history = await _run()

    assert result.status == "success"
    assert len(sent_prompts) == 17
    for prompt in sent_prompts:
        assert "### File Contents" in prompt
        assert '"express": "^5.1.0"' in prompt  # the manifest goes to every step
        assert SECRET_TEXT not in prompt
        assert OUTSIDE_TEXT not in prompt
    apis = [p for p in sent_prompts if APIS_PROMPT_LINE in p]
    assert len(apis) == 1
    # Manifest first, then the file that matches the APIs section, then the entry file
    files = [line for line in apis[0].splitlines() if line.startswith("#### File: ")]
    assert files[:3] == ["#### File: package.json", "#### File: src/routes/orders.js", "#### File: src/index.js"]
    assert f"#### File: src/routes/orders.js\n```\nmodule.exports = router => {{\n  {ROUTE_TEXT}\n}}\n```" in apis[0]
    assert all(MODEL_TEXT in p for p in sent_prompts)  # a tiny repo fits the budget whole


async def test_file_text_stays_out_of_workflow_history(fixture_repo):
    _, history = await _run()

    assert any(ROUTE_TEXT in p for p in sent_prompts)  # the model got it ...
    text = history.to_json()
    assert ROUTE_TEXT not in text and MODEL_TEXT not in text
    await Replayer(workflows=[InvestigateSingleRepoWorkflow],
                   data_converter=pydantic_data_converter).replay_workflow(history)


async def test_budget_zero_sends_the_tree_only(fixture_repo, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("PROMPT_FILES_MAX_CHARS", "0")

    result, _ = await _run()

    assert result.status == "success"
    assert sent_prompts and all("### File Contents" not in p and ROUTE_TEXT not in p for p in sent_prompts)
    assert any("No file contents added (PROMPT_FILES_MAX_CHARS=0" in r.getMessage() for r in caplog.records)


async def test_new_workflow_runs_on_an_older_workers_activity(fixture_repo):
    """Rolling deploy or rollback: new workflow code, old 4-parameter save activity. No TypeError."""
    old = [a for a in ACTIVITIES if a is not save_prompt_context_activity] + [save_prompt_context_before_core10]

    result, history = await _run(old)

    assert result.status == "success"
    assert len(sent_prompts) == 17
    assert all("### File Contents" not in p for p in sent_prompts)  # the old activity sends the tree only
    await Replayer(workflows=[InvestigateSingleRepoWorkflow],
                   data_converter=pydantic_data_converter).replay_workflow(history)
