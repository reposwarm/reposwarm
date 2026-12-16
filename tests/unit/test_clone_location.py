"""Each step that reads the clone stops at once when the clone is not on this worker (CORE-12)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from temporalio.exceptions import ApplicationError  # noqa: E402

from activities import clone_location  # noqa: E402
from activities import investigate_activities as ia  # noqa: E402
from activities.investigation_cache_activities import check_if_repo_needs_investigation  # noqa: E402
from models.activities import CacheCheckInput  # noqa: E402

GONE = "/nonexistent/clone/demo_1234abcd"


def calls(path):
    return {
        "cache_check": lambda: check_if_repo_needs_investigation(
            CacheCheckInput(repo_name="demo", repo_url="https://github.com/o/demo", repo_path=path)),
        "structure": lambda: ia.analyze_repository_structure_activity(path),
        "deps": lambda: ia.read_dependencies_activity(path),
        "save_context": lambda: ia.save_prompt_context_activity(
            {"repo_name": "demo", "step_name": "APIs", "prompt_version": "1", "repo_path": path}, "p", "tree"),
        "write": lambda: ia.write_analysis_result_activity(path, path, "# demo"),
    }


@pytest.mark.parametrize("step", sorted(calls(GONE)))
async def test_step_without_the_clone_fails_without_retry(step):
    with pytest.raises(ApplicationError) as error:
        await calls(GONE)[step]()

    assert error.value.type == clone_location.REPO_MISSING
    assert error.value.non_retryable
    assert GONE in error.value.message


@pytest.mark.parametrize("path", [None, ""])
def test_no_path_is_no_clone(path):
    with pytest.raises(ApplicationError):
        clone_location.require_clone(path)


def test_a_clone_on_this_disk_passes(tmp_path):
    clone_location.require_clone(str(tmp_path))


async def test_save_context_without_a_path_still_sends_the_tree(monkeypatch):
    """A run scheduled before CORE-10 passes no repo_path: tree only, not an error."""
    saved = {}

    class Context:
        def save_prompt_data(self, prompt, structure):
            saved["structure"] = structure

        def to_dict(self):
            return {"repo_name": "demo"}

    import utils.prompt_context
    monkeypatch.setattr(utils.prompt_context, "create_prompt_context_from_dict", lambda d: Context())

    result = await ia.save_prompt_context_activity({"repo_name": "demo", "step_name": "APIs"}, "p", "tree")

    assert result["status"] == "success" and saved["structure"] == "tree"


async def test_clone_reports_this_workers_queue(monkeypatch, tmp_path):
    from investigator.core import git_manager
    monkeypatch.setattr(git_manager.GitRepositoryManager, "clone_or_update", lambda self, url, target: target)
    monkeypatch.setattr(clone_location, "WORKER_TASK_QUEUE", "investigate-task-queue-worker-abc")

    result = await ia.clone_repository_activity("https://github.com/o/demo", "demo")

    assert result["worker_task_queue"] == "investigate-task-queue-worker-abc"
    monkeypatch.setattr(clone_location, "WORKER_TASK_QUEUE", None)
    assert "worker_task_queue" not in await ia.clone_repository_activity("https://github.com/o/demo", "demo")
