"""Explicit FTS, dense, shadow and hybrid retrieval modes."""

from __future__ import annotations

import threading
import time
from typing import Any

from .embedding import EmbeddingError, EmbeddingProvider, EmbeddingResult
from .embedding_jobs import configured_namespace
from .vectors import ModelNamespace


class RetrievalError(ValueError):
    pass


def _error_details(exc: Exception) -> tuple[str, str | None]:
    return f"{type(exc).__name__}: {exc}", getattr(exc, "code", None)


def _validate(mode: str, doc_id: str | None, kind: str | None, limit: int) -> None:
    if mode not in ("fts", "dense", "shadow", "hybrid"):
        raise RetrievalError("mode must be fts, dense, shadow or hybrid")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise RetrievalError("limit must be a positive integer")
    if doc_id is not None and (not isinstance(doc_id, str) or not doc_id.strip()):
        raise RetrievalError("doc_id must be a nonempty string")
    if kind is not None and kind not in ("text", "table", "equation"):
        raise RetrievalError("kind must be text, table or equation")


def _candidates(
    store: Any,
    provider: EmbeddingProvider | None,
    query: str,
    namespace: ModelNamespace | None,
    *,
    doc_id: str | None,
    kind: str | None,
    limit: int,
    query_result: EmbeddingResult | None = None,
) -> tuple[list[dict[str, Any]], ModelNamespace | None]:
    if provider is None or namespace is None:
        raise EmbeddingError("disabled", "Embeddings are disabled; configure a provider explicitly")
    result = query_result or provider.embed_query(query)
    if result.input_kind not in {None, "query"}:
        raise EmbeddingError("query_encoding_mismatch", "Provider returned a document encoding for a query")
    query_namespace = ModelNamespace.from_result(
        result,
        query=True,
        embedding_version=namespace.embedding_version if namespace else "v1",
    )
    if namespace is not None and query_namespace != namespace:
        raise EmbeddingError("namespace_mismatch", "Query embedding does not match the configured vector namespace")
    if len(result.vectors) != 1 or len(result.vectors[0]) != query_namespace.dimension:
        raise EmbeddingError("dimension_mismatch", "Query embedding dimension does not match the index")
    return store.vector_candidates(
        query_namespace,
        result.vectors[0],
        doc_id=doc_id,
        kind=kind,
        limit=limit,
    ), query_namespace


def reciprocal_rank_fusion(
    fts: list[dict[str, Any]], dense: list[dict[str, Any]], rrf_k: int = 60
) -> list[dict[str, Any]]:
    scores: dict[int, float] = {}
    rows: dict[int, dict[str, Any]] = {}
    for ranked in (fts, dense):
        for rank, hit in enumerate(ranked, 1):
            block_id = hit["block_id"]
            scores[block_id] = scores.get(block_id, 0.0) + 1.0 / (rrf_k + rank)
            rows.setdefault(block_id, hit)
    return [
        {**rows[block_id], "score": round(scores[block_id], 6)}
        for block_id in sorted(rows, key=lambda item: (-scores[item], item))
    ]


_fuse = reciprocal_rank_fusion


def retrieve(
    store: Any,
    query: str,
    *,
    provider: EmbeddingProvider | None,
    namespace: ModelNamespace | None,
    mode: str = "fts",
    doc_id: str | None = None,
    kind: str | None = None,
    limit: int = 10,
    candidate_limit: int = 100,
    rrf_k: int = 60,
    diagnostics: bool = False,
    query_result: EmbeddingResult | None = None,
) -> Any:
    _validate(mode, doc_id, kind, limit)
    if diagnostics and mode not in {"shadow", "hybrid"}:
        raise RetrievalError("diagnostics are only supported for shadow and hybrid")
    if not isinstance(query, str) or not query.strip():
        raise RetrievalError("query must be a nonempty string")
    if (
        not isinstance(candidate_limit, int)
        or isinstance(candidate_limit, bool)
        or candidate_limit < limit
        or not isinstance(rrf_k, int)
        or isinstance(rrf_k, bool)
        or rrf_k < 0
    ):
        raise RetrievalError("candidate_limit must cover limit and rrf_k cannot be negative")
    started = time.perf_counter()
    fts = [] if mode == "dense" else store.search(
        query,
        doc_id=doc_id,
        kind=kind,
        limit=candidate_limit if mode == "hybrid" else limit,
    )
    if mode == "fts":
        return fts
    dense: list[dict[str, Any]] = []
    resolved_namespace: ModelNamespace | None = None
    error: str | None = None
    error_code: str | None = None
    try:
        dense, resolved_namespace = _candidates(
            store,
            provider,
            query,
            namespace,
            doc_id=doc_id,
            kind=kind,
            limit=candidate_limit,
            query_result=query_result,
        )
    except Exception as exc:
        error, error_code = _error_details(exc)
    elapsed = round((time.perf_counter() - started) * 1000, 3)
    if mode == "dense":
        if error and not dense:
            raise RetrievalError(error)
        return dense[:limit]
    hits = fts[:limit] if mode == "shadow" or not dense else reciprocal_rank_fusion(fts, dense, rrf_k)[:limit]
    if error and mode == "hybrid":
        hits = fts[:limit]
    fused = fts if error or not dense else reciprocal_rank_fusion(fts, dense, rrf_k)
    if diagnostics:
        return {
            "mode": mode,
            "requested_mode": mode,
            "fallback": bool(error),
            "error": error,
            "error_code": error_code,
            "latency_ms": elapsed,
            "namespace": resolved_namespace.as_dict() if resolved_namespace else None,
            "dense": dense[:limit],
            "fts": fts[:limit],
            "hybrid": fused[:limit],
            "results": hits,
        }
    return hits


