"""Opt-in evaluation of the shipped similar-incident pipeline with the real model.

Run with: DEVPULSE_REAL_MODELS=1 uv run pytest tests/realmodels -v -s
It seeds evals/similarity/dataset.jsonl into a fresh org, indexes every incident with
the real embedder, runs the production `find_similar_for_incident` for every
cluster-member query, writes evals/similarity/RESULTS.md, and asserts regression floors.
"""

from __future__ import annotations

import json
import math
import os
import random
import statistics
import sys
import time
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import EmbeddingSettings
from app.modules.incidents.models import Incident, IncidentSeverity
from app.modules.organizations.models import Organization
from app.modules.services.models import Service
from app.modules.similarity.indexing import IndexOutcome, index_incident
from app.modules.similarity.retrieval import find_similar_for_incident
from app.modules.similarity.runtime import build_fastembed_runtime, set_runtime

pytestmark = [
    pytest.mark.realmodels,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("DEVPULSE_REAL_MODELS") != "1",
        reason="set DEVPULSE_REAL_MODELS=1 to run the real-model evaluation",
    ),
]

EVAL_DIR = Path(__file__).resolve().parents[2] / "evals" / "similarity"
DATASET = EVAL_DIR / "dataset.jsonl"
RESULTS = EVAL_DIR / "RESULTS.md"

# Regression floors for the shipped pipeline: measured value minus 0.03, rounded down.
MIN_RECALL_AT_3 = 0.59
MIN_MRR_AT_10 = 0.70

BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 12345
THRESHOLDS = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80]
RANK_DEPTH = 10
TOP_N = 3

Factory = async_sessionmaker[AsyncSession]
Pair = tuple[float, bool]


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct / 100 * len(ordered)) - 1))
    return ordered[idx]


def _floor2(x: float) -> float:
    return math.floor(round(x, 6) * 100) / 100


def bootstrap_ci(per_cluster: dict[str, list[float]]) -> tuple[float, float]:
    """95% cluster bootstrap CI of the mean per-query value."""
    names = sorted(per_cluster)
    rng = random.Random(BOOTSTRAP_SEED)  # noqa: S311 (seeded resampling, not security)
    means: list[float] = []
    for _ in range(BOOTSTRAP_RESAMPLES):
        pooled: list[float] = []
        for _ in names:
            pooled.extend(per_cluster[rng.choice(names)])
        means.append(statistics.fmean(pooled))
    means.sort()
    return means[int(0.025 * BOOTSTRAP_RESAMPLES)], means[int(0.975 * BOOTSTRAP_RESAMPLES) - 1]


def _dist(scores: list[float]) -> str:
    if not scores:
        return "0 | n/a | n/a | n/a | n/a | n/a"
    q = statistics.quantiles(scores, n=4, method="inclusive")
    return (
        f"{len(scores)} | {min(scores):.3f} | {q[0]:.3f} | {q[1]:.3f} | {q[2]:.3f} | "
        f"{max(scores):.3f}"
    )


def threshold_row(
    t: float, pairs: list[tuple[int, float, bool]], total_relevant: int, n_queries: int
) -> tuple[int, float, float, int, int]:
    """(kept, precision, recall, queries with a result, queries with a correct result)."""
    kept = [(q, rel) for q, score, rel in pairs if score >= t]
    tp = sum(1 for _, rel in kept if rel)
    precision = tp / len(kept) if kept else float("nan")
    recall = tp / total_relevant if total_relevant else 0.0
    with_result = len({q for q, _ in kept})
    with_correct = len({q for q, rel in kept if rel})
    assert with_result <= n_queries
    return len(kept), precision, recall, with_result, with_correct


def _fmt_p(p: float) -> str:
    return "n/a" if math.isnan(p) else f"{p:.3f}"


async def _seed(factory: Factory, rows: list[dict[str, str]]) -> dict[str, UUID]:
    """Insert the dataset into a fresh org. Returns dataset id -> incident id."""
    async with factory() as s:
        org = Organization(name="Eval", slug=f"eval-{uuid4().hex[:10]}")
        s.add(org)
        await s.flush()
        services: dict[str, Service] = {}
        for name in sorted({r["service"] for r in rows}):
            svc = Service(org_id=org.id, name=name, slug=name)
            s.add(svc)
            services[name] = svc
        await s.flush()
        incidents: dict[str, Incident] = {}
        for r in rows:
            inc = Incident(
                org_id=org.id,
                service_id=services[r["service"]].id,
                title=r["title"],
                description=r["description"],
                severity=IncidentSeverity.SEV2,
            )
            s.add(inc)
            incidents[r["id"]] = inc
        await s.flush()
        ids = {key: inc.id for key, inc in incidents.items()}
        await s.commit()
    return ids


