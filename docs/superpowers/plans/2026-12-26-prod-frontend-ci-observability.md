# Production frontend container, frontend CI and observability: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build three things:
- run the full stack in production mode behind a single nginx entry point
- check the frontend and both Docker images in CI
- instrument the API and worker with request IDs, Prometheus metrics, tracing and optional Sentry, plus an optional self-hosted Grafana stack

**Architecture:**
- **Frontend:** the `frontend/Dockerfile` image serves `dist/` with nginx and proxies `/api/` to `api:8000`. `docker-compose.prod.yml` publishes only that container.
- **Instrumentation:** a new `app/observability/` package holds one pure ASGI middleware (request ID, access log, HTTP metrics), the metric objects, tracing setup and Sentry setup. Domain metrics are recorded at single points in the AI service, the similarity router, indexing and the runtime.
- **Monitoring stack:** `docker-compose.observability.yml` adds Prometheus, Grafana, Tempo, Loki and Alloy, configured from `infrastructure/observability/`.

**Tech stack:** FastAPI, structlog, prometheus-client, OpenTelemetry SDK (OTLP over HTTP), sentry-sdk, arq, React 19 + Vite + Vitest + oxlint, nginx-unprivileged, Docker Compose 2.24+, GitHub Actions, Prometheus, Grafana, Tempo, Loki, Grafana Alloy.

**Spec:** `docs/superpowers/specs/2026-12-26-prod-frontend-ci-observability-design.md`. Read it fully before any task. It holds the exact headers, metric names, alert thresholds and threat model, and this plan does not repeat them.

## Global constraints

- Zero spend. No required external accounts. Sentry is active only when `SENTRY_DSN` is set, and tracing only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
- With every observability setting at its default, the existing behavior holds: all existing backend tests (337 passed, 1 skipped) and frontend tests (148) pass.
- Every image has an arm64 build and is pinned to an exact version tag.
- Metric labels never carry raw paths, user, org or incident IDs. The route label is the matched route template, or `unmatched`.
- Telemetry never records the Authorization or Cookie headers, request or response bodies, prompts, incident text, SQL parameters or query strings.
- The public port serves only static files and `/api/`. `/metrics`, `/docs`, `/healthz`, `/readyz`, port 9101, Prometheus, Tempo, Loki and Alloy are never published. Grafana is published only on `127.0.0.1:3000`.
- Backend: `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy app mcp_server` stay clean. Frontend: `npm run lint` (0 errors, 3 pre-existing warnings), `npx tsc -b` and `npm test` pass.
- No em dashes anywhere: code, comments, docs or commit messages.
- Commits are authored by the configured git user only, with no Co-Authored-By and no Claude, Anthropic or "Generated with" text. Imperative subject, short body saying why. Never use bare `git stash`.
- Python package for the new code is `app/observability/`. Do not reuse the name `metrics`, because `app/modules/metrics` and `tests/integration/test_metrics.py` already exist for the domain feature.

## Review focus

1. **A scanner hitting random paths** (`/wp-login.php`, `/api/v1/xyz123`) must not create new metric series; all of it counts under `route="unmatched"`. Tested in Task 5.
2. **A hostile `X-Request-ID`** (contains a newline, is 10 KB long, or is empty) is replaced with a generated ID, never logged verbatim. Tested in Task 4.
3. **Refreshing a deep link** (`/incidents/<uuid>`) returns the SPA, but an unknown API path (`/api/v1/nope`) returns the API's JSON 404, not `index.html`. Tested in Task 8's smoke script.
4. **A slow AI request** of about 90 s is not cut off by nginx with a 504. nginx's proxy read timeout is at least 120 s. Asserted in Task 8 by checking `nginx -T` output in the running web container.
5. **A missing production secret** (for example `REDIS_PASSWORD` unset) makes `docker compose ... config` fail with the variable named, instead of starting with a default. Tested in Task 8's smoke script before the stack starts.

---

### Task 1: Frontend relative API base, dev proxy, self-hosted fonts, Node pin

**Files:**
- Modify: `frontend/src/lib/api/client.ts:12-13`, `frontend/vite.config.ts`, `frontend/index.html`, `frontend/src/index.css` (or wherever the global styles live)
- Create: `frontend/.nvmrc`, holding the current Node LTS major (24 at time of writing, so verify it), and the font files under `frontend/public/fonts/`, or an `@fontsource` dependency
- Test: `frontend/src/lib/api/client.test.ts` (create if absent)

