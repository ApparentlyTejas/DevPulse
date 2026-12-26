# DevPulse

DevPulse is a backend that tracks services, metrics, alerts, and incidents for an organization, and lets Claude triage and draft postmortems for those incidents, either over a normal REST API or over a native MCP server, so any MCP client (Claude Desktop included) can list, create, and act on the same incidents directly.

It is built like something meant to run, not a demo wrapped around a chatbot: org-scoped auth, Redis-backed rate limiting on every paid AI call, pagination on every unbounded list endpoint, a prod-safe secret guard, and a test suite that runs against real Postgres and Redis containers instead of mocking the database away.

![CI](https://github.com/ApparentlyTejas/DevPulse/actions/workflows/ci.yml/badge.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.0%20async-d71f00?logo=sqlalchemy&logoColor=white)
![Ruff](https://img.shields.io/badge/lint-ruff-261230?logo=ruff&logoColor=white)
![mypy](https://img.shields.io/badge/type%20checked-mypy%20strict-blue)
![Coverage](https://img.shields.io/badge/coverage-92%25-brightgreen)

## What it does

DevPulse models the core of an incident-management tool (think a small internal PagerDuty slice): organizations and members, services, metrics, alert rules and alert events, and incidents with a status lifecycle. On top of that it adds an AI layer backed by the Anthropic API:

- **Incident triage.** Claude reads an incident's title, severity, status, linked service, and description, and returns a structured summary, a suggested severity, and a confidence score, enforced through a forced tool call rather than parsed from freeform text. Every run is appended to an `incident_triages` table, so an incident keeps a full triage history, not just the latest guess.
- **Postmortem generation.** Claude drafts a postmortem strictly from the incident's recorded facts (timestamps, severity, linked service, full triage history) and is explicitly instructed to say "the data doesn't support a root cause" rather than invent one. Every draft is persisted, same as triage.
- **MCP server.** A separate process (`backend/mcp_server/`) exposes incidents, services, triage, and postmortems as MCP tools, so a model talking over the Model Context Protocol can list incidents, create one, trigger a triage, or pull a postmortem, all through the same authenticated REST API everything else uses.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        UI[REST API client]
        MCPClient[MCP client, e.g. Claude Desktop]
    end

    subgraph DevPulse Backend
        API[FastAPI app<br/>auth, orgs, services,<br/>metrics, alerts, incidents]
        AI[AI module<br/>triage + postmortem service]
        RL[Redis rate limiter<br/>per-org, per-minute]
        MCP[MCP server<br/>stdio process, no DB of its own]
    end

    PG[(PostgreSQL 16<br/>+ pgvector)]
    REDIS[(Redis 7)]
    CLAUDE[Anthropic API<br/>Claude, forced tool calls]

    UI -->|HTTPS + JWT| API
    MCPClient -->|MCP over stdio| MCP
    MCP -->|HTTPS + same access token<br/>same org-scoped authz| API
    API --> PG
    API --> AI
    AI --> RL
    RL --> REDIS
    AI -->|structured tool-call request| CLAUDE
    CLAUDE -->|summary, severity, confidence| AI
    AI -->|persist triage / postmortem| PG
```

The MCP server deliberately holds no database connection of its own. Every tool call it makes is a plain HTTP request against the already-running API, so it inherits the exact same org-membership authorization as any other client instead of duplicating that logic in a second place.

Inside the API, each domain (`app/modules/*`) is a self-contained router → service → models slice; the only module every other one depends on is `auth` (for `CurrentUser`), and `ai` is the one exception that reaches sideways into `incidents.service` to read the facts it triages or summarizes:

```mermaid
flowchart TB
  AUTH["modules/auth/<br/>router, service, security"]

  subgraph Domain["Sibling domain modules"]
    SVC["modules/services/"]
    MET["modules/metrics/"]
    ALR["modules/alerts/"]
    INC["modules/incidents/"]
  end

  SVC --> AUTH
  MET --> AUTH
  ALR --> AUTH
  INC --> AUTH

  AI["modules/ai/<br/>router, service, client"] --> AUTH
  AI -->|reads incident facts| INC
  AI --> CLAUDE[("Anthropic API")]

  MCPC["mcp_server/client.py"] -->|plain HTTPS, bearer token, no DB access| INC
  MCPC -->|plain HTTPS| SVC

  AUTH --> DB[("PostgreSQL")]
  SVC --> DB
  MET --> DB
  ALR --> DB
  INC --> DB
  AI --> DB
```

## Features

- Org-scoped auth with argon2id password hashing and JWT access tokens.
- Services, metrics, alert rules, alert events, and incidents, each with its own router, service layer, and SQLAlchemy models.
- Claude-backed incident triage with a persisted history (`incident_triages`), driven by a forced tool call so the response shape never depends on how the model phrases things.
- Claude-backed postmortem generation, grounded only in recorded incident facts, with a persisted history (`postmortems`).
- An MCP server (`devpulse-mcp`) exposing `list_incidents`, `get_incident`, `create_incident`, `update_incident_status`, `triage_incident`, `list_incident_triages`, `generate_postmortem`, `list_postmortems`, and `list_services` as MCP tools.
- Every unbounded list endpoint (incidents, services, alert events, metrics) returns `{items, total, limit, offset}` instead of a bare array; small, human-bounded collections (org members, alert rules) intentionally stay as plain lists.
- A Redis-backed, fixed-window rate limit shared by triage and postmortem generation, scoped per organization per minute, returning `429` with `Retry-After` when exceeded.
- An explicit Anthropic request timeout and retry count instead of the SDK's 600 second default, so a stalled Claude call can't hold a database session open for minutes.
- A prod secret guard: `Settings` refuses to construct when `APP_ENV=prod` and the JWT signing secret is still a default, a placeholder, or under 32 characters.

## Tech stack

| Layer | Technology |
| --- | --- |
| API | FastAPI, Python 3.12, Pydantic v2 |
| Database | PostgreSQL 16 with pgvector, SQLAlchemy 2.0 (async), Alembic migrations |
| Cache / queue | Redis 7, arq, APScheduler |
| Auth | argon2id (argon2-cffi), PyJWT |
| AI | Anthropic SDK (forced tool calls), MCP Python SDK |
| Testing | pytest, pytest-asyncio, testcontainers (real Postgres/Redis in CI), freezegun |
| Tooling | ruff, mypy (strict), uv, Docker Compose, GitHub Actions |
| Logging | structlog (structured JSON) |

Frontend (React, TypeScript, Vite, Tailwind, shadcn/ui, Base UI) lives in `frontend/`: auth, org switching, services, incidents, alert rules/events, metrics, AI triage/postmortems, and org members are all wired to the API. To run it:

```bash
cd frontend
npm install
cp .env.example .env   # defaults to http://localhost:8000/api/v1
npm run dev
```

Run its tests with `npm test` and its production build with `npm run build`.

## Running it locally

Requirements: Docker, Docker Compose v2, GNU Make.

```bash
cp .env.example .env       # then edit secrets, including ANTHROPIC_API_KEY
make up                    # starts postgres, redis, api
curl http://localhost:8000/healthz
make logs                  # tail container logs
make down                  # stop everything
```

Postgres and Redis are published on localhost only, so `psql` and `redis-cli` work from your machine but not from the network. Redis needs the password from `REDIS_PASSWORD` (`devpulse` in `.env.example`), and `make redis-cli` supplies it for you. With `APP_ENV=prod` the app refuses to start unless both the Redis and Postgres passwords are strong.

Tests, lint, and type-check:

```bash
make test
make lint
make typecheck
```

Or without Docker, from `backend/` with [uv](https://docs.astral.sh/uv/):

```bash
cd backend
uv sync --extra dev
uv run ruff check .
uv run ruff format --check .
uv run mypy app
uv run pytest --cov=app --cov-report=term-missing --cov-report=html
```

Integration tests spin up ephemeral Postgres and Redis containers via [testcontainers](https://testcontainers-python.readthedocs.io/), so Docker needs to be running, but no manual setup or secrets are required for them.

To run the MCP server against a running API:

```bash
cd backend
uv sync --extra dev
DEVPULSE_MCP_ACCESS_TOKEN=<a valid access token> \
DEVPULSE_MCP_ORG_ID=<the org to scope every call to> \
uv run devpulse-mcp
```

## Running in production mode

```bash
make prod-up       # builds the images and starts the stack
make prod-logs     # tail logs (SERVICE=api to follow one service)
make prod-down     # stop it, keeping volumes
```

This runs `docker-compose.yml` with `docker-compose.prod.yml` on top. Compose refuses to start unless `.env` sets all four of these:

- `SECURITY_JWT_SECRET`, at least 32 characters
- `POSTGRES_PASSWORD`, at least 16 characters
- `REDIS_PASSWORD`, at least 16 characters
- `ANTHROPIC_API_KEY`

The app also rejects weak or placeholder values when `APP_ENV=prod`. Use URL-safe secrets such as `openssl rand -hex 32`, because the Postgres connection string is built with the password inside it.

Only the web container is published, on `WEB_PORT` (default 8080). It is nginx: it serves the frontend and proxies `/api/` to the API. `/docs`, `/metrics`, `/healthz` and `/readyz` never reach the API: nginx answers those paths with the frontend page. Nginx overwrites `X-Forwarded-For` with the address it sees, so clients cannot spoof their IP. Once a trusted TLS proxy sits in front, enable the commented `real_ip` block in `frontend/nginx/default.conf` so the original client address survives. Postgres, Redis and the API publish nothing in this mode.

Migrations run in a one-shot `migrate` service that executes `alembic upgrade head`. The API and the worker start only after it succeeds, so a failed migration leaves them down instead of running against the wrong schema.

## Observability

The monitoring stack is optional and runs next to the app: Prometheus for metrics, Tempo for traces, Loki for logs, Alloy to ship container logs, and Grafana to look at all of it.

```bash
make obs-up                                   # dev stack plus monitoring (set GRAFANA_ADMIN_PASSWORD in .env, or pass it inline)
make prod-obs-up                              # production stack plus monitoring
make obs-down                                 # or prod-obs-down
```

Grafana is at http://127.0.0.1:3000, user `admin`, password from `GRAFANA_ADMIN_PASSWORD`. The variable has no default, and the down targets need it set too, because Compose reads the whole file before it stops anything. Grafana binds to 127.0.0.1 only. On a server, reach it through a tunnel:

```bash
ssh -L 3000:127.0.0.1:3000 user@host
```

The "DevPulse overview" dashboard has these panels:

- **HTTP:** request rate, 5xx ratio, in-flight requests, and p50, p95 and p99 latency by route.
- **AI and similarity:** Anthropic calls by outcome and their latency, similar-incident requests by outcome, and similar query duration.
- **Worker:** whether the embedding model is loaded, index jobs by outcome, embed duration, and reconcile runs and indexed counts.
- **Process:** CPU and resident memory.
- **Logs:** log volume by service, with the log stream below it.

Prometheus also evaluates alert rules from `infrastructure/observability/prometheus/alerts.yml`: a high 5xx ratio, high API latency, high latency on the AI routes, the API or worker being down, the worker model not loading, failing index jobs, and a high Anthropic error ratio. They show up in Grafana. Nothing is notified yet, so nobody gets paged when one fires.

Every request carries a request ID. In dev, logs are console text and `request_id` and `trace_id` appear as `key=value`. With any `APP_ENV` other than `local`, including `prod`, they are JSON.

The metrics endpoint is on by default (`OBSERVABILITY_METRICS_ENABLED`), and the worker serves its own on `OBSERVABILITY_WORKER_METRICS_PORT` (default 9101). Metrics assume one process per container. Running several uvicorn workers in one container would need Prometheus multiprocess mode, which is not set up.

**Log shipping and the Docker socket.** Alloy reads container logs through the Docker API, so the stack mounts `/var/run/docker.sock` into it. The mount is read-only, runs as root, and Alloy only ships containers from this Compose project. A read-only mount still allows Docker API calls, so treat Alloy as having root on the host, and do not run this stack on a machine where that is not acceptable. The alternative is to read `/var/lib/docker/containers` directly. That does not work on Docker Desktop, where those files live inside a VM, and the files carry no Compose labels to filter on. [ADR 0007](docs/adr/0007-self-hosted-observability.md) has the reasoning.

**Tracing.** Set `OTEL_EXPORTER_OTLP_ENDPOINT` and the API and worker export traces over OTLP/HTTP. The observability compose file sets it to `http://tempo:4318` for both. `OBSERVABILITY_OTEL_SAMPLE_RATIO` (0 to 1, default 1) controls how many traces are kept. Query strings are stripped from span URLs.

**Sentry.** Set `SENTRY_DSN` to report errors. DevPulse sends no user info, cookies, headers or request bodies, and every event goes through a scrubber before it leaves the process.

## CI

CI runs backend lint, types and tests, then frontend lint, types, tests and build. It also builds both images, runs `promtool` over the Prometheus config and alert rules, and runs `infrastructure/ci/smoke.sh`, which brings up the production stack in an isolated Compose project and checks it end to end. You can run the same script locally with `bash infrastructure/ci/smoke.sh`.

## Similar incidents

Open an incident and DevPulse shows the three past incidents in your org that look most like it. Three things use the same lookup: the panel on the incident page, `GET /organizations/{org_id}/incidents/{incident_id}/similar`, and a `find_similar_incidents` tool on the MCP server. Triage and postmortem prompts also get a short, clearly labeled section with close matches. The prompt tells Claude that matches may not share a cause, and a match only reaches a prompt if it clears a stricter floor than the panel does.

It runs on your machine and costs nothing per query. The embedder is [`Qwen/Qwen3-Embedding-0.6B-Q`](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) (Apache-2.0, int8 ONNX) run through fastembed 0.10.0, and the vectors live in pgvector. Search is a plain cosine lookup within the org. There is no lexical leg and no reranker, because both made results worse (see below).

How good is it? On a synthetic set of 100 incidents with known causes, the top 3 contains on average 62% of the other incidents with the same cause (recall@3 0.622, 95% CI 0.525 to 0.718), and at least one of them for 84 of 100 queries. The original design (hybrid search plus a cross-encoder reranker) scored 0.192 on the same set, and the first embedder alone scored 0.462. Cosine scores separate right from wrong matches only weakly, so the panel shows matches in ranked order with no confidence label. Full tables are in [RESULTS.md](backend/evals/similarity/RESULTS.md), the bake-off that picked the model is in [MODEL_SELECTION.md](backend/evals/similarity/MODEL_SELECTION.md), and the decision is in [ADR 0006](docs/adr/0006-dense-only-similarity-retrieval.md). The thresholds were tuned on synthetic data, so revisit them once you have real incidents.

Resources to plan for:

- The model download is about 1.1 GB, once.
- Only the worker loads the model. It peaks around 1.8 GB and settles around 1.4 GB, as measured in the Linux image. The API needs no extra memory for it.
- Embedding one incident takes about 0.4 to 0.8 s on a laptop CPU and about 2.6 s under Docker Desktop. Searching is fast because it reuses the stored vector (about 13 ms).

Embedding happens in the background, and never in the API. If you open the panel for an incident the worker has not indexed yet, the API asks the worker to do it and answers 503 with a `Retry-After` of 5 seconds. The panel shows "still being indexed" and checks again on its own for about two minutes, and the MCP tool passes the same message along. The worker indexes an incident when it is created or edited, and a reconciler runs every 10 minutes to pick up anything missed. Each run stops starting new incidents after 240 seconds, which is roughly 300 to 600 incidents on a laptop and about 90 under Docker Desktop, capped at 1000. For a large backfill, or after changing the model, run `devpulse-reindex-embeddings`. The reconciler also treats vectors from a different model as stale and rebuilds them on its own, just more slowly.

```bash
docker compose run --rm worker devpulse-download-models   # first start: fetch and verify the model files
make up
```

`devpulse-download-models` downloads the model into the shared cache volume and checks every file against a committed SHA-256 manifest. The worker checks it again at load time. On a mismatch, or if the model can't be loaded at all, the worker refuses to start and exits with an error, so new incidents are not indexed (their panels keep saying "still being indexed") while the rest of the API keeps running. Compose restarts the worker, which covers a download that failed halfway, and a tampered cache keeps failing loudly. fastembed fetches the model's current upstream files and has no way to pin a revision, so if upstream changes them, a fresh deploy fails verification until you review the change and regenerate the manifest with `devpulse-download-models --write-manifest`. Docker Compose turns the feature on for both services. Outside Compose it is off until you set `EMBEDDINGS_ENABLED=true`. Settings, all with an `EMBEDDINGS_` prefix: `ENABLED`, `CACHE_DIR`, `EMBED_MODEL`, `MIN_SCORE` (panel floor, default 0.55), `PROMPT_MIN_SCORE` (prompt floor, default 0.65, never below the panel floor), `RECONCILE_TIME_BUDGET_SECONDS`, `SIMILAR_RATE_LIMIT_PER_MINUTE`. See `.env.example`.

To rerun the evaluation (loads the real model, takes about a minute and a half, and needs Docker for the test database):

```bash
cd backend
DEVPULSE_REAL_MODELS=1 uv run pytest tests/realmodels -v -s
```

This rewrites `backend/evals/similarity/RESULTS.md` and fails if recall@3 or MRR@10 drops below the committed floors.

## Benchmarks

Reproducible locally with `backend/scripts/run_bench.sh` (seeds an org with 200 incidents, then runs [ApacheBench](https://httpd.apache.org/docs/2.4/programs/ab.html) against three endpoints that exercise different layers of the stack). Measured against the `make up` Docker stack (API + Postgres + Redis, no external AI calls) on an Apple M1, 8 cores:

| Endpoint | What it exercises | Requests/sec | Median | p95 | p99 |
|---|---|---|---|---|---|
| `GET /organizations/{org_id}/incidents` (c=10, n=500) | JWT auth, org-scoped paginated query | 339 | 25ms | 55ms | 114ms |
| `POST /organizations/{org_id}/incidents` (c=10, n=300) | JWT auth, org-scoped insert | 350 | 25ms | 40ms | 107ms |
| `POST /auth/login` (c=10, n=200) | argon2id password verification | 15 | 587ms | 1637ms | 1995ms |

The login endpoint is ~25x slower than the authenticated CRUD paths, deliberately: argon2id's memory-hard hashing is the whole point of that cost, not a bug to optimize away. The Claude-backed triage and postmortem endpoints are excluded from this benchmark because they call a real, metered Anthropic API; the rate limiter and timeout/retry settings described below exist precisely because that cost isn't something to load-test casually.

These numbers describe this machine and this seed, not a production SLA; rerun `run_bench.sh` on your own hardware before citing a number elsewhere.

## What's technically interesting here

- **Forcing structure out of an LLM, not parsing it out.** Both triage and postmortem generation use Anthropic's tool-call mechanism to force Claude into a fixed response shape (`summary`, `suggested_severity`, `confidence` for triage) instead of asking for JSON in a prompt and hoping. That removes an entire class of "the model added a markdown fence around its JSON" bugs that string-parsed LLM integrations tend to hit in production.
- **An MCP server with no database of its own.** Rather than building a second data-access layer for MCP clients, `mcp_server/` is a thin stdio process that calls the real API over HTTP using a real access token. That one design choice means the authorization rules (who can see which org's incidents) only exist in one place, and the MCP surface can never drift out of sync with the REST API's behavior as the product grows.
- **Picking the retrieval model by measurement.** The original design used hybrid search with a cross-encoder reranker. Before shipping it, a bake-off with selection rules written down in advance compared 11 embedders, every fusion variant, and 4 rerankers. The reranker lost by a wide margin (0.19 recall@3 against 0.46 for plain vector search), so the shipped pipeline is dense-only with a different embedder at 0.62.
- **Treating the Claude API as a cost center, not just a feature.** The rate limiter, the explicit request timeout (overriding the SDK's 600-second default), and the retry count are all aimed at one failure mode that most AI side-projects never think about: a bug or an abusive client quietly running up real money against a paid API while holding database connections open. Those three pieces plus the prod secret guard are the difference between "AI demo" and "AI feature with a production incident budget."

## Project status

| Phase | Area | Status |
| --- | --- | --- |
| Phase 1 | Core backend (auth through incidents) | Done |
| Phase 2 | AI layer (Claude triage, MCP, similar incidents) | Done: triage, postmortems, the MCP server, and similar-incident search are shipped |
| Phase 3 | Frontend | Done: auth, org switching, services, incidents, alert rules/events, metrics, AI triage/postmortems, and org members are all shipped |
| Phase 4 | Production infrastructure | In progress: pagination, rate limiting, Claude timeouts/retries, the prod secret guard, the production container and compose file, CI for the frontend and both images, metrics, tracing, request IDs, and the monitoring stack are shipped; hosting and deployment, and alert notifications, are next |
| Phase 5 | Polish, docs, demo | Not started |

See [docs/adr/](docs/adr) for the architecture decision records behind these choices.
