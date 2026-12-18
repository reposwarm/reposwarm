"""src/worker.py's start-up check reports the identity the worker really takes: a name of its own
per process unless TEMPORAL_IDENTITY is set, and an empty value counts as unset (AUD-CORE-12)."""

import logging
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))

import worker  # noqa: E402

OWN_NAME = "investigate-worker-<hostname>-<pid>-<6 random hex>"


def identity_line(env, caplog):
    """The 'Temporal identity' line validate_environment logs under this environment."""
    with patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1", **env}, clear=True):
        with patch("boto3.client"), caplog.at_level(logging.INFO, logger=worker.logger.name):
            worker.validate_environment()
    [line] = [r.getMessage() for r in caplog.records if "Temporal identity" in r.getMessage()]
    return line


@pytest.mark.parametrize("env", [{}, {"TEMPORAL_IDENTITY": ""}], ids=["unset", "empty"])
def test_without_an_identity_the_check_names_the_per_process_default(env, caplog):
    assert OWN_NAME in identity_line(env, caplog)


def test_a_set_identity_is_reported_as_it_is(caplog):
    assert identity_line({"TEMPORAL_IDENTITY": "worker-a"}, caplog).endswith("Temporal identity: worker-a")


def test_the_docstring_gives_the_same_default_and_does_not_require_a_region():
    doc = worker.main.__doc__
    required, optional = doc.split("Optional environment variables:")
    assert f"TEMPORAL_IDENTITY: Worker identity (default: {OWN_NAME})" in optional
    assert "REGION" not in required
    assert "AWS_DEFAULT_REGION" in optional and "AWS_REGION" in optional