**Interfaces:**
- Produces: `API_BASE_URL` defaults to `"/api/v1"`. `VITE_API_BASE_URL` overrides it. Tasks 2 and 8 rely on this.

- [ ] **Step 1: Write a failing test.** Requests go to `/api/v1/...` when `VITE_API_BASE_URL` is unset. Stub `fetch` with `vi.stubGlobal`, and stub the env with `vi.stubEnv` plus a dynamic `import()` after `vi.resetModules()`. Assert that the first argument passed to `fetch` starts with `/api/v1/`.
- [ ] **Step 2:** Run `npx vitest run src/lib/api/client.test.ts`. Expect a FAIL showing `http://localhost:8000`.
- [ ] **Step 3: Change the default to `"/api/v1"`.** Add `server.proxy: { '/api': 'http://localhost:8000' }` to the Vite config. Update `frontend/.env.example` so the commented example shows the override as optional.
- [ ] **Step 4: Self-host the fonts.**
  - Self-host IBM Plex Sans (400, 500, 600) and IBM Plex Mono (400, 500) as woff2 with `font-display: swap`.
  - Remove the three Google Fonts tags from `index.html`.
  - Keep the same family names the Tailwind config uses, so the rendered look does not change.
- [ ] **Step 5: Verify.**
  - `npm test`, `npx tsc -b`, `npm run lint` and `npm run build` all pass.
  - `grep -r "googleapis\|gstatic" frontend/index.html frontend/src` finds nothing.
- [ ] **Step 6: Commit** with subject "Default the API client to a relative path and self-host the fonts".

### Task 2: Frontend production image

**Files:**
- Create: `frontend/Dockerfile`, `frontend/.dockerignore`, `frontend/nginx/default.conf`, and `frontend/nginx/security-headers.conf` (an include file, so the headers apply in every `location` block; nginx `add_header` is not inherited once a location sets its own)

**Interfaces:**
- Consumes: Task 1's relative base URL.
- Produces: the image listens on 8080 as non-root, with a healthcheck on `/`, and proxies `/api/` to `http://api:8000/api/`. Task 3 runs it as service `web`.

- [ ] **Step 1: Write the Dockerfile.**
  - **Build stage:** `node:${NODE_VERSION}-alpine`, pinned. `ARG NODE_VERSION` must equal `frontend/.nvmrc`; the build context cannot read files outside `frontend/`, so CI checks they match (Task 8). Runs `npm ci` with the lockfile copied first so the layer caches, then `npm run build`.
  - **Runtime stage:** `nginxinc/nginx-unprivileged:<version>-alpine`, pinned. Copies `dist/` to `/usr/share/nginx/html` and the confs to `/etc/nginx/conf.d/`.
  - `HEALTHCHECK` uses `wget -q --spider http://127.0.0.1:8080/`.
- [ ] **Step 2: Write the `.dockerignore`.** Exclude `node_modules`, `dist`, `coverage`, `.env*` and `*.log`.
- [ ] **Step 3: Write the nginx config,** following the spec's section 1 exactly:
  - **Routing:**
    - `location /api/` proxies to `http://api:8000`.
    - `location /assets/` gets the immutable cache header.
    - `location /` uses `try_files $uri /index.html` with `no-cache` on `index.html`.
  - **Proxy headers:**
    - `X-Request-ID`: use a `map` that keeps `$http_x_request_id` when it matches `^[A-Za-z0-9-]{8,64}$`, and otherwise uses `$request_id`.
    - `X-Forwarded-For $remote_addr`, `X-Forwarded-Proto $scheme`, `Host`.
  - **Limits:** `proxy_read_timeout 120s`, `client_max_body_size 1m`, gzip, `server_tokens off`.
  - **Front-proxy switch:** a commented `real_ip` block, with one comment line saying when to enable it.
  - **Headers:** the security headers include in every location.
- [ ] **Step 4: Verify locally.**
  - `docker build -t devpulse-web:local frontend` succeeds.
  - `docker run --rm -d -p 8080:8080 --name web-check devpulse-web:local`, then `curl -sI localhost:8080/` shows `200`, the `Content-Security-Policy` and the other spec headers.
  - `curl -s localhost:8080/incidents/abc` returns the HTML root div.
  - `docker exec web-check id -u` prints a non-zero uid.
  - Stop the container.
