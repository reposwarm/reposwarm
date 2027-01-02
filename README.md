# How do you give AI coding agents context across multiple repositories?

RepoSwarm analyzes repositories and generates standardized `.arch.md` architecture files.
It commits the results to a shared hub repository that coding agents can read as context.

Add that hub to your agent's workspace so it can consult architecture documentation across repositories.
Architects and developers can use the same output for onboarding and architecture reviews.
Generated findings need human review.

- **Git providers:** GitHub, GitLab, AWS CodeCommit, Azure DevOps and Bitbucket.
- **Model backends:** Anthropic API, Amazon Bedrock or a LiteLLM proxy.
- **Updates:** checks repository commits, branches and prompt versions to decide when to re-analyze.
- **Caching:** reuse prompt results stored in DynamoDB or local files; repository-level update checks use DynamoDB.
- **Runs with Temporal workflows.** Local setup requires running Docker, Docker Compose and Git.
- **License:** Apache-2.0.

[See generated output](https://github.com/royosherove/repo-swarm-sample-results-hub/blob/main/repo-swarm.arch.md) · [Install and run](https://github.com/reposwarm/reposwarm-cli) · [How agent context works](https://robotpaper.ai/reposwarm-give-ai-agents-context-across-all-your-repos/)

<p align="center">
  <img src="assets/banner-nodes.png" alt="RepoSwarm - Multi-Repo Architecture Discovery" width="100%">
</p>

<p align="center">
  <strong>AI-powered multi-repo architecture discovery platform</strong>
</p>

<p align="center">
  <a href="https://reposwarm.ai/"><img src="https://img.shields.io/badge/Visit_RepoSwarm_website-reposwarm.ai-0A66C2.svg?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Visit RepoSwarm website" title="Visit RepoSwarm website"></a>
</p>

<p align="center">
  <a href="https://github.com/reposwarm/reposwarm/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg?style=for-the-badge" alt="License"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.12+-3776AB.svg?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="https://www.youtube.com/watch?v=rOMf9xvpgtc"><img src="https://img.shields.io/badge/Demo-YouTube-red.svg?style=for-the-badge&logo=youtube" alt="YouTube Demo"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> •
  <a href="#what-is-reposwarm">What Is It</a> •
  <a href="#how-it-works">How It Works</a> •
  <a href="#ecosystem">Ecosystem</a> •
  <a href="#contributing">Contributing</a>
</p>

> **📦 Previously `loki-bedlam/repo-swarm`. Moved to the [RepoSwarm organization](https://github.com/reposwarm). The old URL now leads to the archived copy, [`reposwarm/reposwarm-old`](https://github.com/reposwarm/reposwarm-old), not to this repo.**

---

## Quick Start

Install the CLI and bootstrap everything in one shot:

```bash
curl -fsSL https://raw.githubusercontent.com/reposwarm/reposwarm-cli/main/install.sh | sh
```

Then:

```bash
reposwarm new --local             # Bootstrap everything: Temporal, API, Worker, UI
reposwarm doctor                  # Full health check
reposwarm repos add my-app --url https://github.com/org/my-app
reposwarm investigate my-app      # Run your first investigation
reposwarm dashboard               # Watch it work
```

That's it. The CLI handles setup, configuration, investigation, diagnostics, and results — all from a single binary.

### Prerequisites

- **Docker must be running** (not just installed) — all services run as containers
- **Git** — for cloning repositories during investigation

### Bedrock Users

If using Amazon Bedrock, the worker needs these env vars (set automatically by the CLI):
- `CLAUDE_CODE_USE_BEDROCK=1`
- `AWS_REGION=us-east-1` (or your region)
- `ANTHROPIC_MODEL=claude-sonnet-5-5` (the default; known IDs and the Bedrock map are in `src/model_ids.py`)

On Bedrock a plain model ID, or a `us.` profile ID, becomes the same model's inference profile in the worker's region. The region is `AWS_REGION`, else `AWS_DEFAULT_REGION`, else `us-east-1`; an `AWS_REGION` that is set but empty counts as no region. Where the `us.` profile exists it is kept, as before (but in `ca-west-1` a model with a `ca.` profile uses that). `global.` is used only when no narrower profile for that model exists in the region:

| region | profile used |
|---|---|
| US regions, GovCloud, China, ISO, EUSC (`eusc-*`), no region | `us.` (unchanged) |
| EU regions | `eu.` (models with no `eu.` profile, today Fable 5 and Fable 5.1: `global.`) |
| `ap-southeast-2`, `ap-southeast-4` | `au.` (models with no `au.` profile, today the Fable models and Opus 4.5: `global.`) |
| `ap-southeast-6` | `au.` for Sonnet 4.6, Opus 4.6, Haiku 4.5 and Sonnet 4.5, else `global.` |
| `ap-south-1`, `ap-south-2` | `in.` where it exists, else `global.` |
| `ap-northeast-1`, `ap-northeast-3` | `jp.` where it exists, else `global.` |
| `ca-central-1` | `us.` (unchanged: those profiles exist there) |
| `ca-west-1` | `ca.` for Sonnet 5.5 and Haiku 5.5, else `us.` where it exists, else `global.` |
| other commercial regions | `global.` |

Picking `global.`, or changing a `us.` ID you gave, logs one warning line naming the model given, the model used, the region and why. An ID you give with another prefix (`eu.`, `global.`, `apac.`, ...) or an ARN is sent as given. A model with no profile in the region (for example Opus 4.1 outside the US) fails the run once with a message naming the model and region.

Auth options: IAM role (recommended), access keys, AWS profile, or Bedrock API keys.
See [CLI docs](https://github.com/reposwarm/reposwarm-cli#-configure-llm-provider) for setup.

👉 **Full CLI docs:** [**reposwarm-cli**](https://github.com/reposwarm/reposwarm-cli)

---

## What is RepoSwarm?

RepoSwarm automatically analyzes your entire codebase portfolio and generates standardized architecture documentation. Point it at your GitHub repos (or CodeCommit, GitLab, Azure DevOps, Bitbucket) and get back clean, structured `.arch.md` files — perfect as AI agent context, onboarding docs, or architecture reviews.

<p align="center">
  <img src="assets/banner-swarm.png" alt="RepoSwarm Agents" width="80%">
</p>

### ✨ Key Features

- 🔍 **AI-Powered Analysis** — Uses Claude to deeply understand codebases
- 📝 **Standardized Output** — Generates consistent `.arch.md` architecture files
- 🔄 **Incremental Updates** — Checks repository commits, branches, and prompt versions to decide when to re-analyze
- 💾 **Smart Caching** — DynamoDB or file-based caching avoids redundant work
- 🎯 **Type-Aware Prompts** — Specialized analysis for backend, frontend, mobile, infra, and libraries
- 📦 **Results Hub** — All architecture docs committed to a centralized repository
- 🔌 **Multi-Provider** — Anthropic API, Amazon Bedrock, or LiteLLM proxy
- 🌐 **Multi-Git** — GitHub, GitLab, CodeCommit, Azure DevOps, Bitbucket

### 📋 See It In Action

Check out [RepoSwarm's self-analysis](https://github.com/royosherove/repo-swarm-sample-results-hub/blob/main/repo-swarm.arch.md) — RepoSwarm investigating its own codebase!

🎬 **Architecture Overview (click to play)**

[![▶ Watch on YouTube](https://img.youtube.com/vi/rOMf9xvpgtc/hqdefault.jpg)](https://www.youtube.com/watch?v=rOMf9xvpgtc)

---

## How It Works

<p align="center">
  <img src="assets/architecture.png" alt="RepoSwarm Architecture" width="100%">
</p>

**Pipeline:** Health check → Clone → Load prompts (for the repo's given type, else `generic`) → Cache check (stops here when nothing changed) → Structure analysis → Dependencies → AI analysis (one call per prompt) → Write the arch file → Push to the arch hub → Save metadata → Cleanup

---

## Common Workflows

### Run an Investigation

```bash
reposwarm repos add my-app --url https://github.com/org/my-app
reposwarm investigate my-app
reposwarm wf progress
reposwarm results read my-app
```

### Investigate All Repos in Parallel

```bash
reposwarm investigate --all --parallel 3
reposwarm dashboard
```

### Diagnose Issues

```bash
reposwarm doctor                       # Full health check
reposwarm errors                       # Stalls + failures
reposwarm wf retry <workflow-id>       # Re-run a failed investigation
```

### Search Across All Architecture Docs

```bash
reposwarm results search "authentication"
reposwarm results diff repo-a repo-b
reposwarm results export --all -d ./docs
```

👉 **Full command reference:** [**reposwarm-cli README**](https://github.com/reposwarm/reposwarm-cli)

---

## Configuration

### LLM Provider

```bash
reposwarm config provider setup        # Interactive (Anthropic, Bedrock, LiteLLM)
```

### Git Provider

```bash
reposwarm config git setup             # Interactive (GitHub, GitLab, CodeCommit, Azure, Bitbucket)
```

Self-hosted GitLab or Bitbucket: also set `GITLAB_HOST` or `BITBUCKET_HOST` on the worker to the server's host name (for example `gitlab.example.com`). The worker sends the token only to `gitlab.com` / `bitbucket.org` and to that exact host, over `https`. In local development (see below), with `GITLAB_ENABLED=true`, the daily run also gets the repo list for `prompts/repos.json` from `GITLAB_HOST`. It cannot list an own Bitbucket server or a GitLab on another port: add those repos to the file by hand.

### Adding Repositories

```bash
reposwarm repos add my-backend --url https://github.com/org/my-backend
reposwarm repos add my-frontend --url https://github.com/org/my-frontend
reposwarm repos discover               # Auto-discover from your configured git provider (GitHub, GitLab, CodeCommit, Azure DevOps, Bitbucket)
```

The daily run with no repo list (the API's `POST /investigate/daily`, which starts the worker's `InvestigateReposWorkflow`) runs the repos registered this way: the worker reads them from the DynamoDB table the API writes. It does not read `prompts/repos.json`, which in the image is a sample list. A repo runs when its URL starts with `http://` or `https://` (lower case, as the run request requires), its name has no control or invisible format characters (zero-width, bidi override, BOM), no line breaks, no space other than a plain one and no `@`, its `enabled` is not `false`, `"false"`, `0`, null or `""`, and it makes a valid run request; other repos are left out and logged by name. If the table cannot be read within 20 s, that cycle runs no repo and the worker logs why. A repo that already has an open run (one started from the CLI or the API, or by another daily run) is skipped for that cycle with one log line; the next cycle runs it.

For local development without the API, edit `prompts/repos.json` directly. With `PROMPT_CONTEXT_STORAGE=file` (the `env*.example` files set it) and no `REPOS_SOURCE`, the daily run reads that file, refreshes it from your git provider as before, and makes no AWS call to get the list, unless your git provider is CodeCommit (`CODECOMMIT_ENABLED=true`), whose repo list is itself an AWS call; `REPOS_SOURCE=file` or `table` picks the list explicitly:

```json
{
  "repositories": {
    "my-backend": {
      "url": "https://github.com/org/my-backend",
      "type": "backend",
      "description": "Main API service"
    }
  }
}
```

### Worker Settings

- `WORKER_SHUTDOWN_GRACE_SECONDS` (default `30`, kept within 0 to 50): on SIGTERM or SIGINT (a stop, a rolling deploy) the worker stops taking new work and gives the steps in flight this many seconds to finish. Steps still running after that are cancelled, and Temporal retries them on another worker. Stop a worker you started with `docker run` with `docker stop -t 120 <container>`: without `-t`, Docker kills it after 10 seconds.
- `TEMPORAL_IDENTITY`: the name the worker shows under in Temporal. Unset or empty, each worker process gets its own: `investigate-worker-<hostname>-<pid>-<6 random hex>`.

The image runs the worker under `tini`, so the stop signal reaches it and leftover git processes are cleaned up.

### What the Model Reads (file contents)

Each analysis section sends the model the repository's file tree **and the text of selected files**, chosen for that section. Before this, the model saw only the tree and the documents said so.

- **Which files:** root manifests and the root README first (`package.json`, `pyproject.toml`, `go.mod`, `Dockerfile`, ...; together at most a third of the budget), then files whose path matches the section (routes and controllers for APIs, models and migrations for DBs, CI workflows and Terraform for deployment, ...), then entry points (`main.*`, `index.*`, `app.*`) and nested manifests, then the rest. Code comes before config, tests and docs. The order is fixed, so the same commit gives the same prompt.
- **How much:** the whole "File Contents" block of a section, headers and fences included, is at most `PROMPT_FILES_MAX_CHARS` characters (default `24000`, about 10k tokens); at most 6000 characters from one file. Cut files and files left out are marked in the prompt.
- **Never sent:**
  - credential files by name: `.env*`; anything under `.aws/`, `.kube/`, `.docker/`, `.ssh/`, `.gnupg/`, `.azure/`, `.gcloud/`; names holding `.tfstate` or `.tfvars`; `kubeconfig*`, `admin.conf`; `.s3cfg`, `.boto`, `.npmrc`, `.pypirc`, `pip.conf`, `pip.ini`, `.yarnrc`, `.yarnrc.yml`, `.netrc`, `.pgpass`, `.my.cnf`, `.mylogin.cnf`, `.git-credentials`, `.htpasswd`, `.vault-token`, `.terraformrc`, `authorized_keys`, `netrc`, `my.cnf`, `rclone.conf`, `.flaskenv`, `env.*` data files, `local.settings.json`, `deploy_key`; `service-account*.json`, `*sa-key*.json`, `firebase-adminsdk*.json`; keys and certificates (`*.pem`, `*.key`, `*.p8`, `*.p12`, `*.crt`, `id_rsa*`, ...)
  - data files (`.json`, `.yaml`, `.csv`, `.txt`, `.ini`, no extension, ...) whose name holds `secret`, `credential`, `creds`, `password`, `apikey`, `accesskey` or similar, or ends in `token` (so `credentials.csv`, `creds.json`, `token.txt`, `secrets.yaml`). Source files, scripts, templates, styles and docs with those words stay: `credentials.py`, `secret_service.ts`, `auth/token.py`, `fetch-secrets.sh`, `password_reset.html`, `docs/secrets.md`
  - files by content: a private-key header, a Docker `"auths"` block with `"auth"` values, kubeconfig `client-key-data:` / `client-certificate-data:`, a Kubernetes `kind: Secret` manifest
  - lock files, binaries, files that are mostly non-printable, empty files, minified and generated files (`*.min.js`, `*.gen.*`, `@generated` / `DO NOT EDIT`), `node_modules`, `vendor`, build output, files over 1 MB
  - names with control characters, symlinks, hard links, and anything that resolves outside the clone; paths over 400 characters or more than 25 directories deep
- **Masked** with `[MASKED]`: AWS key IDs and secret keys; GitHub, GitLab, Slack (tokens and webhook URLs), Stripe, Anthropic, OpenAI, Google (`AIza`, `ya29.`), npm, PyPI, SendGrid, Hugging Face, EKS and Vault (`hvs.`, `hvb.`, `s.`) tokens; JWTs (`eyJ...`); DER key bodies (`MII...`); the password in `scheme://user:password@host`, `?password=`, `;Password=`, `curl -u user:password`; `Authorization: Basic/Bearer` values and Azure `AccountKey=` / `sig=`; values of password, secret, token and API-key settings in `.env`, YAML, properties, ini and docker-compose form (`PASSWORD=`, `db.password: `, `- POSTGRES_PASSWORD=`, `_authToken=`). Plain settings such as `API_KEY_HEADER=X-Api-Key`, `TOKEN_URL=https://...`, `TOKEN_ALGORITHM=HS256`, and code that reads a secret (`SECRET_KEY = os.environ[...]`, `API_KEY=${API_KEY}`) are left as they are.
- **Best effort.** These rules cut known credential files and key shapes. They do not promise that no secret ever reaches the model: a secret in an unusual file or format can still be sent. If that is not acceptable for a repository, set `PROMPT_FILES_MAX_CHARS=0` to turn file text off.
- **Bounded time:** every mask pattern is bounded, so a hostile file cannot make it slow (at most about 40 ms for 24,500 characters of hostile text, measured over 57 input families). The work runs in a worker thread, not on the worker's event loop, and a section that takes over 20 s is sent with the tree only and logs a warning. At most 100,000 names are looked at and 400 files opened per section.
- **Text:** UTF-8; a file that is not valid UTF-8 is read as Latin-1.
- **Safety:** file text is fenced and labelled as untrusted data; nothing in it is run. Control characters in names are shown as `?` in the tree.

**Cost.** A run has 17 sections (more for typed repos). Extra input tokens per run depend on the repository; these are measured examples, not a promise. A tiny library (`is-fullwidth-code-point`, Bedrock, Sonnet 5.5) took about 54k more: about 129k input tokens per run with file contents, about 75k with `PROMPT_FILES_MAX_CHARS=0`. A larger repo that fills the budget adds about 125k-150k (at most about 9.3k per section). At list prices that is about $0.30 per large-repo run on Sonnet 5.5 ($2 per million input tokens) or about $0.015 on Haiku 5.5; Bedrock prices can differ.

**Tune it** on the worker: `PROMPT_FILES_MAX_CHARS=12000` halves the cost; `PROMPT_FILES_MAX_CHARS=0` turns file contents off (tree only, the old behavior). The smallest useful value is about `1500`: below about 1,350 the fixed header and footer leave no room and the section is empty. The setting is not part of the cache key: after you change it, run `reposwarm investigate <repo> --force` to redo cached sections.

### Analysis Prompt Types

| Type | Focus | Prompts |
|------|-------|---------|
| 🔧 **Backend** | APIs, databases, services | [`prompts/backend/`](prompts/backend/) |
| 🎨 **Frontend** | Components, routing, state | [`prompts/frontend/`](prompts/frontend/) |
| 📱 **Mobile** | UI, device features, offline | [`prompts/mobile/`](prompts/mobile/) |
| 📚 **Libraries** | API surface, internals | [`prompts/libraries/`](prompts/libraries/) |
| ☁️ **Infrastructure** | Resources, deployments | [`prompts/infra-as-code/`](prompts/infra-as-code/) |
| 🔗 **Shared** | Security, auth, monitoring | [`prompts/shared/`](prompts/shared/) |

---

## Ecosystem

| Project | Description | Install / Pull |
|---------|-------------|----------------|
| ⌨️ [**reposwarm-cli**](https://github.com/reposwarm/reposwarm-cli) | CLI — setup, investigate, diagnose, results | `curl -fsSL .../install.sh \| sh` |
| 🔌 [**reposwarm-api**](https://github.com/reposwarm/reposwarm-api) | REST API server for repos, workflows, prompts | `docker pull ghcr.io/reposwarm/api:latest` |
| 📊 [**reposwarm-ui**](https://github.com/reposwarm/reposwarm-ui) | Next.js dashboard for browsing investigations | `docker pull ghcr.io/reposwarm/ui:latest` |
| 🤖 **reposwarm** (this repo) | Core engine — Temporal workflows + analysis | `docker pull ghcr.io/reposwarm/worker:latest` |
| 🧠 [**reposwarm-askbox**](https://github.com/reposwarm/reposwarm-askbox) | AI agent for querying architecture docs | `docker pull ghcr.io/reposwarm/askbox:latest` |
| 📋 [**sample-results-hub**](https://github.com/royosherove/repo-swarm-sample-results-hub) | Example output — generated `.arch.md` files | — |

All Docker images are multi-arch (`linux/amd64` + `linux/arm64`) and published automatically on every push to `main` that changes code (a change to docs alone publishes nothing).

---

## Project Structure

```
reposwarm/
├── prompts/                 # AI analysis prompts by repo type
│   ├── backend/            # API, database, service prompts
│   ├── frontend/           # UI, component, routing prompts
│   ├── mobile/             # Mobile app specific prompts
│   ├── libraries/          # Library/API prompts
│   ├── infra-as-code/      # Infrastructure prompts
│   ├── shared/             # Cross-cutting concerns
│   └── repos.json          # Repository configuration
├── src/
│   ├── investigator/       # Core analysis engine
│   │   └── core/          # Main analysis logic
│   ├── workflows/          # Temporal workflow definitions
│   ├── activities/         # Temporal activity implementations
│   ├── models/             # Data models and schemas
│   └── utils/              # Storage adapters and utilities
├── tests/                  # Unit and integration tests
└── temp/                   # Generated .arch.md files (local dev)
```

---

## Credits

RepoSwarm was born out of a hackathon at [Verbit](https://verbit.ai/), built by:
- [Moshe](https://github.com/mosher)
- [Idan](https://github.com/Idandos)
- [Roy](https://github.com/royosherove)

---

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make changes and add tests
4. Submit a pull request

---

## Fixes from March 2026 (2026-03-23)

### 🔧 DynamoDB Local — Table Creation Fails on Fresh Install

**Symptom:** `reposwarm repos add` returns 500 with "Request must contain either a valid AWS access key ID or X.509 certificate." `reposwarm doctor` shows `DynamoDB — DISCONNECTED` even though the container is running.

**Root cause:** The API server used a no-op SigV4 signer (`signer: { sign: async (req) => req }`) that stripped all auth headers. DynamoDB Local accepts unsigned requests for data operations (PutItem, GetItem) but rejects control plane operations (CreateTable, DescribeTable) with `MissingAuthenticationToken`. This caused `ensureTable()` to silently fail on startup — the table was never created, and all subsequent operations returned 500.

**Fix:** Removed the no-op signer. DynamoDB Local needs valid SigV4 signatures but doesn't verify the actual credentials — dummy static credentials with normal signing work fine.

**Update:** `docker compose pull api && docker compose up -d api`

### 🔧 Anthropic Provider — API Key Not Written to worker.env

**Symptom:** After running `reposwarm config provider setup` with the Anthropic provider, the `ANTHROPIC_API_KEY` was never written to `worker.env`. Investigations fail with authentication errors even though the key was entered during setup.

**Fix:** Added `APIKey` field to the provider config struct, added `--api-key` flag and interactive prompt, and wired it through to `WorkerEnvVars()` for Anthropic.

**Update:** `curl -fsSL https://raw.githubusercontent.com/reposwarm/reposwarm-cli/main/install.sh | sh`

### 🔧 Provider Switch — Stale Bedrock Env Vars Survive

**Symptom:** Switching from Bedrock to Anthropic (or vice versa) left stale environment variables (`CLAUDE_CODE_USE_BEDROCK=1`, `CLAUDE_PROVIDER=bedrock`) in `worker.env`, causing the worker to stay in Bedrock mode.

**Fix:** Added provider-aware cleanup to `writeWorkerEnvForProvider()` — removes exclusive env vars from other providers when switching.

### 🔧 DynamoDB Local — Fails on Machines Without AWS Credentials

**Symptom:** On fresh EC2 instances or machines without IAM roles or `~/.aws/credentials`, the API and worker containers fail because the AWS SDK tries to resolve credentials via IMDS and hangs.

**Fix:** Added dummy `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` defaults to API, worker, and UI services in the Docker Compose template. DynamoDB Local accepts any credentials.

### 2026-03-24

#### 🔧 UI: Repos added via CLI now visible in dashboard

**Symptom:** Repos added with `reposwarm repos add` appeared in the CLI but not in the web UI on Docker installs.

**Root cause:** The UI container had no way to reach the API container — `/v1/*` requests from the browser were hitting the UI's own Next.js server, which had no route for them.

**Fix:** Added Next.js rewrites to proxy `/v1/*` requests from the UI container to the API container. Repos added via CLI now appear immediately in the dashboard.

**Update:** `docker compose pull ui && docker compose up -d ui`

#### 🔧 CLI: `doctor` correctly detects provider credentials on Docker installs

**Symptom:** `reposwarm doctor` reported `ANTHROPIC_API_KEY — NOT SET` even when the key was correctly configured in `worker.env`.

**Root cause:** On Docker installs, `doctor` was querying the API container for environment variable status. The API container doesn't have access to `worker.env` — only the worker container does. So the key always appeared missing.

**Fix:** `reposwarm doctor` now reads `worker.env` directly from the local filesystem instead of querying the API container.

**Update:** `curl -fsSL https://raw.githubusercontent.com/reposwarm/reposwarm-cli/main/install.sh | sh`

#### 🔧 UI: Auto-Discover is now provider-agnostic

**Symptom:** The "Auto-Discover from CodeCommit" button implied discovery only worked with AWS CodeCommit.

**Fix:** Button text updated to "Auto-Discover". Discovery works with GitHub, GitLab, Azure DevOps, Bitbucket, and CodeCommit based on your configured git provider.

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).
