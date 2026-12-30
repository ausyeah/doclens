"""Independent resumable embedding backfill; never occupies the ingest worker."""

from __future__ import annotations

import copy
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .embedding import (
    EmbeddingConfig,
    EmbeddingProvider,
    build_embedding_provider,
    embedding_chunking_version,
    embedding_encoding_version,
    embedding_normalization_version,
    revision_matches,
)
from .store import Store
from .vectors import ModelNamespace, VectorWrite


def configured_namespace(config: EmbeddingConfig, stored: ModelNamespace | None) -> ModelNamespace | None:
    if stored is None or config.provider == "none":
        return None
    model_id = config.model_path or config.model
    if stored.provider != config.provider or stored.model_id != model_id:
        return None
    expected_precision = "api" if config.provider == "openai_compatible" else config.precision
    if stored.precision != expected_precision:
        return None
    if config.revision and not revision_matches(config.revision, stored.model_revision):
        return None
    if config.dimension is not None and stored.dimension != config.dimension:
        return None
    if stored.embedding_version != config.embedding_version:
        return None
    if stored.prefix_version != config.prefix_version:
        return None
    if config.provider == "local" and stored.dimension is None:
        return None
    expected_normalization = embedding_normalization_version(config)
    if not stored.normalized or stored.normalization_version != expected_normalization:
        return None
    expected_chunking = embedding_chunking_version(config)
    if stored.chunking_version != expected_chunking:
        return None
    if stored.encoding_version != embedding_encoding_version(config):
        return None
    if config.provider == "local":
        if stored.model_revision == "unknown" and config.revision is None:
            return None
        if config.max_length <= 0 or config.max_chunk_chars <= 0:
            return None
    return stored


