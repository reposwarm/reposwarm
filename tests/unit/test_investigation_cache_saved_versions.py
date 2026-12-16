"""The skip check reads the prompt versions the save wrote (R4-4).

save_investigation_metadata puts them inside analysis_data; the DynamoDB row
has no top-level prompt_metadata. These tests save through the real
DynamoDBClient code (with an in-memory table) and check the next run.
"""

import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities.investigation_cache import InvestigationCache  # noqa: E402
from models.investigation import RepositoryState  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402

COMMIT = "a" * 40
VERSIONS = {"hl_overview": "3", "module_deep_dive": "2", "monitoring": "1"}


class FakeTable:
    """put_item / query on (repository_name, analysis_timestamp), newest first."""

    def __init__(self):
        self.items = []

    def put_item(self, Item):
        self.items.append(Item)

    def query(self, **kwargs):
        name = kwargs["KeyConditionExpression"].get_expression()["values"][1]
        rows = sorted((i for i in self.items if i["repository_name"] == name),
                      key=lambda i: i["analysis_timestamp"], reverse=True)
        return {"Items": [dict(r) for r in rows[:kwargs.get("Limit", len(rows))]]}


@pytest.fixture
def table():
    return FakeTable()


@pytest.fixture
def cache(table):
    client = DynamoDBClient.__new__(DynamoDBClient)  # no boto3: the save/read code with a fake table
    client.table_name = "test"
    client.table = table
    return InvestigationCache(client)


def save_like_the_workflow(cache, versions=VERSIONS, commit=COMMIT):
    """The arguments InvestigateSingleRepoWorkflow._save_to_dynamodb sends."""
    result = cache.save_investigation_metadata(
        repo_name="demo", repo_url="https://github.com/o/demo", commit_sha=commit, branch_name="main",
        analysis_summary={"analysis_steps": len(versions), "prompt_versions": dict(versions),
                          "arch_file_path": "/x/demo.arch.md"},
        prompt_versions=dict(versions))
    assert result["status"] == "success"


def check(cache, versions=VERSIONS, commit=COMMIT):
    state = RepositoryState(commit_sha=commit, branch_name="main", has_uncommitted_changes=False)
    return cache.check_needs_investigation("demo", state, dict(versions))


def old_row(table, analysis_data):
    table.put_item({"repository_name": "demo", "analysis_timestamp": 1700000000, "latest_commit": COMMIT,
                    "branch_name": "main", "analysis_type": "investigation",
                    **({} if analysis_data is None else {"analysis_data": json.dumps(analysis_data)})})


def test_saved_row_has_no_top_level_prompt_metadata(cache, table):
    save_like_the_workflow(cache)

    assert "prompt_metadata" not in table.items[0]
    assert json.loads(table.items[0]["analysis_data"])["prompt_metadata"]["versions"] == VERSIONS


def test_same_commit_and_prompt_versions_is_skipped(cache):
    save_like_the_workflow(cache)

    decision = check(cache)

    assert decision.needs_investigation is False, decision.reason
    assert decision.reason.startswith("No changes since last investigation")


def test_a_changed_prompt_version_runs(cache):
    save_like_the_workflow(cache)

    decision = check(cache, {**VERSIONS, "hl_overview": "4"})

    assert decision.needs_investigation is True
    assert decision.reason == "Prompt 'hl_overview' version changed (v3 → v4)"


def test_a_new_commit_runs(cache):
    save_like_the_workflow(cache)

    decision = check(cache, commit="b" * 40)

    assert decision.needs_investigation is True and decision.reason.startswith("New commits detected")


def test_an_added_prompt_runs(cache):
    save_like_the_workflow(cache)

    decision = check(cache, {**VERSIONS, "security_check": "1"})

    assert decision.needs_investigation is True and decision.reason == "Prompt count changed (3 → 4)"


def test_a_removed_prompt_runs(cache):
    save_like_the_workflow(cache)

    decision = check(cache, {"hl_overview": "3", "module_deep_dive": "2"})

    assert decision.needs_investigation is True and decision.reason == "Prompt count changed (3 → 2)"


def test_a_renamed_prompt_runs(cache):
    """Same count, one name swapped: the new name has no saved version (assumed v1), the old one is gone."""
    save_like_the_workflow(cache, {"hl_overview": "3", "old_step": "1"})

    decision = check(cache, {"hl_overview": "3", "new_step": "1"})

    assert decision.needs_investigation is True and decision.reason == "Prompt 'old_step' was removed"


def test_a_row_with_partial_versions_runs(cache):
    save_like_the_workflow(cache, {"hl_overview": "3"})

    assert check(cache).needs_investigation is True


def test_old_row_with_only_prompt_versions_in_analysis_data_is_skipped(cache, table):
    old_row(table, {"analysis_steps": 3, "prompt_versions": VERSIONS})

    assert check(cache).needs_investigation is False


