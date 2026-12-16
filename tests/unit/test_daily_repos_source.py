"""The daily run's repo list is the registered repos, not the image's repos.json (R4-6).

One rule (_daily_refusal) decides which entries the list may hold, a time budget bounds the
table read, and no log line or result text holds a URL password.
"""

import asyncio
import logging
import os
import sys
import time
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

from activities import investigate_activities as ia  # noqa: E402
from utils import dynamodb_client  # noqa: E402
from utils.dynamodb_client import DynamoDBClient  # noqa: E402

SAMPLE = {k for k, v in ia._read_repos_file()["repositories"].items() if isinstance(v, dict)}
PW = "hunter2-FAKE-pw"  # a fake password; no test may find it in a log line or result text


class FakeTable:
    """scan with an Attr(...).eq(...) filter, a projection, pages of page_size rows (0 = one empty page)."""

    def __init__(self, items, page_size=2, delay=0.0, empty_pages=()):
        self.items, self.page_size, self.delay, self.empty_pages = items, page_size, delay, set(empty_pages)
        self.calls = []

    def scan(self, FilterExpression, ProjectionExpression, ExpressionAttributeNames, ExclusiveStartKey=None):
        self.calls.append({"projection": ProjectionExpression, "names": ExpressionAttributeNames,
                           "start": ExclusiveStartKey})
        time.sleep(self.delay)
        attr, value = FilterExpression.get_expression()["values"]
        rows = [i for i in self.items if i.get(attr.name) == value]
        page_no = len(self.calls) - 1
        start = ExclusiveStartKey["i"] if ExclusiveStartKey else 0
        if page_no in self.empty_pages:  # a filtered page with nothing left, but more after it
            return {"Items": [], "LastEvaluatedKey": {"i": start}}
        page = rows[start:start + self.page_size]
        more = start + self.page_size < len(rows)
        fields = set(ExpressionAttributeNames.values())
        page = [{k: v for k, v in r.items() if k in fields} for r in page]
        return {"Items": page, **({"LastEvaluatedKey": {"i": start + self.page_size}} if more else {})}


def client_with(table):
    client = DynamoDBClient.__new__(DynamoDBClient)
    client.table_name, client.table = "test", table
    return client


def repo_row(name, url=None, **extra):
    return {"repository_name": name, "analysis_timestamp": 0, "url": url or f"https://github.com/o/{name}",
            "source": "GitHub", "status": "active", **extra}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")

    def use(items, **kw):
        t = FakeTable(items, **kw)
        monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: client_with(t))
        return t
    return use


def no_secret(caplog, *results):
    text = caplog.text + "".join(repr(r) for r in results)
    assert PW not in text


# ---------- the one rule ----------

