"""
Tests for worker identity uniqueness when scaling.

Verifies that each worker gets a unique identity by default (hostname + PID),
enabling docker compose --scale worker=N to create distinguishable workers
in Temporal's worker list.
"""

import os
import re
import sys
import socket
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'src'))


def _get_temporal_config():
    """Import get_temporal_config with mocked temporalio to avoid import errors."""
    # The investigate_worker module imports temporalio at module level.
    # Mock it to avoid needing the full temporalio package in unit tests.
    import importlib
    from unittest.mock import MagicMock

    # The real package when installed: a mocked 'temporalio' is not a package,
    # so the worker's other temporalio imports failed when this file ran alone.
    try:
        import temporalio.client, temporalio.service, temporalio.worker  # noqa: F401
        import temporalio.contrib.pydantic  # noqa: F401
    except ImportError:
        pass

    # Ensure temporalio modules are mocked if not available
    temporalio_mocks = {}
    modules_to_mock = [
        'temporalio', 'temporalio.worker', 'temporalio.client',
        'temporalio.contrib', 'temporalio.contrib.pydantic',
        'temporalio.contrib.pydantic.pydantic_data_converter',
        'temporalio.common', 'temporalio.exceptions',
    ]
    for mod in modules_to_mock:
        if mod not in sys.modules:
            temporalio_mocks[mod] = MagicMock()
            sys.modules[mod] = temporalio_mocks[mod]

    try:
        # Force reimport to pick up env changes
        if 'investigate_worker' in sys.modules:
            importlib.reload(sys.modules['investigate_worker'])
        from investigate_worker import get_temporal_config
        return get_temporal_config()
    finally:
        # Clean up mocks
        for mod in temporalio_mocks:
            if sys.modules.get(mod) is temporalio_mocks[mod]:
                del sys.modules[mod]