def test_empty_prompt_metadata_falls_back_to_prompt_versions(cache, table):
    old_row(table, {"prompt_metadata": {"count": 0, "versions": {}}, "prompt_versions": VERSIONS})

    assert check(cache).needs_investigation is False


@pytest.mark.parametrize("analysis_data", [None, {}, {"analysis_steps": 3}, {"prompt_versions": {}},
                                           {"prompt_versions": "hl_overview=3"}, {"prompt_metadata": "x"}])
def test_old_row_without_versions_still_runs_when_a_prompt_is_past_v1(cache, table, analysis_data):
    old_row(table, analysis_data)

    decision = check(cache)

    assert decision.needs_investigation is True
    assert "no previous version tracking" in decision.reason


def test_old_row_without_versions_and_all_prompts_v1_is_skipped_as_before(cache, table):
    old_row(table, {"analysis_steps": 1})

    assert check(cache, {"hl_overview": "1"}).needs_investigation is False


def test_saved_versions_that_are_not_strings_run_and_do_not_crash(cache, table):
    old_row(table, {"prompt_versions": {"hl_overview": 3, "module_deep_dive": "2", "monitoring": "1"}})

    assert check(cache).needs_investigation is True


def test_file_storage_row_with_top_level_prompt_metadata_still_works(cache, table):
    table.put_item({"repository_name": "demo", "analysis_timestamp": 1700000000, "latest_commit": COMMIT,
                    "branch_name": "main", "prompt_metadata": {"count": 3, "versions": VERSIONS},
                    "analysis_data": json.dumps({"prompt_versions": {"hl_overview": "1"}})})

    assert check(cache).needs_investigation is False  # top-level wins, as before
    assert check(cache, {**VERSIONS, "monitoring": "2"}).needs_investigation is True


def test_the_api_repo_list_row_is_not_a_past_run(cache, table):
    table.put_item({"repository_name": "demo", "analysis_timestamp": 0, "url": "https://github.com/o/demo"})

    assert check(cache).reason == "No previous investigation found"


def test_empty_top_level_prompt_metadata_is_filled_from_analysis_data(cache, table):
    table.put_item({"repository_name": "demo", "analysis_timestamp": 1700000000, "latest_commit": COMMIT,
                    "branch_name": "main", "prompt_metadata": {},
                    "analysis_data": json.dumps({"prompt_versions": VERSIONS})})

    assert check(cache).needs_investigation is False


def test_prompt_metadata_wins_over_prompt_versions_when_they_differ(cache, table):
    old_row(table, {"prompt_metadata": {"count": 3, "versions": VERSIONS},
                    "prompt_versions": {**VERSIONS, "hl_overview": "1"}})

    assert check(cache).needs_investigation is False
    assert check(cache, {**VERSIONS, "hl_overview": "1"}).reason == "Prompt 'hl_overview' version changed (v3 → v1)"


PW = "hunter2-FAKE-pw"
URL_WITH_PW = f"https://u:{PW}@git.local/o/demo"


def secret_row(table, analysis_data=None, **top):
    table.put_item({"repository_name": "demo", "analysis_timestamp": 1700000000, "latest_commit": COMMIT,
                    "branch_name": "main", "repository_url": URL_WITH_PW,
                    **({} if analysis_data is None else {"analysis_data": json.dumps(analysis_data)}), **top})


@pytest.mark.parametrize("analysis_data, top", [
    ({"prompt_versions": {"hl_overview": 3, "module_deep_dive": 2, "monitoring": 1}}, {}),  # ints
    ({"prompt_versions": {"hl_overview": "3.0", "module_deep_dive": "2", "monitoring": "1"}}, {}),
    ({"prompt_versions": {"hl_overview": URL_WITH_PW, "module_deep_dive": "2", "monitoring": "1"}}, {}),
    ({"prompt_versions": {URL_WITH_PW: "3", "module_deep_dive": "2", "monitoring": "1"}}, {}),
    (None, {"prompt_metadata": {"count": 3, "versions": {"hl_overview": 3}}}),  # file-storage shape, bad
    (None, {"prompt_metadata": {"count": "x", "versions": {"hl_overview": URL_WITH_PW}}}),
    (None, {"latest_commit": "   "}),  # InvestigationMetadata itself fails
    (None, {"repository_url": [URL_WITH_PW]}),  # ... and its error text quotes the bad value
])
def test_odd_rows_run_and_no_log_or_reason_holds_the_url_password(cache, table, caplog, analysis_data, top):
    caplog.set_level(logging.DEBUG)
    secret_row(table, analysis_data, **top)

    decision = check(cache)

    assert decision.needs_investigation is True
    assert PW not in caplog.text
    assert PW not in decision.reason


def test_a_storage_error_hides_url_userinfo(cache, table, caplog):
    caplog.set_level(logging.DEBUG)
    table.query = lambda **kw: (_ for _ in ()).throw(RuntimeError(f"cannot reach {URL_WITH_PW}"))

    decision = check(cache)

    assert decision.needs_investigation is True and "https://***@git.local" in decision.reason
    assert PW not in caplog.text and PW not in decision.reason
