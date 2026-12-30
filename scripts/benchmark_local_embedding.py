"""Measure DocLens local embedding latency on synthetic public text only."""

from __future__ import annotations

import argparse
import json
import math
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from doclens.embedding import (  # noqa: E402
    E5_SMALL_MODEL,
    EmbeddingConfig,
    build_embedding_provider,
    suggested_local_config,
)

PASSAGES = [
    "Federated learning reduces the need to centralize private training data.",
    "SQLite FTS5 combines an inverted index with BM25 ranking.",
    "Vector embeddings support semantic retrieval across languages.",
    "Database rollback restores a consistent state after a failed transaction.",
    "Local inference keeps document text inside the trusted network boundary.",
    "模型版本和向量维度必须隔离，避免混用不同空间的表示。",
    "引用校验需要保留页码、字符区间和文档版本。",
    "批处理可以提高吞吐量，但在线延迟仍然取决于排队时间。",
]
QUERIES = [
    "How can training preserve data privacy?",
    "Which local index provides keyword search?",
    "How are semantic vectors compared?",
    "What happens after a transaction fails?",
    "Does local embedding send text to a cloud API?",
    "如何隔离不同模型生成的向量？",
    "引用定位需要哪些元数据？",
    "批处理如何影响吞吐和延迟？",
]


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def _memory_windows() -> dict[str, int | None]:
    if platform.system() != "Windows":
        return {"current_working_set_bytes": None, "peak_working_set_bytes": None}
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    process = ctypes.windll.kernel32.GetCurrentProcess()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
        return {"current_working_set_bytes": None, "peak_working_set_bytes": None}
    return {
        "current_working_set_bytes": int(counters.WorkingSetSize),
        "peak_working_set_bytes": int(counters.PeakWorkingSetSize),
    }


def _vector_checks(result: Any) -> dict[str, Any]:
    norms = [math.sqrt(sum(value * value for value in vector)) for vector in result.vectors]
    return {
        "vector_count": len(result.vectors),
        "dimension": result.dimension,
        "normalized": result.normalized,
        "normalization_version": result.normalization_version,
        "min_l2_norm": min(norms),
        "max_l2_norm": max(norms),
        "all_finite": all(math.isfinite(value) for vector in result.vectors for value in vector),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=E5_SMALL_MODEL)
    parser.add_argument("--model-path", help="Local model snapshot; no download is attempted by default")
    parser.add_argument("--revision", help="Immutable commit hash for a remote model")
    parser.add_argument("--device", choices=["auto", "cpu", "cuda"], default="auto")
    parser.add_argument("--precision", choices=["fp32", "fp16", "bf16"], default="fp32")
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--allow-model-download", action="store_true")
    parser.add_argument("--out", help="Write the JSON result to this path")
    args = parser.parse_args(argv)
    if args.batch_size <= 0 or args.iterations <= 0 or args.warmup < 0 or args.timeout <= 0:
        parser.error("batch-size, iterations and timeout must be positive; warmup cannot be negative")
    started = time.perf_counter()
    config = suggested_local_config(
        args.model,
        model_path=args.model_path,
        revision=args.revision,
        device=args.device,
        precision=args.precision,
        batch_size=args.batch_size,
        inference_timeout_seconds=args.timeout,
        allow_model_download=args.allow_model_download,
    )
    provider = build_embedding_provider(config)
    try:
        cold_started = time.perf_counter()
        first = provider.embed_documents(PASSAGES)
        cold_ms = (time.perf_counter() - cold_started) * 1000
        for _ in range(args.warmup):
            provider.embed_documents(PASSAGES)
            provider.embed_query(QUERIES[0])
        document_ms = []
        query_ms = []
        for index in range(args.iterations):
            batch_started = time.perf_counter()
            documents = provider.embed_documents(PASSAGES)
            document_ms.append((time.perf_counter() - batch_started) * 1000)
            query_started = time.perf_counter()
            query = provider.embed_query(QUERIES[index % len(QUERIES)])
            query_ms.append((time.perf_counter() - query_started) * 1000)
        model = getattr(provider, "_model", None)
        actual_device = None
        if model is not None:
            try:
                actual_device = str(next(model.parameters()).device)
            except (AttributeError, StopIteration):
                actual_device = None
        payload = {
            "status": "succeeded",
            "python": platform.python_version(),
            "platform": platform.platform(),
            "config": {
                "provider": config.provider,
                "model": config.model,
                "model_path": config.model_path,
                "revision_requested": config.revision,
                "device_requested": config.device,
                "device_actual": actual_device,
                "precision": config.precision,
                "batch_size": config.batch_size,
                "max_length": config.max_length,
                "query_prefix": config.query_prefix,
                "passage_prefix": config.passage_prefix,
                "prefix_version": config.prefix_version,
                "chunking_version": first.chunking_version,
                "encoding_version": first.encoding_version,
                "allow_model_download": config.allow_model_download,
            },
            "model_revision": first.model_revision,
            "cold_first_document_batch_ms": round(cold_ms, 3),
            "end_to_end_seconds": round(time.perf_counter() - started, 3),
            "document_batch": {
                "items": len(PASSAGES),
                "samples": len(document_ms),
                "p50_ms": round(statistics.median(document_ms), 3),
                "p95_ms": round(_percentile(document_ms, 0.95), 3),
                "amortized_p50_ms_per_item": round(statistics.median(document_ms) / len(PASSAGES), 3),
                "amortized_p95_ms_per_item": round(_percentile(document_ms, 0.95) / len(PASSAGES), 3),
            },
            "online_query": {
                "samples": len(query_ms),
                "p50_ms": round(statistics.median(query_ms), 3),
                "p95_ms": round(_percentile(query_ms, 0.95), 3),
            },
            "document_vectors": _vector_checks(documents),
            "query_vectors": _vector_checks(query),
            "memory": _memory_windows(),
            "notes": [
                "Synthetic public text only; no user PDFs or API calls.",
                "Cold means the first provider call in this process, not a cold operating-system file cache.",
                "Warm percentiles are descriptive for this sample size and shared machine, not an SLA.",
            ],
        }
    except Exception as exc:
        payload = {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "memory": _memory_windows(),
        }
    finally:
        close = getattr(provider, "close", None)
        if close is not None:
            close()
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        output = Path(args.out).expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if payload["status"] == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
