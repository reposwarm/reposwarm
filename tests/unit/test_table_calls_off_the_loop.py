"""Table calls of the activities run in table threads, not on the worker's event loop (AUD-CORE-19).

The table is moto's, made slow by a wait before each request is sent: that blocks the calling
thread the way a slow network does. No request leaves the machine.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from temporalio import activity
from temporalio.testing import ActivityEnvironment

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from activities import investigate_activities  # noqa: E402
from activities.dynamodb_health_check_activity import check_dynamodb_health, cleanup_old_health_checks  # noqa: E402
from activities.investigation_cache_activities import save_investigation_metadata  # noqa: E402
from models.activities import SaveMetadataInput  # noqa: E402
from activities.investigate_activities import (  # noqa: E402
    analyze_with_claude_context, cache_dependencies_activity, retrieve_all_results_activity, save_prompt_context_activity)
from investigator.core.claude_analyzer import ClaudeAnalyzer  # noqa: E402
from models import AnalyzeWithClaudeInput  # noqa: E402
from utils import dynamodb_client  # noqa: E402
from activities.investigation_cache_activities import check_if_repo_needs_investigation  # noqa: E402
from models.activities import CacheCheckInput  # noqa: E402

TABLE_THREADS = 8
HANG = 2  # seconds a hung request lasts at most, so a failing test ends


def investigation(commit):
    return SaveMetadataInput(repo_name="r", repo_url="https://github.com/o/r", latest_commit=commit, branch_name="main")


PROMPT_CONTEXT = {"repo_name": "r", "step_name": "hl_overview"}
COMMIT = "a" * 40
MODEL_STEP = AnalyzeWithClaudeInput(latest_commit=COMMIT, context_dict={
    **PROMPT_CONTEXT, "data_reference_key": "prompt-key", "context_reference_keys": ["r_earlier_step"]})
ACTIVITIES = {
    "analyze_with_claude_context": (analyze_with_claude_context, MODEL_STEP),
    "cache_dependencies_activity": (cache_dependencies_activity, "r", {"d": "x"}),
    "check_if_repo_needs_investigation": (check_if_repo_needs_investigation, CacheCheckInput(
        repo_name="r", repo_url="https://github.com/o/r", repo_path="clone", prompt_versions={"a": "1"})),
    "cleanup_old_health_checks": (cleanup_old_health_checks,),
    "check_dynamodb_health": (check_dynamodb_health,),
    "retrieve_all_results_activity": (retrieve_all_results_activity, {"repo_name": "r", "step_results": {"a": "k"}}),
    "save_investigation_metadata": (save_investigation_metadata, investigation("a" * 40)),
    "save_prompt_context_activity": (save_prompt_context_activity, PROMPT_CONTEXT, "prompt", "tree"),
}
each_activity = pytest.mark.parametrize("name", ACTIVITIES)


@pytest.fixture
def table(monkeypatch):
    for name in ("DYNAMODB_ENDPOINT", "DYNAMODB_TABLE", "AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DYNAMODB_TABLE_NAME", "t")
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    for name in ("SKIP_DYNAMODB_CHECK", "LOCAL_TESTING"):  # the health check then uses the table
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI", "x")
    monkeypatch.setenv("AWS_EXECUTION_ENV", "x")
    monkeypatch.setenv("TEMPORAL_SERVER_URL", "temporal.example:7233")
    monkeypatch.setattr(dynamodb_client, "_dynamodb_client", None)
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "repository_name", "KeyType": "HASH"},
                       {"AttributeName": "analysis_timestamp", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "repository_name", "AttributeType": "S"},
                                  {"AttributeName": "analysis_timestamp", "AttributeType": "N"}])
        yield dynamodb_client.get_dynamodb_client()


@pytest.fixture(autouse=True)
def model(monkeypatch):
    """The model's answers, in order; the last one again and again. No model is called."""
    answers = ["answer"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "FAKE")
    monkeypatch.setattr(ClaudeAnalyzer, "__init__", lambda *args: None)
    monkeypatch.setattr(ClaudeAnalyzer, "analyze_with_context",
                        lambda *args, **kwargs: answers.pop(0) if len(answers) > 1 else answers[0])
    return answers


def before_each_request(client, wait, operation=""):
    def handler(**kwargs):
        wait()  # its value is not returned: botocore would take it as the response

    client.dynamodb.meta.client.meta.events.register_first(f"before-send.dynamodb{operation}", handler)