@pytest.mark.parametrize("name, info, reason", [
    ("ok", {"url": "https://github.com/o/ok"}, None),
    ("ok-http", {"url": "http://git.local/o/ok"}, None),
    # the request model checks the scheme case-sensitively, so the rule does too (R2-MF1)
    ("upper", {"url": "HTTPS://github.com/o/ok"}, "url is not http(s)"),
    ("mixed", {"url": "Http://github.com/o/ok"}, "url is not http(s)"),
    ("mixed2", {"url": "hTTps://github.com/o/ok"}, "url is not http(s)"),
    ("zwsp\u200b", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("bidi\u202eexe.r", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("\ufeffbom", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("nb\u00a0sp", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("ideo\u3000sp", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("ok space", {"url": "https://github.com/o/r"}, None),
    ("ok-émoji-漢", {"url": "https://github.com/o/r"}, None),
    ("github.com/o/r", {"url": "https://github.com/o/r"}, None),
    ("", {"url": "https://github.com/o/r"}, "no name"),
    ("   ", {"url": "https://github.com/o/r"}, "no name"),
    (None, {"url": "https://github.com/o/r"}, "no name"),
    (7, {"url": "https://github.com/o/r"}, "no name"),
    ("a\nb", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("a\rb", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("a\x1bb", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("a\x85b", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("a\u2028b", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("a\x7fb", {"url": "https://github.com/o/r"}, "unsafe name"),
    (f"u:{PW}@github.com/o/r", {"url": "https://github.com/o/r"}, "unsafe name"),
    ("ok", "https://github.com/o/ok", "not an object"),
    ("ok", {}, "url is not http(s)"),
    ("ok", {"url": None}, "url is not http(s)"),
    ("ok", {"url": 7}, "url is not http(s)"),
    ("ok", {"url": f"ssh://u:{PW}@github.com/o/r"}, "url is not http(s)"),
    ("ok", {"url": f"git@github.com:o/r.git"}, "url is not http(s)"),
    ("ok", {"url": "ext::sh -c id"}, "url is not http(s)"),
    ("ok", {"url": "file:///etc"}, "url is not http(s)"),
    ("ok", {"url": " https://github.com/o/r"}, "url is not http(s)"),
    ("ok", {"url": "https://github.com/o/r x"}, "unsafe url"),
    ("ok", {"url": "https://github.com/o/r\n"}, "unsafe url"),
    ("ok", {"url": "https://github.com/o/r\x00"}, "unsafe url"),
])
def test_daily_refusal(name, info, reason):
    assert ia._daily_refusal(name, info) == reason


@pytest.mark.parametrize("url", [f"HTTPS://u:{PW}@github.com/o/r", f"Http://u:{PW}@github.com/o/r",
                                 f"hTTp://{PW}@github.com/o/r", f"HTTP://u:{PW}@h/r"])
def test_upper_case_scheme_with_a_password_is_left_out_by_name(url, caplog):
    caplog.set_level(logging.DEBUG)
    kept = ia._daily_repos([("svc", {"url": url})])
    assert kept == {}
    assert "Left out of the daily list: 'svc' (url is not http(s))" in caplog.text
    assert PW not in caplog.text


def test_any_request_model_failure_is_a_refusal_by_name(monkeypatch, caplog):
    import models

    class Strict(models.InvestigateSingleRepoRequest):
        def __init__(self, **kw):
            raise ValueError(f"model text quoting {kw['repo_url']}")

    monkeypatch.setattr(models, "InvestigateSingleRepoRequest", Strict)
    caplog.set_level(logging.DEBUG)
    url = f"https://u:{PW}@github.com/o/r"
    assert ia._daily_refusal("svc", {"url": url}) == "not a valid run request"
    assert ia._daily_repos([("svc", {"url": url})]) == {}
    assert PW not in caplog.text


def test_a_bad_type_is_refused_by_the_model():
    assert ia._daily_refusal("svc", {"url": "https://github.com/o/r", "type": ["x"]}) == "not a valid run request"


@pytest.mark.parametrize("enabled", [False, "false", "FALSE", " false ", "\tFalse\n", 0, Decimal(0), 0.0, None, "", "  "])
def test_false_like_enabled_is_left_out(enabled):
    assert ia._daily_refusal("ok", {"url": "https://github.com/o/ok", "enabled": enabled}) == "not enabled"


@pytest.mark.parametrize("enabled", [True, "true", " true ", "TRUE", 1, Decimal(1), "yes", "1", "0", "on", "no"])
def test_anything_else_is_enabled_as_the_ui_shows_it(enabled):
    """reposwarm-api shows every value but boolean false as enabled; the rule also drops 0, null and ""."""
    assert ia._daily_refusal("ok", {"url": "https://github.com/o/ok", "enabled": enabled}) is None


def test_missing_enabled_is_enabled():
    assert ia._daily_refusal("ok", {"url": "https://github.com/o/ok"}) is None


def test_daily_repos_keeps_url_and_type_and_logs_refusals_by_name_only(caplog):
    caplog.set_level(logging.DEBUG)
    entries = [("b", {"url": "https://github.com/o/b", "type": "backend", "description": "x", "enabled": True}),
               ("a", {"url": f"ssh://u:{PW}@github.com/o/a"}),
               ("_comment", "a comment"),
               ("_config", {"url": "https://github.com/o/c"}),
               (f"u:{PW}@h", {"url": "https://github.com/o/r"})]

    repos = ia._daily_repos(entries)

    assert repos == {"b": {"url": "https://github.com/o/b", "type": "backend"}}
    assert "Left out of the daily list: 'a' (url is not http(s))" in caplog.text
    assert "Left out of the daily list: '***@h' (unsafe name)" in caplog.text
    assert "_comment" not in caplog.text and "_config" not in caplog.text
    no_secret(caplog, repos)


# ---------- the table read ----------

def test_scan_asks_only_for_the_fields_it_needs_and_reads_every_page():
    t = FakeTable([repo_row(f"r{i}") for i in range(5)], page_size=2, empty_pages=(1,))

    rows = client_with(t).list_registered_repos()

    assert sorted(r["repository_name"] for r in rows) == ["r0", "r1", "r2", "r3", "r4"]
    assert t.calls[0]["projection"] == "#n, #u, #e"
    assert set(t.calls[0]["names"].values()) == {"repository_name", "url", "enabled"}
    assert len(t.calls) == 4  # the empty middle page did not end the read
    assert set(rows[0]) <= {"repository_name", "url", "enabled"}


def test_list_registered_repos_stops_at_its_deadline():
    t = FakeTable([repo_row(f"r{i}") for i in range(10)], page_size=1, delay=0.05)

    with pytest.raises(TimeoutError):
        client_with(t).list_registered_repos(deadline=time.monotonic() + 0.12)
    assert len(t.calls) < 10


ROWS = [
    repo_row("mine", enabled=True),
    repo_row("no-enabled-field"),
    repo_row("one", enabled=Decimal(1)),
    repo_row("off", enabled=False),
    repo_row("off-text", enabled=" false "),
    repo_row("off-zero", enabled=Decimal(0)),
    repo_row("off-null", enabled=None),
    repo_row("ssh", url=f"ssh://git:{PW}@github.com/o/ssh"),
    repo_row("", url="https://github.com/o/empty-name"),
    {"repository_name": "_prompt_hl_overview", "analysis_timestamp": 0, "content": "x"},
    {"repository_name": "_config", "analysis_timestamp": 0},
    {"repository_name": "_lease_abc", "analysis_timestamp": -1},
    {"repository_name": "mine", "analysis_timestamp": 1765000000, "latest_commit": "a" * 40},
]


async def test_table_source_returns_the_rows_that_pass_the_rule(table, caplog):
    caplog.set_level(logging.DEBUG)
    table(ROWS)

    data = await ia.read_repos_config()

    assert data == {"repositories": {"mine": {"url": "https://github.com/o/mine"},
                                     "no-enabled-field": {"url": "https://github.com/o/no-enabled-field"},
                                     "one": {"url": "https://github.com/o/one"}}}
    assert not SAMPLE & set(data["repositories"])
    no_secret(caplog, data)


async def test_http_url_with_userinfo_is_kept_but_never_logged(table, caplog):
    """Like an API single run, the URL goes to the run as given; no log line of this read shows it."""
    caplog.set_level(logging.DEBUG)
    table([repo_row("priv", url=f"https://u:{PW}@git.local/o/priv")])

    data = await ia.read_repos_config()

    assert data["repositories"]["priv"]["url"] == f"https://u:{PW}@git.local/o/priv"
    assert PW not in caplog.text


async def test_read_works_while_the_default_pool_is_saturated(table):
    """Model calls and clones fill the default pool; the repo read has a thread of its own."""
    import concurrent.futures
    import threading
    table(ROWS)
    loop = asyncio.get_running_loop()
    busy = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    release = threading.Event()
    loop.set_default_executor(busy)
    try:
        hogs = [loop.run_in_executor(None, release.wait) for _ in range(2)]
        data = await asyncio.wait_for(ia.read_repos_config(), 5)
        assert set(data["repositories"]) == {"mine", "no-enabled-field", "one"}
    finally:
        release.set()
        await asyncio.gather(*hogs)
        busy.shutdown(wait=True)


async def test_empty_registered_list_runs_nothing(table):
    table([])

    assert await ia.read_repos_config() == {"repositories": {}}


async def test_table_error_does_not_fall_back_to_repos_json_and_hides_userinfo(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")

    def broken():
        raise RuntimeError(f"no credentials for https://u:{PW}@dynamodb.local")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", broken)

    data = await ia.read_repos_config()

    assert "error" not in data  # the workflow's error path would end the daily workflow
    assert data == {"repositories": {}, "warning": "Could not read the registered repos from the table: "
                                                   "RuntimeError: no credentials for https://***@dynamodb.local"}
    no_secret(caplog, data)


async def test_slow_table_read_returns_no_repos_within_the_budget(table, monkeypatch):
    monkeypatch.setattr(ia, "REPOS_READ_BUDGET_SECONDS", 0.5)
    table([repo_row("mine")], delay=3)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    tick = asyncio.ensure_future(ticker())
    started = time.monotonic()
    data = await ia.read_repos_config()
    took = time.monotonic() - started
    tick.cancel()

    assert data == {"repositories": {}, "warning": "Reading the registered repos from the table took longer than 0.5 s"}
    assert took < 1.5
    assert ticks >= 5  # the scan ran off the event loop


async def test_many_slow_pages_stop_at_the_scan_deadline(table, monkeypatch):
    monkeypatch.setattr(ia, "REPOS_READ_BUDGET_SECONDS", 0.3)
    t = table([repo_row(f"r{i}") for i in range(50)], page_size=1, delay=0.05)

    data = await ia.read_repos_config()

    assert data["repositories"] == {} and "took longer than 0.3 s" in data["warning"]
    await asyncio.sleep(0.2)
    assert len(t.calls) < 15  # the thread stopped reading pages after the deadline


def test_budget_fits_the_activity_timeout():
    """read_repos_config has start_to_close 30 s in InvestigateReposWorkflow; leave room for set-up."""
    import inspect
    from workflows import investigate_repos_workflow as wf
    src = inspect.getsource(wf.InvestigateReposWorkflow._run_investigation)
    call = src[src.index("read_repos_config,"):]
    assert "start_to_close_timeout=timedelta(seconds=30)" in call[:200]
    assert ia.REPOS_READ_BUDGET_SECONDS <= 20


# ---------- the source ----------

@pytest.mark.parametrize("value", [None, "", "table", " TABLE "])
async def test_table_source_with_dynamodb_storage(table, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("REPOS_SOURCE", value)
    table([repo_row("mine")])

    assert await ia.read_repos_config() == {"repositories": {"mine": {"url": "https://github.com/o/mine"}}}


@pytest.mark.parametrize("storage_env", [{"PROMPT_CONTEXT_STORAGE": "file"},
                                         {"PROMPT_CONTEXT_STORAGE": "auto"},
                                         {}])
async def test_file_storage_without_repos_source_makes_no_aws_call(monkeypatch, storage_env):
    for name in ("REPOS_SOURCE", "PROMPT_CONTEXT_STORAGE", "DYNAMODB_ENDPOINT", "DYNAMODB_TABLE_NAME",
                 "DYNAMODB_TABLE", "ECS_CONTAINER_METADATA_URI", "AWS_ACCESS_KEY_ID", "AWS_PROFILE",
                 "TEMPORAL_WORKER"):
        monkeypatch.delenv(name, raising=False)
    for k, v in storage_env.items():
        monkeypatch.setenv(k, v)
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("AWS client in file mode"))
    monkeypatch.setattr(boto3, "resource", lambda *a, **k: pytest.fail("AWS resource in file mode"))
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: pytest.fail("table read in file mode"))

    data = await ia.read_repos_config()

    assert set(data["repositories"]) == SAMPLE and SAMPLE


async def test_auto_storage_with_a_dynamodb_endpoint_reads_the_table(table, monkeypatch):
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "auto")
    monkeypatch.setenv("DYNAMODB_ENDPOINT", "http://localhost:8000")  # the CLI's local stack
    table([repo_row("mine")])

    assert set((await ia.read_repos_config())["repositories"]) == {"mine"}


async def test_file_source_reads_repos_json_through_the_rule(monkeypatch):
    monkeypatch.setenv("REPOS_SOURCE", "file")
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: pytest.fail("table read in file mode"))

    data = await ia.read_repos_config()

    assert set(data["repositories"]) == SAMPLE and SAMPLE
    assert all(set(v) <= {"url", "type"} for v in data["repositories"].values())


async def test_file_source_applies_the_rule(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("REPOS_SOURCE", "file")
    monkeypatch.setattr(ia, "_read_repos_file", lambda: {"repositories": {
        "good": {"url": "https://github.com/o/good", "type": "backend"},
        "bad": {"url": f"ssh://u:{PW}@github.com/o/bad"},
        "off": {"url": "https://github.com/o/off", "enabled": False}}})

    data = await ia.read_repos_config()

    assert data["repositories"] == {"good": {"url": "https://github.com/o/good", "type": "backend"}}
    no_secret(caplog, data)


@pytest.mark.parametrize("value", ["files", "dynamodb", "yes", f"https://u:{PW}@x"])
async def test_unknown_source_is_a_warning_and_reads_nothing(monkeypatch, caplog, value):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("REPOS_SOURCE", value)
    monkeypatch.setattr(dynamodb_client, "get_dynamodb_client", lambda: pytest.fail("table read"))
    monkeypatch.setattr(ia, "_read_repos_file", lambda: pytest.fail("file read"))

    data = await ia.read_repos_config()

    assert data["repositories"] == {} and "error" not in data
    assert data["warning"].startswith("REPOS_SOURCE must be 'table' or 'file', got ")
    no_secret(caplog, data)


@pytest.mark.parametrize("value", [None, "table", "bogus"])
async def test_update_repos_list_does_not_refresh_repos_json_unless_file(monkeypatch, value):
    monkeypatch.setenv("PROMPT_CONTEXT_STORAGE", "dynamodb")
    if value is None:
        monkeypatch.delenv("REPOS_SOURCE", raising=False)
    else:
        monkeypatch.setenv("REPOS_SOURCE", value)
    monkeypatch.setattr(ia, "_update_repos_from_github", lambda: pytest.fail("refreshed repos.json"))

    assert (await ia.update_repos_list())["status"] == "skipped"


@pytest.mark.parametrize("env", [{"REPOS_SOURCE": "file"}, {"PROMPT_CONTEXT_STORAGE": "file"}])
async def test_update_repos_list_refreshes_in_file_mode(monkeypatch, env):
    monkeypatch.delenv("REPOS_SOURCE", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for flag in ("CODECOMMIT_ENABLED", "GITLAB_ENABLED", "BITBUCKET_ENABLED", "AZURE_DEVOPS_ENABLED"):
        monkeypatch.delenv(flag, raising=False)

    async def fake():
        return {"status": "success", "message": "fake"}
    monkeypatch.setattr(ia, "_update_repos_from_github", fake)

    assert (await ia.update_repos_list())["status"] == "success"


# ---------- the scrubber ----------

@pytest.mark.parametrize("text, want", [
    (f"https://u:{PW}@h/o/r", "https://***@h/o/r"),
    (f"see ssh://git:{PW}@github.com/o/r.git now", "see ssh://***@github.com/o/r.git now"),
    (f"git:{PW}@github.com:o/r.git", "***@github.com:o/r.git"),
    (f"https://u:p@{PW}@h/x", "https://***@h/x"),
    (f"input_value='https://u:{PW}@h'", "input_value='https://***@h'"),
    ("https://github.com/o/r", "https://github.com/o/r"),
])
def test_without_userinfo(text, want):
    from utils.log_safety import without_userinfo
    assert without_userinfo(text) == want


@pytest.mark.parametrize("hostile", ["://" * 5000, "a://b" * 5000, ("x" * 50 + "@") * 1000, "@" * 20000])
def test_without_userinfo_is_fast_on_hostile_text(hostile):
    from utils.log_safety import without_userinfo
    started = time.monotonic()
    without_userinfo(hostile)
    assert time.monotonic() - started < 0.1