class RetrievalRuntime:
    def __init__(self, store: Any, config: Any) -> None:
        from .embedding import build_embedding_provider

        self.store = store
        self.config = config
        self._closed = False
        self._close_lock = threading.Lock()
        self._namespace_lock = threading.Lock()
        self.provider: EmbeddingProvider | None = None
        self.namespace = configured_namespace(config, store.get_embedding_namespace())
        self.error: str | None = None
        if config.provider != "none":
            try:
                self.provider = build_embedding_provider(config)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"

    def _refresh_namespace(self) -> None:
        with self._namespace_lock:
            self.namespace = configured_namespace(
                self.config, self.store.get_embedding_namespace()
            )

    def _accept_query_result(self, result: EmbeddingResult) -> ModelNamespace:
        actual = ModelNamespace.from_result(
            result, query=True, embedding_version=self.config.embedding_version
        )
        with self._namespace_lock:
            current = configured_namespace(
                self.config, self.store.get_embedding_namespace()
            )
            if current is not None:
                if actual != current:
                    raise EmbeddingError(
                        "namespace_mismatch",
                        "Query embedding does not match the configured vector namespace",
                    )
                self.namespace = current
                return current
            if configured_namespace(self.config, actual) is None:
                raise EmbeddingError(
                    "namespace_mismatch",
                    "Provider output does not match the configured namespace",
                )
            self.store.set_embedding_namespace(actual)
            self.namespace = actual
            return actual

    def _fallback(
        self,
        query: str,
        *,
        mode: str,
        doc_id: str | None,
        kind: str | None,
        limit: int,
        candidate_limit: int,
        error: str,
        error_code: str | None = None,
        started: float,
    ) -> Any:
        import time

        fts = self.store.search(
            query,
            doc_id=doc_id,
            kind=kind,
            limit=candidate_limit if mode == "hybrid" else limit,
        )
        response = {
            "mode": mode,
            "requested_mode": mode,
            "fallback": True,
            "error": error,
            "error_code": error_code,
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "namespace": self.namespace.as_dict() if self.namespace else None,
            "dense": [],
            "fts": fts[:limit],
            "hybrid": fts[:limit],
            "results": fts[:limit],
        }
        return response

    def search(self, query: str, **kwargs: Any) -> Any:
        mode = kwargs.get("mode", "fts")
        _validate(
            mode,
            kwargs.get("doc_id"),
            kwargs.get("kind"),
            kwargs.get("limit", 10),
        )
        if not isinstance(query, str) or not query.strip():
            raise RetrievalError("query must be a nonempty string")
        if mode == "fts":
            return retrieve(self.store, query, provider=None, namespace=None, **kwargs)
        started = time.perf_counter()
        if self.provider is None:
            if self.error and mode in {"shadow", "hybrid"}:
                if not kwargs.get("diagnostics", False):
                    return self.store.search(
                        query,
                        doc_id=kwargs.get("doc_id"),
                        kind=kwargs.get("kind"),
                        limit=kwargs.get("limit", 10),
                    )
                return self._fallback(
                    query,
                    mode=mode,
                    doc_id=kwargs.get("doc_id"),
                    kind=kwargs.get("kind"),
                    limit=kwargs.get("limit", 10),
                    candidate_limit=kwargs.get("candidate_limit", 100),
                    error=self.error,
                    error_code=None,
                    started=started,
                )
            return retrieve(
                self.store, query, provider=None, namespace=None, **kwargs
            )
        self._refresh_namespace()
        query_result = None
        try:
            if self.namespace is None:
                query_result = self.provider.embed_query(query)
                self._accept_query_result(query_result)
            response = retrieve(
                self.store,
                query,
                provider=self.provider,
                namespace=self.namespace,
                **kwargs,
                query_result=query_result,
            )
        except Exception as exc:
            if mode not in {"shadow", "hybrid"}:
                raise
            error, error_code = _error_details(exc)
            if not kwargs.get("diagnostics", False):
                return self.store.search(
                    query,
                    doc_id=kwargs.get("doc_id"),
                    kind=kwargs.get("kind"),
                    limit=kwargs.get("limit", 10),
                )
            return self._fallback(
                query,
                mode=mode,
                doc_id=kwargs.get("doc_id"),
                kind=kwargs.get("kind"),
                limit=kwargs.get("limit", 10),
                candidate_limit=kwargs.get("candidate_limit", 100),
                error=error,
                error_code=error_code,
                started=started,
            )
        return response

    def status(self) -> dict[str, Any]:
        return {
            "provider": self.config.provider,
            "model": self.config.model_path or self.config.model or None,
            "namespace": self.namespace.as_dict() if self.namespace else None,
            "configured": self.config.provider != "none",
            "ready": self.provider is not None and self.namespace is not None,
            "error": self.error,
        }

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if self.provider is not None:
            close = getattr(self.provider, "close", None)
            if close:
                close()
