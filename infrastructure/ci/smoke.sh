#!/usr/bin/env bash
# Production smoke test: brings up the prod compose stack in an isolated
# project and checks it through the one published port (web).
#
# Run from the repo root: bash infrastructure/ci/smoke.sh
# Optional: SMOKE_SKIP_BUILD=1 reuses already built devpulse-backend:local and
# devpulse-web:local images instead of building them (CI loads them first).
#
# Isolation: its own compose project (devpulse-smoke), a generated override
# that drops container names and renames every volume and the network, and a
# scratch env file passed with --env-file. Safe next to a dev stack.
set -euo pipefail

cd "$(dirname "$0")/../.."

PROJECT=devpulse-smoke
TMP="$(mktemp -d)"
ENV_FILE="$TMP/smoke.env"
OVERRIDE="$TMP/override.yml"
CREATED_DOTENV=0
OK=0

cleanup() {
  local code=$?
  set +e
  if [ "$OK" -ne 1 ]; then
    [ "$code" -eq 0 ] && code=1
    echo "--- smoke test FAILED (exit $code); compose logs follow ---" >&2
    compose logs --no-color --tail=200 >&2 2>/dev/null
  fi
  compose down -v --remove-orphans >/dev/null 2>&1
  [ "$CREATED_DOTENV" -eq 1 ] && rm -f .env
  rm -rf "$TMP"
  exit "$code"
}

compose() {
  docker compose -p "$PROJECT" \
    -f docker-compose.yml -f docker-compose.prod.yml -f "$OVERRIDE" \
    --env-file "$ENV_FILE" "$@"
}

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "ok: $*"; }

port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

# A non-default port so a dev stack on 8080 does not collide.
WEB_PORT=18080
while ! port_free "$WEB_PORT"; do WEB_PORT=$((WEB_PORT + 1)); done

trap cleanup EXIT

cat > "$ENV_FILE" <<ENV
SECURITY_JWT_SECRET=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 32)
REDIS_PASSWORD=$(openssl rand -hex 32)
ANTHROPIC_API_KEY=sk-ant-smoke-dummy
EMBEDDINGS_ENABLED=false
WEB_PORT=$WEB_PORT
ENV

cat > "$OVERRIDE" <<'YML'
services:
  postgres: { container_name: !reset null }
  redis: { container_name: !reset null }
  api: { container_name: !reset null }
  worker: { container_name: !reset null }
  migrate: { container_name: !reset null }
  web: { container_name: !reset null }
volumes:
  postgres-data: { name: devpulse_smoke_postgres_data }
  redis-data: { name: devpulse_smoke_redis_data }
  model-cache: { name: devpulse_smoke_model_cache }
networks:
  devpulse: { name: devpulse_smoke }
YML

# The base file's `env_file: .env` needs the file to exist. Create it from the
# scratch env only if absent. If a real .env exists it is left untouched; its
# values then also reach api and worker through env_file, which is acceptable
# locally and does not happen in CI.
if [ ! -e .env ]; then
  cp "$ENV_FILE" .env
  CREATED_DOTENV=1
fi

# Review focus 5: a missing production secret must fail config and name it.
grep -v '^REDIS_PASSWORD=' "$ENV_FILE" > "$TMP/missing.env"
if out=$(env -u REDIS_PASSWORD docker compose -p "$PROJECT" \
  -f docker-compose.yml -f docker-compose.prod.yml -f "$OVERRIDE" \
  --env-file "$TMP/missing.env" config 2>&1); then
  fail "compose config succeeded without REDIS_PASSWORD"
fi
grep -q 'REDIS_PASSWORD' <<<"$out" || fail "config error does not name REDIS_PASSWORD: $out"
pass "config without REDIS_PASSWORD fails and names it"

BUILD="--build"
[ "${SMOKE_SKIP_BUILD:-0}" = 1 ] && BUILD=""
echo "bringing up the stack on port $WEB_PORT"
compose up -d $BUILD --wait --wait-timeout 300 \
  postgres redis migrate api worker web

