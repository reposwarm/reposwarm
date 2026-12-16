# Worker Docker image — python:3.12-slim + uv for deps
# No mise, no extra runtimes — just Python and the worker code
FROM python:3.12-slim

# Build arguments
ARG BUILD_ENV=development
ARG GIT_COMMIT=unknown

# Install system dependencies
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential curl git ca-certificates tini \
    # tini is PID 1: it reaps orphaned git children (zombies) and passes SIGTERM
    # to the worker. Fail the build if Debian ships another tini than 0.19.0.
    && tini --version 2>&1 | grep -q 'tini version 0\.19\.0' \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# Create a non-root user and working directory
RUN useradd --create-home --shell /bin/bash app \
    && mkdir -p /app && chown app:app /app
USER app

# Install uv for fast Python package management
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/home/app/.local/bin:$PATH"

# Set the working directory
WORKDIR /app

# Copy application source
COPY --chown=app:app . .

# Install runtime dependencies exactly as locked; dev/test packages stay out.
# --frozen fails the build on a stale lock instead of re-resolving.
RUN uv sync --frozen --no-dev

# Activate the uv venv
ENV VIRTUAL_ENV=/app/.venv
ENV PATH="/app/.venv/bin:$PATH"

# Set Python path to include src
ENV PYTHONPATH=/app/src

# Build metadata
ENV BUILD_ENV=${BUILD_ENV}
ENV GIT_COMMIT=${GIT_COMMIT}

# Runtime defaults (can be overridden by docker-compose env/env_file)
ENV TEMPORAL_SERVER_URL=localhost:7233
ENV TEMPORAL_NAMESPACE=default
ENV TEMPORAL_TASK_QUEUE=investigate-task-queue
# No TEMPORAL_IDENTITY here: each worker defaults to investigate-worker-<hostname>-<pid>-<random>.
ENV LOCAL_TESTING=false

# Ensure proper logging output
ENV PYTHONUNBUFFERED=1
ENV PYTHONIOENCODING=utf-8

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python /app/src/health_check.py || exit 1

# Run the worker under tini. On SIGTERM the worker stops polling and gives work
# in flight WORKER_SHUTDOWN_GRACE_SECONDS (default 30, 0..50) before it exits.
WORKDIR /app/src
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "investigate_worker"]
