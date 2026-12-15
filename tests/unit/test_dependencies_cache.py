"""The dependencies cache is written and read back on both storage backends (CORE-9).

Before the fix, InvestigationCache.save_dependencies called
save_temporary_analysis_data(data_content=...), a keyword the DynamoDB client
does not take. Every run logged "DEPENDENCIES ERROR" and nothing was stored.

These tests call the real DynamoDBClient against moto's DynamoDB (real boto3
requests, real table schema) and the real file-based manager, so a call that
does not fit the storage function's signature fails here. No loose mock.
"""

import importlib
import os
import sys
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

# Some older unit tests replace temporalio with a MagicMock at import time.
for _name in [n for n in sys.modules if n == 'temporalio' or n.startswith('temporalio.')]:
    if isinstance(sys.modules[_name], MagicMock):
        del sys.modules[_name]

from temporalio.testing import ActivityEnvironment  # noqa: E402

import activities.investigate_activities as acts  # noqa: E402

if isinstance(acts.activity, MagicMock):
    acts = importlib.reload(acts)

from activities.investigation_cache import InvestigationCache  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402
from utils.prompt_context_file import FileBasedPromptContextManager  # noqa: E402

TABLE = "core-9-test-table"

DEPS = {
    "Python": {
        "production_dependencies": [
            {"full_path": "pyproject.toml", "content": "[project]\ndependencies = [\"boto3>=1.40\"]"}
        ],
        "developer_only_dependencies": [
            {"full_path": "requirements-dev.txt", "content": "pytest==9.0.0\n"}
        ],
    },
    "JavaScript": {
        "production_dependencies": [{"full_path": "package.json", "content": "{\"dependencies\": {}}"}],
        "developer_only_dependencies": [],
    },
}


def _create_table():
    boto3.client("dynamodb", region_name="us-east-1").create_table(
        TableName=TABLE,
        KeySchema=[
            {"AttributeName": "repository_name", "KeyType": "HASH"},
            {"AttributeName": "analysis_timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "repository_name", "AttributeType": "S"},
            {"AttributeName": "analysis_timestamp", "AttributeType": "N"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def dynamodb(monkeypatch):
    for var in ("DYNAMODB_ENDPOINT", "AWS_PROFILE", "DYNAMODB_TABLE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing-fake-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing-fake-secret")
    monkeypatch.setenv("DYNAMODB_TABLE_NAME", TABLE)
    with mock_aws():
        _create_table()
        yield DynamoDBClient(table_name=TABLE)


@pytest.fixture
def file_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "file")
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE_DIR", str(tmp_path))
    return FileBasedPromptContextManager("demo-repo")


def test_save_then_get_dependencies_round_trips_on_dynamodb(dynamodb):
    cache = InvestigationCache(dynamodb)

    saved = cache.save_dependencies("demo-repo", DEPS, reference_key="deps_demo-repo_1_abcd1234")

    assert saved["status"] == "success", saved
    assert saved["reference_key"] == "deps_demo-repo_1_abcd1234"
    assert cache.get_dependencies("deps_demo-repo_1_abcd1234") == DEPS
    # Not the name of the real "dependencies" report section.
    items = dynamodb.table.scan()["Items"]
    assert [i.get("step_name") for i in items] == ["dependencies_cache"]


def test_save_then_get_dependencies_round_trips_on_file_storage(file_storage):
    cache = InvestigationCache(file_storage)

    saved = cache.save_dependencies("demo-repo", DEPS, reference_key="deps_demo-repo_1_abcd1234")

    assert saved["status"] == "success", saved
    assert cache.get_dependencies("deps_demo-repo_1_abcd1234") == DEPS


def test_get_dependencies_for_an_unknown_key_is_none(dynamodb):
    assert InvestigationCache(dynamodb).get_dependencies("deps_never_saved") is None


async def test_cache_dependencies_activity_stores_data_that_reads_back(dynamodb, monkeypatch):
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")

    result = await ActivityEnvironment().run(acts.cache_dependencies_activity, "demo-repo", DEPS)

    assert result["status"] == "success", result
    key = result["deps_reference_key"]
    assert key and "deps_demo-repo_" in key
    assert InvestigationCache(DynamoDBClient(table_name=TABLE)).get_dependencies(key) == DEPS


async def test_cache_dependencies_activity_on_file_storage(file_storage):
    result = await ActivityEnvironment().run(acts.cache_dependencies_activity, "demo-repo", DEPS)

    assert result["status"] == "success", result
    assert InvestigationCache(file_storage).get_dependencies(result["deps_reference_key"]) == DEPS
