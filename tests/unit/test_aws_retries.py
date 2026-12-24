"""Our AWS calls retry the same way on every boto3 version (AUD-CORE-18).

A local fake server stands in for AWS; the keys are fake.
"""

import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from botocore.exceptions import EndpointConnectionError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

import worker  # noqa: E402
from activities.investigation_cache import InvestigationCache  # noqa: E402
from investigator.core.git_manager import GitRepositoryManager  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402

ANSWERS = {
    "Query": {"Count": 1, "Items": [{"result_content": {"S": "SAVED"}}]},
    "GetParameter": {"Parameter": {"Name": "n", "Value": "table-from-ssm"}},
    "ListRepositories": {"repositories": [{"repositoryName": "r1", "repositoryId": "1"}]},
    "GetRepository": {"repositoryMetadata": {"repositoryName": "r1", "cloneUrlHttp": "https://c/r1"}},
}
STS_ANSWER = b"""<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<GetCallerIdentityResult><Arn>arn:aws:iam::123456789012:user/fake</Arn></GetCallerIdentityResult>
</GetCallerIdentityResponse>"""
STS_ERROR = b"<ErrorResponse><Error><Code>InternalFailure</Code><Message>x</Message></Error></ErrorResponse>"


class FakeAws:
    """Fails the first `failures` calls (`status` after `delay` s, or a dropped connection), then answers."""

    def __init__(self):
        self.failures = 0
        self.status = 500
        self.delay = 0.0
        self.drop = False
        self.calls = []  # the time each call came in

    def reply(self, handler):
        body = handler.rfile.read(int(handler.headers.get("Content-Length", 0)))
        self.calls.append(time.monotonic())
        if b"GetCallerIdentity" in body:
            answer, error = STS_ANSWER, STS_ERROR
        else:
            operation = handler.headers["X-Amz-Target"].rpartition(".")[2]
            answer = json.dumps(ANSWERS[operation]).encode()
            error = b'{"__type": "InternalServerError", "message": "x"}'
        if len(self.calls) > self.failures:
            return 200, answer
        time.sleep(self.delay)
        return None if self.drop else (self.status, error)


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            reply = fake.reply(self)
            if reply is None:
                self.close_connection = True
                return
            status, body = reply
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr("boto3.DEFAULT_SESSION", None)  # it keeps the keys and settings of earlier tests
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                 "AWS_MAX_ATTEMPTS", "CLAUDE_CODE_USE_BEDROCK", "DYNAMODB_TABLE_NAME", "DYNAMODB_TABLE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"AWS_ACCESS_KEY_ID": "AKIAFAKEFAKEFAKEFAKE", "AWS_SECRET_ACCESS_KEY": "fake-secret",
                        "AWS_DEFAULT_REGION": "us-east-1", "AWS_ENDPOINT_URL": url, "DYNAMODB_ENDPOINT": url,
                        # the default of boto3 1.45, so these tests mean the same on older versions
                        "AWS_RETRY_MODE": "standard"}.items():
        monkeypatch.setenv(name, value)
    yield fake
    server.shutdown()
    server.server_close()


# ---------- the table and the lookup of its name ----------

@pytest.mark.parametrize("failure", [500, 502, 503, 504, "dropped connection"])
def test_a_saved_step_result_is_found_after_three_failed_calls(aws, failure):
    aws.failures = 3
    if failure == "dropped connection":
        aws.drop = True
    else:
        aws.status = failure

    check = InvestigationCache(DynamoDBClient("t")).check_prompt_needs_analysis("r", "hl_overview", "a" * 40)

    assert (check["needs_analysis"], check["cached_result"]) == (False, "SAVED")


def test_the_table_name_is_found_after_six_failed_calls(aws):
    """Six: two failed tries for each of the three names it looks up used to end in the default table."""
    aws.failures = 6

    assert DynamoDBClient().table_name == "table-from-ssm"


def test_a_table_that_keeps_failing_is_tried_for_over_a_second_then_given_up(aws):
    aws.failures = 1000

    with pytest.raises(Exception, match="InternalServerError"):
        DynamoDBClient("t").get_analysis_result("k")

    assert 1 < aws.calls[-1] - aws.calls[0] < 6


def test_a_table_that_refuses_connections_is_tried_for_over_a_second(aws, monkeypatch):
    monkeypatch.setenv("DYNAMODB_ENDPOINT", "http://127.0.0.1:1")  # nothing listens there
    started = time.monotonic()

    with pytest.raises(EndpointConnectionError):
        DynamoDBClient("t").get_analysis_result("k")

    assert time.monotonic() - started > 1


def test_a_table_that_fails_slowly_gets_one_more_try_a_second_later(aws):
    """Only one: slow tries must not add up past the hung-call limit. A second later: the outage
    that made the first try slow may still be there right after it."""
    aws.failures, aws.delay = 1000, 2.1

    with pytest.raises(Exception, match="InternalServerError"):
        DynamoDBClient("t").get_analysis_result("k")

    assert len(aws.calls) == 2
    assert aws.calls[1] - aws.calls[0] > 2.1 + 0.9


# ---------- CodeCommit and the start-up credentials check ----------

@pytest.fixture
def no_wait(monkeypatch):
    """Skip botocore's waits between tries (up to 15 s in all)."""
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda seconds: None)


def test_the_codecommit_list_is_tried_five_times(aws, no_wait):
    aws.failures = 4

    result = GitRepositoryManager(logging.getLogger("t")).list_codecommit_repositories()

    assert (result["status"], result.get("count")) == ("success", 1)


@pytest.fixture
def credentials_line(caplog):
    """Runs worker.py's start-up check; returns its line about AWS credentials."""
    def check():
        with caplog.at_level(logging.INFO, logger=worker.logger.name):
            worker.validate_environment()
        [line] = [m for m in caplog.messages if "AWS identity" in m or "AWS credentials via" in m] or [None]
        return line
    return check


def test_the_bedrock_credentials_check_is_tried_five_times(aws, no_wait, monkeypatch, credentials_line):
    monkeypatch.setenv("CLAUDE_PROVIDER", "bedrock")
    aws.failures = 4

    assert credentials_line() == "  ✓ AWS identity: arn:aws:iam::123456789012:user/fake"


def test_the_credentials_check_without_bedrock_is_tried_five_times(aws, no_wait, monkeypatch, tmp_path,
                                                                  credentials_line):
    monkeypatch.setenv("CLAUDE_PROVIDER", "anthropic")
    # This check runs only when the environment has no keys: give them in a file.
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    keys = tmp_path / "credentials"
    keys.write_text("[default]\naws_access_key_id = AKIAFAKEFAKEFAKEFAKE\naws_secret_access_key = fake-secret\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(keys))
    aws.failures = 4

    assert credentials_line() == "  ✓ AWS credentials via IAM role"
