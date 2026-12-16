import sys
import os

# Immediate startup logging
print("=" * 60, flush=True)
print("INVESTIGATE WORKER STARTING UP", flush=True)
print(f"Python executable: {sys.executable}", flush=True)
print(f"Python version: {sys.version}", flush=True)
print(f"Current working directory: {os.getcwd()}", flush=True)
print(f"Script path: {os.path.abspath(__file__)}", flush=True)
print("Environment variables:", flush=True)
print(f"  PROMPT_CONTEXT_STORAGE: {os.environ.get('PROMPT_CONTEXT_STORAGE', 'NOT SET')}", flush=True)
print(f"  SKIP_DYNAMODB_CHECK: {os.environ.get('SKIP_DYNAMODB_CHECK', 'NOT SET')}", flush=True)
print(f"  LOCAL_TESTING: {os.environ.get('LOCAL_TESTING', 'NOT SET')}", flush=True)
print("=" * 60, flush=True)

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import asyncio
import logging
import signal
from datetime import timedelta
from typing import Any, Optional
from pathlib import Path
import threading
import time

# Configure logging immediately. Every line, SDK tracebacks included, goes out with no URL
# userinfo (a repo name or workflow id typed as a URL, a library's error text).
from utils.log_safety import UserinfoFilter
_log_handler = logging.StreamHandler(sys.stdout)
_log_handler.addFilter(UserinfoFilter())
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[_log_handler]
)
logger = logging.getLogger(__name__)

logger.info("Starting imports...")
try:
    from temporalio.client import Client
    logger.info("  ✓ Imported temporalio.client.Client")
except ImportError as e:
    logger.error(f"  ✗ Failed to import temporalio.client.Client: {e}")
    raise

try:
    from temporalio.worker import Worker
    logger.info("  ✓ Imported temporalio.worker.Worker")
except ImportError as e:
    logger.error(f"  ✗ Failed to import temporalio.worker.Worker: {e}")
    raise

try:
    from temporalio.service import TLSConfig
    logger.info("  ✓ Imported temporalio.service.TLSConfig")
except ImportError as e:
    logger.error(f"  ✗ Failed to import temporalio.service.TLSConfig: {e}")
    raise

try:
    from temporalio.contrib.pydantic import pydantic_data_converter
    logger.info("  ✓ Imported temporalio.contrib.pydantic.pydantic_data_converter")
except ImportError as e:
    logger.error(f"  ✗ Failed to import temporalio.contrib.pydantic.pydantic_data_converter: {e}")
    raise

try:
    from workflows.investigate_repos_workflow import InvestigateReposWorkflow
    logger.info("  ✓ Imported InvestigateReposWorkflow")
except ImportError as e:
    logger.error(f"  ✗ Failed to import InvestigateReposWorkflow: {e}")
    raise

try:
    from workflows.investigate_single_repo_workflow import InvestigateSingleRepoWorkflow
    logger.info("  ✓ Imported InvestigateSingleRepoWorkflow")
except ImportError as e:
    logger.error(f"  ✗ Failed to import InvestigateSingleRepoWorkflow: {e}")
    raise


try:
    from activities.investigate_activities import (
    save_to_arch_hub,
    read_repos_config,
    list_open_single_runs,
    update_repos_list,
    save_prompt_context_activity,
    analyze_with_claude_context,
    retrieve_all_results_activity,
    clone_repository_activity,
    analyze_repository_structure_activity,
    get_prompts_config_activity,
    read_prompt_file_activity,
    write_analysis_result_activity,
    cleanup_repository_activity,
    read_dependencies_activity,
    cache_dependencies_activity
)
    logger.info("  ✓ Imported investigate activities")
except ImportError as e:
    logger.error(f"  ✗ Failed to import investigate activities: {e}")
    raise

try:
    from activities.investigation_cache_activities import (
        check_if_repo_needs_investigation,
        save_investigation_metadata
    )
    logger.info("  ✓ Imported investigation cache activities")
except ImportError as e:
    logger.error(f"  ✗ Failed to import investigation cache activities: {e}")
    raise

try:
    from activities.dynamodb_health_check_activity import (
        check_dynamodb_health,
        cleanup_old_health_checks
    )
    logger.info("  ✓ Imported DynamoDB health check activities")
except ImportError as e:
    logger.error(f"  ✗ Failed to import DynamoDB health check activities: {e}")
    raise

from activities import clone_location

logger.info("All imports successful!")

