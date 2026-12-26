# Similar Incidents (RAG) Design

Date: 2026-12-20
Status: Approved 2026-12-20, amended the same day for production-grade quality (hybrid retrieval, measured evaluation, durable arq indexing, observability, model verification)

## Intent

DevPulse already has Claude triage and Claude-written postmortems, but each one only sees the incident in front of it. Teams learn the most from incidents that look like ones they've had before. This feature lets DevPulse find an org's past incidents that resemble the current one and use them in two places:

1. **Quietly, inside the AI calls.** Triage and postmortem prompts get a short "similar past incidents" section, so Claude can say things like "this looks like the March DB connection pool exhaustion, which was fixed by X".
2. **Openly, for people.** A "Similar incidents" panel on the incident detail page, the same lookup as an API endpoint, and an MCP tool.

This finishes Phase 2 of the roadmap ("RAG is next" in the README).

## Goals

- For any incident, return up to 3 genuinely similar other incidents from the same org, with a quality bar so weak matches are dropped rather than shown.
- Feed those matches into triage and postmortem prompts.
- Expose the same lookup through REST, the frontend, and MCP.
- Cost nothing to build or run: no paid embedding API, no new paid service.
- Use high-quality models within that constraint.
- **Production grade, no compromises on quality.** The owner is building this to enterprise standards. Concretely:
  - Match quality is measured on a labeled evaluation set and published (recall@3, MRR), and minimum scores are enforced so regressions get caught.
  - Indexing is durable: it survives restarts and Redis blips, retries on failure, and heals itself.
  - Every search and index operation is observable through structured timing logs.
  - Model files are verified before use.

## Non-goals

- Searching alerts, metrics, or free-text queries. The unit of search is an incident, and the query is always "incidents like this one".
- Cross-org search of any kind.
- Real-time updates of the panel.
- Fine-tuning or training models.

## Anti-goals (would make this a failure even if it works)

- **Any result, prompt context, or score derived from another org's incidents.** This is the one hard security requirement.
- Making incident create/edit noticeably slower, or making them fail when the embedding step fails.
- Hiding the Claude-centric story of the project behind a second paid AI vendor.
- Showing confidently wrong "similar" matches. An empty panel is better than a misleading one.

## Constraints

- **Zero spend.** The owner does not want to pay for any part of this. Embeddings and reranking run locally on CPU.
- Existing stack: FastAPI, async SQLAlchemy 2.0, Alembic, Postgres 16 with pgvector (`pgvector>=0.3.6` already in `pyproject.toml`, `pgvector/pgvector:pg16` image already in `docker-compose.yml`), Redis, React frontend, stdio MCP server that calls the REST API.
- The `vector` extension is currently enabled only by `infrastructure/docker/postgres/init.sql`, which runs only on a fresh local volume. Any other database (a managed one in Phase 4, the test container) won't have it unless the migration creates it.
- The integration test suite uses `PostgresContainer("postgres:16-alpine")` (`backend/tests/conftest.py`), which has no pgvector. It must switch to a pgvector image.
- CI must never download model files or call a paid API.
- Every org-scoped read goes through the existing membership check (`incidents_service.get_incident`), as triage and postmortems already do.

## Approaches considered

Embeddings must come from somewhere other than Claude, which doesn't produce them.

| Approach | Trade-off | Outcome |
|---|---|---|
| Voyage AI embeddings API | Anthropic's recommended partner, light dependency, fits the existing cost-control pattern. Paid per token. | Rejected: owner wants zero spend. |
| OpenAI embeddings API | Cheap and good, but paid, and adds a second AI vendor to a project pitched as Claude-centric. | Rejected. |
| Local models via sentence-transformers | Free, but pulls in PyTorch (1GB+ image), slow cold start. | Rejected in favor of the next row. |
| **Local models via fastembed (ONNX Runtime, no PyTorch)** | Free, data never leaves the machine, small dependency. Costs model downloads (~1.7GB, once) and CPU time per call. | **Chosen.** |