BASE="http://localhost:$WEB_PORT"
HDRS="$TMP/headers"
BODY="$TMP/body"

# get PATH: stores headers and body, prints the status code.
get() { curl -sS -o "$BODY" -D "$HDRS" -w '%{http_code}' "$BASE$1"; }
header() { awk -v h="$1" 'tolower($0) ~ "^" tolower(h) ":" && !seen { sub(/\r$/, ""); print; seen = 1 }' "$HDRS"; }

code=$(get /)
[ "$code" = 200 ] || fail "/ returned $code"
grep -q 'id="root"' "$BODY" || fail "/ has no id=\"root\""
pass "/ serves the SPA"
for h in Content-Security-Policy X-Content-Type-Options Referrer-Policy \
  Permissions-Policy Strict-Transport-Security; do
  [ -n "$(header "$h")" ] || fail "missing header $h on /"
done
pass "security headers present on /"

# Review focus 3: a deep link is the SPA, an unknown API path is a JSON 404.
code=$(get /incidents/00000000-0000-0000-0000-000000000000)
[ "$code" = 200 ] && grep -q 'id="root"' "$BODY" || fail "deep link did not return the SPA ($code)"
pass "deep link returns the SPA"

code=$(get /api/v1/nope)
[ "$code" = 404 ] || fail "/api/v1/nope returned $code"
ctype=$(header content-type)
grep -qi 'application/json' <<<"$ctype" || fail "/api/v1/nope is not JSON"
grep -qi '<html' "$BODY" && fail "/api/v1/nope returned HTML"
[ -n "$(header X-Request-ID)" ] || fail "no X-Request-ID on an /api/ response"
pass "/api/v1/nope is a JSON 404 with X-Request-ID"

code=$(get /api/v1/openapi.json)
[ "$code" = 200 ] || fail "/api/v1/openapi.json returned $code"
pass "/api/v1/openapi.json is 200"

# Internal endpoints must not leak through the public port.
for p in /metrics /docs; do
  code=$(get "$p")
  case "$code" in
    200) grep -q 'id="root"' "$BODY" || fail "$p returned 200 without the SPA" ;;
    404) ;;
    *) fail "$p returned $code" ;;
  esac
  if grep -Eq 'http_requests_total|^# (HELP|TYPE) |swagger-ui|SwaggerUIBundle' "$BODY"; then
    fail "$p exposes internal content"
  fi
done
pass "/metrics and /docs are not exposed"

# Only web may publish a host port.
compose ps --all --format json | python3 -c '
import json, sys
text = sys.stdin.read().strip()
rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
bad = [r["Service"] for r in rows if r["Service"] != "web"
       and any(p.get("PublishedPort", 0) != 0 for p in r.get("Publishers") or [])]
web = [r for r in rows if r["Service"] == "web"]
if bad:
    sys.exit("services publishing host ports: " + ", ".join(bad))
if not web:
    sys.exit("web service not found")
' || fail "host port check"
pass "only web publishes a host port"

# Inside the compose network.
# Capture output first: `cmd | grep -q` under pipefail can fail on SIGPIPE.
out=$(compose exec -T api curl -fsS http://localhost:8000/metrics) || fail "api /metrics unreachable"
grep -q http_requests_total <<<"$out" \
  || fail "api /metrics lacks http_requests_total"
out=$(compose exec -T api curl -fsS http://worker:9101/metrics) || fail "worker /metrics unreachable"
grep -q devpulse_index_jobs_total <<<"$out" \
  || fail "worker /metrics lacks devpulse_index_jobs_total"
pass "api and worker expose metrics inside the network"

# Review focus 4: nginx must not cut off a slow AI request.
out=$(compose exec -T web nginx -T 2>/dev/null) || fail "nginx -T failed"
grep -q 'proxy_read_timeout 120s' <<<"$out" \
  || fail "nginx proxy_read_timeout 120s not found"
pass "nginx proxy_read_timeout is 120s"

OK=1
echo "smoke test passed"
