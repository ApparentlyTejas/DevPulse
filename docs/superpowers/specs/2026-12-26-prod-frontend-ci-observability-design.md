# Production frontend container, frontend CI, and observability

Date: 2026-12-26
Status: Draft for approval

## Intent

Phase 4 of the roadmap is production infrastructure. Hosting is undecided (the leading option is a single free Oracle Cloud ARM server running compose), so this work covers the three pieces that do not depend on where the app ends up:

1. A production container for the React app, so the whole stack runs from compose in production mode.
2. Frontend checks and Docker image builds in CI, which today checks only the backend.
3. Observability built into the API and worker, plus an optional monitoring stack (Prometheus, Grafana, Tempo, Loki) that runs locally now and on the server later without changes.

The owner wants this production grade, at zero spend, with no new paid accounts or required external services.

## Goals

- `docker compose -f docker-compose.yml -f docker-compose.prod.yml up` runs the full stack with one public port (the web container). The API, worker, Postgres and Redis are not reachable from outside the compose network.
- The browser talks to one origin. The web container serves the SPA and proxies `/api/` to the API, so no CORS configuration is needed in production.
- CI fails on frontend lint, type, test or build errors, on a broken Dockerfile for either image, and on a production stack that does not come up and serve through nginx.
- Every request has a request ID that appears in the response header, in every log line written while handling it, and in the trace.
- The API and the worker expose Prometheus metrics. A provisioned Grafana dashboard shows traffic, latency, errors, AI calls, index jobs and the reconciler.
- Traces cover HTTP requests, SQL, Redis and outgoing HTTP (the Anthropic client), viewable in Grafana through Tempo, with log lines linked to their trace.
- Logs from every container land in Loki and are searchable by request ID and trace ID.

## Non-goals

- Choosing or provisioning a host, Terraform, TLS certificates, DNS, image publishing to a registry, and deploy automation. These come with the hosting decision.
- Alert notifications (email, Slack, pager). Alert rules are defined and visible in Grafana; routing them somewhere waits for deployment.
- Changing how auth tokens are stored in the browser.
- Horizontal scaling (multiple API replicas, multi-process uvicorn).

## Anti-goals

- Anything that makes metrics, Grafana, Prometheus, Loki, Tempo or Swagger UI reachable from the public port.
- High-cardinality metric labels (raw paths, user IDs, org IDs, incident IDs).
- Telemetry that carries secrets or personal data: no Authorization headers, request bodies, prompts, incident text or tokens in logs, span attributes or error reports.
- Making the monitoring stack required. The app must run, and every test must pass, with all of it off.

## Constraints

- Zero spend. All images are open source and self-hosted. Sentry is optional and only active when a DSN is set (its free tier exists, but nothing requires it).
- Existing stack: FastAPI, async SQLAlchemy, Redis, arq worker, structlog JSON logs, React 19 + Vite + Vitest + oxlint, uv, strict mypy, ruff, testcontainers.
- The target server is likely ARM (aarch64), so every image used must have an arm64 build. CI builds for amd64 only for now (no push), but nothing may block a multi-arch build later.
- The user's global rules apply: hardened-backend practices and a security review before done, no em dashes, human-sounding in-app copy, commits authored by the owner only with no AI attribution.

## Approaches considered

**Frontend serving.**
- **Chosen: one nginx container serving the SPA and reverse-proxying `/api/`.** One origin, no CORS, security headers in one place, and only one port to expose.
- **Rejected: static files on a CDN, with the API on its own origin.** That needs CORS, two deploy targets, and gains nothing on a single server.

**Observability depth.** The owner picked option B.
- **A, rejected:** in-app instrumentation only. It's ready but leaves nothing to look at.
- **B, chosen:** A plus an optional self-hosted Prometheus, Grafana, Tempo and Loki stack with a provisioned dashboard and alert rules.
- **C, rejected:** A plus Grafana Cloud's free tier. It's an external account with usage caps.

