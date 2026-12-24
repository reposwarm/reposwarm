# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

This is the **core engine** of RepoSwarm: a Temporal-based worker that clones repositories, runs a versioned pipeline of Claude prompts against each one, and commits the resulting `<repo>.arch.md` files to a central "architecture hub" git repo. The CLI, REST API, and web UI live in separate repos (`reposwarm-cli`, `reposwarm-api`, `reposwarm-ui`) — this repo owns workflows, activities, prompts, and storage.

## Commands

Prefer `mise` tasks over ad-hoc shell commands — `mise.toml` is the canonical task registry and each task carries a "Use when:" comment. Run `mise tasks` to list them. Note that `mise.toml` references a few scripts/files that no longer exist (`scripts/full-docker.sh`, `test_dynamodb_local.py`, `test_health_check.py`, `test_workflow_cache_simple.py`), so `investigate-production-docker`, `test-dynamodb*`, `test-health-check`, and `test-workflow-cache` are currently broken.

```bash
mise dev-dependencies       # uv sync
mise get-started            # interactive wizard → writes .env.local
mise verify-config          # validate env + repo access before running anything

mise dev-server             # temporal server start-dev (needed by everything below)
mise dev-worker             # run the Temporal worker (cd src && python -m investigate_worker)
mise dev-client             # trigger InvestigateReposWorkflow with chunk-size 2
mise kill                   # stop all Temporal servers/workers

mise investigate-one [REPO_NAME_OR_URL] [force] [model M] [max-tokens N] [type T] [dry-run]
mise investigate-all [force] [chunk-size N] [sleep-hours N] [dry-run]
mise monitor-workflow <workflow-id>   # query workflow progress
mise cleanup-temp                     # wipe ./temp
```

There is no linter configured. Type checking is pyright in `basic` mode (`pyrightconfig.json`, covers `src`, `tests`, `scripts`).

### Tests

`pytest.ini` sets `testpaths = tests/unit` and `norecursedirs` includes `src`, so a bare `pytest` only runs unit tests. Integration tests must be named explicitly.

```bash
mise test-units          # tests/unit
mise test-integration    # tests/integration, -m "not slow"
mise test-all            # both
```

Development tasks and Docker use Python 3.12; CI tests Python 3.12 and 3.13. Use Python 3.12 to match the development environment:

```bash
uv run --python 3.12 python -m pytest tests/unit/test_config.py -q
uv run --python 3.12 python -m pytest tests/unit/test_config.py::TestArchHubURLConstruction::test_get_arch_hub_repo_url_with_org_url -q
```

Tests add `src` to `sys.path` with `append` or `insert`; follow the nearby test's setup rather than relying on package installation. Unit tests mock `temporalio` at import time where needed (see `tests/unit/test_worker_identity.py`) — do not assume the worker module is importable without it.

## Architecture

### Two workflows, one task queue

The default task queue is `investigate-task-queue`. Worker/client configuration reads `TEMPORAL_TASK_QUEUE`, while the parent workflow currently hardcodes its child-workflow queue to the default. Workers are registered in `src/investigate_worker.py` (the real entry point; `src/worker.py` is an env-validation variant).

