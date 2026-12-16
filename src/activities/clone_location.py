"""Where a run's clone lives, and the error for "it is not here".

A clone sits on the local disk of the worker process that ran the clone
activity. Each worker process also polls a task queue of its own
(WORKER_TASK_QUEUE, set at start-up by investigate_worker); the clone activity
reports it, and the workflow schedules the steps that read the clone there.

Standard library and temporalio only: the workflow imports REPO_MISSING.
"""

import os
from typing import Optional

from temporalio.exceptions import ApplicationError

# Error type of the activity failure raised when the clone is not on this worker.
REPO_MISSING = "RepoMissing"

# This process's own task queue; None in a process that does not poll one
# (tests, tools). The clone activity then reports no queue and the run is not pinned.
WORKER_TASK_QUEUE: Optional[str] = None


def require_clone(repo_path: Optional[str]) -> None:
    """Fail the step at once, without retry, when the clone is not on this worker's disk.

    Without this a step on the wrong worker reads nothing and goes on: the
    model gets the bare repo name and the run fails only after every model call.
    """
    if not repo_path or not os.path.isdir(repo_path):
        raise ApplicationError(
            f"The clone {repo_path!r} is not on this worker; the steps of a run must run "
            "on the worker that cloned it",
            type=REPO_MISSING,
            non_retryable=True,
        )