## Design

### 1. Production frontend container

**Build.** `frontend/Dockerfile` is multi-stage:
- **Build stage:** a Node LTS image runs `npm ci` and `npm run build`.
- **Runtime stage:** `nginxinc/nginx-unprivileged` (alpine, pinned version), listening on 8080 as a non-root user, serving `dist/`.
- **Ignore file:** a `.dockerignore` keeps `node_modules`, `dist`, test output and `.env*` out of the context. A local `.env` with an absolute `VITE_API_BASE_URL` would otherwise be baked into the image.

**API base URL.** The client defaults to the relative path `/api/v1` instead of `http://localhost:8000/api/v1`.
- In dev, the Vite dev server proxies `/api` to `http://localhost:8000`, so dev and prod use the same relative path.
- `VITE_API_BASE_URL` still overrides it when set.

**Fonts.** IBM Plex Sans and IBM Plex Mono are self-hosted from `public/fonts` (or an npm font package), removing the Google Fonts links. This keeps the content security policy at `'self'` and stops leaking visitor IPs to Google. The rendered look must not change.

**nginx config.** The config lives in `frontend/nginx.conf`, or as a template if env substitution is needed.
- **Routing:**
  - `/api/` proxies to `http://api:8000/api/`.
  - Everything else is served from `dist/` with SPA fallback to `index.html`.
  - Nothing else is proxied: `/docs`, `/metrics`, `/healthz` and `/readyz` on the API are not reachable through nginx. `/api/v1/openapi.json` stays reachable, since it describes a public repo's API.