- [ ] **Step 5: Commit** with subject "Add the production frontend image served by nginx".

### Task 3: Production compose file and Make targets

**Files:**
- Create: `docker-compose.prod.yml`
- Modify: `docker-compose.yml` (bind the API port to `127.0.0.1`), `Makefile`

**Interfaces:**
- Consumes: the Task 2 image.
- Produces: `make prod-up`, `make prod-down`, `make prod-logs`, and a compose variable `COMPOSE_PROD := docker compose -f docker-compose.yml -f docker-compose.prod.yml` in the Makefile, which Tasks 7 and 8 reuse.

- [ ] **Step 1: Write `docker-compose.prod.yml`,** following the spec's section 1 and its resolution notes:
  - **Services and ports:**
    - `web`: builds `./frontend`, image `devpulse-web:local`, publishes `${WEB_PORT:-8080}:8080`, depends on a healthy `api`.
    - `ports: !reset []` on `api`, `postgres` and `redis`.
  - **Migrations:** a `migrate` service using the backend image with `command: ["alembic", "upgrade", "head"]` and `restart: "no"`. The `api` and `worker` depend on it with `service_completed_successfully`.
  - **Environment:**
    - `APP_ENV: prod`, and `EMBEDDINGS_ENABLED: ${EMBEDDINGS_ENABLED:-true}` on `api` and `worker`.
    - Required secrets use `${VAR:?set VAR in .env}` for `SECURITY_JWT_SECRET`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and `ANTHROPIC_API_KEY`, on every service that reads them.
    - Postgres's own `POSTGRES_PASSWORD` and Redis's `REDIS_PASSWORD` use `:?` too, overriding the base file's `:-devpulse` defaults.
- [ ] **Step 2: Add the Make targets** `prod-up` (`$(COMPOSE_PROD) up -d --build`, then print the web URL), `prod-down` and `prod-logs`.
- [ ] **Step 3: Verify.**
  - With a scratch `.env` holding strong hex secrets and `EMBEDDINGS_ENABLED=false`, run `make prod-up`.
  - `curl localhost:8080/api/v1/openapi.json` returns 200.
  - `docker compose -f docker-compose.yml -f docker-compose.prod.yml ps --format '{{.Service}} {{.Publishers}}'` shows only `web` published.
  - `curl -s -o /dev/null -w '%{http_code}' localhost:8000/healthz` fails to connect.
  - Run `make prod-down` and delete the scratch `.env`, restoring any `.env` you moved aside.
  - `docker compose config -q` (dev) still passes.
- [ ] **Step 4: Commit** with subject "Add a production compose file with one public port".

### Task 4: Observability settings, request IDs and the access log

**Files:**
- Create: `backend/app/observability/__init__.py`, `backend/app/observability/http.py`
- Modify: `backend/app/core/config.py`, `backend/app/main.py`, `backend/app/workers/queue.py`, `backend/app/workers/settings.py`, and the `backend/Dockerfile` CMD plus the `docker-compose.override.yml` command (add `--no-access-log`, so the new access log is not duplicated)
- Test: `backend/tests/unit/test_request_context.py`, plus additions to `tests/unit/test_job_serialization.py` and `tests/integration/test_similarity_jobs.py`

**Interfaces:**
- Produces:
  - `ObservabilitySettings` on `Settings.observability`, with these fields:
    - `metrics_enabled: bool = True`, env `OBSERVABILITY_METRICS_ENABLED`
    - `worker_metrics_port: int = 9101`
    - `otel_endpoint: str | None = None`, env alias `OTEL_EXPORTER_OTLP_ENDPOINT`
    - `otel_sample_ratio: float = 1.0`, bounded to [0, 1]
    - `sentry_dsn: SecretStr | None = None`, env alias `SENTRY_DSN`, with an empty string treated as None
  - `RequestContextMiddleware(app)`, a pure ASGI class in `app/observability/http.py`, and `REQUEST_ID_HEADER = "X-Request-ID"`.
  - `index_incident_job(ctx, incident_id: str, request_id: str | None = None)`.

