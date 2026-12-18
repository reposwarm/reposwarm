"""Every DynamoDB setting the example env files and the get-started wizard write is one the
worker reads; a name it does not read is silently ignored (AUD-CORE-10)."""

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = ["env.example", "env.local.example", ".env.example", "scripts/get-started.sh"]


def names_read_by_the_worker():
    """Every name that stands in quotes in src/, as in os.environ.get('DYNAMODB_ENDPOINT')."""
    source = "\n".join(path.read_text() for path in (REPO / "src").rglob("*.py"))
    return set(re.findall(r"""['"]([A-Z][A-Z0-9_]*)['"]""", source))


@pytest.mark.parametrize("example", EXAMPLES)
def test_every_dynamodb_name_in_an_example_is_read_by_the_worker(example):
    written = set(re.findall(r"[A-Z0-9_]*DYNAMODB_[A-Z0-9_]+", (REPO / example).read_text()))
    assert written, f"{example} names no DynamoDB setting: is this test still looking at the right file?"
    assert written - names_read_by_the_worker() == set()
