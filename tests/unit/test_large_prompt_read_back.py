"""A prompt too large for one row, even compressed, is saved in chunks and read back whole (AUD-CORE-22).

The table is moto's, because it gives numbers back as Decimal, as DynamoDB does.
"""

import base64
import os
import random
import sys

import boto3
from moto import mock_aws

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from utils.dynamodb_client import DynamoDBClient  # noqa: E402


@mock_aws
def test_a_prompt_saved_in_chunks_is_read_back_whole(monkeypatch):
    for name in ("DYNAMODB_ENDPOINT", "AWS_PROFILE", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    boto3.client("dynamodb", region_name="us-east-1").create_table(
        TableName="t", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "repository_name", "KeyType": "HASH"},
                   {"AttributeName": "analysis_timestamp", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "repository_name", "AttributeType": "S"},
                              {"AttributeName": "analysis_timestamp", "AttributeType": "N"}])
    table = DynamoDBClient("t")
    prompt = base64.b64encode(random.Random(1).randbytes(600_000)).decode()  # random: it does not compress away

    saved = table.save_temporary_analysis_data("key", prompt, "tree", context="earlier")

    assert saved["total_chunks"] == 3
    assert table.get_temporary_analysis_data("key") == {
        "prompt_content": prompt, "repo_structure": "tree", "context": "earlier", "reference_key": "key"}