# The steps that read the clone. They are also polled on the shared queue, for
# runs that are not pinned (started before CORE-12, or cloned by an older worker).
REPO_ACTIVITIES = [
    check_if_repo_needs_investigation,
    analyze_repository_structure_activity,
    read_dependencies_activity,
    save_prompt_context_activity,
    write_analysis_result_activity,
    cleanup_repository_activity,
]


def worker_task_queue(task_queue: str) -> str:
    """A queue only this process polls. Random, not the identity: TEMPORAL_IDENTITY
    is the same in every container of the image."""
    import uuid
    return f"{task_queue}-worker-{uuid.uuid4().hex}"


# On SIGTERM/SIGINT the worker stops polling at once; work in flight gets this
# many seconds to finish, then it is cancelled and reported back as failed, so
# Temporal retries it on another worker after its retry interval instead of
# after the step's whole start-to-close timeout (up to 15 min). The templates
# give a worker 120 s between SIGTERM and SIGKILL: grace + SHUTDOWN_REPORT_SECONDS
# must fit in that, so the grace is capped at 50.
SHUTDOWN_GRACE_ENV = "WORKER_SHUTDOWN_GRACE_SECONDS"
DEFAULT_SHUTDOWN_GRACE_SECONDS = 30
MAX_SHUTDOWN_GRACE_SECONDS = 50
# After the grace, the time cancelled activities get to report before the
# process exits anyway. A cancelled clone kills its git commands (up to 5 s) and
# waits up to CLONE_THREAD_WAIT_SECONDS (60 s) for its thread before it reports.
SHUTDOWN_REPORT_SECONDS = 70
CLONE_HEARTBEAT_THROTTLE = timedelta(seconds=2)  # see build_workers


def shutdown_grace_seconds() -> int:
    """WORKER_SHUTDOWN_GRACE_SECONDS as a whole number in [0, MAX]; the default when unset or not a number."""
    raw = os.getenv(SHUTDOWN_GRACE_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_SHUTDOWN_GRACE_SECONDS
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning(f"{SHUTDOWN_GRACE_ENV}={raw!r} is not a whole number of seconds; "
                       f"using {DEFAULT_SHUTDOWN_GRACE_SECONDS}")
        return DEFAULT_SHUTDOWN_GRACE_SECONDS
    clamped = min(max(value, 0), MAX_SHUTDOWN_GRACE_SECONDS)
    if clamped != value:
        logger.warning(f"{SHUTDOWN_GRACE_ENV}={value} is outside 0..{MAX_SHUTDOWN_GRACE_SECONDS}; using {clamped}")
    return clamped


def install_stop_signals(stop: asyncio.Event) -> None:
    """SIGTERM (a deploy, scale-in, stop-task) and SIGINT (Ctrl-C) set stop. A second signal is only logged."""
    loop = asyncio.get_running_loop()

    def on_signal(signum: int) -> None:
        name = signal.Signals(signum).name
        if stop.is_set():
            logger.warning(f"{name} again: already stopping; work in flight keeps its grace time")
            return
        logger.info(f"{name}: stopping. No new work is taken; work in flight gets the shutdown grace")
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, on_signal, signum)


async def run_until_stopped(workers: list, stop: asyncio.Event, grace: int) -> int:
    """Run the workers until stop is set, then shut them all down. The exit code.

    Shutdown stops every poller at once, lets activities in flight run for
    grace seconds, then cancels them; the SDK reports a cancel caused by
    worker shutdown as a retryable failure. Raises when a worker stops with
    an error before any signal.
    """
    runs = [asyncio.ensure_future(w.run()) for w in workers]
    stopped = asyncio.ensure_future(stop.wait())
    done, _ = await asyncio.wait([*runs, stopped], return_when=asyncio.FIRST_COMPLETED)
    failed = next((r for r in runs if r in done), None)
    if failed is not None:
        stopped.cancel()
        await asyncio.gather(*(w.shutdown() for w in workers), return_exceptions=True)
        failed.result()  # raises the worker's error
        raise RuntimeError("a worker stopped without an error and without a signal")
    try:
        await asyncio.wait_for(asyncio.gather(*(w.shutdown() for w in workers)), grace + SHUTDOWN_REPORT_SECONDS)
    except asyncio.TimeoutError:
        logger.error(f"Work in flight did not report within {grace + SHUTDOWN_REPORT_SECONDS} s of the stop; "
                     "exiting anyway (Temporal retries it after its timeout)")
        return 1
    await asyncio.gather(*runs, return_exceptions=True)
    logger.info("Worker stopped cleanly")
    return 0


