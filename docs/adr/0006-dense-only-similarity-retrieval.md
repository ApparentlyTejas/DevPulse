# ADR-0006: Similar incidents use dense retrieval only, with Qwen3 embeddings

- **Status:** Accepted
- **Date:** 2026-12-21

## Context

The first design for similar incidents was hybrid: dense vector search and
Postgres full-text search fused with Reciprocal Rank Fusion, then reranked by a
cross-encoder, with a mxbai embedder. Before shipping we built an evaluation
set (100 queries, 95% cluster-bootstrap confidence intervals) and ran a model
bake-off with selection rules fixed before looking at any data. The question
was whether each added stage earned its cost. See
`backend/evals/similarity/RESULTS.md` for the tables.

## Decision

Retrieval is dense only, and the embedder is `Qwen/Qwen3-Embedding-0.6B-Q`
(Apache-2.0, int8 ONNX, 1.12 GB, 1024 dimensions).

- **Search.** Exact pgvector cosine within the incident's org, restricted to
  vectors produced by the configured model, top 3. The score is cosine
  similarity. A model switch needs no data migration: the reconciler already
  treats a model mismatch as stale and reindexes.
- **Text.** Each incident is embedded as a task instruction ("Given an incident
  report, retrieve incident reports caused by the same underlying problem")
  followed by title and description, with the body capped at 2000 characters.
  The instruction is part of the hashed text, so editing it triggers a reindex.
  The service name is left out of the text.
- **Removed.** The cross-encoder reranker and its model, the lexical leg, RRF,
  the `search_tsv` column and its GIN index, and the `rerank_model`,
  `candidate_k` and `fused_k` settings.
- **Thresholds.** Cosine floors, provisional until there is real data.
  `min_score` is 0.55 for the panel, endpoint and MCP tool, and
  `prompt_min_score` is 0.65 for prompt context. Both are configurable and the
  prompt floor may not be below the panel floor.
- **Panel.** Matches are shown in ranked order with no "close match" label and
  no raw score.
- **Cache path.** The model's directory in the cache is resolved from fastembed's
  public model list (the Hugging Face repo it downloads from,
  `Qdrant/Qwen3-Embedding-0.6B-onnx` here), not derived from the model name, and
  verification fails closed if the model is unlisted or has no Hugging Face source.
- **Reconciler budget.** A reconcile run stops picking up new incidents after
  `reconcile_time_budget_seconds` (240), and the cron's arq timeout is that plus
  60 seconds, so a slow embedder ends the run cleanly instead of being killed.

## Alternatives measured

Recall@3 on the 100-query set, with 95% confidence intervals.

- **Hybrid plus cross-encoder rerank (the original design).** 0.192 recall@3
  against 0.462 for dense only with the same embedder, at 4.8 s p50. All four
  rerankers fastembed supports, in three framings, stayed between 0.19 and 0.33.
  Cross-encoders score how well a passage answers a query, not whether two
  incidents share a root cause, and a cosine and rerank blend chose zero rerank
  weight under cross-validation.
- **Lexical fusion (RRF).** With the winning embedder it scored 0.135 below
  dense only (CI -0.205 to -0.067), and no weighted variant beat dense only.
- **mxbai-embed-large-v1 (the first embedder).** Qwen3 with the instruction
  scored 0.622 [0.525, 0.720], which is +0.160 over mxbai [0.093, 0.225]. It was
  the only candidate to clear the replacement rule within the RAM limit.
- **Putting the service name in the embedded text.** Recall dropped by 0.085
  (CI -0.125 to -0.042), so it stays out.
- **A relevance threshold with high precision.** Cosine separates relevant from
  irrelevant top-3 results only weakly (medians 0.645 and 0.599), and no
  threshold reaches precision 0.9 with useful coverage. That is why the floors
  are modest, why the panel drops the relevance label, and why the prompt
  section keeps telling Claude the incidents may not share a cause.

## Consequences

- Simpler pipeline: one model to download, verify and hold in memory, and no
  lexical column to maintain on every incident write.
- The model is larger (1.12 GB) and slower per incident than mxbai, about 0.4 to
  0.8 s on a laptop CPU, which is why indexing needs the reconciler budget.
- Scores are cosine similarity, so they are comparable across incidents but not
  calibrated probabilities. The panel hides them.
- The 0.55 and 0.65 floors are tuned on a synthetic eval set. They should be
  revisited when real incident data exists. At the chosen floors, 94 of 100 eval
  queries return panel results, and prompts get context for 57 of 100 at about
  0.70 precision.
- The evaluation harness measures the shipped pipeline and asserts regression
  floors, and RESULTS.md stays as a dated record of how the model was chosen.
- The API never embeds. An earlier version fell back to embedding the source
  incident inside the request when it had no stored vector. That ran unbounded
  on one executor thread while holding a pooled database connection, and it
  meant every API process held the model, which cost 1.4 to 1.9 GB of RAM each.
  Now only the worker loads the model. When an incident has no vector from the
  configured model yet, the API queues an index job and answers 503 with
  `Retry-After: 5`, the panel polls, and prompts go without context. The cost is
  that a panel opened seconds after an incident is created briefly shows
  "still being indexed".
