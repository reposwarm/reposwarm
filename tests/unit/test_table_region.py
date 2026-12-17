"""The table and SSM clients pick their region from AWS_DEFAULT_REGION, else AWS_REGION,
else us-east-1 (AUD-DT-T4). The deploy templates give the worker AWS_REGION only."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from utils import dynamodb_client  # noqa: E402


@pytest.fixture
def region_env(monkeypatch):
    """Set exactly the given region variables; fake keys, no profile, no SSM lookup."""
    def set_env(env):
        for name in ("AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE", "DYNAMODB_ENDPOINT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFAKEFAKEFAKEFAKE")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
    return set_env


REGION_CASES = [
    ({"AWS_REGION": "eu-west-1"}, "eu-west-1"),
    ({"AWS_DEFAULT_REGION": "eu-central-1"}, "eu-central-1"),
    ({"AWS_DEFAULT_REGION": "eu-central-1", "AWS_REGION": "eu-west-1"}, "eu-central-1"),
    ({"AWS_DEFAULT_REGION": "", "AWS_REGION": "eu-west-1"}, "eu-west-1"),
    ({"AWS_DEFAULT_REGION": "", "AWS_REGION": ""}, "us-east-1"),
    ({}, "us-east-1"),
]


@pytest.mark.parametrize("env,expected", REGION_CASES)
def test_the_table_client_region(region_env, env, expected):
    region_env(env)

    client = dynamodb_client.DynamoDBClient(table_name="t")

    assert client.dynamodb.meta.client.meta.region_name == expected


@pytest.mark.parametrize("env,expected", REGION_CASES)
def test_the_ssm_lookup_of_the_table_name_uses_the_same_region(region_env, monkeypatch, env, expected):
    region_env(env)
    monkeypatch.delenv("DYNAMODB_TABLE_NAME", raising=False)
    monkeypatch.delenv("DYNAMODB_TABLE", raising=False)
    regions = []

    class NoParams:
        def get_parameter(self, **kwargs):
            raise RuntimeError("no SSM here")

    def client(service, **kwargs):
        regions.append((service, kwargs.get("region_name")))
        return NoParams()
    monkeypatch.setattr(dynamodb_client.boto3, "client", client)

    dynamodb_client.DynamoDBClient()

    assert regions == [("ssm", expected)]
