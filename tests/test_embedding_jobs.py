from __future__ import annotations

import hashlib
import threading
import time

import pytest

from doclens.embedding import EmbeddingConfig, EmbeddingError, EmbeddingResult
from doclens.embedding_jobs import EmbeddingBackfillManager
from doclens.jobs import JobManager
from doclens.models import Block, ParsedDocument
from doclens.store import Store


def _document(doc_id: str, count: int = 2) -> ParsedDocument:
    texts = [f"{doc_id} public synthetic block {index}" for index in range(count)]
    offset = 0
    blocks = []
    for index, text in enumerate(texts):
        blocks.append(Block(
            text=text,
            page=1,
            char_start=offset,
            char_end=offset + len(text),
            heading_path=[doc_id],
        ))
        offset += len(text) + 2
    return ParsedDocument(
        doc_id=doc_id,
        title=doc_id,
        markdown="\n\n".join(texts),
        blocks=blocks,
        page_count=1,
    )


def _config(**overrides: object) -> EmbeddingConfig:
    values = {
        "provider": "local",
        "model": "test/model",
        "dimension": 2,
        "batch_size": 1,
        "chunking_version": "test-chunking-v1",
        "encoding_version": "test-encoding-v1",
    }
    values.update(overrides)
    return EmbeddingConfig(**values)


class _Provider:
    def __init__(self, config: EmbeddingConfig) -> None:
        self.config = config
        self.fail = False
        self.closed = False
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        self.calls += 1
        if self.block:
            self.entered.set()
            if not self.release.wait(timeout=5):
                raise EmbeddingError("test_timeout", "Synthetic inference was not released")
        if self.fail:
            raise EmbeddingError("synthetic_failure", "Synthetic provider failure")
        return EmbeddingResult(
            vectors=[[1.0, 0.0] for _ in texts],
            provider="local",
            model_id="test/model",
            model_revision="r1",
            dimension=2,
            precision="fp32",
            prefix_version="raw-v1",
            chunking_version=self.config.chunking_version,
            encoding_version=self.config.encoding_version,
            input_kind="document",
        )

    def embed_query(self, text: str) -> EmbeddingResult:
        return self.embed_documents([text])

    def close(self) -> None:
        self.closed = True


def _wait_for_status(manager: EmbeddingBackfillManager, expected: set[str]) -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = manager.status()
        if status["status"] in expected:
            return status
        time.sleep(0.01)
    raise AssertionError(f"Embedding job did not reach {expected}: {manager.status()}")


def test_disabled_status_and_submit_are_explicit(tmp_path) -> None:
    manager = EmbeddingBackfillManager(tmp_path / "index.db", EmbeddingConfig())
    assert manager.submit() == "disabled"
    status = manager.status()
    assert status["status"] == "disabled"
    assert status["namespace"] is None
    assert status["stats"]["total_blocks"] == 0
    manager.close()


