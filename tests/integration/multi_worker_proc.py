"""One worker process for test_workflow_multi_worker.py (CORE-12). Not a test.

    python multi_worker_proc.py <src dir> <server address> <work dir> <name>

Runs the worker code found in <src dir> (this branch, or a copy of an older
commit) against a Temporal server, the way investigate_worker does: the real
workflows and the real clone, structure, dependency, prompt, save-context and
Claude activities. Stubs: the model (records each prompt), DynamoDB (health,
cache rows and metadata), the hub, and the repo list for the daily workflow.

Each process stands for one container. A container has its own disk, so a
clone made by one worker is not on another's. All processes here share one
host disk, so the clone-reading activities see a path from another process's
clone root as a path on this process's own disk, where it does not exist (the
same name under this process's root). The real activity code then runs on
that path. Everything a process does is appended as JSON lines to
<work dir>/events.jsonl.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid

SRC, ADDRESS, WORK, NAME = sys.argv[1:5]
sys.path.insert(0, SRC)
os.chdir(SRC)
ROOT = os.path.join(SRC, "temp")  # where this process's clones go (clone_repository_activity)
QUEUE = "investigate-task-queue"
HOLD = os.path.join(WORK, "hold")  # while this file exists, each model call waits for its go-<token> file
FIXTURE = os.environ["MW_FIXTURE_REPO"]


def event(kind, **fields):
    try:
        from temporalio import activity as _activity
        fields.setdefault("wf", _activity.info().workflow_id)
    except RuntimeError:  # not in an activity
        pass
    with open(os.path.join(WORK, "events.jsonl"), "a") as f:
        f.write(json.dumps({"worker": NAME, "pid": os.getpid(), "kind": kind, "t": time.time(), **fields}) + "\n")


def on_this_disk(path):
    if not path or os.path.realpath(path).startswith(os.path.realpath(ROOT) + os.sep):
        return path
    return os.path.join(ROOT, os.path.basename(path))


# --- the model ---------------------------------------------------------------
import anthropic  # noqa: E402


class FakeMessages:
    def create(self, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        token = uuid.uuid4().hex if os.path.exists(HOLD) else None
        event("model_call", token=token, has_files="### File Contents" in prompt,
              has_marker=os.environ["MW_MARKER"] in prompt, newer=re.findall(r"pushed-after-the-first-clone-[0-9a-f]+", prompt))
        while token and not os.path.exists(os.path.join(WORK, f"go-{token}")):
            time.sleep(0.05)
        block = type("Block", (), {"type": "text", "text": "stub analysis"})()
        return type("Response", (), {"content": [block], "stop_reason": "end_turn"})()


class FakeAnthropic:
    def __init__(self, *args, **kwargs):
        self.messages = FakeMessages()


anthropic.Anthropic = FakeAnthropic

# --- the clone: a local fixture repo instead of the network ------------------
from investigator.core import git_manager  # noqa: E402


def clone_or_update(self, repo_location, target_dir):
    subprocess.run(["git", "clone", "-q", FIXTURE, target_dir], check=True)
    return target_dir


git_manager.GitRepositoryManager.clone_or_update = clone_or_update

import utils.dynamodb_client  # noqa: E402


def no_dynamodb():
    raise RuntimeError("stub: no DynamoDB in this test")


utils.dynamodb_client.get_dynamodb_client = no_dynamodb  # the cache check then reads the commit only

from temporalio import activity  # noqa: E402
from temporalio.client import Client  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

import investigate_worker  # noqa: E402
from activities import investigate_activities as ia  # noqa: E402
from activities import investigation_cache_activities as ca  # noqa: E402
from models.activities import CacheCheckInput, CacheCheckOutput, SaveMetadataInput, SaveMetadataOutput  # noqa: E402
from workflows.investigate_repos_workflow import InvestigateReposWorkflow  # noqa: E402
from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow  # noqa: E402


def step(name, path):
    event("step", activity=name, path=path, found=bool(path) and os.path.isdir(path))


@activity.defn(name="clone_repository_activity")
async def clone(repo_url: str, repo_name: str, commit: str = None) -> dict:
    # main's activity takes two arguments; this code's takes the commit too
    result = await (ia.clone_repository_activity(repo_url, repo_name, commit) if commit
                    else ia.clone_repository_activity(repo_url, repo_name))
    head = subprocess.run(["git", "-C", result["repo_path"], "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    event("clone", path=result["repo_path"], queue=result.get("worker_task_queue"),
          task_queue=activity.info().task_queue, commit=commit, head=head)
    return result


@activity.defn(name="check_if_repo_needs_investigation")
async def cache_check(params: CacheCheckInput) -> CacheCheckOutput:
    params = params.model_copy(update={"repo_path": on_this_disk(params.repo_path)})
    step("cache_check", params.repo_path)
    result = await ca.check_if_repo_needs_investigation(params)
    if os.environ.get("MW_REPO_CACHED"):  # a saved run with this commit: the repo-level cache hit
        result = result.model_copy(update={"needs_investigation": False, "reason": "stub: cached"})
    return result


@activity.defn(name="analyze_repository_structure_activity")
async def structure(repo_path: str) -> dict:
    step("structure", on_this_disk(repo_path))
    return await ia.analyze_repository_structure_activity(on_this_disk(repo_path))


@activity.defn(name="read_dependencies_activity")
async def deps(repo_path: str) -> dict:
    step("deps", on_this_disk(repo_path))
    return await ia.read_dependencies_activity(on_this_disk(repo_path))


@activity.defn(name="save_prompt_context_activity")
async def save_context(context_dict: dict, prompt_content: str, repo_structure: str,
                       deps_formatted_content: str = None) -> dict:
    if "repo_path" in context_dict:
        context_dict = {**context_dict, "repo_path": on_this_disk(context_dict["repo_path"])}
    step("save_context", context_dict.get("repo_path"))
    return await ia.save_prompt_context_activity(context_dict, prompt_content, repo_structure, deps_formatted_content)


@activity.defn(name="write_analysis_result_activity")
async def write(temp_dir: str, repo_path: str, final_analysis: str) -> dict:
    step("write", on_this_disk(repo_path))
    return await ia.write_analysis_result_activity(on_this_disk(temp_dir), on_this_disk(repo_path), final_analysis)


@activity.defn(name="cleanup_repository_activity")
async def cleanup(repo_path: str, temp_dir: str = None) -> dict:
    step("cleanup", on_this_disk(repo_path))
    return await ia.cleanup_repository_activity(on_this_disk(repo_path), on_this_disk(temp_dir))


@activity.defn(name="check_dynamodb_health")
async def health() -> dict:
    return {"status": "healthy", "message": "stub"}


@activity.defn(name="save_to_arch_hub")
async def hub(files: list) -> dict:
    event("hub")
    return {"status": "skipped", "message": "stub"}


@activity.defn(name="save_investigation_metadata")
async def metadata(params: SaveMetadataInput) -> SaveMetadataOutput:
    return SaveMetadataOutput(status="success", message="stub", timestamp=1.0)


@activity.defn(name="update_repos_list")
async def update_repos() -> dict:
    return {"status": "success", "message": "stub"}


@activity.defn(name="read_repos_config")
async def read_repos() -> dict:
    return json.loads(os.environ["MW_REPOS_JSON"])


REPO_STEPS = [cache_check, structure, deps, save_context, write, cleanup]
ACTIVITIES = REPO_STEPS + [
    clone, health, hub, metadata, update_repos, read_repos,
    ia.get_prompts_config_activity, ia.read_prompt_file_activity, ia.analyze_with_claude_context,
    ia.retrieve_all_results_activity, ia.cache_dependencies_activity,
] + ([ia.list_open_single_runs] if hasattr(ia, "list_open_single_runs") else [])  # an older commit has none


async def main():
    client = await Client.connect(ADDRESS, data_converter=pydantic_data_converter, identity=NAME)
    if hasattr(investigate_worker, "build_workers"):
        investigate_worker.clone_repository_activity = clone  # the clone-queue worker runs the stub too
        workers = investigate_worker.build_workers(client, QUEUE, ACTIVITIES, REPO_STEPS)
    else:  # an older commit: one worker on the shared queue, as its investigate_worker did
        workers = [Worker(client, task_queue=QUEUE,
                          workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow], activities=ACTIVITIES)]
    event("started", queues=[w.task_queue for w in workers])
    # SIGTERM: a deploy stopping this container (SIGKILL is the crash case).
    import signal
    stop = asyncio.Event()
    if hasattr(investigate_worker, "run_until_stopped"):  # the worker's own stop path (CORE-15)
        investigate_worker.install_stop_signals(stop)
        code = await investigate_worker.run_until_stopped(workers, stop, investigate_worker.shutdown_grace_seconds())
        event("stopped", code=code)
        investigate_worker.exit_now(code)
    # An older commit had no stop path: shut down cleanly here.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    runs = [asyncio.ensure_future(w.run()) for w in workers]
    await stop.wait()
    await asyncio.gather(*(w.shutdown() for w in workers))
    await asyncio.gather(*runs, return_exceptions=True)
    event("stopped")


asyncio.run(main())