@pytest.fixture(autouse=True)
def clone(tmp_path, monkeypatch):
    """The current folder holds a git repo with one commit, named clone. Returns the commit."""
    monkeypatch.chdir(tmp_path)
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main", "clone"], check=True)
    subprocess.run([*git, "-C", "clone", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return subprocess.check_output(["git", "-C", "clone", "rev-parse", "HEAD"], text=True).strip()


def run(name):
    function, *args = ACTIVITIES[name]
    return ActivityEnvironment().run(function, *args)


async def longest_block(work):
    """How long the event loop stood still while work ran, in seconds."""
    longest, last = 0.0, time.monotonic()
    task = asyncio.ensure_future(work)
    while not task.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        longest, last = max(longest, now - last), now
    await task
    return longest


@each_activity
async def test_the_loop_goes_on_while_the_table_is_slow(table, name):
    table.save_temporary_analysis_data("prompt-key", "prompt", "tree")
    before_each_request(table, lambda: time.sleep(1))
    assert await longest_block(run(name)) < 0.5


async def test_the_repo_check_answers_from_the_table_and_the_clone(table, clone):
    table.save_investigation_metadata("r", "https://github.com/o/r", clone, "main")
    check = await run("check_if_repo_needs_investigation")
    assert (check.needs_investigation, check.latest_commit, check.branch_name) == (False, clone, "main")


async def test_the_repo_check_still_names_the_commit_when_the_table_fails(table, clone, monkeypatch):
    """The run needs the commit to go on."""
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: 1 / 0)
    check = await run("check_if_repo_needs_investigation")
    assert (check.needs_investigation, check.latest_commit, check.branch_name) == (True, clone, "main")
    assert check.reason == "Unable to check previous investigations (storage error: division by zero)"


async def test_two_first_calls_make_one_client(table, monkeypatch):
    made = []

    class SlowClient:
        def __init__(self):
            made.append(self)
            time.sleep(0.2)

    monkeypatch.setattr(dynamodb_client, "_dynamodb_client", None)
    monkeypatch.setattr(dynamodb_client, "DynamoDBClient", SlowClient)
    first, second = await asyncio.gather(asyncio.to_thread(dynamodb_client.get_dynamodb_client),
                                         asyncio.to_thread(dynamodb_client.get_dynamodb_client))
    assert first is second and made == [first]


async def test_many_saves_at_once_keep_their_own_data(table):
    before_each_request(table, lambda: time.sleep(0.02))
    saved = await asyncio.gather(*[
        ActivityEnvironment().run(cache_dependencies_activity, f"repo-{n}", {"n": n}) for n in range(40)])
    assert [table.get_analysis_result(s["deps_reference_key"]) for s in saved] == [f'{{"n": {n}}}' for n in range(40)]


async def test_many_prompts_saved_at_once_keep_their_own_text(table):
    before_each_request(table, lambda: time.sleep(0.02))
    saved = await asyncio.gather(*[
        ActivityEnvironment().run(save_prompt_context_activity, PROMPT_CONTEXT, f"prompt {n}", "tree") for n in range(40)])
    assert [table.get_temporary_analysis_data(s["context"]["data_reference_key"])["prompt_content"] for s in saved] == \
        [f"prompt {n}" for n in range(40)]


async def test_a_table_thread_knows_its_activity():
    """activity.logger reads this too."""
    async def activity_id_in_the_thread():
        return await dynamodb_client.in_table_thread(lambda: activity.info().activity_id)

    assert await ActivityEnvironment().run(activity_id_in_the_thread) == ActivityEnvironment().info.activity_id


@pytest.fixture
def hung(table):
    """The requests that hang now."""
    answer, requests = threading.Event(), []
    before_each_request(table, lambda: requests.append(1) or answer.wait(HANG))
    yield requests
    answer.set()


async def test_hung_table_threads_do_not_stop_the_loop_or_a_cancel(hung):
    saves = [asyncio.ensure_future(run("cache_dependencies_activity")) for _ in range(TABLE_THREADS + 2)]
    assert await longest_block(asyncio.sleep(0.5)) < 0.5
    assert len(hung) == TABLE_THREADS
    for save in saves:
        save.cancel()
    done, waiting = await asyncio.wait(saves, timeout=1)
    assert not waiting and all(save.cancelled() for save in done)


async def attempt_that_times_out(function, *args):
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(ActivityEnvironment().run(function, *args), 0.3)


@pytest.fixture
def first_request_hangs(table):
    """The first request hangs until .set()."""
    answer, first = threading.Event(), [True]
    before_each_request(table, lambda: first and first.pop() and answer.wait(HANG))
    yield answer
    answer.set()


async def rows_landed(table, count):
    while table.table.scan(Select="COUNT")["Count"] < count:
        await asyncio.sleep(0.05)


async def test_a_late_dependencies_write_has_its_own_key(table, first_request_hangs):
    await attempt_that_times_out(cache_dependencies_activity, "r", {"d": "old"})
    saved = await ActivityEnvironment().run(cache_dependencies_activity, "r", {"d": "new"})
    first_request_hangs.set()
    await rows_landed(table, 2)
    assert table.get_analysis_result(saved["deps_reference_key"]) == '{"d": "new"}'


async def test_a_late_prompt_write_has_its_own_key(table, first_request_hangs):
    await attempt_that_times_out(save_prompt_context_activity, PROMPT_CONTEXT, "old", "tree")
    saved = await ActivityEnvironment().run(save_prompt_context_activity, PROMPT_CONTEXT, "new", "tree")
    first_request_hangs.set()
    await rows_landed(table, 2)
    assert table.get_temporary_analysis_data(saved["context"]["data_reference_key"])["prompt_content"] == "new"


async def test_a_late_metadata_write_does_not_look_newer_than_the_retrys(table, first_request_hangs):
    await attempt_that_times_out(save_investigation_metadata, investigation("0" * 40))
    await asyncio.sleep(1.1)  # Temporal waits longer before a retry
    saved = await ActivityEnvironment().run(save_investigation_metadata, investigation("1" * 40))
    first_request_hangs.set()
    await rows_landed(table, 2)
    newest = table.get_latest_investigation("r")
    assert (newest["latest_commit"], newest["analysis_timestamp"]) == ("1" * 40, saved.timestamp)


async def test_a_metadata_save_that_waits_for_the_client_keeps_its_start_second(table, monkeypatch):
    """So a save held up before its request does not look newer than the retry's row either."""
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: time.sleep(2.1) or table)
    started = time.time()
    saved = await run("save_investigation_metadata")
    assert saved.status == "success" and saved.timestamp < started + 1