def exit_now(code: int) -> None:
    """Exit without waiting for threads: a cancelled model call or clone may still run in one."""
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def build_workers(client, task_queue: str, activities: list, repo_activities: list = REPO_ACTIVITIES,
                  grace: Optional[int] = None) -> list:
    """The shared-queue worker, the clone-queue worker, and the worker for this process's own queue.

    A clone lives on this process's disk; the clone activity reports the own
    queue and the workflow runs that run's clone-reading steps there (CORE-12).
    """
    from workflows.investigate_single_repo_workflow import clone_task_queue
    grace = shutdown_grace_seconds() if grace is None else grace
    options = {"graceful_shutdown_timeout": timedelta(seconds=grace)}
    # The workers that take the clone (its own queue, and the shared queue after the 2 min
    # fallback) send heartbeats at most this far apart. Temporal delivers a cancel to a running
    # activity only in a heartbeat reply, and with no heartbeat timeout the SDK would wait 30 s.
    clone_options = {**options, "default_heartbeat_throttle_interval": CLONE_HEARTBEAT_THROTTLE}
    own_queue = worker_task_queue(task_queue)
    clone_location.WORKER_TASK_QUEUE = own_queue
    logger.info(f"  Own task queue (steps that read this worker's clones): {own_queue}")
    return [
        Worker(client, task_queue=task_queue,
               workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow], activities=activities,
               **clone_options),
        Worker(client, task_queue=clone_task_queue(task_queue), activities=[clone_repository_activity],
               **clone_options),
        Worker(client, task_queue=own_queue, activities=repo_activities, **options),
    ]

# Health check file for ECS
HEALTH_FILE = Path("/tmp/worker_health")

def update_health_file():
    """Update the health check file to indicate the worker is alive."""
    try:
        HEALTH_FILE.touch()
        logger.debug(f"Updated health file: {HEALTH_FILE}")
    except Exception as e:
        logger.error(f"Failed to update health file: {e}")

def health_check_thread():
    """Background thread that updates the health file periodically."""
    logger.info("Starting health check thread...")
    while True:
        update_health_file()
        time.sleep(10)  # Update every 10 seconds

def get_temporal_config():
    """Get Temporal configuration from environment variables."""
    # One identity per process, so each worker shows on its own in Temporal's
    # poller list and the API's worker count. Hostname and PID can repeat across
    # containers (same hostname, PID 7 under tini), hence the random suffix. An
    # operator's TEMPORAL_IDENTITY still wins; an empty one counts as unset.
    import socket
    import uuid
    default_identity = f"investigate-worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    
    config = {
        'server_url': os.getenv('TEMPORAL_SERVER_URL', 'localhost:7233'),
        'namespace': os.getenv('TEMPORAL_NAMESPACE', 'default'),
        'task_queue': os.getenv('TEMPORAL_TASK_QUEUE', 'investigate-task-queue'),
        'identity': os.getenv('TEMPORAL_IDENTITY') or default_identity,
        'api_key': os.getenv('TEMPORAL_API_KEY'),  # Get API key from environment
    }
    
    # Log the configuration (masking sensitive data)
    logger.info("=" * 60)
    logger.info("TEMPORAL CONFIGURATION:")
    logger.info(f"  Server URL: {config['server_url']}")
    logger.info(f"  Namespace: {config['namespace']}")
    logger.info(f"  Task Queue: {config['task_queue']}")
    logger.info(f"  Identity: {config['identity']}")
    logger.info(f"  API Key Present: {bool(config['api_key'])}")
    if config['api_key']:
        logger.info(f"  API Key Length: {len(config['api_key'])} chars")
    logger.info("=" * 60)
    
    return config

async def main():
    """Run the worker until SIGTERM/SIGINT, then exit the process (see run_until_stopped)."""
    stop = asyncio.Event()
    install_stop_signals(stop)
    try:
        code = await serve(stop)
    except Exception:
        code = 1  # serve logged it
    exit_now(code)


