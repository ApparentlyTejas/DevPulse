# ADR-0005: Similarity indexing runs on arq, with the reconciler as an arq cron

- **Status:** Accepted
- **Date:** 2026-12-21
- **Note:** Superseded in part by [ADR-0006](0006-dense-only-similarity-retrieval.md): there is no reranker any more, so the worker and the API load the same single embedder.

## Context

Similar-incident retrieval needs an embedding row per incident. Computing an
embedding takes tens to hundreds of milliseconds on CPU and needs a model in
memory, so it cannot run in the request path. Two things have to happen:

1. When an incident is created or edited, index it soon after (event-driven).
2. If a job is lost (Redis flush, worker down, models still loading, a crash
   mid-write), the system must repair itself without anyone noticing.

ADR-0003 already split background work into APScheduler for periodic jobs and
arq for event-driven jobs.

## Decision

- **Indexing is an arq job.** The API enqueues `index_incident_job` after every
  successful incident create and update, through a small `JobQueue` seam. The
  worker calls `index_incident`, which is idempotent: unchanged text is a cheap
  no-op, so redundant jobs cost almost nothing and the router does not try to
  detect what changed. Enqueue failures are logged and swallowed; they never
  fail the request.
- **Retries.** arq only retries a job that raises `arq.Retry`. A job that is
  not ready (models still loading) retries after 30 seconds. An unexpected
  error retries with a growing delay and fails for good after `max_tries = 5`.
- **The reconciler is an arq cron, not APScheduler.** `reconcile_job` runs every
  10 minutes with `unique=True`, so several worker replicas never run it at the
  same time. We do not add a separate APScheduler container for it.
- **The worker loads only the embedder.** Indexing needs vectors, not
  reranking, so the worker builds its runtime with `with_reranker=False`. That
  saves memory and startup time. The API process keeps the reranker for search.
  Model loading is non-blocking at startup, so the worker accepts jobs at once
  and early ones wait on `Retry`.

## Alternatives considered

- **APScheduler container for the reconciler.** This matches the letter of
  ADR-0003, but it adds a second long-running process and a single-replica
  constraint to run one function every 10 minutes. arq cron is already running
  in the worker we need anyway, and `unique=True` gives the same single-run
  guarantee.
- **Embed inline in the request.** Simple, but it ties request latency and
  availability to model loading and CPU load.
- **Detect title or description changes in the router.** More code in the hot
  path for a saving the idempotent job already gives us.

## Consequences

- One new process type, the arq worker (`app.workers.settings.WorkerSettings`).
  It needs the same database and Redis settings as the API, and its own copy
  of the embedder model.
- The reconciler is the safety net: any incident with no embedding, an older
  one, or one from another model is re-indexed in bounded batches, so lost
  jobs, early jobs, and model changes all heal within about 10 minutes.
- If a job exhausts its retries while models are loading for a long time, the
  reconciler picks the incident up later. No job is the sole source of truth.
- ADR-0003's split still holds for health checks and rollups. This ADR is a
  narrow exception: a periodic task that lives next to the queue worker it
  repairs.
