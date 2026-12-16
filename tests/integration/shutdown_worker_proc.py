"""The real worker entrypoint with a stub model call, for test_worker_shutdown.py. Not a test.

    python shutdown_worker_proc.py <events file>

Runs investigate_worker.main() unchanged (signals, connect, the three workers,
shutdown, exit) against TEMPORAL_SERVER_URL. Only analyze_with_claude_context
is replaced: it records its start and end in <events file> and sleeps in a
thread for the seconds its input names, like a model call (a thread a cancel
cannot stop). The health file goes to HEALTH_FILE; clones go to CLONE_ROOT when set.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

EVENTS = sys.argv[1]
SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from temporalio import activity  # noqa: E402

import investigate_worker  # noqa: E402


def event(kind, **fields):
    with open(EVENTS, "a") as f:
        f.write(json.dumps({"pid": os.getpid(), "kind": kind, "t": time.time(), **fields}) + "\n")


@activity.defn(name="analyze_with_claude_context")
async def model_call(seconds: float) -> str:
    info = activity.info()
    event("start", wf=info.workflow_id, attempt=info.attempt)
    try:
        await asyncio.to_thread(time.sleep, seconds)
    except asyncio.CancelledError:
        event("cancelled", wf=info.workflow_id, worker_shutdown=activity.is_worker_shutdown())
        raise
    event("end", wf=info.workflow_id)
    return f"done by {os.getpid()}"


investigate_worker.analyze_with_claude_context = model_call
if os.environ.get("CLONE_ROOT"):  # the clone tests: clones go here, not into src/temp
    from activities import investigate_activities
    investigate_activities._clone_root = lambda: os.environ["CLONE_ROOT"]
investigate_worker.HEALTH_FILE = Path(os.environ["HEALTH_FILE"])
event("ready")
asyncio.run(investigate_worker.main())