- **Proxy behavior:**
  - Forwards `X-Request-ID` (generated by nginx with `$request_id` unless the client sent a well-formed one, see section 3) and `Host`.
  - Overwrites `X-Forwarded-For` with `$remote_addr` and `X-Forwarded-Proto` with `$scheme`, so a client cannot spoof its IP. When a TLS proxy is later put in front, a commented `real_ip` block (`set_real_ip_from` the proxy's address, `real_ip_header X-Forwarded-For`) and a matching proto passthrough are switched on. Both are documented in the config. The API trusting `--forwarded-allow-ips=*` stays safe because in production only nginx can reach it.
  - `proxy_read_timeout` of 120 s, because AI endpoints can take up to about 90 s with retries.
  - `client_max_body_size` 1m.
  - gzip on for text assets.
- **Caching:** `/assets/*` (hashed filenames) gets `Cache-Control: public, max-age=31536000, immutable`. `index.html` gets `no-cache`.
- **Security headers** on every response:
  - `Content-Security-Policy`: `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'`. The builder may tighten `style-src` if the build allows it.
  - `X-Content-Type-Options: nosniff`
  - `Referrer-Policy: strict-origin-when-cross-origin`
  - `Permissions-Policy` disabling camera, microphone and geolocation
  - `Strict-Transport-Security: max-age=31536000; includeSubDomains`. The header is harmless over plain HTTP locally, and TLS will terminate in front of this container in production.
  - `server_tokens off`

  The CSP matters more than usual because the refresh token lives in `localStorage` (out of scope to change). A strict script policy is the main XSS defense.
- **Healthcheck:** the container has one that requests `/` on 8080.

**`docker-compose.prod.yml`.** An override file used as `-f docker-compose.yml -f docker-compose.prod.yml`. It is not auto-loaded, unlike the existing dev override.
- **Ports:**
  - Adds the `web` service, publishing `${WEB_PORT:-8080}:8080`.
  - Removes every other published port with `ports: !reset []` on `api`, `postgres` and `redis`. The base file publishes Postgres and Redis on `127.0.0.1` for dev, and `!reset` needs Compose v2.24 or newer (the owner has 2.30; GitHub runners ship newer).
- **Embeddings:** the base file hard-codes `EMBEDDINGS_ENABLED: "true"` in `environment:`, which beats `env_file`. The prod file sets `EMBEDDINGS_ENABLED: ${EMBEDDINGS_ENABLED:-true}` on `api` and `worker` so it can be turned off (CI does).
- **Migrations:** adds a one-shot `migrate` service (backend image, `alembic upgrade head`). The API and worker depend on it completing successfully.
- **Settings:**
  - `APP_ENV=prod`. Required secrets use `${VAR:?message}` so a missing one fails at `up`: `SECURITY_JWT_SECRET`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and `ANTHROPIC_API_KEY`. Check the exact variable names against `config.py`.
  - The existing prod validator already rejects weak values.
  - Does not use the dev override's bind mounts or `--reload`.
- **Make targets:** `prod-up`, `prod-down` and `prod-logs`.

### 2. Frontend in CI

**New `frontend` job** in `.github/workflows/ci.yml`, with `working-directory: frontend`:
- `actions/setup-node` on the Node LTS that the Dockerfile uses, with npm cache keyed on `package-lock.json`
- `npm ci`, then `npm run lint`, then `npx tsc -b --noEmit` (or the equivalent the build already runs), then `npm test`, then `npm run build`

**New `images` job:**
- Builds both Dockerfiles with `docker/build-push-action` (`push: false`, GitHub Actions cache).
- Then runs a production smoke test:
  - writes a throwaway `.env` with strong random secrets generated in the job, and `EMBEDDINGS_ENABLED=false` so no model download happens. Secrets must be URL-safe (hex), because `PostgresSettings.dsn` interpolates the password unescaped. `ANTHROPIC_API_KEY` gets a dummy value; nothing calls Claude during the smoke test.
  - brings up `postgres`, `redis`, `migrate`, `api`, `worker` and `web` with the prod compose files
  - also asserts, from inside the compose network (`docker compose exec api curl ...`), that `api:8000/metrics` and `worker:9101/metrics` serve Prometheus text, and that the worker is healthy
  - waits for health, then asserts through the web port:
    - `GET /` returns 200 with HTML containing the root div
    - a deep SPA route such as `/incidents` returns `index.html`
    - `GET /api/v1/openapi.json` returns 200
    - `GET /metrics` and `GET /docs` do not reach the API
    - the response carries the CSP and the other security headers
    - an API response carries an `X-Request-ID` header
  - always tears the stack down, printing container logs on failure

The smoke test is a script in `infrastructure/ci/` so it can also run locally.

The workflow sets `defaults.run.working-directory: backend` at the top level, so the new jobs override it. The repo pins no Node version, so the builder picks the current Node LTS and adds `.nvmrc` with it; CI and the Dockerfile read the same version.

**Workflow security:**
- Workflow-level `permissions: contents: read`.
- Actions pinned to a major version at minimum. The builder may pin to SHAs.
- No secrets are needed.

### 3. Observability in the app

**Request IDs.** A pure ASGI middleware, not `BaseHTTPMiddleware`, so streaming and contextvars behave.
- It reads `X-Request-ID` and accepts it only if it matches `^[A-Za-z0-9-]{8,64}$`. Otherwise it generates a UUID4 hex.
- It binds `request_id` into structlog contextvars for the request, clears them afterwards, and sets the `X-Request-ID` response header.
- CORS `expose_headers` includes it for dev cross-origin use.
- The arq enqueue path passes the request ID into the job, and the job binds it, so a worker log line can be traced to the request that queued it. `index_incident_job` gains an optional `request_id: str | None = None` argument, so jobs already queued during a deploy still run. The job ID (`index:{id}:{version}`) is unchanged, so deduplication still holds: the first request's ID wins. A missing ID is fine (cron jobs).

**Access log.** One structured log line per request:
- method
- route template (not the raw path)
- status
- duration in ms
- request ID
- client IP from `X-Forwarded-For` as resolved by uvicorn's proxy headers

Uvicorn's own access log is turned off so there is no duplicate. Query strings are never logged.

**Metrics.** Uses `prometheus-client` directly. Instrumentation is small enough that a wrapper library adds little. Names follow Prometheus conventions, with a `devpulse_` prefix where a name is app-specific.
- **API:**
  - `http_requests_total{method, route, status}`
  - `http_request_duration_seconds{method, route}`, a histogram
  - `http_requests_in_progress`
  - The route label is the matched route template, or `unmatched` for 404s on unknown paths, so scanners cannot create series.
- **AI calls:**
  - `devpulse_ai_requests_total{kind, outcome}`, where kind is triage or postmortem and outcome is ok, timeout, rate_limited or error. This counts calls to Anthropic only, recorded in `_call_claude` and `_call_claude_text` in `ai/service.py`. `rate_limited` means Anthropic's own 429. The app's per-org 429 happens before any call and already shows in the HTTP metrics.
  - `devpulse_ai_request_duration_seconds{kind}`
- **Similarity:**
  - `devpulse_similar_requests_total{outcome}`, where outcome is ok, not_indexed or disabled. Recorded in the similarity router, because `find_similar_for_incident` signals not_indexed by raising `SimilarityNotIndexedError` and disabled by returning `[]` with embeddings off.
  - `devpulse_similar_query_duration_seconds`
- **Worker:**
  - `devpulse_index_jobs_total{outcome}`, using the existing `IndexOutcome` values
  - `devpulse_embed_duration_seconds`
  - `devpulse_reconcile_runs_total{budget_stopped}`
  - `devpulse_reconcile_indexed_total`
  - `devpulse_worker_model_ready` (0 or 1), exported only when embeddings are enabled, so a worker with embeddings off never trips the model alert
- **Process:** the default process and Python collectors on both.
- **Exposure:**
  - The API serves `/metrics` at the root, outside `/api/v1`, so nginx never proxies it.
  - The worker serves metrics with `prometheus_client.start_http_server` on port 9101 inside the compose network. It starts as the first step of `startup()` in `workers/settings.py`, before the model wait (up to 600 s on a first-start download), so Prometheus sees the worker as up with `model_ready=0` during a normal load instead of seeing it as down.
  - In dev, the base compose file publishes the API on `${API_PORT:-8000}:8000` on all interfaces, which would put the unauthenticated `/metrics` on the LAN. The binding changes to `127.0.0.1:${API_PORT:-8000}:8000`, matching Postgres and Redis.
  - Neither port is published.
  - Single process per container is assumed (it is today), so multiprocess mode is not needed. The doc and code say so.

**Tracing.** OpenTelemetry SDK with OTLP over HTTP, enabled only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. When unset, nothing is installed and nothing is exported.
- **Instrumentations:** FastAPI, SQLAlchemy, Redis, httpx (the Anthropic SDK uses httpx), and the worker's jobs as manual spans.
- **Settings:** `service.name` is `devpulse-api` or `devpulse-worker`, sampling is parent-based with a ratio setting (default 1.0), and the batch span processor is used.
- **Span hygiene:**
  - SQL statements are recorded without parameter values (the SQLAlchemy instrumentation's default).
  - HTTP spans do not record request or response headers or bodies.
  - The FastAPI instrumentation excludes `/metrics`, `/healthz` and `/readyz`.
- **Log correlation:** when tracing is on, a structlog processor adds `trace_id` and `span_id` to each log line.

**Error reporting.** `sentry-sdk`, initialized only when `SENTRY_DSN` is set.
- `send_default_pii=False`
- a `before_send` that strips the Authorization and Cookie headers and request bodies
- environment and release set from `APP_ENV` and the app version
- an optional free-tier convenience, off by default

**Settings.** A new `ObservabilitySettings` group in `config.py`:
- `metrics_enabled`, default true
- `worker_metrics_port`, default 9101
- `otel_endpoint`, default None
- `otel_sample_ratio`
- `sentry_dsn`, a `SecretStr` that may be None

Defaults keep tests and local dev unchanged.

**Things to measure.** Before writing the metrics code, verify where AI call outcomes and similarity outcomes are decided today, and record each metric at that one place rather than in routers.

### 4. Monitoring stack (optional)

**Wiring.** `docker-compose.observability.yml`, added with another `-f`, with configs under `infrastructure/observability/`.
- **Services:** each uses a pinned version with an arm64 build.
  - `prometheus`
  - `grafana`
  - `tempo`
  - `loki`
  - `alloy` (Grafana Alloy; Promtail is end of life)
- **Make targets:** `obs-up` and `obs-down` for dev, and `prod-obs-up` for prod. `docker-compose.override.yml` is auto-loaded only when no `-f` is given, so the Makefile names every file explicitly. For dev that is `-f docker-compose.yml -f docker-compose.override.yml -f docker-compose.observability.yml`, and for prod it is the base, prod and observability files. The observability file is what sets `OTEL_EXPORTER_OTLP_ENDPOINT` on `api` and `worker`.
- **Ports:** only Grafana is published, on `127.0.0.1:3000`. On a server it is reached over an SSH tunnel. Everything else stays internal.

**Prometheus:**
- scrapes `api:8000/metrics` and `worker:9101/metrics` every 15 s
- keeps data for 15 days, capped by size
- loads alert rules from a file

**Alert rules:**
- API 5xx ratio above 5% for 5 min
- API p95 latency above 2 s for 10 min, excluding the AI routes, which get their own looser rule
- API target down for 2 min
- worker target down for 2 min
- `devpulse_worker_model_ready == 0` for 15 min, which covers a first-start download (the series is absent when embeddings are off)
- `devpulse_index_jobs_total{outcome=~"error|model_failed"}` increasing
- AI error or timeout ratio above 20% for 10 min

Rules show as firing in Grafana. There is no Alertmanager or notification routing yet.

**Tempo.** Receives OTLP over HTTP on its internal port. The compose file sets `OTEL_EXPORTER_OTLP_ENDPOINT` on the API and worker only when the observability file is included. Local storage, with retention of a few days.

**Loki and Alloy.** Alloy tails container logs through the Docker socket and ships them to Loki.
- It labels only by compose service and level. Request ID and trace ID stay in the log body and are queried with LogQL's json parser, not used as labels.
- **Security:** the Docker socket is mounted read-only into Alloy. A read-only mount does not stop API calls, so the socket is effectively root on the host. This is accepted only because the stack is optional, Alloy is not reachable from outside, and it is the standard way. ADR 0007 records the risk, and the builder notes it in the README. If a builder finds a socket-free option of similar effort (for example the Docker `json-file` logs directory mounted read-only), prefer it.

**Grafana:**
- **Access:** admin password from `GRAFANA_ADMIN_PASSWORD`, required via `${VAR:?}`. Anonymous access and sign-up are off.
- **Provisioning:**
  - data sources (Prometheus, Tempo, Loki) with trace-to-logs and logs-to-trace links on `trace_id`
  - one "DevPulse overview" dashboard as JSON in the repo, with panels for:
    - request rate, error ratio and p50/p95/p99 by route
    - AI calls by outcome, plus latency
    - similar-incident requests by outcome
    - index jobs by outcome
    - embed duration
    - reconcile runs and indexed count
    - worker model ready
    - process CPU and memory
    - a Loki logs panel filtered by service

**Resources.** Together these should stay around 1 to 1.5 GB of RAM. Fine on the 24 GB server, and opt-in on a laptop.

### Threat model (hardened-backend)

- **Public surface after this change:** only nginx on one port, serving static files and `/api/`. The API's auth, rate limits and validation are unchanged.
- **New internal surfaces:** `/metrics` on the API, port 9101 on the worker, and the Prometheus, Tempo, Loki and Alloy ports. None is published; all are on the compose network only. Misuse if someone exposes them by mistake: metrics reveal traffic shape and route names, not data. The CI smoke test asserts `/metrics` is not reachable through the public port.
- **Grafana:** published on localhost only, password required, no anonymous access. An exposed Grafana with a default password would leak logs, so the password has no default.
- **Telemetry content:**
  - The request ID is validated before it is trusted, which prevents log injection.
  - Route templates are used, not raw paths, which prevents cardinality attacks.
  - No headers, bodies, prompts or SQL parameters are recorded.
  - Sentry scrubs auth headers and bodies.
- **The Docker socket in Alloy:** see section 4.
- **Supply chain:** pinned image versions and pinned Python and npm dependency ranges, locked in `uv.lock` and `package-lock.json`. New Python dependencies are `prometheus-client`, the OpenTelemetry SDK, the OTLP exporter and four instrumentations, and `sentry-sdk`. All are widely used and maintained.
- **Review:** run `security-review` on the branch before calling it done.

### Testing

**Backend:**
- **Request ID middleware, unit:**
  - generates an ID when the header is absent
  - accepts a valid inbound ID
  - replaces an invalid or overlong one
  - sets the response header
  - binds the ID into log lines during the request and clears it after
- **Metrics:**
  - after requests to a known route and an unknown path, `/metrics` shows the route template label and `unmatched`, never the raw path
  - AI and similarity outcome counters increment at their single recording point, tested with the existing fakes
  - worker job outcome counters increment
- **Tracing:**
  - with no endpoint set, no tracer provider is installed
  - with an in-memory exporter, a request produces a server span with the route and child SQL spans, and no Authorization header attribute
  - log lines carry `trace_id` when a span is active
- **Sentry:** `before_send` strips headers and bodies.
- **Settings:** defaults and validation.

**Frontend:**
- **Existing suite:** passes with the relative base URL.
- **Unit test:** `buildUrl` with and without `VITE_API_BASE_URL`, if practical.

**Containers:** the CI smoke script above.

**Monitoring stack:**
- `docker compose ... config -q` validates the files.
- `promtool check rules` (run from the Prometheus image) validates the alert rules in CI.
- A one-time manual verification, recorded in the README section: data appears in each Grafana panel, and a trace opens from a log line.

### Docs

- **README:**
  - a "Running in production mode" section (the prod compose command, required env vars, the single public port)
  - an "Observability" section (how to start the stack, the Grafana URL, the SSH-tunnel note for servers, what the dashboard shows, the Docker socket note)
  - the Phase 4 row updated: drop "(AWS)", since hosting is undecided
- **`.env.example`:** the new variables, commented.
- **ADR 0007:** the observability stack choice (self-hosted Prometheus, Grafana, Tempo and Loki over Grafana Cloud or in-app only), the single-process metrics assumption, and the Docker socket trade-off.

## Left to the builder

- Exact image versions. Pick the current stable release of each with an arm64 build, and pin them.
- The Node LTS version, matching what the project already runs locally if a version file exists.
- Whether fonts come from `public/fonts` or a font package.
- Dashboard layout details and panel styling.
- Pinning Actions to SHAs, and the smoke script's language (bash or Python).
- The exact nginx config structure, as long as the routes, headers and timeouts above hold.

## Calls made by the designer (not discussed with the owner)

- Same-origin proxy and the relative `/api/v1` default, with a Vite dev proxy.
- Self-hosting the fonts to keep the CSP strict.
- Not proxying `/docs` in production.
- A one-shot `migrate` service in the prod compose file.
- `prometheus-client` directly, rather than an instrumentation wrapper.
- Grafana on localhost only, with no alert notifications yet.
- Sentry optional and off by default.
- Alloy for log shipping, with the Docker socket risk documented.
- The CI smoke test includes the worker, with embeddings off.
- The worker metrics server starts before the model wait.
- nginx overwrites the forwarding headers by default, with `real_ip` ready for a trusted front proxy.
- The request ID reaches jobs as an optional argument.
- AI metrics count Anthropic calls only.
- The dev API port is bound to localhost.
- A new `.nvmrc` pins Node.
