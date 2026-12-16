"""The daily run's repo list is the registered repos, not the image's repos.json (R4-6)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from utils import dynamodb_client  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402

SAMPLE = set(ia._read_repos_file()["repositories"])  # the image's sample list (react, ...)


class FakeTable:
    """scan with an Attr(...).eq(...) filter and pages of page_size items."""

    def __init__(self, items, page_size=2):
        self.items, self.page_size, self.scans = items, page_size, 0

    def scan(self, FilterExpression, ExclusiveStartKey=None):
        self.scans += 1
        attr, value = FilterExpression.get_expression()["values"]
        rows = [i for i in self.items if i.get(attr.name) == value]
        start = ExclusiveStartKey["i"] if ExclusiveStartKey else 0
        page = rows[start:start + self.page_size]
        more = start + self.page_size < len(rows)
        return {"Items": page, **({"LastEvaluatedKey": {"i": start + self.page_size}} if more else {})}


def client_with(items, page_size=2):
    client = DynamoDBClient.__new__(DynamoDBClient)
    client.table_name, client.table = "test", FakeTable(items, page_size)
    return client


def repo_row(name, url=None, **extra):
    return {"repository_name": name, "analysis_timestamp": 0, "url": url or f"https://github.com/o/{name}",
            "source": "GitHub", "status": "active", **extra}


ROWS = [
    repo_row("mine", enabled=True),
    repo_row("no-enabled-field"),
    repo_row("enabled-text", enabled="true"),
    repo_row("off", enabled=False),
    repo_row("off-text", enabled="false"),
    repo_row("off-zero", enabled=0),
    {"repository_name": "_prompt_hl_overview", "analysis_timestamp": 0, "content": "x"},
    {"repository_name": "_config", "analysis_timestamp": 0},
    {"repository_name": "_lease_abc", "analysis_timestamp": -1},
    {"repository_name": "mine", "analysis_timestamp": 1765000000, "latest_commit": "a" * 40},
    {"repository_name": "ran-once", "analysis_timestamp": 1765000000, "latest_commit": "a" * 40},
    repo_row("bad-url", url="ext::sh -c id"),
]


def test_list_registered_repos_keeps_enabled_repo_rows_only():
    client = client_with(ROWS)

    repos = client.list_registered_repos()

    assert repos == {"bad-url": {"url": "ext::sh -c id"},
                     "enabled-text": {"url": "https://github.com/o/enabled-text"},
                     "mine": {"url": "https://github.com/o/mine"},
                     "no-enabled-field": {"url": "https://github.com/o/no-enabled-field"}}
    assert client.table.scans > 1  # read every page


def test_list_registered_repos_empty_table():
    assert client_with([]).list_registered_repos() == {}


@pytest.fixture
def table_client(monkeypatch):
    def use(items):
        client = client_with(items)
        monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: client)
        return client
    return use


@pytest.mark.parametrize("value", [None, "", "table", " TABLE "])
async def test_default_source_is_the_registered_repos(table_client, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("REPOS_SOURCE", raising=False)
    else:
        monkeypatch.setenv("REPOS_SOURCE", value)
    table_client([repo_row("mine")])

    data = await ia.read_repos_config()

    assert data == {"repositories": {"mine": {"url": "https://github.com/o/mine"}}}
    assert not SAMPLE & set(data["repositories"])


async def test_empty_registered_list_runs_nothing(table_client, monkeypatch):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    table_client([])

    assert await ia.read_repos_config() == {"repositories": {}}


async def test_table_error_does_not_fall_back_to_repos_json(monkeypatch):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)

    def broken():
        raise RuntimeError("no credentials")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", broken)

    data = await ia.read_repos_config()

    assert "error" not in data  # the workflow's error path would end the daily workflow
    assert data == {"repositories": {}, "warning": "Could not read the registered repos from the table: no credentials"}


async def test_file_source_reads_repos_json(monkeypatch):
    monkeypatch.setenv("REPOS_SOURCE", "file")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: pytest.fail("table read in file mode"))

    data = await ia.read_repos_config()

    assert set(data["repositories"]) == SAMPLE and SAMPLE


@pytest.mark.parametrize("value", ["files", "dynamodb", "yes"])
async def test_unknown_source_is_an_error_and_reads_nothing(monkeypatch, value):
    monkeypatch.setenv("REPOS_SOURCE", value)
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: pytest.fail("table read"))

    data = await ia.read_repos_config()

    assert data["repositories"] == {} and "error" not in data
    assert data["warning"] == f"REPOS_SOURCE must be 'table' or 'file', got {value!r}"


@pytest.mark.parametrize("value", [None, "table", "bogus"])
async def test_update_repos_list_does_not_refresh_repos_json_unless_file(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("REPOS_SOURCE", raising=False)
    else:
        monkeypatch.setenv("REPOS_SOURCE", value)
    monkeypatch.setattr(ia, "_update_repos_from_github", lambda: pytest.fail("refreshed repos.json"))

    assert (await ia.update_repos_list())["status"] == "skipped"


async def test_update_repos_list_refreshes_in_file_mode(monkeypatch):
    monkeypatch.setenv("REPOS_SOURCE", "file")
    for flag in ("CODECOMMIT_ENABLED", "GITLAB_ENABLED", "BITBUCKET_ENABLED", "AZURE_DEVOPS_ENABLED"):
        monkeypatch.delenv(flag, raising=False)

    async def fake():
        return {"status": "success", "message": "fake"}
    monkeypatch.setattr(ia, "_update_repos_from_github", fake)

    assert (await ia.update_repos_list())["status"] == "success"