class TestWorkerIdentity:
    """Tests for unique worker identity generation."""

    def test_default_identity_includes_hostname(self):
        """Default worker identity should include the hostname."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TEMPORAL_IDENTITY', None)
            config = _get_temporal_config()

        hostname = socket.gethostname()
        assert hostname in config['identity'], (
            f"Expected hostname '{hostname}' in identity '{config['identity']}'. "
            "Without unique identity, scaled workers are indistinguishable in Temporal."
        )

    def test_default_identity_includes_pid(self):
        """Default worker identity should include the PID."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TEMPORAL_IDENTITY', None)
            config = _get_temporal_config()

        pid = str(os.getpid())
        assert pid in config['identity'], (
            f"Expected PID '{pid}' in identity '{config['identity']}'. "
            "PID ensures uniqueness even on the same host."
        )

    def test_default_identity_starts_with_prefix(self):
        """Default identity should start with 'investigate-worker-'."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TEMPORAL_IDENTITY', None)
            config = _get_temporal_config()

        assert config['identity'].startswith('investigate-worker-'), (
            f"Expected identity to start with 'investigate-worker-', got '{config['identity']}'"
        )

    def test_explicit_identity_overrides_default(self):
        """TEMPORAL_IDENTITY env var should override the generated default."""
        with patch.dict(os.environ, {'TEMPORAL_IDENTITY': 'my-custom-worker'}):
            config = _get_temporal_config()

        assert config['identity'] == 'my-custom-worker', (
            f"Expected 'my-custom-worker', got '{config['identity']}'. "
            "Explicit TEMPORAL_IDENTITY should take priority."
        )


class TestWorkerSecretLogging:
    """core-15: no part of TEMPORAL_API_KEY may reach the logs."""

    def test_api_key_is_not_logged(self, caplog):
        import logging
        # Every 4-char run of this key holds a `~`, which no host name, PID, hex suffix or other log line
        # here holds, so a run can only be in the log if the key itself was logged (no chance match:
        # the old key's `0123456789abcdef` matched a PID such as 2345).
        key = 'tm~SEC~RET~KEY~Z9q~W7x~0a1'
        assert all('~' in key[i:i + 4] for i in range(len(key) - 3))
        caplog.set_level(logging.DEBUG)
        with patch.dict(os.environ, {'TEMPORAL_API_KEY': key}):
            config = _get_temporal_config()
        assert config['api_key'] == key
        logged = caplog.text
        assert 'API Key Present: True' in logged
        for i in range(len(key) - 3):
            assert key[i:i + 4] not in logged, f"API key fragment {key[i:i + 4]!r} was logged"


ROOT = os.path.join(os.path.dirname(__file__), '..', '..')


class TestOneIdentityPerWorker:
    """CORE-15: every container of the image polled as 'investigate-worker', so the API counted 3 workers as 1."""

    def test_image_sets_no_identity(self):
        dockerfile = open(os.path.join(ROOT, 'Dockerfile')).read()
        assert 'ENV TEMPORAL_IDENTITY' not in dockerfile

    def test_empty_identity_counts_as_unset(self):
        with patch.dict(os.environ, {'TEMPORAL_IDENTITY': ''}):
            config = _get_temporal_config()
        assert re.fullmatch(rf"investigate-worker-{re.escape(socket.gethostname())}-{os.getpid()}-[0-9a-f]{{6}}",
                            config['identity']), config['identity']

    def test_same_hostname_and_pid_still_differ(self):
        """Two containers can share a hostname and a PID (PID 7 under tini): the random suffix tells them apart."""
        os.environ.pop('TEMPORAL_IDENTITY', None)
        identities = {_get_temporal_config()['identity'] for _ in range(20)}
        assert len(identities) == 20


class TestIdentityLoggedOnce:
    """R6-6 (AWS e2e run 6): each worker start logged its Identity: line twice."""

    def test_one_identity_line_per_start(self, caplog):
        import asyncio
        import logging
        _get_temporal_config()
        import investigate_worker

        async def never(*args, **kwargs):
            await asyncio.sleep(3600)

        async def start():
            stop = asyncio.Event()
            stop.set()  # stopped while connecting: serve returns before any work
            return await investigate_worker.serve(stop)

        with patch.object(investigate_worker.Client, 'connect', never), caplog.at_level(logging.INFO):
            assert asyncio.run(start()) == 0
        lines = [r.getMessage() for r in caplog.records if 'Identity:' in r.getMessage()]
        assert len(lines) == 1, lines


class TestImageInit:
    """CORE-15: the worker ran as PID 1 with no init, so orphaned git children stayed zombies."""

    def test_tini_is_the_entrypoint(self):
        dockerfile = open(os.path.join(ROOT, 'Dockerfile')).read()
        assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in dockerfile
        assert "tini --version 2>&1 | grep -q 'tini version 0\\.19\\.0'" in dockerfile
        assert dockerfile.rstrip().endswith('CMD ["python", "-m", "investigate_worker"]')


class TestShutdownGrace:
    """WORKER_SHUTDOWN_GRACE_SECONDS: a whole number in 0..50, else the default 30."""

    @pytest.mark.parametrize("raw, expected", [
        (None, 30), ("", 30), ("  ", 30), ("12", 12), (" 12 ", 12), ("0", 0), ("50", 50),
        ("-5", 0), ("51", 50), ("90", 50), ("99999999999999999999", 50),
        ("abc", 30), ("1.5", 30), ("1e3", 30), ("30s", 30),
    ])
    def test_values(self, raw, expected):
        _get_temporal_config()  # imports investigate_worker with the mocks
        import investigate_worker
        env = {} if raw is None else {'WORKER_SHUTDOWN_GRACE_SECONDS': raw}
        with patch.dict(os.environ, env):
            if raw is None:
                os.environ.pop('WORKER_SHUTDOWN_GRACE_SECONDS', None)
            assert investigate_worker.shutdown_grace_seconds() == expected

    def test_largest_grace_and_report_time_fit_the_templates_stop_timeout(self):
        _get_temporal_config()
        import investigate_worker
        # ECS stopTimeout and the Helm terminationGracePeriodSeconds are 120 s. A hung
        # clone reports at grace + 65 s (measured 65.2 s); the report window is 70 s.
        assert investigate_worker.MAX_SHUTDOWN_GRACE_SECONDS + investigate_worker.SHUTDOWN_REPORT_SECONDS <= 120
        assert investigate_worker.DEFAULT_SHUTDOWN_GRACE_SECONDS <= investigate_worker.MAX_SHUTDOWN_GRACE_SECONDS