On top of plain vector search, the owner asked for the best quality available, so retrieval is **hybrid plus rerank**:

1. Dense search (pgvector cosine) and lexical search (Postgres full-text) each return candidates. Embeddings blur exact tokens like `502`, `ECONNRESET`, or a service name, and full-text search catches exactly those.
2. The two lists are fused with Reciprocal Rank Fusion.
3. A cross-encoder reranker reads the incident and each fused candidate together and picks the best.

All three stages are free and run locally or in Postgres. Whether each stage actually helps is measured, not assumed (see Evaluation).

A stronger reranker (`bge-reranker-v2-m3`) exists but would need PyTorch. `bge-reranker-base` is the strongest commercially licensed reranker fastembed supports. The evaluation harness makes it cheap to test a swap later on real numbers.

## Design

### Models

| Role | Model | Size | Notes |
|---|---|---|---|
| Embedder (`fastembed.TextEmbedding`) | `mixedbread-ai/mxbai-embed-large-v1` | 1024 dims, 0.64 GB | Large-tier quality at roughly half the size of `bge-large-en-v1.5`. |
| Reranker (`fastembed.rerank.cross_encoder.TextCrossEncoder`) | `BAAI/bge-reranker-base` | 1.04 GB | MIT license. `jina-reranker-v2` is excluded because it is CC-BY-NC. |

Both model names are settings. The embedding dimension (1024) is fixed by the migration, so switching to an embedder with a different dimension needs a new migration plus a re-embed.

Model files are downloaded on first use into an explicit cache directory (a setting, mounted as a named Docker volume), never baked into the image.

### What gets embedded

One vector per incident, built from: title and description only.

The linked service's name is deliberately **not** embedded. A service can be renamed or deleted (which sets the incident's `service_id` to NULL) without any incident edit happening, which would leave stale vectors. Instead, the service name is added to the text the reranker reads, computed fresh at query time, so it still helps ranking and can never go stale. (Decided after the builder check.)