def _render(
    *,
    rows: list[dict[str, str]],
    settings: EmbeddingSettings,
    recall3: list[float],
    hit3: list[float],
    mrr10: list[float],
    latency_ms: list[float],
    per_cluster: dict[str, list[float]],
    pairs: list[tuple[int, float, bool]],
    total_relevant: int,
) -> str:
    clusters: dict[str, int] = defaultdict(int)
    for r in rows:
        clusters[r["cluster"]] += 1
    multi = {c: n for c, n in clusters.items() if n > 1}
    singles = [c for c, n in clusters.items() if n == 1]
    n_queries = len(recall3)
    lo, hi = bootstrap_ci(per_cluster)
    rel = [s for _, s, r in pairs if r]
    non = [s for _, s, r in pairs if not r]

    lines = [
        "# Similar incidents: evaluation results",
        "",
        "Generated by `tests/realmodels/test_similarity_eval.py`. Do not edit by hand.",
        "Rerun with `DEVPULSE_REAL_MODELS=1 uv run pytest tests/realmodels -v -s` from `backend/`.",
        "Only the latency columns change between runs.",
        "How the model was chosen is recorded in [MODEL_SELECTION.md](MODEL_SELECTION.md).",
        "",
        "## Setup",
        "",
        f"- Embedder: `{settings.embed_model}` (1024 dimensions), dense only, exact pgvector cosine",
        f"- fastembed: {version('fastembed')}",
        "- Pipeline: the production `find_similar_for_incident` with `min_score=-1.0` and "
        f"`top_k={RANK_DEPTH}`, using each incident's stored vector",
        "",
        "## Dataset",
        "",
        f"- {len(rows)} synthetic incidents in `dataset.jsonl`",
        f"- {len(multi)} clusters of 3 to 4 incidents ({n_queries} incidents, each used as a query)",
        f"- {len(singles)} single-incident distractors (same service or error code as a "
        "cluster, different cause). They stay in the corpus and are never queried.",
        "- The relevant set for a query is the other members of its cluster.",
        "",
        "## Shipped pipeline",
        "",
        "Macro-averaged over queries. recall@3 uses the true number of relevant items as the "
        "denominator, hit@3 is whether any relevant item is in the top 3, MRR@10 is the "
        "reciprocal rank of the first relevant item within 10. The interval is a 95% cluster "
        f"bootstrap over the {len(multi)} queried clusters ({BOOTSTRAP_RESAMPLES} resamples, "
        f"seed {BOOTSTRAP_SEED}).",
        "",
        "| recall@3 | 95% CI | hit@3 | MRR@10 | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|",
        f"| {statistics.fmean(recall3):.3f} | [{lo:.3f}, {hi:.3f}] | "
        f"{statistics.fmean(hit3):.3f} | {statistics.fmean(mrr10):.3f} | "
        f"{_percentile(latency_ms, 50):.0f} | {_percentile(latency_ms, 95):.0f} |",
        "",
        "Latency is wall time of one search (stored-vector lookup and SQL) on the machine "
        "that ran the evaluation. It excludes embedding the query, which happens at index "
        "time.",
        "",
        "## Cosine calibration",
        "",
        f"Population: the top {TOP_N} results of all {n_queries} queries, {len(pairs)} "
        f"(query, result) pairs. A pair is relevant when both incidents are in the same "
        f"cluster. There are {total_relevant} relevant pairs in total, "
        f"{len(rel)} of them in the top {TOP_N}.",
        "",
        "| Pairs | n | min | p25 | median | p75 | max |",
        "|---|---|---|---|---|---|---|",
        f"| Relevant | {_dist(rel)} |",
        f"| Not relevant | {_dist(non)} |",
        "",
        "## Thresholds",
        "",
        "Precision is over returned results. Recall is relevant pairs returned divided by "
        f"the {total_relevant} relevant pairs. The last two columns count queries (out of "
        f"{n_queries}) that still return at least one result, and at least one correct result.",
        "",
        "| Cosine threshold | kept | precision | recall | queries with a result | "
        "queries with a correct result |",
        "|---|---|---|---|---|---|",
    ]
    for t in [-1.0, *THRESHOLDS]:
        kept, prec, rec, wr, wc = threshold_row(t, pairs, total_relevant, n_queries)
        label = "none (no cut)" if t < 0 else f"{t:.2f}"
        lines.append(f"| {label} | {kept} | {_fmt_p(prec)} | {rec:.3f} | {wr} | {wc} |")
    lines += ["", "### Shipped defaults", ""]
    lines += [
        "| Setting | Cosine floor | kept | precision | recall | queries with a result | "
        "queries with a correct result |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, t in [
        ("`min_score` (panel, endpoint, MCP tool)", settings.min_score),
        ("`prompt_min_score` (triage and postmortem prompts)", settings.prompt_min_score),
    ]:
        kept, prec, rec, wr, wc = threshold_row(t, pairs, total_relevant, n_queries)
        lines.append(f"| {name} | {t:.2f} | {kept} | {_fmt_p(prec)} | {rec:.3f} | {wr} | {wc} |")
    lines += [
        "",
        "Precision is not monotone in the threshold: wrong-cause neighbours that share a "
        "service or error code score as high as true neighbours. Treat the floors as coarse "
        "filters, not as a confidence claim.",
        "",
        "## Recall@3 by cluster, weakest first",
        "",
        "| Cluster | recall@3 |",
        "|---|---|",
    ]
    ranked = sorted(per_cluster.items(), key=lambda kv: (statistics.fmean(kv[1]), kv[0]))
    for name, vals in ranked[:8]:
        lines.append(f"| {name} | {statistics.fmean(vals):.2f} |")
    lines.append("")
    return "\n".join(lines)


