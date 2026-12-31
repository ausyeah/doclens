"""Retrieval-only metrics over frozen synthetic queries and stable block IDs."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from .embedding import config_from_env
from .retrieval import RetrievalRuntime
from .store import Store


def ranking_metrics(
    retrieved_ids: list[int], relevant_ids: set[int], k: int
) -> dict[str, float]:
    top = retrieved_ids[:k]
    relevant = relevant_ids & set(top)
    recall = len(relevant) / len(relevant_ids) if relevant_ids else 0.0
    reciprocal = 0.0
    for rank, block_id in enumerate(top, 1):
        if block_id in relevant_ids:
            reciprocal = 1.0 / rank
            break
    dcg = sum(
        1.0 / math.log2(rank + 1)
        for rank, block_id in enumerate(top, start=1)
        if block_id in relevant_ids
    )
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(k, len(relevant_ids)) + 1))
    ndcg = dcg / ideal if ideal else 0.0
    return {"recall": recall, "mrr": reciprocal, "ndcg": ndcg}


def load_fixture(path: str | Path) -> list[dict[str, Any]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    queries = payload.get("queries") if isinstance(payload, dict) else payload
    if not isinstance(queries, list) or not queries:
        raise ValueError("Fixture must contain a nonempty queries list")
    for query in queries:
        if not isinstance(query, dict) or not isinstance(query.get("query"), str):
            raise ValueError("Each fixture query needs a query string")
        if not query["query"].strip():
            raise ValueError("Fixture queries cannot be empty")
        relevant = query.get("relevant")
        if not isinstance(relevant, list) or not relevant or not all(
            isinstance(item, dict) and isinstance(item.get("doc_id"), str)
            and isinstance(item.get("ordinal"), int)
            and not isinstance(item.get("ordinal"), bool) for item in relevant
        ):
            raise ValueError("Each query needs relevant doc_id/ordinal pairs")
    return queries


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def run_retrieval_evaluation(
    db_path: str | Path,
    fixture_path: str | Path,
    *,
    modes: list[str] | None = None,
    k: int = 5,
) -> dict[str, Any]:
    if not isinstance(k, int) or isinstance(k, bool) or k <= 0:
        raise ValueError("k must be positive")
    selected_modes = modes or ["fts", "dense", "shadow", "hybrid"]
    if any(mode not in {"fts", "dense", "shadow", "hybrid"} for mode in selected_modes):
        raise ValueError("Unknown retrieval mode")
    queries = load_fixture(fixture_path)
    summaries: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    with Store(db_path) as store:
        runtime = RetrievalRuntime(store, config_from_env())
        try:
            for mode in selected_modes:
                latencies: list[float] = []
                recalls: list[float] = []
                reciprocal: list[float] = []
                ndcgs: list[float] = []
                rows: list[dict[str, Any]] = []
                for fixture_query in queries:
                    relevant_ids: set[int] = set()
                    for item in fixture_query["relevant"]:
                        row = store._conn.execute(
                            "SELECT block_id FROM blocks WHERE doc_id=? AND ordinal=?",
                            (item["doc_id"], item["ordinal"]),
                        ).fetchone()
                        if row is not None:
                            relevant_ids.add(row["block_id"])
                    started = time.perf_counter()
                    error = None
                    try:
                        hits = runtime.search(
                            fixture_query["query"], mode=mode, limit=k,
                            diagnostics=mode in {"shadow", "hybrid"},
                        )
                        results = hits.get("results", hits) if isinstance(hits, dict) else hits
                        if hits.get("fallback") if isinstance(hits, dict) else False:
                            error = "fts_fallback"
                    except Exception as exc:
                        results = []
                        error = f"{type(exc).__name__}: {exc}"
                    elapsed = (time.perf_counter() - started) * 1000
                    if not relevant_ids:
                        error = error or "relevant_blocks_not_found"
                    if error:
                        errors.append({"mode": mode, "query": fixture_query["query"], "error": error})
                    retrieved = [hit["block_id"] for hit in results]
                    metrics = ranking_metrics(retrieved, relevant_ids, k)
                    recalls.append(metrics["recall"])
                    reciprocal.append(metrics["mrr"])
                    ndcgs.append(metrics["ndcg"])
                    latencies.append(elapsed)
                    rows.append({
                        "query": fixture_query["query"],
                        "retrieved_block_ids": retrieved,
                        "relevant_block_ids": sorted(relevant_ids),
                        **metrics,
                        "latency_ms": round(elapsed, 3),
                        "error": error,
                    })
                count = len(rows)
                summaries[mode] = {
                    "queries": count,
                    "recall_at_k": sum(recalls) / count,
                    "mrr_at_k": sum(reciprocal) / count,
                    "ndcg_at_k": sum(ndcgs) / count,
                    "p50_ms": _percentile(latencies, 0.5),
                    "p95_ms": _percentile(latencies, 0.95),
                    "error_count": sum(row["error"] is not None for row in rows),
                    "details": rows,
                }
        finally:
            runtime.close()
    return {
        "k": k,
        "query_count": len(queries),
        "fixture": str(fixture_path),
        "summary": summaries,
        "errors": errors,
        "notes": [
            "Synthetic fixture only; not a quality estimate for user PDFs.",
            "Cold model loading is included; shadow latency is not shadow ranking latency.",
        ],
    }
