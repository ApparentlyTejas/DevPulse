# ADR-0007: Self-hosted observability with Prometheus, Grafana, Tempo and Loki

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The API and worker had no metrics, no traces and no way to follow one request
through the logs. Before choosing hosting we wanted the app to be observable
anywhere it runs, and we wanted it to work on a laptop with one command so the
dashboards get used during development, not only after a deploy.

## Decision

Instrument the app, and ship an optional Compose stack to look at the data.

- **App.** Prometheus metrics on the API and the worker (the worker on its own
  port), a request ID on every request and log line, OpenTelemetry traces that
  switch on when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, and Sentry that switches
  on when `SENTRY_DSN` is set. Query strings are stripped from span URLs, and
  Sentry events carry no user info, cookies, headers or bodies and pass through a
  scrubber.
- **Stack.** `docker-compose.observability.yml` adds Prometheus, Tempo, Loki,
  Grafana Alloy and Grafana, with one provisioned dashboard and a set of alert
  rules. `make obs-up` and `make prod-obs-up` start it. Only Grafana is
  published, bound to 127.0.0.1, and its admin password is required with no
  default.
- **Logs.** Alloy reads container logs through the Docker socket, mounted read
  only, and ships only containers from this Compose project.
- **Alerts.** Rules are evaluated by Prometheus and visible in Grafana. Nothing
  sends a notification yet.

## Alternatives considered

- **In-app only (logs and a health endpoint).** No new containers, but no
  history, no latency percentiles, and no way to see a slow request across the
  API and the worker.
- **Grafana Cloud or another hosted service.** Less to run, but it needs an
  account and credentials before anyone can try the project, sends data off the
  machine, and the free tiers have retention and volume limits. The app side is
  standard OTLP and Prometheus, so pointing it at a hosted backend later needs
  no code changes.
- **Reading `/var/lib/docker/containers` instead of the Docker socket.** It
  avoids the socket, but it does not work on Docker Desktop, where those files
  are inside the VM, and the files carry no Compose labels, so Alloy could not
  restrict itself to this project.

## Consequences

- The stack costs memory. Five more containers run beside the app, and Loki,
  Tempo and Prometheus all hold data on local volumes. It is optional for that
  reason.
- Metrics assume one process per container. Running several uvicorn workers in
  one container would need Prometheus multiprocess mode, which is not set up.
- Alloy has the Docker socket and runs as root. A read-only mount still allows
  Docker API calls, so this is effectively root on the host. We accepted that for
  a stack that is opt-in and meant for a machine the owner controls, and
  documented it in the README. A shared or untrusted host should not run it.
- Alerts have no destination, so a firing rule goes unnoticed unless someone is
  looking at Grafana. Notifications are a follow-up.
- Grafana is reachable only from the host itself. On a server that means an SSH
  tunnel, which is awkward but keeps another login page off the internet.
