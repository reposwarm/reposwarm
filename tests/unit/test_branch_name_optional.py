"""A repo record with no branch_name means "the repo's default branch" (CORE-11, R3-7).

reposwarm-api writes the repo list into the same DynamoDB table as the
worker's investigation records: key (repository_name, analysis_timestamp=0),
no latest_commit, no branch_name. The worker read that row as the "last
investigation", failed to parse it (branch_name Field required) and logged
the last run as 1970-01-01.

The clone always takes the remote's default branch, and the branch that is
saved comes from git on that clone, so a missing, null, empty or blank
branch_name must act like the default branch everywhere it is read.
"""

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from activities.investigation_cache import InvestigationCache  # noqa: E402
from models.activities import SaveMetadataInput
from models.investigation import InvestigationMetadata, RepositoryState
from models.workflows import InvestigateSingleRepoResult, InvestigationResult
from utils.dynamodb_client import DynamoDBClient

COMMIT = "abc123def456789012345678901234567890abcd"
STATE = RepositoryState(commit_sha=COMMIT, branch_name="main", has_uncommitted_changes=False)

# The exact row reposwarm-api wrote in AWS e2e run 3 (runs/worker-log-1.txt:848).
API_REPO_ROW = {
    "enabled": True, "source": "GitHub",
    "url": "https://github.com/sindresorhus/is-plain-obj",
    "repository_name": "is-plain-obj", "status": "active", "analysis_timestamp": 0.0,
}

BLANK_BRANCHES = [pytest.param("missing", id="missing"), None, "", "   ", "\t\n"]


class _Storage:
    def __init__(self, row):
        self.row = row

    def get_latest_investigation(self, repo_name):
        return dict(self.row) if self.row is not None else None


def _with_branch(row, branch):
    row = dict(row)
    if branch != "missing":
        row["branch_name"] = branch
    return row


@pytest.mark.parametrize("branch", BLANK_BRANCHES)
def test_api_repo_row_is_not_a_previous_investigation(branch, caplog):
    cache = InvestigationCache(_Storage(_with_branch(API_REPO_ROW, branch)))
    with caplog.at_level(logging.INFO):
        decision = cache.check_needs_investigation("is-plain-obj", STATE, {"hl_overview": "1"})
    assert decision.needs_investigation is True
    assert decision.reason == "No previous investigation found"
    assert decision.branch_name == "main"
    assert decision.latest_commit == COMMIT
    assert "Failed to parse" not in caplog.text
    assert "1970-01-01" not in caplog.text


@pytest.mark.parametrize("branch", BLANK_BRANCHES)
def test_real_record_without_branch_is_the_default_branch(branch, caplog):
    """An investigation saved without a branch, same commit and prompts: skip, real date."""
    row = _with_branch({
        "repository_name": "r", "latest_commit": COMMIT, "analysis_timestamp": 1765843200.0,
        "prompt_metadata": {"count": 1, "versions": {"hl_overview": "1"}},
    }, branch)
    cache = InvestigationCache(_Storage(row))
    with caplog.at_level(logging.INFO):
        decision = cache.check_needs_investigation("r", STATE, {"hl_overview": "1"})
    assert decision.needs_investigation is False, decision.reason
    assert "2025-12-16" in decision.reason
    assert "Failed to parse" not in caplog.text
    assert "1970-01-01" not in caplog.text


def test_real_record_on_another_branch_still_reinvestigates():
    row = {"repository_name": "r", "latest_commit": COMMIT, "branch_name": "develop",
           "analysis_timestamp": 1765843200.0,
           "prompt_metadata": {"count": 1, "versions": {"hl_overview": "1"}}}
    decision = InvestigationCache(_Storage(row)).check_needs_investigation("r", STATE, {"hl_overview": "1"})
    assert decision.needs_investigation is True
    assert "Branch changed" in decision.reason


def test_record_with_commit_but_no_timestamp_has_no_1970_date(caplog):
    row = {"repository_name": "r", "latest_commit": COMMIT, "branch_name": "main",
           "prompt_metadata": {"count": 1, "versions": {"hl_overview": "1"}}}
    with caplog.at_level(logging.INFO):
        decision = InvestigationCache(_Storage(row)).check_needs_investigation("r", STATE, {"hl_overview": "1"})
    assert decision.needs_investigation is False
    assert "1970-01-01" not in caplog.text
    assert "1970-01-01" not in decision.reason


@pytest.mark.parametrize("branch", [None, "", "   "])
def test_models_accept_blank_branch_as_none(branch):
    assert InvestigationMetadata(latest_commit=COMMIT, branch_name=branch, analysis_timestamp=1.0).branch_name is None
    assert SaveMetadataInput(repo_name="r", repo_url="u", latest_commit=COMMIT, branch_name=branch).branch_name is None
    assert InvestigateSingleRepoResult(status="success", repo_name="r", repo_url="u", latest_commit=COMMIT,
                                       branch_name=branch, message="m").branch_name in (None, branch)
    assert InvestigationResult(status="success", arch_file_path="p", analysis_steps=0, prompt_versions={},
                               repo_name="r", repo_url="u", latest_commit=COMMIT, branch_name=branch,
                               arch_file_content="c").branch_name in (None, branch)


def test_models_missing_branch_is_none():
    assert InvestigationMetadata(latest_commit=COMMIT, analysis_timestamp=1.0).branch_name is None
    assert SaveMetadataInput(repo_name="r", repo_url="u", latest_commit=COMMIT).branch_name is None
    assert InvestigateSingleRepoResult(status="skipped", repo_name="r", repo_url="u",
                                       latest_commit=COMMIT, message="m").branch_name is None


def test_old_worker_payload_with_branch_still_parses():
    """A payload an old worker sent (branch_name set) reads the same on a new worker."""
    old = {"status": "success", "repo_name": "r", "repo_url": "u", "latest_commit": COMMIT,
           "branch_name": "main", "message": "m"}
    assert InvestigateSingleRepoResult(**old).branch_name == "main"
    assert SaveMetadataInput(repo_name="r", repo_url="u", latest_commit=COMMIT,
                             branch_name=" main ").branch_name == "main"


@pytest.mark.parametrize("branch", [None, ""])
def test_saved_item_has_real_date_and_no_blank_branch(branch):
    class _Table:
        def put_item(self, Item):
            self.item = Item

    client = DynamoDBClient.__new__(DynamoDBClient)
    client.table = _Table()
    item = client.save_investigation_metadata("r", "u", COMMIT, branch)
    assert item["analysis_timestamp"] > 1_700_000_000
    assert "branch_name" not in client.table.item