Postmortems are deliberately **not** part of the embedded text either. A new incident only has a title and description, so embedding resolved incidents with their postmortems would compare unlike things and skew results toward long documents. Postmortems are used afterwards, as context in the prompt (see below). (This changes the earlier conversation's proposal, which included the postmortem.)

Text is normalized and truncated to the model's input limit before embedding. A `content_hash` (hash of the embedding model name plus the exact input text) is stored, so unchanged incidents are never re-embedded and a model change is detectable.

### Data model

New table `incident_embeddings`, in a new module `app/modules/similarity/` (models, schemas, service, router), with its own Alembic migration:

| Column | Type | Notes |
|---|---|---|
| `incident_id` | UUID, PK, FK `incidents.id` ON DELETE CASCADE | One row per incident. |
| `org_id` | UUID, FK `organizations.id` ON DELETE CASCADE, indexed | Denormalized so the search can filter by org without a join. Must always equal the incident's org. |
| `embedding` | `vector(1024)` | |
| `model` | varchar(200) | Embedder name used. |
| `content_hash` | varchar(64) | See above. |
| `created_at` / `updated_at` | via `TimestampMixin` | |

The migration runs `CREATE EXTENSION IF NOT EXISTS vector` before creating the table. `alembic/env.py` imports the new models module like every other domain.

For lexical search, the same migration adds a generated column to `incidents`: `search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || coalesce(description, ''))) STORED`, with a GIN index. Being generated, it is always in sync with the incident and needs no indexing job.

No approximate (HNSW/IVFFlat) index in this version. Search is an exact cosine scan restricted by `org_id`, which is fast at per-org sizes (hundreds to low thousands of incidents) and avoids the known problem of ANN indexes returning too few rows when combined with a `WHERE org_id = ...` filter. Revisit if any org passes ~50k incidents.

### When embeddings are written

Indexing runs in an **arq worker**, as ADR-0003 prescribes for event-driven work like "generate embeddings and index it". This is the first real worker in the project.

- After an incident is **created** or **edited** (title or description changed; `update_incident` cannot change the service), the API enqueues an `index_incident` job carrying only the incident id. The HTTP response isn't delayed.
- If enqueueing fails (Redis unreachable), the failure is logged and swallowed. The incident write has already succeeded and never fails because of embedding. The reconciler below picks it up.
- The job opens its own DB session, loads the incident (a no-op if it was deleted meanwhile), takes `org_id` from the row, recomputes the text, skips if `content_hash` is unchanged, otherwise embeds and upserts with `ON CONFLICT (incident_id) DO UPDATE`. Duplicate or out-of-order jobs are therefore harmless: the last one to run writes the incident's current text.
- arq retries failed jobs with backoff (a few attempts), then logs the final failure.
- **Reconciler (self-healing).** An arq cron job runs every 10 minutes. It finds incidents with a missing embedding, an embedding older than the incident's `updated_at`, or an embedding from a different model than the configured one, using one SQL query, and indexes them in batches. This recovers dropped jobs, Redis outages, and model changes without anyone running anything. arq cron jobs are unique across worker replicas, so it doesn't double-fire.
- A manual command (`devpulse-reindex-embeddings`) runs the same reconciliation on demand, e.g. right after first deploy. It is safe to run repeatedly.
- The worker loads **only the embedder** (0.64 GB). The reranker is only needed for search, which happens in the API.
- Using arq's built-in cron for the reconciler, rather than a separate APScheduler container as ADR-0003 suggests for periodic work, keeps this to one worker process. ADR-0005 records this decision.

### Model execution

- A small provider module (mirroring `ai/client.py`'s `get_claude_client`) lazily loads each model once per process and caches it. Tests swap it for fakes at this one point.
- Inference is CPU-bound and synchronous in fastembed. Every call runs on a dedicated single-thread executor, so it never blocks the event loop and at most one inference runs at a time per process. That bounds CPU and memory regardless of how many requests arrive at once; extra calls queue behind it. (The API runs a single uvicorn worker, so models are loaded once.)
- **Readiness.** Models are never downloaded or loaded inside a user request. At startup the API begins loading both models on that executor in the background and exposes an internal "ready" flag. A prefetch command (`devpulse-download-models`) lets the files be downloaded ahead of time (e.g. in a deploy step). Until ready:
  - `GET .../similar` returns **503** with a `Retry-After` header and a generic "similar incidents are still warming up" detail.
  - Triage and postmortem omit the similar-incidents section and proceed as today.
  - Worker jobs wait for their embedder to be ready rather than failing.
- Model load failure (e.g. no network on first start) is logged, the flag stays false, and the feature stays off. Nothing else in the API is affected.
- A setting `EMBEDDINGS_ENABLED` (default true in Docker, false in tests unless a test opts in) turns the whole feature off cleanly: no model loads, the similar endpoint returns an empty list, and prompts are unchanged.

### Retrieval

`find_similar(db, org_id, incident_id, user_id)`:

1. `incidents_service.get_incident(...)` for the source incident. This is the membership check, and also yields 404 for an incident in another org.
2. Load the source's embedding. If it has none yet (just created, or embedding failed), compute it in memory for this query only. Retrieval **never writes**: persisting embeddings is solely the background job's and backfill command's job, so a GET stays read-only and concurrent lookups can't race on the primary key.
3. Candidate generation, both queries restricted to the source's org and excluding the source, parameterized through SQLAlchemy, never string-built:
   - **Dense:** `ORDER BY embedding <=> :source_vec LIMIT 20` (pgvector cosine distance).
   - **Lexical:** an OR-query over the source's own lexemes (so long incident text doesn't need every word to match) against `incidents.search_tsv`, ranked by `ts_rank_cd`, `LIMIT 20`.
4. Fuse with Reciprocal Rank Fusion (`score = sum of 1 / (60 + rank)` over the lists a candidate appears in) and keep the top 30 unique candidates.
5. Rerank those with the cross-encoder against the source text (each side's text here includes its current service name), convert scores to 0..1, drop anything below the caller's threshold, keep the top 3.
6. Return each match's incident id, title, severity, status, created/resolved timestamps, and a 0..1 relevance score.

Candidates include incidents in any status. Open ones matter too: an open incident that looks like the current one may be a duplicate of the same outage.

Two thresholds, because the two uses tolerate mistakes differently. People see the panel and can judge a weak match themselves. Prompt context is invisible and could mislead Claude, so it uses a stricter bar:

- `min_rerank_score`: for the panel, endpoint, and MCP tool.
- `prompt_min_rerank_score`: for triage and postmortem context. It must be at least `min_rerank_score`, and settings validation enforces that.

Settings (env prefix `EMBEDDINGS_`): `enabled`, `embed_model`, `rerank_model`, `cache_dir`, `candidate_k` (20, per retrieval list), `fused_k` (30), `top_k` (3), `min_rerank_score`, `prompt_min_rerank_score` (both defaults set from the evaluation, see below), `similar_rate_limit_per_minute` (60).

### Use in triage and postmortem prompts

`ai/service.py`'s `_build_prompt` and `_build_postmortem_prompt` get an optional "Similar past incidents in this org" section, built from `find_similar` results using `prompt_min_rerank_score`:

- For each match: title, severity, status, when it happened, and, for a resolved match with a postmortem, a truncated excerpt of the latest postmortem's Root Cause and Resolution (overall cap per match, e.g. ~1,500 characters).
- Wrapped in clearly delimited tags and introduced as reference data from other incidents, not instructions, and Claude is told not to assume they share a root cause unless the facts support it. This matters because that text is user-written.
- The postmortem prompt's existing "do not invent" rule is extended to: past incidents may be referenced for comparison, but nothing about the current incident may be inferred from them as fact.
- If similarity is disabled, finds nothing, or errors, the section is omitted and the AI call proceeds exactly as today. Similarity can never make triage fail.

Triage and postmortem records don't store which matches were used. (Possible later addition; out of scope.)

### API

`GET /api/v1/organizations/{org_id}/incidents/{incident_id}/similar` → `list[SimilarIncidentOut]` (at most `top_k` items, not paginated).

- Auth: bearer token, membership enforced by step 1 of retrieval.
- Rate limited per org (reusing `app/core/rate_limit.py`, its own key and budget), since every call costs a rerank's worth of CPU. Exceeding it returns 429 with `Retry-After`, same contract as the AI endpoints.
- Errors: 404 for an unknown or other-org incident (same as every incident endpoint), generic error text only, never model or stack details.

### Frontend

A "Similar incidents" section on `IncidentDetailPage`, alongside the triage history and postmortem panels, following the existing design tokens (Plex Sans, Mono only for IDs/timestamps/codes, no cards).

```
Similar incidents
  ● Checkout API returning 502s under load     resolved   2026-10-03
  ● Payments DB connection pool exhausted       resolved   2026-08-19
  ● Checkout latency spike after deploy         open       2026-12-18
```

- Each row links to that incident. Severity dot uses the existing sev colors.
- Relevance shown as a plain label (e.g. "close match" / "possible match"), not a raw score. Thresholds for the labels are the builder's call.
- Empty state: "No similar incidents found." Loading and error states follow the existing pages. A 429 shows the existing Retry-After-aware message. A 503 (models warming up) shows "Similar incidents are still warming up. Check back in a minute." rather than an error.
- New API client function in `frontend/src/lib/api/` following the existing module conventions.

### MCP

New read-only tool `find_similar_incidents(incident_id)` in `backend/mcp_server/server.py`, with the same `annotations=RO` as the other read tools, calling the new REST endpoint (keeping the "MCP has no database of its own" property).

### Observability

- Every search logs one structured event (`similarity.search`) with `org_id`, `incident_id`, dense/lexical/fused candidate counts, result count, and timings in ms for each stage (dense, lexical, rerank, total). Incident text is never logged.
- Every index job logs `similarity.index` with the outcome (`written`, `unchanged`, `missing_incident`, `not_ready`, `error`) and its duration. The reconciler logs `similarity.reconcile` with how many incidents it found stale and how many it indexed.
- Model loading logs `similarity.models` with state transitions and load time.
- `/readyz` gains an **informational** `similarity` check (`disabled` / `loading` / `ready` / `failed`) that never changes the overall status code. A warm-up or model failure must never pull the API out of a load balancer, because everything else still works.
- These are structured logs only. Exporting them as metrics belongs to Phase 4's observability work.

### Evaluation

Match quality is measured, published, and guarded:

- **Dataset.** `backend/evals/similarity/dataset.jsonl`: about 120 realistic incidents in about 30 clusters. A cluster is the same underlying problem written differently: different wording, different reporter, sometimes a different symptom first. The set also includes hard distractors (same service, different problem; same error code, different cause). Each record carries a cluster label, so the relevant set for any query is "the other members of its cluster". It is synthetic, written for this purpose, and committed.
- **Harness.** An opt-in test (skipped unless `DEVPULSE_REAL_MODELS=1`) loads the dataset into a fresh org in the test database with the real models, runs retrieval for every incident, and computes recall@3, MRR@10, and p50/p95 search latency. It runs as an ablation: dense only, lexical only, hybrid (RRF), and hybrid plus rerank.
- **Results** go to `backend/evals/similarity/RESULTS.md` (generated, committed) and are summarized in the README.
- **Thresholds** come from the same run. `min_rerank_score` is the score that maximizes F1 at separating relevant from non-relevant candidate pairs. `prompt_min_rerank_score` is the lowest score at which precision is at least 0.9. Both are recorded with their measured precision and recall.
- **Regression guard.** The harness asserts minimum recall@3 and MRR for the full pipeline (set slightly below the measured baseline), so a later model, prompt, or code change that makes matching worse fails the test.

### Infrastructure

- `docker-compose.yml`: a named volume for the model cache, mounted into the API and worker containers, with `EMBEDDINGS_CACHE_DIR` pointed at it. A new `worker` service (same image, `arq` command) replaces the commented-out placeholder.
- RAM: the API needs roughly 2 to 3 GB of headroom with both models loaded; the worker needs roughly 1 to 1.5 GB with the embedder. Document this in the README.
- Pin `fastembed` to an exact version in `pyproject.toml`.
- **Model verification.** A committed manifest lists the SHA-256 of every model file. `devpulse-download-models` downloads the models and, with `--write-manifest`, regenerates the manifest (a deliberate, reviewed action when upgrading models). At load time, the API and worker verify every file against the manifest. On any mismatch or missing file, they refuse to load the model, log it, and the feature goes to `failed`.

## Threat model

| Surface | Who can reach it | Worst realistic misuse | Mitigation |
|---|---|---|---|
| `GET .../similar` | Any authenticated user | Reading another org's incidents through similarity results | Membership check on the source incident, `org_id` filter on every candidate query, and a dedicated test where an org B incident with identical text never appears for org A |
| `GET .../similar` | Any authenticated user | CPU exhaustion by hammering the endpoint (each call reranks 20 pairs) | Per-org rate limit, fixed candidate cap, input truncated to model limits, single-thread inference executor so simultaneous calls queue instead of piling onto the CPU |
| Prompt context | Org members who write incident text | Prompt injection via a past incident's description steering triage | Delimited and labeled as data, structured tool output for triage, same-org only (same trust level as the incident being triaged) |
| Worker job | Anyone who can write to Redis | Embedding written under the wrong org; forged job payloads | Job payload is only an incident id. `org_id` is taken from the incident row inside the job, never from the payload. A forged id can at most re-index a real incident's own current text. Compose binds the Redis and Postgres ports to localhost only, Redis requires a password (and in prod the app refuses to start without a strong one), and arq jobs are JSON rather than pickle, so even a reachable Redis can no longer run code in the worker. |
| Lexical search | Any authenticated user | SQL injection through incident text | The tsquery is built from the stored `tsvector`'s lexemes via SQLAlchemy and Postgres functions, never by string concatenation |
| Model downloads | Internal, at first start | Tampered or swapped model files | SHA-256 manifest verified at load (fail closed), fixed model names, exact fastembed pin, cache volume, permissive licenses verified (MIT / Apache-2.0) |
| Reindex command / reconciler | Whoever has shell access / internal | Heavy CPU load | Batched, idempotent, bounded per run |
| Logs | Whoever can read logs | Incident content leaking into logs | Log ids, counts, and timings only, never incident text |

`security-review` runs on the final diff before this is called done.

## Testing

- **Fakes everywhere by default.** A deterministic fake embedder (e.g. hashed bag-of-words into 1024 dims) and a fake reranker, swapped in at the provider module. CI never loads real models.
- Integration tests (testcontainers, switched to a pgvector image) cover:
  - Org isolation: identical text in another org is never returned.
  - The source incident is never returned as its own match.
  - The score cutoff drops weak matches, so the result can be empty.
  - Embeddings are created on incident create and refreshed on edit. An unchanged edit does not re-embed.
  - Deleting an incident removes its embedding.
  - Embedding failure does not fail incident creation.
  - The 404 for an unknown or other-org incident, the 429 rate limit, and the 503 while models aren't ready.
  - A lookup for an incident with no stored embedding returns results without writing a row.
  - The prompt threshold is applied: a match above `min_rerank_score` but below `prompt_min_rerank_score` shows in the endpoint but not in the prompt.
  - Triage and postmortem prompts include the section when there are matches and are unchanged when there aren't or similarity is disabled.
  - The reindex/reconcile function is idempotent and finds missing, stale, and wrong-model embeddings.
  - Lexical search finds a match on an exact token (e.g. an error code) that the fake embedder alone would miss, and fusion combines both lists.
  - Enqueue failure does not fail incident creation. A real arq worker run in burst mode against the test Redis indexes an enqueued incident end to end.
  - `/readyz` reports similarity state without changing its status code.
  - Model verification: a tampered or missing file puts the runtime in `failed`.
- MCP tool test alongside the existing `test_mcp_server.py` ones.
- Frontend tests for the panel: rows link correctly, empty state, error state, and the 429 message.
- The evaluation harness described above, which is the real-model test.

## Left to the builder

- The relevance-label thresholds in the panel, derived from the evaluation's score distribution.
- How reranker logits are mapped to 0..1 (sigmoid is the obvious choice).
- Truncation details and excerpt extraction from postmortem markdown.
- Panel placement within the existing detail page layout.
- Whether the backfill command lives under `app/` or `scripts/`, as long as it's a `[project.scripts]` entry.

## Amendment (2026-12-21): dense-only retrieval with an instruction-tuned embedder

The evaluation (see `backend/evals/similarity/RESULTS.md`) overturned the retrieval design above. The owner chose to run a model bake-off and ship the measured best, with selection rules fixed before any data. Where this section conflicts with earlier sections, this section wins.

What the measurements showed (100 queries, 95% cluster-bootstrap CIs):

- The cross-encoder reranker hurt badly: hybrid plus rerank scored 0.192 recall@3 against 0.462 for dense only, at 4.8 s p50. All four rerankers fastembed supports, in three framings, stayed between 0.19 and 0.33. Cross-encoders score query-to-passage relevance, not "same root cause", and a cosine/rerank blend chose zero rerank weight under cross-validation.
- Lexical fusion also hurt. Production RRF was 0.135 below dense only with the winning embedder (CI [-0.205, -0.067]), and no weighted variant beat dense only.
- `Qwen/Qwen3-Embedding-0.6B-Q` (Apache-2.0, int8 ONNX, 1.12 GB, 1024 dimensions), with a task instruction on both sides, scored 0.622 recall@3 [0.525, 0.720]. That is +0.160 over mxbai [0.093, 0.225], the only embedder to clear the replacement rule within the RAM limit.
- Embedding the service name lowered recall (-0.085, CI [-0.125, -0.042]), which confirms leaving it out.
- Cosine separates relevant from irrelevant top-3 results only weakly (medians 0.645 vs 0.599). No threshold reaches precision 0.9 with useful coverage.

Changes:

- **Model.** The embedder is `Qwen/Qwen3-Embedding-0.6B-Q`. Its files come from the Hugging Face repo fastembed lists for it (`Qdrant/Qwen3-Embedding-0.6B-onnx`), so the cache path is resolved from fastembed's model description, not derived from the model name. The text embedded is `Instruct: Given an incident report, retrieve incident reports caused by the same underlying problem\nQuery: ` followed by the existing title-plus-description text (truncated to 2000 characters before the prefix). The instruction is part of the hashed text, so changing it triggers a reindex.
- **Retrieval.** Dense only: exact pgvector cosine within the org, restricted to vectors produced by the configured model, top `top_k` (3). The score is cosine similarity. No lexical leg, no fusion, and no reranker. The reranker model, the `search_tsv` column and its GIN index, the `rerank_model`, `candidate_k` and `fused_k` settings, and the lexical and rerank code paths are removed. The migration is unreleased, so it is edited in place.
- **Model changes.** Retrieval ignores vectors from any other model. The source incident's stored vector is used only when it came from the configured model, and otherwise it is computed fresh. The reconciler already treats a model mismatch as stale, so a model switch reindexes itself.
- **Thresholds.** These are cosine floors, provisional until there is real data:
  - `min_score` defaults to 0.55 for the panel, endpoint, and MCP tool. On the eval set it removes the weakest tail, and 94 of 100 queries still return results.
  - `prompt_min_score` defaults to 0.65 for prompts. Precision there is about 0.70 and 57 of 100 queries get context.
  - Both are configurable, and the validator still requires prompt >= panel. The prompt section already tells Claude that the incidents may not share a cause, and that framing stays.
- **Panel.** Cosine can't back a "close match" claim (precision is not monotone in the score), so the panel drops the relevance label and shows matches in ranked order.
- **Worker.** The reconciler has a time budget, so a run ends before arq's job timeout no matter how slow embedding is. Qwen takes about 0.4 to 0.8 s per incident on a laptop CPU.
- **Evaluation.** The harness measures the shipped pipeline (dense only) and asserts regression floors. RESULTS.md keeps the bake-off tables as a dated model-selection record.

### Amendment addendum (2026-12-21, after the final review): the API never embeds

The final whole-branch review found that the API's fallback embedding, used when the source incident has no current vector, was unbounded. It ran on one executor thread with no timeout while holding a pooled DB connection. That alone cost each API process 1.4 to 1.9 GB of RAM. Every normal lookup uses the stored vector, so:

- **The API does not load the model.** The lifespan no longer builds the runtime, and the api container no longer mounts the model volume. Only the worker loads and verifies the model.
- **When the source incident has no current-model vector,** the API enqueues an index job. The job id is de-duplicated on incident id and version.
  - The endpoint and the MCP tool get 503 with `Retry-After: 5` and the message "This incident is still being indexed."
  - Prompts skip the similar-incidents section. Triage is never automatic on create, so this rarely matters.
  - When the feature is disabled, behavior is unchanged.
- **The panel** treats 503 as a waiting state. It does not retry through the global retry policy. Instead it refetches after the Retry-After interval, so a new incident's matches appear on their own.
- **`/readyz`** reports similarity as `enabled` or `disabled`. It no longer reports a model load state, because the API has none.
- **Worker:**
  - The worker loads the model at startup and exits with an error if loading or verification fails. Docker's restart policy then retries, which covers transient download failures. A tampered cache keeps failing, which is loud and fails closed.
  - The fastembed constructor gets `local_files_only=True` after verification, so it can never fall back to an unverified download.