async def test_similarity_eval(test_session_factory: Factory) -> None:
    factory = test_session_factory
    cache = os.environ.get("EMBEDDINGS_CACHE_DIR", ".model-cache")
    rows = [json.loads(line) for line in DATASET.read_text().splitlines() if line.strip()]
    cluster_of = {r["id"]: r["cluster"] for r in rows}
    members: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        members[r["cluster"]].add(r["id"])

    base = EmbeddingSettings(enabled=True, cache_dir=cache)
    runtime = build_fastembed_runtime(base)
    runtime.start_loading()
    assert await runtime.wait_ready(900.0), "real model failed to load"
    set_runtime(runtime)

    recall3: list[float] = []
    hit3: list[float] = []
    mrr10: list[float] = []
    latency_ms: list[float] = []
    per_cluster: dict[str, list[float]] = defaultdict(list)
    pairs: list[tuple[int, float, bool]] = []
    try:
        ids = await _seed(factory, rows)
        by_uuid = {v: k for k, v in ids.items()}
        for key, incident_id in ids.items():
            outcome = await index_incident(factory, base, incident_id, runtime=runtime)
            assert outcome is IndexOutcome.WRITTEN, f"{key}: {outcome}"

        queries = [r["id"] for r in rows if len(members[r["cluster"]]) > 1]
        settings = base.model_copy(update={"top_k": RANK_DEPTH})
        for qn, qid in enumerate(queries):
            async with factory() as s:
                incident = await s.get(Incident, ids[qid])
                assert incident is not None
                start = time.perf_counter()
                matches = await find_similar_for_incident(s, settings, incident, min_score=-1.0)
                latency_ms.append((time.perf_counter() - start) * 1000)
            ranked = [by_uuid[m.incident.id] for m in matches]
            relevant = members[cluster_of[qid]] - {qid}
            found = len(relevant & set(ranked[:TOP_N]))
            recall3.append(found / len(relevant))
            hit3.append(1.0 if found else 0.0)
            mrr10.append(
                next((1.0 / pos for pos, rid in enumerate(ranked, 1) if rid in relevant), 0.0)
            )
            per_cluster[cluster_of[qid]].append(found / len(relevant))
            pairs.extend((qn, m.score, by_uuid[m.incident.id] in relevant) for m in matches[:TOP_N])
    finally:
        set_runtime(None)
        runtime.shutdown()

    total_relevant = sum(len(members[cluster_of[q]]) - 1 for q in queries)
    RESULTS.write_text(
        _render(
            rows=rows,
            settings=base,
            recall3=recall3,
            hit3=hit3,
            mrr10=mrr10,
            latency_ms=latency_ms,
            per_cluster=per_cluster,
            pairs=pairs,
            total_relevant=total_relevant,
        )
    )

    mean_recall, mean_mrr = statistics.fmean(recall3), statistics.fmean(mrr10)
    # Console summary for the person running `-s`; the full report is in RESULTS.md.
    sys.stdout.write(
        f"\nrecall@3={mean_recall:.3f} hit@3={statistics.fmean(hit3):.3f} mrr@10={mean_mrr:.3f}\n"
    )
    assert mean_recall >= MIN_RECALL_AT_3
    assert mean_mrr >= MIN_MRR_AT_10