def run_backfill(
    store: Store,
    provider: EmbeddingProvider,
    config: EmbeddingConfig,
    *,
    namespace: ModelNamespace | None = None,
    force: bool = False,
    retry_failed: bool = False,
    block_ids: list[int] | None = None,
    max_batches: int | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_batch: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if max_batches is not None and (
        not isinstance(max_batches, int) or isinstance(max_batches, bool) or max_batches <= 0
    ):
        raise ValueError("max_batches must be a positive integer")
    if block_ids is not None and any(
        not isinstance(value, int) or isinstance(value, bool) or value <= 0
        for value in block_ids
    ):
        raise ValueError("block_ids must contain positive integers")
    started = time.perf_counter()
    if config.provider == "none":
        return {
            "status": "disabled",
            "processed": 0,
            "written": 0,
            "failed": 0,
            "stale": 0,
            "batches": 0,
            "namespace": None,
            "elapsed_ms": 0.0,
        }
    if should_stop is not None and should_stop():
        return {
            "status": "paused", "processed": 0, "written": 0, "failed": 0,
            "stale": 0, "batches": 0,
            "namespace": namespace.as_dict() if namespace else None,
            "elapsed_ms": 0.0,
        }
    if namespace is None:
        namespace = configured_namespace(config, store.get_embedding_namespace())
    result: dict[str, Any] = {
        "status": "completed",
        "processed": 0,
        "written": 0,
        "failed": 0,
        "stale": 0,
        "batches": 0,
        "namespace": namespace.as_dict() if namespace else None,
    }
    batch_size = config.batch_size
    target_ids = store.embedding_block_ids(
        namespace=namespace,
        block_ids=block_ids,
        force=force,
        retry_failed=retry_failed,
    )
    if not target_ids:
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if namespace is not None:
            stats = store.embedding_stats(namespace)
            result["coverage"] = stats["coverage"]
            result["ready"] = stats["ready"]
            result["pending"] = stats["pending"]
            result["failed_total"] = stats["failed"]
        return result
    batches = 0
    snapshot_offset = 0
    while max_batches is None or batches < max_batches:
        if should_stop is not None and should_stop():
            result["status"] = "paused"
            break
        remaining_ids = target_ids[snapshot_offset:]
        if not remaining_ids:
            break
        if namespace is not None:
            rows = store.pending_embedding_blocks(
                namespace,
                block_ids=remaining_ids,
                limit=len(remaining_ids),
                force=force,
                retry_failed=retry_failed,
            )
            candidate_ids = [row["block_id"] for row in rows][:batch_size]
            candidate_set = set(candidate_ids)
            batch_ids = [block_id for block_id in remaining_ids if block_id in candidate_set]
            if not batch_ids:
                break
        else:
            batch_ids = remaining_ids[:batch_size]
        if not batch_ids:
            break
        if namespace is None:
            rows = store.discover_embedding_blocks(
                block_ids=batch_ids, limit=len(batch_ids), force=force
            )
        else:
            rows = store.pending_embedding_blocks(
                namespace,
                block_ids=batch_ids,
                limit=len(batch_ids),
                force=force,
                retry_failed=retry_failed,
            )
        if not rows:
            break
        texts = [row["text"] for row in rows]
        try:
            embedded = provider.embed_documents(texts)
        except Exception as exc:
            result["status"] = "failed"
            result["error"] = f"{type(exc).__name__}: {exc}"
            result["failed"] = len(rows)
            if namespace is not None:
                for row in rows:
                    store.mark_embedding_failed(
                        namespace, row["block_id"], row["content_hash"], result["error"]
                    )
            break
        if namespace is None:
            namespace = ModelNamespace.from_result(
                embedded, query=False, embedding_version=config.embedding_version
            )
            if embedded.input_kind not in {None, "document"}:
                result["status"] = "failed"
                result["error"] = "Backfill requires document encodings"
                result["failed"] = len(rows)
                break
            if configured_namespace(config, namespace) is None:
                result["status"] = "failed"
                result["error"] = "Provider output does not match the configured namespace"
                result["failed"] = len(rows)
                break
            if config.dimension is not None and namespace.dimension != config.dimension:
                result["status"] = "failed"
                result["error"] = "Configured dimension differs from provider output"
                result["failed"] = len(rows)
                break
            store.set_embedding_namespace(namespace)
            result["namespace"] = namespace.as_dict()
        else:
            actual = ModelNamespace.from_result(
                embedded, query=False, embedding_version=config.embedding_version
            )
            if embedded.input_kind not in {None, "document"}:
                result["status"] = "failed"
                result["error"] = "Backfill requires document encodings"
                result["failed"] = len(rows)
                break
            if actual != namespace:
                result["status"] = "failed"
                result["error"] = "Provider namespace changed during backfill; refusing mixed vectors"
                result["failed"] = len(rows)
                break
        if configured_namespace(config, namespace) is None:
            result["status"] = "failed"
            result["error"] = "Provider output does not match the configured namespace"
            result["failed"] = len(rows)
            break
        writes: list[VectorWrite] = []
        if len(embedded.vectors) != len(rows):
            result["status"] = "failed"
            result["error"] = "Embedding provider returned an unexpected batch size"
            result["failed"] = len(rows)
            break
        current_hashes = store.block_content_hashes([row["block_id"] for row in rows])
        for row, vector in zip(rows, embedded.vectors):
            content_hash = current_hashes.get(row["block_id"])
            if content_hash != row["content_hash"]:
                result["stale"] += 1
                continue
            writes.append(VectorWrite(row["block_id"], content_hash, vector))
        try:
            result["written"] += store.put_embeddings(namespace, writes)
        except ValueError:
            for write in writes:
                try:
                    result["written"] += store.put_embeddings(namespace, [write])
                except ValueError:
                    result["stale"] += 1
        batches += 1
        snapshot_offset += len(batch_ids)
        result["batches"] = batches
        result["processed"] += len(rows)
        if on_batch is not None:
            on_batch(copy.deepcopy(result))
        if result["status"] == "failed":
            break
    if namespace is not None:
        stats = store.embedding_stats(namespace)
        result["coverage"] = stats["coverage"]
        result["ready"] = stats["ready"]
        result["pending"] = stats["pending"]
        result["failed_total"] = stats["failed"]
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
    return result


class EmbeddingBackfillManager:
    def __init__(
        self,
        db_path: str | Path,
        config: EmbeddingConfig,
        *,
        provider: EmbeddingProvider | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.config = config
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._provider = provider

    def _provider_for_run(self) -> EmbeddingProvider:
        if self._provider is None:
            try:
                self._provider = build_embedding_provider(self.config)
            except Exception:
                with Store(self.db_path) as store:
                    store.set_embedding_job_state({
                        "status": "failed",
                        "error": "embedding_provider_unavailable",
                        "finished_at": time.time(),
                    })
                raise
        return self._provider

    def status(self) -> dict[str, Any]:
        with Store(self.db_path) as store:
            namespace = configured_namespace(self.config, store.get_embedding_namespace())
            state = store.get_embedding_job_state()
            paused = store.is_embedding_paused()
            stats = store.embedding_stats(namespace)
        running = self._thread is not None and self._thread.is_alive()
        if self.config.provider == "none":
            status = "disabled"
        elif running:
            status = "running"
        elif paused:
            status = "paused"
        elif state.get("status") == "failed":
            status = "failed"
        else:
            status = state.get("status", "idle")
        return {
            "status": status,
            "provider": self.config.provider,
            "model": self.config.model_path or self.config.model or None,
            "namespace": namespace.as_dict() if namespace else None,
            "paused": paused,
            "stats": stats,
            "last_run": state or None,
        }

    def submit(
        self,
        *,
        provider: EmbeddingProvider | None = None,
        force: bool = False,
        retry_failed: bool = False,
        block_ids: list[int] | None = None,
        max_batches: int | None = None,
    ) -> str:
        if max_batches is not None and (
            not isinstance(max_batches, int) or isinstance(max_batches, bool) or max_batches <= 0
        ):
            raise ValueError("max_batches must be a positive integer")
        if block_ids is not None and any(
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
            for value in block_ids
        ):
            raise ValueError("block_ids must contain positive integers")
        with self._lock:
            if self._closed:
                raise RuntimeError("Embedding manager is closed")
            if self.config.provider == "none":
                return "disabled"
            if provider is not None and self._provider is not provider:
                self._provider = provider
            if self._thread is not None and self._thread.is_alive():
                return self._thread.name
            job_id = uuid.uuid4().hex
            self._thread = threading.Thread(
                target=self._run,
                args=(job_id, force, retry_failed, block_ids, max_batches),
                name=job_id,
                daemon=True,
            )
            self._thread.start()
            return job_id

    def _run(
        self,
        job_id: str,
        force: bool,
        retry_failed: bool,
        block_ids: list[int] | None,
        max_batches: int | None,
    ) -> None:
        provider = None
        with Store(self.db_path) as store:
            namespace = configured_namespace(self.config, store.get_embedding_namespace())
            store.set_embedding_job_state(
                {"job_id": job_id, "status": "running", "started_at": time.time()}
            )
            def persist(state: dict[str, Any]) -> None:
                store.set_embedding_job_state({**state, "job_id": job_id, "updated_at": time.time()})

            try:
                provider = self._provider_for_run()
                result = run_backfill(
                    store,
                    provider,
                    self.config,
                    namespace=namespace,
                    force=force,
                    retry_failed=retry_failed,
                    block_ids=block_ids,
                    max_batches=max_batches,
                    should_stop=lambda: store.is_embedding_paused(),
                    on_batch=persist,
                )
            except Exception as exc:
                result = {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "processed": 0,
                    "written": 0,
                    "failed": 0,
                    "batches": 0,
                }
            persist({**result, "finished_at": time.time()})

    def pause(self) -> None:
        with Store(self.db_path) as store:
            store.set_embedding_paused(True)

    def resume(self) -> None:
        with Store(self.db_path) as store:
            store.set_embedding_paused(False)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            provider = self._provider
        if provider is not None:
            close = getattr(provider, "close", None)
            if close:
                close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