The clone lives on the local disk of one worker process, so each process also polls two more queues (`build_workers`): `<queue>-clone` (the clone activity only; new workflow code clones there, so in a mixed fleet the clone lands on a worker with this code) and `<queue>-worker-<uuid>`, its own. The clone result reports the own queue and the clone's HEAD, and `InvestigateSingleRepoWorkflow._repo_activity` runs every step that reads the clone (cache check, structure, dependencies, save-context, write, cleanup) there with a 30 s schedule-to-start timeout. Those activities raise a non-retryable `RepoMissing` (`src/activities/clone_location.py`) when the path is not on their disk. A schedule-to-start timeout (holder gone), `RepoMissing`, or a start-to-close timeout on a pinned step makes the workflow clone again and pin to the new holder, up to 3 clones, then fail `CloneUnavailable`; no commit after the cache check fails `CommitUnknown`. One run reads one commit: every re-clone runs on the clone queue and checks out the commit the run already read, the workflow stops `CloneWrongCommit` if the reported HEAD differs, and once the commit is known a re-clone that no worker takes in 2 min stops the run instead of falling back. Only the first clone (no commit yet) falls back to the shared queue after 2 min; if an older worker takes it (no queue reported), the run stops `CloneUnavailable` before any model call. All of these stop before more model calls, and a failed or cancelled run removes its clone where its holder is alive (not a terminated run). `clone_repository_activity` removes its own dir when the clone fails, the checkout of the run's commit fails (`CommitGone`), the HEAD is not the run's commit, or the activity is cancelled (its git commands are killed first, then it waits for its thread). Every git command of a clone job (the first clone, the OOM fallbacks, the fetch, checkout and rev-parse) runs through `utils/git_process._run_git` in a process group of its own and ends by one deadline, `CLONE_JOB_TIMEOUT_SECONDS` (540 s, 60 s under the 600 s start-to-close); a timeout or a cancel kills the whole group (git and its transport children), so a hung git server leaves no git process, thread or dir on a live worker (R7-1). A process that leaves git's process group (a hook's `setsid`, an ssh `ControlPersist` master) is not killed. The hub save (`save_to_arch_hub`) runs its clone, local steps (git config, add, commit, checkout -b; `_run_git` with 60 s each, `GIT_LOCAL_TIMEOUT_SECONDS` for add/commit/checkout) and push the same way: `_git_job` (a thread, a heartbeat every second, `groups.kill()` on a failure or cancel) with one 540 s deadline (`HUB_GIT_JOB_TIMEOUT_SECONDS`, under its 600 s start-to-close); `_update_repository` (fetch, pull) and `push_with_authentication` run through `_run_git` with 540 s bounds. A failed clone command's text comes from one function, `GitRepositoryManager.clone_failure` (git's `fatal:`/`error:`/`remote:` lines from `_run_git`'s masked stderr, where `_safe_stderr` is the one scrub: each secret env value and the password of the command's URL (or the `url=` given) is masked plain, %-encoded and base64, after ANSI escapes and control bytes are removed; the URL-password and provider-token wordings; "the worker has none for this host" when the host rule gives none; the clone dir shown as `<clone dir>`): use it on any new clone path, never `str()` of a `CalledProcessError` or `GitCommandError` (the command line with the local dir), and raise the new error `from None` when it is raised while one is handled: a chained `CalledProcessError` puts that command line and dir in every logged traceback (the SDK logs a failed activity with `exc_info`) (R12-2, `tests/unit/test_git_error_chain.py`). A command killed by a cancel raises `RuntimeError` ("abandoned"), never the -9 an OOM kill gives, so no fallback clone starts. A cancel while a clone runs does not drop the clone: `_run_clone` waits for it, removes it on its holder, then ends the run cancelled (patch `core-13-clone-cancel-cleanup`). It also asks Temporal to cancel the clone activity (patch `core-17-cancel-stops-clone-retries`), so no new attempt starts: a clone still waiting for a worker or in its retry backoff ends at once, and a running attempt gets the cancel with its next heartbeat: the clone activity heartbeats every second while its thread runs, and the workers that take the clone send heartbeats at most `CLONE_HEARTBEAT_THROTTLE` (2 s) apart (without it the SDK waits 30 s when no heartbeat timeout is set), so the clone ends within seconds; then the removal step (30 s to start, 2 min to run) when that attempt made a clone. A run that is not cancelled keeps all 3 attempts. The time-skipping test server retries an activity after a cancel request (a real server does not), so the CORE-17 tests run on the dev server. The model call and the git clone run in a thread so the event loop stays free for the own queue. An in-process test worker must also poll `<queue>-clone`, or each clone waits those 2 min. The patch ids `core-12-*`, `core-13-*`, `core-17-*`, `core-18-*` and `core-21-*` keep runs started before each change on their recorded path; `tests/integration/data/single_repo_history_core1[237]_*.json` are histories recorded with every one of them, so removing, renaming or reordering a `workflow.patched` call fails replay. `test_every_patch_id_has_a_recorded_history` reads the ids of `patched`/`deprecate_patch` calls (`workflow.patched`, a bare from-imported `patched`, or an alias from `import patched as …`) in `src/workflows/*.py` only, and fails until a history recorded with a new id is listed in `HISTORIES_WITH_MARKERS`; an id that is not a string literal or a module-level constant fails it with a message. `tests/integration/test_workflow_multi_worker.py` runs real worker processes (`multi_worker_proc.py`) against the local dev server.

Stopping a worker (CORE-15): `investigate_worker.main` handles SIGTERM and SIGINT. It stops every poller at once, gives activities in flight `WORKER_SHUTDOWN_GRACE_SECONDS` (default 30, clamped to 0..50 so grace + 70 s fits the templates' 120 s) through the SDK's `graceful_shutdown_timeout`, then the SDK cancels them and reports each as a retryable failure, so Temporal retries it elsewhere after its retry interval instead of after its start-to-close timeout. The process then exits with `os._exit` (a cancelled model call's thread may still run): 0 after a clean stop, 1 if activities did not report within the grace plus 70 s. A second signal is only logged. A SIGKILL or crash still leaves its steps to their timeouts. The image runs the worker under `tini` (PID 1, reaps orphaned git children). The default identity is `investigate-worker-<hostname>-<pid>-<6 random hex>`; the image sets no `TEMPORAL_IDENTITY`. `tests/integration/test_worker_shutdown.py` signals the real entrypoint in a child process.

- **`InvestigateReposWorkflow`** (`src/workflows/investigate_repos_workflow.py`) — the long-running parent. Its repo list (`read_repos_config`) is the repos reposwarm-api registered in the DynamoDB table (rows at `analysis_timestamp` 0, `DynamoDBClient.list_registered_repos`, projected to name/url/enabled, read in a thread within `REPOS_READ_BUDGET_SECONDS` = 20, under the activity's 30 s timeout); with `REPOS_SOURCE=file`, or no `REPOS_SOURCE` and file prompt-context storage, it refreshes and reads `prompts/repos.json` instead (the image's copy is a sample list, R4-6). Both lists go through one rule, `_daily_refusal` (a URL starting lower-case `http://` or `https://`, a name with no control or format characters, line breaks, non-plain spaces or `@`, `enabled` not false-like, and last the same `InvestigateSingleRepoRequest` the workflow builds, so a model refusal, whose text quotes the URL, never reaches the workflow); refused entries are logged by name only. The table read runs on its own one-thread executor (`_REPOS_READ_EXECUTOR`), not the default pool. A table error, an overrun or a bad `REPOS_SOURCE` returns no repos with a `warning`, not `error`: the workflow's `error` path builds an invalid result and would end the daily workflow FAILED. Log text that may hold a URL goes through `utils/log_safety.without_userinfo`. It then starts `InvestigateSingleRepoWorkflow` child workflows (one attempt each per cycle, patch `core-18-daily-child-one-attempt`; before, a failed child was run 3 times in a row, R7-3) in **chunks** (`chunk_size`, default 8), awaiting each chunk before starting the next. Before each chunk it asks `list_open_single_runs` (Temporal's list of open `InvestigateSingleRepoWorkflow` runs, each run's `repo_name` read from its start input, 20 s budget) and skips, with one log line, a repo whose exact `repo_name` already has an open run (an API or CLI start, another daily run's child): both would write the same docs (patch `core-21-daily-skips-open-run`). The name is compared stripped, as the request model stores it. A failed check starts the chunk as before; a child start that then fails because its id is open (`WorkflowAlreadyStartedError`) is the same skip, not a failed daily run. The reverse case (an API start while the daily's child runs) is refused by reposwarm-api. Table and SSM calls use `dynamodb_client.BOTO_CONFIG` (5 s connect, 15 s read, 2 tries; the wait after a 5xx or a failed connection is a random 0 to 1 s, `_wait_up_to_a_second_before_the_retry`). After the cycle it sleeps `sleep_hours` (default 6) and calls `continue_as_new`, so `force` only applies on `iteration_count == 0`.
- **`InvestigateSingleRepoWorkflow`** (`src/workflows/investigate_single_repo_workflow.py`) — the actual 8-step pipeline, exposed as `get_progress`/`get_status` Temporal queries. Order matters and is subtle: prompts config is loaded **before** the cache check (step 1.5) because prompt versions are an input to the cache decision.

Pipeline: health check → clone → load prompts config → cache check (early-return "skipped") → structure analysis → read/cache dependencies → per-prompt Claude calls → write arch file → push to arch hub → save metadata to DynamoDB → cleanup temp dir.

Ordering constraint: metadata is saved to DynamoDB **after the hub-save step**. A failed hub save raises before metadata is written, so the repo is not marked as investigated and can be retried next cycle. A skipped hub save or successful local-folder save still allows metadata to be recorded. Preserve this ordering.

### Workflow sandbox discipline

Temporal's workflow sandbox forbids I/O and most imports at workflow scope. Consequences you must respect:

- All file/network/AWS work lives in `@activity.defn` functions in `src/activities/`, which do their heavy imports **inside the function body** (`from investigator.core... import ...`) plus a `sys.path.append`. Match this style when adding activities.
- `src/workflow_config.py` is a dependency-free duplicate of validation logic from `src/investigator/core/config.py`, existing solely so workflows can validate inputs. `Config` (investigator) is what actually drives Claude calls; `WorkflowConfig` is not. Both delegate model validation to `src/model_ids.py` (standard library only, safe in the sandbox): change model support there, nowhere else.

### Prompts: inheritance + versioning

`prompts/base_prompts.json` defines the 17 shared analysis steps (all files under `prompts/shared/`). Each type directory (`backend/`, `frontend/`, `mobile/`, `libraries/`, `infra-as-code/`, `generic/`) has a `prompts.json` that either `extends` the base and appends `additional_prompts`, or stands alone. `FileManager.read_prompts_config` implements the merge; `prompts/shared/*` files are referenced with `../` paths and resolved relative to the type directory.

Repo type is **not** auto-detected at runtime — `RepositoryTypeDetector` just maps the `type` field from `repos.json` to a directory, falling back to `generic`. (`prompts/prompt_selector.json` and `prompts/DETECTION.md` describe a scoring-based detector that the current code path does not use.)

**Every prompt `.md` must start with `version=N` on line 1.** `AnalysisResultsCollector.extract_prompt_version` raises if it's missing, `ClaudeAnalyzer.clean_prompt` strips it before sending, and the version is baked into cache keys. Bumping a version is how you invalidate cached analysis for that step. Prompts substitute `{repo_structure}` and `{previous_context}` (in one pass, so placeholder text inside repository files is left alone). `{repo_structure}` is the tree plus a "File Contents" block: `save_prompt_context_activity` reads `context_dict["repo_path"]` (in the dict, not a fifth argument, so old and new workers mix) and calls `investigator/core/file_contents.py`, which picks files per step (manifests, step keywords in `STEP_KEYWORDS`, entry points, the rest), skips secrets/locks/binaries/generated/vendored/symlinks/outside-the-clone paths, fences the text, masks token-shaped strings, and caps the whole block at `PROMPT_FILES_MAX_CHARS` (default 24000; 0 = tree only). The text is stored with the prompt data, never returned to the workflow, so it stays out of history. A new step name needs an entry in `STEP_KEYWORDS` (a unit test checks).

A step may declare `context: [{"type": "step", "val": "hl_overview"}]`; the workflow threads that prior step's result reference key forward so its output becomes `{previous_context}`. `AnalysisResultsCollector` also hard-fails if the `monitoring` section is missing from combined results — a deliberate tripwire for silently dropped sections, and `EXPECTED_BASE_PROMPT_COUNT` in `src/investigator/core/constants.py` must be kept in sync with `base_prompts.json`.

### Two-level caching

1. **Repo level** — `InvestigationCache.check_needs_investigation` compares the latest commit SHA, branch, and the full prompt-version map against the last DynamoDB investigation record. The save writes the versions inside `analysis_data` (`prompt_metadata`, and `prompt_versions`), not at the top of the row, so the check reads them from there when the row has no top-level `prompt_metadata` (file storage has one; R4-4). Any change ⇒ re-investigate. The clone always checks out the remote's default branch, so a saved row with a missing, null or blank `branch_name` counts as that branch; the row reposwarm-api writes for its repo list (same table, `analysis_timestamp` 0, no commit) is not a past run.
2. **Prompt level** — inside `analyze_with_claude_context`, each step is keyed by `{repo}_{step}_{commit_sha}_v{version}` (`src/utils/storage_keys.py`). A hit skips the Claude call entirely. `config_overrides.force_section` bypasses it for one step; the workflow sets `force_section = "__all__"` when `force` is passed.

`src/utils/storage_keys.py` is the single source of truth for key formats — DynamoDB uses `to_storage_key()`, file storage uses `to_file_safe_key()`. Never hand-build these strings.

### Pluggable storage

`src/utils/prompt_context.py` is a factory over `PromptContextBase`: DynamoDB (`prompt_context_dynamodb.py`) or local files under `./temp/prompt_context_storage/` (`prompt_context_file.py`). Selection is `PROMPT_CONTEXT_STORAGE` = `file` | `dynamodb` | `auto` (auto sniffs `DYNAMODB_*`, ECS metadata, AWS creds, `TEMPORAL_WORKER`). Large prompt payloads are chunked across DynamoDB items; items carry TTLs.

Claude-analysis activities use storage reference keys to retrieve context. Some surrounding activities still pass full prompt, structure, dependency, and result content through Temporal payloads. Prefer references when adding large payloads; workflow history size is a real constraint here (hence `continue_as_new`).

### Multi-provider seams

- **Git** (`src/investigator/core/git_manager.py`): GitHub, CodeCommit, GitLab, Bitbucket, Azure DevOps. Auth is per git command: `_git_auth_env` passes a credential helper through `GIT_CONFIG_COUNT`/`KEY`/`VALUE`, scoped to the URL's exact https host, with the secret in the child's environment only — never in URLs, argv, files or `git config --global`. A token is offered only to the provider's exact host (`_provider_for_url`); self-hosted GitLab/Bitbucket need `GITLAB_HOST`/`BITBUCKET_HOST`. `_sanitize_url_for_logging` / `_sanitize_error_message` keep secrets out of logs; keep new code paths behind them. Provider selection for repo discovery is via `*_ENABLED` env flags (`CODECOMMIT_ENABLED`, `GITLAB_ENABLED`, `BITBUCKET_ENABLED`, `AZURE_DEVOPS_ENABLED`), falling back to GitHub.
- **LLM** (`src/investigator/core/claude_analyzer.py`): standard Anthropic API vs Bedrock, chosen by `CLAUDE_PROVIDER=bedrock` or `CLAUDE_CODE_USE_BEDROCK=1`. `src/model_ids.py` holds the known model IDs (default `claude-sonnet-5-5`), the Bedrock ID map and the one validator: plain IDs are mapped on Bedrock, Bedrock IDs and ARNs pass on Bedrock only, and an unknown, retired or wrong-case ID is an error (no silent pass-through). Bedrock IDs must name a mapped model with a known region prefix; application-inference-profile ARNs pass as-is. On Bedrock, a `us.` ID (given, or mapped from a plain ID) becomes the same model's profile in the client's region (`bedrock_region()`: `AWS_REGION`, `AWS_DEFAULT_REGION`, `us-east-1`): two rules: a `us.` profile that exists in the region is kept (US regions, ca-central-1, most models in ca-west-1), and `global.` is used only when no narrower profile for the model exists there; otherwise the region's own geo prefix (`BEDROCK_REGION_PROFILES`, read live from `list-inference-profiles`, seven regions from the Bedrock model cards; refresh it when adding a model). Choosing `global.` or rewriting a given `us.` ID logs one warning line. US regions, GovCloud, China, ISO, `eusc-*` and an empty region (including `AWS_REGION=""`) keep `us.`; other prefixes and ARNs pass as-is; a model with no profile in the region is an error. `DEPRECATED_ALIASES` keeps the pre-CORE-3 `...-4-6-20260120` names working with a warning. With `ANTHROPIC_BASE_URL` (LiteLLM proxy) the model name is sent as given. Errors a retry cannot fix (bad model, `max_tokens` or other non-final stop reason, 400/401/403/404) are `NonRetryableAnalysisError`; the activity fails the step as non-retryable and nothing is cached. Bad request values in `InvestigateReposWorkflow` raise a non-retryable `ApplicationError`: a plain exception in workflow code would retry the workflow task forever. A failed step in `InvestigateSingleRepoWorkflow` raises `_step_failed(...)` (an `ApplicationError`) for the same reason; `permanent=True` only when a new run cannot pass. Both workflows list pydantic `ValidationError` in `failure_exception_types`, so input that fails the request model (at decode or in `run`) ends the workflow FAILED once; `InvestigateReposWorkflow.run` takes two parameters, so a one-argument start arrives as raw JSON and is validated in `run`. This applies to a `ValidationError` raised anywhere in workflow code, including activity and child result decode: it fails the workflow for good, not the task. Models built from data that is not the start input must catch it themselves (the per-repo request build in `_run_investigation` records that repo as failed and goes on). A start with the wrong number of arguments still raises `TypeError` and hangs (known limit).
- **Arch hub output**: `ARCH_HUB_MODE=git` (clone, write, commit, push) or `local` (write to `ARCH_HUB_LOCAL_PATH`). If `ARCH_HUB_BASE_URL` is still the `https://github.com/your-org` placeholder, the save is **skipped**, not failed.

### Models

`src/models/` holds all Pydantic models (investigation, cache, activities, workflows) and both client and worker use `pydantic_data_converter`. Activity signatures take/return these models rather than loose dicts — though several older activities still return plain `dict` and the workflow converts at the boundary (e.g. `CloneRepositoryResult(**clone_result)`).

## Config

Env is loaded from `.env.local` then `.env` (mise `[env] _.file`), with `PYTHONPATH={{cwd}}`. `env.example` / `env.local.example` are the templates. Local development typically sets `LOCAL_TESTING=true`, `SKIP_DYNAMODB_CHECK=true`, `PROMPT_CONTEXT_STORAGE=file` — the first two let the health-check activity pass without DynamoDB.

`mise dev-worker` does `cd src` first: modules import each other as top-level packages (`from activities...`, `from workflows...`), so `src` must be on the path. The Dockerfile sets `PYTHONPATH=/app/src` and `WORKDIR /app/src` for the same reason.

## Conventions

From `.cursor/rules/`:

- Be pragmatic and neutral. When bugs are present, describe them plainly ("the failure seems to be…"), not optimistically. Avoid exclamation points and cheerleading.
- Analyze thoroughly before proposing fixes; give concrete diagnostic steps before code changes.
- If you find yourself repeating a shell command for debugging, consider adding it as a `mise.toml` task (ask first).

CI (`.github/workflows/ci.yml`) runs unit tests on Python 3.12 and 3.13, then integration tests, then builds and pushes a multi-arch `ghcr.io/reposwarm/worker` image on pushes to `main` that touch non-docs files.

`.gitallowed` whitelists mock credential strings used in adapter unit tests — new fake credentials in tests may need adding there to pass secret scanning.