async def serve(stop: asyncio.Event) -> int:
    """Connect, run the workers until stop is set; the exit code."""
    logger.info("=" * 60)
    logger.info("STARTING TEMPORAL WORKER")
    logger.info(f"Python version: {sys.version}")
    logger.info(f"Current directory: {os.getcwd()}")
    logger.info(f"Script location: {os.path.abspath(__file__)}")
    logger.info("=" * 60)
    
    try:
        logger.info("Step 1: Getting Temporal configuration...")
        config = get_temporal_config()
        
        logger.info("Step 2: Preparing connection parameters...")
        logger.info(f"  Connecting to: {config['server_url']}")
        logger.info(f"  Namespace: {config['namespace']}")
        logger.info(f"  Task queue: {config['task_queue']}")
        
        # Configure connection based on server URL and whether we have an API key
        connection_kwargs: dict[str, Any] = {}
        is_localhost = config['server_url'].startswith('localhost')
        
        if not is_localhost and config['api_key']:
            logger.info("Step 3: Configuring TLS for Temporal Cloud...")
            logger.info("  Creating TLS configuration...")
            tls_config = TLSConfig()
            logger.info("  TLS configuration created successfully")
            connection_kwargs = {
                "api_key": config['api_key'],
                "tls": tls_config,
            }
            logger.info("  Connection parameters configured for Temporal Cloud")
        else:
            logger.info("Step 3: Configuring for local Temporal server...")
            if is_localhost:
                logger.info("  Detected localhost - using insecure connection (no TLS)")
            else:
                logger.info("  No API key provided, using unsecured connection")
        
        # Create client connected to server at the given address
        logger.info("Step 4: Attempting to connect to Temporal server...")
        logger.info(f"  Connection URL: {config['server_url']}")
        logger.info(f"  Namespace: {config['namespace']}")
        
        connect = asyncio.ensure_future(Client.connect(
            config['server_url'],
            namespace=config['namespace'],
            identity=config['identity'],
            data_converter=pydantic_data_converter,
            **connection_kwargs
        ))
        stopped = asyncio.ensure_future(stop.wait())
        await asyncio.wait([connect, stopped], return_when=asyncio.FIRST_COMPLETED)
        stopped.cancel()
        if stop.is_set() and not connect.done():
            connect.cancel()
            logger.info("Stopped before the connection to Temporal was made; no work was taken")
            return 0
        client = connect.result()
        logger.info("✓ Successfully connected to Temporal server!")
        
        # Start health check thread after successful connection
        logger.info("Starting health check mechanism...")
        health_thread = threading.Thread(target=health_check_thread, daemon=True)
        health_thread.start()
        update_health_file()  # Create initial health file
        logger.info("✓ Health check mechanism started")
        
        # Run the worker for investigation workflows
        logger.info("Step 5: Creating worker instance...")
        logger.info(f"  Task queue: {config['task_queue']}")
        logger.info(f"  Workflows: {[w.__name__ for w in [InvestigateReposWorkflow, InvestigateSingleRepoWorkflow]]}")
        all_activities = [
            save_to_arch_hub, 
            read_repos_config,
            list_open_single_runs,
            update_repos_list,
            save_prompt_context_activity,
            analyze_with_claude_context,
            retrieve_all_results_activity,
            clone_repository_activity,
            analyze_repository_structure_activity,
            get_prompts_config_activity,
            read_prompt_file_activity,
            write_analysis_result_activity,
            cleanup_repository_activity,
            check_if_repo_needs_investigation,
            save_investigation_metadata,
            check_dynamodb_health,
            cleanup_old_health_checks,
            read_dependencies_activity,
            cache_dependencies_activity
        ]
        logger.info(f"  Activities: {[a.__name__ for a in all_activities]}")
        
        grace = shutdown_grace_seconds()
        logger.info(f"  Shutdown grace: {grace} s ({SHUTDOWN_GRACE_ENV})")
        workers = build_workers(client, config['task_queue'], all_activities, grace=grace)
        logger.info("✓ Worker instances created successfully!")
        
        logger.info("Step 6: Starting worker run loop...")
        logger.info("=" * 60)
        logger.info("TEMPORAL WORKER IS RUNNING")
        logger.info(f"Listening on task queue: {config['task_queue']}")
        logger.info("Waiting for workflows...")
        logger.info("=" * 60)
        
        # All, or none: if one stops with an error the process exits.
        return await run_until_stopped(workers, stop, grace)
        
    except ImportError as e:
        logger.error(f"Import error - missing dependency: {str(e)}", exc_info=True)
        logger.error("Make sure all required packages are installed")
        raise
    except ConnectionError as e:
        logger.error(f"Connection error - could not connect to Temporal: {str(e)}", exc_info=True)
        logger.error("Check your Temporal server URL and network connectivity")
        raise
    except Exception as e:
        logger.error(f"Unexpected error during startup: {str(e)}", exc_info=True)
        logger.error(f"Error type: {type(e).__name__}")
        raise

if __name__ == "__main__":
    try:
        print(f"Starting worker from __main__ at {os.getcwd()}", flush=True)
        asyncio.run(main())
    except KeyboardInterrupt:  # Ctrl-C before the signal handlers are in place
        print("Worker stopped by user", flush=True)
        sys.exit(0)
    except Exception as e:
        print(f"FATAL ERROR: {e}", flush=True)
        print(f"Error type: {type(e).__name__}", flush=True)
        import traceback
        traceback.print_exc()
        sys.exit(1) 