async def test_a_late_health_check_removes_its_own_row_only(table, first_request_hangs):
    await attempt_that_times_out(check_dynamodb_health)
    table.save_investigation_metadata("r", "https://github.com/o/r", "a" * 40, "main")
    assert (await run("check_dynamodb_health"))["status"] == "healthy"
    first_request_hangs.set()
    await asyncio.sleep(0.5)
    assert [row["repository_name"] for row in table.table.scan()["Items"]] == ["r"]


async def test_a_late_model_result_does_not_hide_the_retrys(table, model):
    """Both have the same key; the reader takes the one whose save began last."""
    table.save_temporary_analysis_data("prompt-key", "prompt", "tree")
    model[:] = ["old", "new"]
    answer, first = threading.Event(), [True]
    before_each_request(table, lambda: first and first.pop() and answer.wait(HANG + 2), ".PutItem")
    await attempt_that_times_out(analyze_with_claude_context, MODEL_STEP)
    await asyncio.sleep(1.1)  # Temporal waits longer before a retry
    step = await run("analyze_with_claude_context")
    answer.set()
    await rows_landed(table, 3)
    assert table.get_analysis_result(step.context.result_reference_key) == "new"


async def test_a_result_file_is_never_written_late(table, tmp_path, monkeypatch):
    """File storage has one file per result, so a late write would replace the retry's."""
    from types import SimpleNamespace
    from utils.prompt_context_file import FileBasedPromptContextManager
    monkeypatch.chdir(tmp_path)
    began, written = threading.Event(), []

    def slow_save(self, reference_key, result_content, **kwargs):
        began.set()
        time.sleep(0.5)
        written.append(result_content)
        return {"status": "success"}

    monkeypatch.setattr(FileBasedPromptContextManager, "save_analysis_result", slow_save)
    monkeypatch.setattr("utils.prompt_context.create_prompt_context_from_dict", lambda data: SimpleNamespace(
        get_prompt_and_context=lambda: {"prompt_content": "p", "repo_structure": "t", "context": None},
        to_dict=lambda: data))
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
    attempt = asyncio.ensure_future(run("analyze_with_claude_context"))
    while not began.is_set():
        await asyncio.sleep(0.01)
    attempt.cancel()
    await asyncio.wait([attempt])
    assert written == ["answer"]