def test_pause_is_persistent_across_managers_and_resume_continues(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    config = _config()
    with Store(db_path) as store:
        store.save(_document("doc", count=3))
    provider = _Provider(config)
    provider.block = True
    manager = EmbeddingBackfillManager(db_path, config, provider=provider)
    job_id = manager.submit()
    assert provider.entered.wait(timeout=2)
    manager.pause()
    provider.release.set()
    status = _wait_for_status(manager, {"paused"})
    assert status["paused"] is True
    assert status["last_run"]["job_id"] == job_id
    assert status["stats"]["ready"] == 1

    reopened = EmbeddingBackfillManager(db_path, config, provider=provider)
    assert reopened.status()["status"] == "paused"
    reopened.resume()
    assert reopened.status()["paused"] is False
    reopened.submit()
    completed = _wait_for_status(reopened, {"completed"})
    assert completed["stats"]["ready"] == 3
    assert completed["last_run"]["written"] == 2
    reopened.close()
    manager.close()
    assert provider.closed is True


def test_failure_is_recorded_per_block_and_retry_failed_recovers(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    config = _config(batch_size=2)
    with Store(db_path) as store:
        store.save(_document("doc", count=2))
    provider = _Provider(config)
    manager = EmbeddingBackfillManager(db_path, config, provider=provider)
    job_id = manager.submit()
    assert _wait_for_status(manager, {"completed"})["last_run"]["job_id"] == job_id
    assert manager.status()["stats"]["ready"] == 2

    provider.fail = True
    failed_job = manager.submit(force=True)
    failed = _wait_for_status(manager, {"failed"})
    assert failed["last_run"]["job_id"] == failed_job
    assert failed["stats"]["failed"] == 2
    assert "Synthetic provider failure" in failed["last_run"]["error"]

    provider.fail = False
    skipped_job = manager.submit()
    skipped = _wait_for_status(manager, {"completed"})
    assert skipped["last_run"]["job_id"] == skipped_job
    assert skipped["stats"]["ready"] == 0
    assert skipped["stats"]["failed"] == 2
    assert skipped["last_run"]["failed_total"] == 2
    completed_job = manager.submit(retry_failed=True)
    completed = _wait_for_status(manager, {"completed"})
    assert completed["last_run"]["job_id"] == completed_job
    assert completed["stats"]["ready"] == 2
    assert completed["stats"]["failed"] == 0
    manager.close()


def test_reopened_backfill_is_idempotent_after_partial_run(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    config = _config()
    with Store(db_path) as store:
        store.save(_document("doc", count=3))
    provider = _Provider(config)
    first = EmbeddingBackfillManager(db_path, config, provider=provider)
    first.submit(max_batches=1)
    assert _wait_for_status(first, {"completed"})["stats"]["ready"] == 1
    first.close()

    second = EmbeddingBackfillManager(db_path, config, provider=provider)
    second.submit()
    assert _wait_for_status(second, {"completed"})["stats"]["ready"] == 3
    second.submit()
    assert _wait_for_status(second, {"completed"})["last_run"]["written"] == 0
    second.close()


def test_blocked_embedding_does_not_block_fts_ingest(tmp_path, sample_pdf) -> None:
    db_path = tmp_path / "index.db"
    config = _config()
    with Store(db_path) as store:
        store.save(_document("existing"))
    provider = _Provider(config)
    provider.block = True
    embeddings = EmbeddingBackfillManager(db_path, config, provider=provider)
    jobs = JobManager(db_path)
    try:
        embeddings.submit()
        assert provider.entered.wait(timeout=2)
        job_id = jobs.submit(sample_pdf)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            job = jobs.get(job_id)
            if job["status"] == "completed":
                break
            assert job["status"] != "failed", job
            time.sleep(0.01)
        else:
            raise AssertionError("FTS ingest waited for blocked embedding inference")
        with Store(db_path) as store:
            assert store.search("federated")
            assert store.embedding_stats(None)["total_blocks"] >= 2
    finally:
        provider.release.set()
        jobs.close()
        embeddings.close()


def test_provider_load_failure_is_recorded(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "index.db"

    def fail_to_build(config: EmbeddingConfig):
        raise EmbeddingError("dependency_missing", "Synthetic missing dependency")

    monkeypatch.setattr("doclens.embedding_jobs.build_embedding_provider", fail_to_build)
    manager = EmbeddingBackfillManager(db_path, _config())
    manager.submit()
    status = _wait_for_status(manager, {"failed"})
    assert "Synthetic missing dependency" in status["last_run"]["error"]
    manager.close()


def test_backfill_rejects_dimension_drift_without_writing_vectors(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    config = _config()
    with Store(db_path) as store:
        store.save(_document("doc", count=1))

    class WrongDimensionProvider(_Provider):
        def embed_documents(self, texts: list[str]) -> EmbeddingResult:
            result = super().embed_documents(texts)
            result.dimension = 3
            result.vectors = [[1.0, 0.0, 0.0] for _ in texts]
            return result

    provider = WrongDimensionProvider(config)
    manager = EmbeddingBackfillManager(db_path, config, provider=provider)
    manager.submit()
    status = _wait_for_status(manager, {"failed"})
    assert status["namespace"] is None
    with Store(db_path) as store:
        assert store._conn.execute("SELECT COUNT(*) FROM block_embeddings").fetchone()[0] == 0
        block = store._conn.execute("SELECT text FROM blocks").fetchone()
        assert hashlib.sha256(block["text"].encode("utf-8")).hexdigest()
    manager.close()


def test_backfill_rejects_query_encoding_without_persisting_namespace(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    config = _config()
    with Store(db_path) as store:
        store.save(_document("doc", count=1))

    class QueryEncodingProvider(_Provider):
        def embed_documents(self, texts: list[str]) -> EmbeddingResult:
            result = super().embed_documents(texts)
            result.input_kind = "query"
            return result

    provider = QueryEncodingProvider(config)
    manager = EmbeddingBackfillManager(db_path, config, provider=provider)
    manager.submit()
    status = _wait_for_status(manager, {"failed"})
    assert "document encodings" in status["last_run"]["error"]
    assert status["namespace"] is None
    with Store(db_path) as store:
        assert store.get_embedding_namespace() is None
        assert store._conn.execute("SELECT COUNT(*) FROM block_embeddings").fetchone()[0] == 0
    manager.close()
