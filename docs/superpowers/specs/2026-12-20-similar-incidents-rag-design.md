# Similar Incidents (RAG) Design

Date: 2026-12-20
Status: Approved 2026-12-20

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

On top of plain vector search, the owner asked for good models, so retrieval is two-stage: pgvector narrows to candidates, then a cross-encoder reranker reads the incident and each candidate together and picks the best. This is the biggest quality lever available for free.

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

No approximate (HNSW/IVFFlat) index in this version. Search is an exact cosine scan restricted by `org_id`, which is fast at per-org sizes (hundreds to low thousands of incidents) and avoids the known problem of ANN indexes returning too few rows when combined with a `WHERE org_id = ...` filter. Revisit if any org passes ~50k incidents.

### When embeddings are written

- After an incident is **created** or **edited** (title or description changed; `update_incident` cannot change the service), the API schedules an embed job using FastAPI `BackgroundTasks`, so the HTTP response is not delayed.
- The background job opens its own DB session through an injectable session factory (so tests can point it at the per-test database, the same way the `client` fixture overrides `get_db_session`), recomputes the text, skips if `content_hash` is unchanged, otherwise embeds and upserts.
- Failure is logged and swallowed. The incident write has already succeeded and never fails because of embedding.
- A backfill command (`devpulse-reindex-embeddings`, a `[project.scripts]` entry) embeds every incident that is missing a row or has a stale `content_hash`. It is how existing incidents get indexed and how recovery happens after failed or lost background jobs, and it is safe to run repeatedly.

**Departure from ADR-0003.** That ADR assigns event-driven work like "generate embeddings and index it" to an arq worker, but no worker exists yet. This design uses in-process `BackgroundTasks` instead of standing up the first worker container just for this. The cost: jobs are lost if the process dies mid-job (the backfill command recovers them) and there are no automatic retries. Moving to arq later is contained, because everything goes through one `index_incident(incident_id)` function. The design doc for the eventual worker should pick this up.

### Model execution

- A small provider module (mirroring `ai/client.py`'s `get_claude_client`) lazily loads each model once per process and caches it. Tests swap it for fakes at this one point.
- Inference is CPU-bound and synchronous in fastembed. Every call runs on a dedicated single-thread executor, so it never blocks the event loop and at most one inference runs at a time per process. That bounds CPU and memory regardless of how many requests arrive at once; extra calls queue behind it. (The API runs a single uvicorn worker, so models are loaded once.)
- **Readiness.** Models are never downloaded or loaded inside a user request. At startup the API begins loading both models on that executor in the background and exposes an internal "ready" flag. A prefetch command (`devpulse-download-models`) lets the files be downloaded ahead of time (e.g. in a deploy step). Until ready:
  - `GET .../similar` returns **503** with a `Retry-After` header and a generic "similar incidents are still warming up" detail.
  - Triage and postmortem omit the similar-incidents section and proceed as today.
  - Background embed jobs wait for readiness rather than failing.
- Model load failure (e.g. no network on first start) is logged, the flag stays false, and the feature stays off. Nothing else in the API is affected.
- A setting `EMBEDDINGS_ENABLED` (default true in Docker, false in tests unless a test opts in) turns the whole feature off cleanly: no model loads, the similar endpoint returns an empty list, and prompts are unchanged.

### Retrieval

`find_similar(db, org_id, incident_id, user_id)`:

1. `incidents_service.get_incident(...)` for the source incident. This is the membership check, and also yields 404 for an incident in another org.
2. Load the source's embedding. If it has none yet (just created, or embedding failed), compute it in memory for this query only. Retrieval **never writes**: persisting embeddings is solely the background job's and backfill command's job, so a GET stays read-only and concurrent lookups can't race on the primary key.
3. Candidate query: `WHERE org_id = :org_id AND incident_id != :source_id ORDER BY embedding <=> :source_vec LIMIT 20` (pgvector cosine distance, parameterized through SQLAlchemy, never string-built).
4. Rerank the 20 candidates with the cross-encoder against the source text (each side's text here includes its current service name), convert scores to 0..1, drop anything below the caller's threshold, keep the top 3.
5. Return each match's incident id, title, severity, status, created/resolved timestamps, and a 0..1 relevance score.

Candidates include incidents in any status. Open ones matter too: an open incident that looks like the current one may be a duplicate of the same outage.

Two thresholds, because the two uses tolerate mistakes differently. People see the panel and can judge a weak match themselves. Prompt context is invisible and could mislead Claude, so it uses a stricter bar:

- `min_rerank_score`: for the panel, endpoint, and MCP tool.
- `prompt_min_rerank_score`: for triage and postmortem context. It must be at least `min_rerank_score`, and settings validation enforces that.

Settings (env prefix `EMBEDDINGS_`): `enabled`, `embed_model`, `rerank_model`, `cache_dir`, `candidate_k` (20), `top_k` (3), `min_rerank_score`, `prompt_min_rerank_score` (both defaults chosen by the builder after trying real incident text, documented with their rationale), `similar_rate_limit_per_minute` (60).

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

### Infrastructure

- `docker-compose.yml`: a named volume for the model cache, mounted into the API container, with `EMBEDDINGS_CACHE_DIR` pointed at it.
- The API container needs roughly 2 to 3 GB of RAM headroom with both models loaded. Document this in the README.
- Pin `fastembed` to an exact version in `pyproject.toml`. Pin model files to a specific revision if fastembed exposes that. Otherwise record the model names and the fastembed version in the README so downloads are reproducible.

## Threat model

| Surface | Who can reach it | Worst realistic misuse | Mitigation |
|---|---|---|---|
| `GET .../similar` | Any authenticated user | Reading another org's incidents through similarity results | Membership check on the source incident, `org_id` filter on every candidate query, and a dedicated test where an org B incident with identical text never appears for org A |
| `GET .../similar` | Any authenticated user | CPU exhaustion by hammering the endpoint (each call reranks 20 pairs) | Per-org rate limit, fixed candidate cap, input truncated to model limits, single-thread inference executor so simultaneous calls queue instead of piling onto the CPU |
| Prompt context | Org members who write incident text | Prompt injection via a past incident's description steering triage | Delimited and labeled as data, structured tool output for triage, same-org only (same trust level as the incident being triaged) |
| Background embed job | Internal | Embedding written under the wrong org | `org_id` taken from the incident row inside the job, never from request input |
| Model downloads | Internal, at first start | Tampered or swapped model files | Fixed model names in settings, exact fastembed pin, cache volume, permissive licenses verified (MIT / Apache-2.0) |
| Backfill command | Whoever has shell access | Heavy CPU load | Batched, idempotent, run manually |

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
  - The backfill command is idempotent.
- MCP tool test alongside the existing `test_mcp_server.py` ones.
- Frontend tests for the panel: rows link correctly, empty state, error state, and the 429 message.
- An opt-in test marked so it's skipped by default, which loads the real models and checks that obviously related incident pairs outrank unrelated ones. It's for local runs and for tuning `min_rerank_score`.

## Left to the builder

- The exact `min_rerank_score` default and the relevance-label thresholds, tuned on realistic incident text, with the reasoning recorded.
- How reranker logits are mapped to 0..1 (sigmoid is the obvious choice).
- Truncation details and excerpt extraction from postmortem markdown.
- Panel placement within the existing detail page layout.
- Whether the backfill command lives under `app/` or `scripts/`, as long as it's a `[project.scripts]` entry.