async def test_a_failing_table_fails_the_health_check(table):
    """An error, not an "unhealthy" answer: only an error starts the workflow's next attempt."""
    table.table.delete()
    with pytest.raises(ClientError, match="ResourceNotFoundException"):
        await run("check_dynamodb_health")


async def test_a_save_still_waiting_for_a_thread_is_dropped_when_its_activity_ends(table):
    answer = threading.Event()
    before_each_request(table, lambda: answer.wait(HANG))
    hung = [asyncio.ensure_future(run("cleanup_old_health_checks")) for _ in range(TABLE_THREADS)]
    try:
        await asyncio.sleep(0.1)
        await attempt_that_times_out(cache_dependencies_activity, "r", {"d": "old"})
    finally:
        answer.set()
    await asyncio.gather(*hung)
    await asyncio.sleep(0.3)
    assert table.table.scan()["Items"] == []


# The daily run's repo lists (file mode): the provider's list blocks too, so it runs in a thread.

REPO_LISTS = ["codecommit", "gitlab", "bitbucket", "azure_devops", "github"]


@pytest.fixture
def repos_file(tmp_path, monkeypatch):
    """prompts/repos.json of this test, not the repo's own."""
    monkeypatch.setattr(investigate_activities, "__file__", str(tmp_path / "src" / "activities" / "x.py"))
    monkeypatch.setenv("REPOS_SOURCE", "file")
    path = tmp_path / "prompts" / "repos.json"
    path.parent.mkdir()
    path.write_text('{"repositories": {}}')
    return path


def use_provider(monkeypatch, provider, list_repos):
    """The daily list asks this provider, and list_repos answers for it: the repo names."""
    for name in REPO_LISTS:
        monkeypatch.setenv(f"{name.upper()}_ENABLED", str(name == provider).lower())
    if provider == "github":  # a script, which writes repos.json itself
        monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(
            args, 0, f"Total repositories: {len(list_repos())}\n", ""))
        return
    from investigator.core.git_manager import GitRepositoryManager
    monkeypatch.setattr(GitRepositoryManager, f"list_{provider}_repositories", lambda self: {
        "status": "success", "region": "us-east-1",
        "repositories": [{"name": name, "clone_url_http": f"https://git.example/{name}"} for name in list_repos()]})


@pytest.mark.parametrize("provider", REPO_LISTS)
async def test_the_loop_goes_on_while_a_repo_list_is_slow(repos_file, monkeypatch, provider):
    use_provider(monkeypatch, provider, lambda: time.sleep(1) or ["o/r"])
    results = []

    async def update():
        results.append(await ActivityEnvironment().run(investigate_activities.update_repos_list))

    assert await longest_block(update()) < 0.5
    assert results[0]["status"] == "success"
    if provider != "github":
        assert list(json.loads(repos_file.read_text())["repositories"]) == ["o/r"]


async def test_a_late_repo_list_does_not_write_the_file(repos_file, monkeypatch):
    answer, calls = threading.Event(), []

    def list_repos():
        calls.append(1)
        if len(calls) == 1:
            answer.wait(HANG)
            return ["o/old"]
        return ["o/new"]

    use_provider(monkeypatch, "codecommit", list_repos)
    await attempt_that_times_out(investigate_activities.update_repos_list)
    await ActivityEnvironment().run(investigate_activities.update_repos_list)
    answer.set()
    await asyncio.sleep(0.3)
    assert list(json.loads(repos_file.read_text())["repositories"]) == ["o/new"]


async def test_a_repo_list_does_not_wait_for_model_calls(repos_file, monkeypatch):
    """Model calls and clones hold the default threads for minutes."""
    use_provider(monkeypatch, "github", lambda: ["o/r"])
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    model_call_ends = threading.Event()
    model_call = asyncio.ensure_future(asyncio.to_thread(model_call_ends.wait, HANG))
    try:
        update = ActivityEnvironment().run(investigate_activities.update_repos_list)
        assert (await asyncio.wait_for(update, 1))["status"] == "success"
    finally:
        model_call_ends.set()
        await model_call