- [ ] **Step 1: Write the failing unit tests.** Use a tiny Starlette app wrapped in the middleware, a route that logs one event, and `structlog.testing.capture_logs`.
  - `test_generates_request_id_when_absent`: the response header matches `^[0-9a-f]{32}$`.
  - `test_keeps_valid_inbound_request_id`: `abcd-1234-efgh` is echoed back.
  - `test_replaces_invalid_request_id`, parametrized over `"bad\nid"`, `"x" * 10_000`, `""` and `"short"`: a generated ID is returned and the bad value appears in no captured log.
  - `test_request_id_bound_in_logs_and_cleared`: the route's log event has `request_id`, and after the request, `structlog.contextvars.get_contextvars()` has no `request_id`.
  - `test_access_log_uses_route_template`: a request to `/items/42?secret=x` logs one `http.request` event with `route="/items/{item_id}"`, `status=200`, an int `duration_ms`, and no `secret` anywhere.
  - Settings tests: the defaults, `SENTRY_DSN=""` becoming None, and a sample ratio of 1.5 being rejected.
- [ ] **Step 2:** Run `uv run pytest tests/unit/test_request_context.py -q`. Expect a FAIL with an import error.
- [ ] **Step 3: Implement the settings and the middleware.**
  - The middleware handles only `http` scopes and passes everything else straight through.
  - It wraps `send` to add the header on `http.response.start`, and reads `scope["route"].path` after the app returns.
  - It logs `http.request` with `method`, `route`, `status`, `duration_ms`, `request_id` and `client_ip` (from `scope["client"]`, which uvicorn's proxy headers already resolve).
  - It clears its contextvars in `finally`.
  - Register it in `create_app` as the outermost middleware, added after CORS. Add `expose_headers=["X-Request-ID"]` to CORS.
- [ ] **Step 4: Propagate the request ID to jobs.**
  - `ArqJobQueue.enqueue_index` reads `structlog.contextvars.get_contextvars().get("request_id")` and passes it as the third positional argument, only when it is set. The job ID is unchanged.
  - `index_incident_job` binds `request_id` with `structlog.contextvars.bound_contextvars` when it is given.
  - **Tests:**
    - a job called with and without the argument both run
    - the JSON serializer round-trips the three-argument form
    - an integration test shows that a `/similar` 503 enqueue carries the caller's `X-Request-ID`, by inspecting the queued job's args through the arq pool or the existing fake queue
- [ ] **Step 5: Verify.** Run the full backend suite, ruff, format and mypy. Everything is green.
- [ ] **Step 6: Commit** with subject "Add request IDs and a structured access log".

### Task 5: Prometheus metrics

**Files:**
- Create: `backend/app/observability/metrics.py`
- Modify: `backend/app/observability/http.py`, `backend/app/main.py` (mount `/metrics`), `backend/app/modules/ai/service.py` (`_call_claude`, `_call_claude_text`), `backend/app/modules/similarity/router.py`, `backend/app/modules/similarity/indexing.py` (`index_incident`, `reconcile`), `backend/app/modules/similarity/runtime.py` (`embed`), `backend/app/workers/settings.py` (`startup`), `backend/pyproject.toml` (`prometheus-client`), `uv.lock`
- Test: `backend/tests/unit/test_observability_metrics.py`, `backend/tests/integration/test_observability_http.py`

**Interfaces:**
- Consumes: `RequestContextMiddleware` and `ObservabilitySettings`.
- Produces: the metric objects named in the spec's section 3, module-level in `app/observability/metrics.py`, plus `start_worker_metrics_server(port: int) -> None` and `MODEL_READY` (a Gauge that is only set when embeddings are enabled). Task 7's dashboard and alert rules use these exact names:
  - `http_requests_total`
  - `http_request_duration_seconds`
  - `http_requests_in_progress`
  - `devpulse_ai_requests_total`
  - `devpulse_ai_request_duration_seconds`
  - `devpulse_similar_requests_total`
  - `devpulse_similar_query_duration_seconds`
  - `devpulse_index_jobs_total`
  - `devpulse_embed_duration_seconds`
  - `devpulse_reconcile_runs_total`
  - `devpulse_reconcile_indexed_total`
  - `devpulse_worker_model_ready`

- [ ] **Step 1: Write the failing tests.** Read values with `prometheus_client.REGISTRY.get_sample_value` and assert deltas, because the registry is process-global.
  - `test_known_route_counted_by_template` (integration, with the `client` fixture): a GET on an incident route increments `http_requests_total{route="/api/v1/organizations/{org_id}/incidents/{incident_id}", method="GET", status="200"}`.
  - `test_unknown_paths_share_unmatched`: GETs on `/wp-login.php` and `/api/v1/xyz123` both land in `route="unmatched"`, and no sample label contains `wp-login` or `xyz123`.
  - `test_metrics_endpoint_serves_text`: `GET /metrics` is 200 with `text/plain; version=0.0.4`, and is not under `/api/v1`.
  - `test_metrics_disabled`: with `metrics_enabled=False`, `/metrics` is 404.
  - AI outcomes (unit, with `tests/ai_fakes.py`): ok, `APITimeoutError` becoming timeout, `RateLimitError` becoming rate_limited, and another `APIError` becoming error. Each increments the matching `{kind, outcome}` once, for both triage and postmortem.
  - Similar outcomes (integration): ok, not_indexed (the 503 path) and disabled.
  - Indexing: `index_incident` increments `devpulse_index_jobs_total{outcome}` for each `IndexOutcome` reached. Reconcile increments its run counter with `budget_stopped` and adds `indexed`.
  - Worker: `startup()` calls `start_worker_metrics_server` before `wait_ready`, asserted with monkeypatched fakes that record the call order. `MODEL_READY` is 0 during the wait and 1 after, and has no sample when embeddings are disabled.
- [ ] **Step 2:** Run them and expect them to FAIL.
- [ ] **Step 3: Implement.**
  - Histograms use explicit buckets suited to each metric: HTTP from 5 ms to 10 s, AI from 0.5 s to 120 s, embed from 50 ms to 10 s.
  - Record each outcome at exactly one point.
  - The middleware skips recording for `/metrics` itself.
  - Mount `/metrics` with `prometheus_client.make_asgi_app()` only when `metrics_enabled` is true.
  - Add a module comment saying the single-process assumption is why multiprocess mode is not used.
- [ ] **Step 4: Verify.** Run the full suite, ruff, format and mypy.
- [ ] **Step 5: Commit** with subject "Expose Prometheus metrics from the API and worker".

### Task 6: Tracing, log correlation and Sentry

**Files:**
- Create: `backend/app/observability/tracing.py`, `backend/app/observability/errors.py`
- Modify: `backend/app/main.py`, `backend/app/workers/settings.py`, `backend/app/core/logging.py` (add a processor), `backend/pyproject.toml`, `uv.lock`
- Test: `backend/tests/unit/test_tracing.py`, `backend/tests/unit/test_sentry_scrub.py`

**Interfaces:**
- Produces:
  - `configure_tracing(settings: Settings, service_name: str, *, app: FastAPI | None = None, engine: AsyncEngine | None = None, exporter: SpanExporter | None = None) -> bool`. Returns whether tracing was installed. `exporter` exists so tests can pass an `InMemorySpanExporter`.
  - `add_trace_context(logger, method, event_dict)`, a structlog processor.
  - `configure_error_reporting(settings: Settings) -> bool` and `scrub_event(event, hint) -> event`.
  - Service names `devpulse-api` and `devpulse-worker`.

- [ ] **Step 1: Write the failing tests.**
  - `test_tracing_off_without_endpoint`: returns False, and the global tracer provider is still the default no-op or proxy.
  - `test_request_produces_server_and_sql_spans`: with an in-memory exporter and a test app plus engine, one request yields a server span named after the route template, and at least one child span from SQLAlchemy whose statement attribute has no literal parameter values.
  - `test_no_auth_header_in_span_attributes`: after a request with `Authorization: Bearer secret`, no exported span attribute value contains `secret`.
  - `test_health_and_metrics_excluded`: `/healthz` and `/metrics` produce no spans.
  - `test_log_lines_carry_trace_id`: inside an active span, `add_trace_context` adds a 32-hex `trace_id` and a 16-hex `span_id`. Outside a span it adds nothing.
  - `test_scrub_event_strips_sensitive_fields`: the Authorization and Cookie headers, `request.data` and `request.cookies` are removed or redacted, and other fields are kept.
  - `test_error_reporting_off_without_dsn`.
- [ ] **Step 2:** Run them and expect them to FAIL.
- [ ] **Step 3: Implement.**
  - Use the OTLP HTTP exporter (`<endpoint>/v1/traces`), `ParentBased(TraceIdRatioBased(ratio))`, `BatchSpanProcessor`, and the FastAPI, SQLAlchemy, Redis and httpx instrumentors. The FastAPI instrumentor gets `excluded_urls="healthz,readyz,metrics"`.
  - The worker wraps each job in a manual span named after the function.
  - Sentry uses `send_default_pii=False`, `before_send=scrub_event`, `environment=app_env` and `release=__version__`.
  - Call both from `create_app` and from the worker's `startup`.
- [ ] **Step 4: Verify** the full suite and the static checks. Also check that `uv run python -c "import app.main"` with no OTEL or Sentry env prints no exporter warnings.
- [ ] **Step 5: Commit** with subject "Add opt-in tracing and error reporting".

### Task 7: Monitoring stack

**Files:**
- Create: `docker-compose.observability.yml` and, under `infrastructure/observability/`:
  - `prometheus/prometheus.yml`
  - `prometheus/alerts.yml`
  - `tempo/tempo.yml`
  - `loki/loki.yml`
  - `alloy/config.alloy`
  - `grafana/provisioning/datasources/datasources.yml`
  - `grafana/provisioning/dashboards/dashboards.yml`
  - `grafana/dashboards/devpulse-overview.json`
- Modify: `Makefile` (`obs-up`, `obs-down`, `prod-obs-up`)

**Interfaces:**
- Consumes: the Task 5 metric names, the Task 6 OTLP endpoint setting, and Task 3's `COMPOSE_PROD`.
- Produces: `make obs-up`, which serves Grafana on `http://127.0.0.1:3000`. CI (Task 8) runs `promtool check rules` and `promtool check config` on these files.

- [ ] **Step 1: Write the compose file,** following the spec's section 4:
  - five services with pinned arm64-capable versions, named volumes for each data store, and no published ports except Grafana on `127.0.0.1:3000`
  - `GRAFANA_ADMIN_PASSWORD` set with `:?`
  - the file sets `OTEL_EXPORTER_OTLP_ENDPOINT: http://tempo:4318` on `api` and `worker`
- [ ] **Step 2: Configure log shipping.** Before using the Docker socket, check whether Alloy can tail `/var/lib/docker/containers/*/*.log` read-only, with labels coming from compose. Use that if it works on Docker Desktop and Linux. Otherwise mount the socket read-only and keep the risk comment.
- [ ] **Step 3: Write the alert rules and the dashboard,** exactly as listed in the spec. The dashboard JSON uses a datasource UID variable so provisioning binds it. Trace-to-logs and logs-to-trace links use `trace_id`.
- [ ] **Step 4: Verify.**
  - `docker run --rm -v $PWD/infrastructure/observability/prometheus:/p --entrypoint promtool prom/prometheus:<pinned> check config /p/prometheus.yml` passes, and so does `check rules /p/alerts.yml`.
  - `make obs-up` (dev) brings everything up healthy.
  - After a few API requests: Prometheus targets `api` and `worker` are UP, the dashboard panels show data, a log line in Loki shows `request_id`, and a trace opens in Tempo from a log line's `trace_id`.
  - Note what you saw in the task report.
  - Run `make obs-down`.
- [ ] **Step 5: Commit** with subject "Add an optional Prometheus, Grafana, Tempo and Loki stack".

### Task 8: CI for the frontend, the images and a production smoke test

**Files:**
- Create: `infrastructure/ci/smoke.sh`
- Modify: `.github/workflows/ci.yml`

**Interfaces:**
- Consumes: everything above.

- [ ] **Step 1: Write `infrastructure/ci/smoke.sh`.**
  - **Shell setup:** bash with `set -euo pipefail`, runnable locally from the repo root. It takes no arguments and writes its scratch `.env` to a temp file, passed with `--env-file`. It must never touch a real `.env`.
  - **Missing-secret check:** first assert that `docker compose -f docker-compose.yml -f docker-compose.prod.yml config` without `REDIS_PASSWORD` exits non-zero and names `REDIS_PASSWORD` (Review focus 5).
  - **Bring-up:** generate hex secrets with `openssl rand -hex 32`, set a dummy `ANTHROPIC_API_KEY` and `EMBEDDINGS_ENABLED=false`, then run `up -d --build --wait` for postgres, redis, migrate, api, worker and web.
  - **Assertions through `localhost:${WEB_PORT}`:**
    - `/` returns 200 and contains `id="root"`
    - `/incidents/00000000-0000-0000-0000-000000000000` returns HTML
    - `/api/v1/nope` returns a JSON 404, not HTML
    - `/api/v1/openapi.json` returns 200
    - `/metrics` and `/docs` return the SPA HTML or a 404, never Prometheus text or Swagger
    - the CSP, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy` and HSTS headers are present on `/`
    - an `/api/` response has an `X-Request-ID` header
  - **Inside the compose network:** `docker compose exec -T api curl -fsS http://localhost:8000/metrics` contains `http_requests_total`, and `curl -fsS http://worker:9101/metrics` contains `devpulse_index_jobs_total`.
  - **nginx timeout:** `docker compose exec -T web nginx -T` shows `proxy_read_timeout 120s` (Review focus 4).
  - **Teardown:** a `trap` runs `down -v`, and prints `docker compose logs` on failure.
- [ ] **Step 2: Run it locally and see it pass.** Then break it once on purpose, for example by commenting out the CSP include, see it fail, and restore it.
- [ ] **Step 3: Edit `ci.yml`.**
  - Add workflow-level `permissions: contents: read`.
  - Add a `frontend` job with `defaults.run.working-directory: frontend`, using `actions/setup-node` with `node-version-file: frontend/.nvmrc` and the npm cache. A step fails if the `NODE_VERSION` ARG in `frontend/Dockerfile` differs from `frontend/.nvmrc`. It runs `npm ci`, `npm run lint`, `npx tsc -b`, `npm test` and `npm run build`.
  - Add an `images` job:
    - `docker/setup-buildx-action`
    - `docker/build-push-action` for `./backend` and `./frontend` with `push: false`, `load: true` and the gha cache
    - the promtool checks from Task 7
    - `docker compose -f docker-compose.yml -f docker-compose.observability.yml config -q`, with a dummy Grafana password in the env
    - finally `bash infrastructure/ci/smoke.sh`
  - Existing jobs keep their working directory.
- [ ] **Step 4: Verify.**
  - `actionlint` passes, if available (`docker run --rm -v $PWD:/repo -w /repo rhysd/actionlint:latest`).
  - Push the branch. All CI jobs go green on GitHub. Report the run URL.
- [ ] **Step 5: Commit** with subject "Check the frontend, both images and a production smoke test in CI".

### Task 9: Docs

**Files:**
- Modify: `README.md`, `.env.example`
- Create: `docs/adr/0007-self-hosted-observability.md`

- [ ] **Step 1: README.**
  - Add a "Running in production mode" section: the command, the required env vars, the single public port, and how migrations run.
  - Add an "Observability" section:
    - `make obs-up`, the Grafana URL and password variable
    - the SSH tunnel command for a server (`ssh -L 3000:127.0.0.1:3000 user@host`)
    - what the dashboard shows, and that alerts have no notifications yet
    - the log shipping security note
    - how to turn on tracing and Sentry
  - Update the Phase 4 row and drop "(AWS)".
  - Change the dev URLs printed by `make up` if any changed.
  - Plain sentences that sound human-written, with no filler.
- [ ] **Step 2: `.env.example`.** Add commented `WEB_PORT`, `GRAFANA_ADMIN_PASSWORD`, `OBSERVABILITY_METRICS_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OBSERVABILITY_OTEL_SAMPLE_RATIO` and `SENTRY_DSN`, one line each on what they do.
- [ ] **Step 3: ADR 0007.** Write context, decision, alternatives (in-app only, Grafana Cloud), consequences (RAM, single-process metrics, the log shipping trade-off as built in Task 7), and the date 2026-12-26. Match the format of ADRs 0005 and 0006.
- [ ] **Step 4: Verify.** `grep -rnP '\x{2014}' README.md .env.example docs/adr/0007*` (the em dash character) returns nothing.
- [ ] **Step 5: Commit** with subject "Document production mode and the observability stack".

---

## Execution notes for the coordinator

- **Two tracks run in parallel:**
  - **Frontend track:** Task 1, then Task 2, then Task 3. It touches only `frontend/`, `docker-compose.yml`, `docker-compose.prod.yml` and the Makefile.
  - **Backend track:** Task 4, then Task 5, then Task 6. It touches only `backend/` and `docker-compose.override.yml`.

  The tracks share no files. The Makefile is touched by Task 3 and later by Task 7. Run them in separate worktrees off `main` and merge both before Task 7.
- Tasks 7, 8 and 9 run in that order after both tracks merge.
- Final gate:
  - a whole-branch review
  - the `security-review` skill on the full diff, as the owner's hardened-backend rule requires
  - the full backend and frontend suites
  - the smoke script
  - green CI on GitHub
- Merge to `main` with a regular merge commit and push.
