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
from typing import Any
from pathlib import Path
import threading
import time

# Configure logging immediately
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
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


def build_workers(client, task_queue: str, activities: list, repo_activities: list = REPO_ACTIVITIES) -> list:
    """The shared-queue worker, the clone-queue worker, and the worker for this process's own queue.

    A clone lives on this process's disk; the clone activity reports the own
    queue and the workflow runs that run's clone-reading steps there (CORE-12).
    """
    from workflows.investigate_single_repo_workflow import clone_task_queue
    own_queue = worker_task_queue(task_queue)
    clone_location.WORKER_TASK_QUEUE = own_queue
    logger.info(f"  Own task queue (steps that read this worker's clones): {own_queue}")
    return [
        Worker(client, task_queue=task_queue,
               workflows=[InvestigateReposWorkflow, InvestigateSingleRepoWorkflow], activities=activities),
        Worker(client, task_queue=clone_task_queue(task_queue), activities=[clone_repository_activity]),
        Worker(client, task_queue=own_queue, activities=repo_activities),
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
    # Build a unique worker identity using hostname and PID
    # This allows multiple workers (via docker compose --scale) to be
    # distinguishable in Temporal's worker list for debugging.
    import socket
    default_identity = f"investigate-worker-{socket.gethostname()}-{os.getpid()}"
    
    config = {
        'server_url': os.getenv('TEMPORAL_SERVER_URL', 'localhost:7233'),
        'namespace': os.getenv('TEMPORAL_NAMESPACE', 'default'),
        'task_queue': os.getenv('TEMPORAL_TASK_QUEUE', 'investigate-task-queue'),
        'identity': os.getenv('TEMPORAL_IDENTITY', default_identity),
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
    """Main function to run the Temporal worker for investigation workflows."""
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
        logger.info(f"  Identity: {config['identity']}")
        
        client = await Client.connect(
            config['server_url'],
            namespace=config['namespace'],
            identity=config['identity'],
            data_converter=pydantic_data_converter,
            **connection_kwargs
        )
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
        
        workers = build_workers(client, config['task_queue'], all_activities)
        logger.info("✓ Worker instances created successfully!")
        
        logger.info("Step 6: Starting worker run loop...")
        logger.info("=" * 60)
        logger.info("TEMPORAL WORKER IS RUNNING")
        logger.info(f"Listening on task queue: {config['task_queue']}")
        logger.info("Waiting for workflows...")
        logger.info("=" * 60)
        
        # Both, or neither: if one stops with an error the process exits.
        await asyncio.gather(*(w.run() for w in workers))
        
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
    except KeyboardInterrupt:
        print("Worker stopped by user", flush=True)
        sys.exit(0)
    except Exception as e:
        print(f"FATAL ERROR: {e}", flush=True)
        print(f"Error type: {type(e).__name__}", flush=True)
        import traceback
        traceback.print_exc()
        sys.exit(1) 