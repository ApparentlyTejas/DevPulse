# ADR-0005: Similarity indexing runs on arq, with the reconciler as an arq cron

- **Status:** Accepted
- **Date:** 2026-12-21
- **Note:** Superseded in part by [ADR-0006](0006-dense-only-similarity-retrieval.md): there is no reranker any more, and since the final review the API never loads the model at all, so the worker is the only process that embeds.

## Context

Similar-incident retrieval needs an embedding row per incident. Computing an
embedding takes about 0.4 to 0.8 s per incident on a laptop CPU (about 2.6 s
under Docker Desktop) and needs a model in memory, so it cannot run in the
request path. Two things have to happen:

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
- **Retries.** arq only retries a job that raises `arq.Retry`. The worker only
  takes jobs once its model is ready, so a not-ready retry (after 30 seconds)
  is a safety path rather than a normal one. An unexpected error retries with
  a growing delay and fails for good after `max_tries = 5`.
  A runtime that failed to load is final, so it gets a distinct `model_failed`
  outcome that is logged as an error and not retried.
- **The reconciler is an arq cron, not APScheduler.** `reconcile_job` runs every
  10 minutes with `unique=True`, so several worker replicas never run it at the
  same time. We do not add a separate APScheduler container for it.
- **Only the worker loads the model.** It builds the runtime in `on_startup`
  and waits for it to be ready. If loading or verification fails it logs
  `similarity.model_failed` and raises, so the process exits non-zero and the
  container's restart policy tries again. A transient failure such as a dropped
  download heals that way, while a tampered cache keeps failing, loudly. The API
  never loads the model: when it needs an incident that has no vector yet, it
  enqueues an index job (job id `index:{incident_id}:{version}`, so repeats
  queue one job) and answers 503 until the worker has written it.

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
  It needs the same database and Redis settings as the API, plus the model
  cache volume. The API needs neither the volume nor any extra memory for the
  model.
- The reconciler is the safety net: any incident with no embedding, an older
  one, or one from another model is re-indexed in bounded batches, so lost
  jobs and early jobs heal on their own. A run is bounded by a time budget, which
  covers roughly 90 incidents under Docker Desktop, so a backlog of 1,000
  incidents takes about two hours to drain. After a model change or for a large
  backfill, `devpulse-reindex-embeddings` is the bulk path.
- If a job fails for good, the reconciler picks the incident up later. The API
  also will not re-queue the same incident version for about an hour, because
  arq keeps a finished job's id that long, so the reconciler is the path that
  heals it. No job is the sole source of truth.
- ADR-0003's split still holds for health checks and rollups. This ADR is a
  narrow exception: a periodic task that lives next to the queue worker it
  repairs.
