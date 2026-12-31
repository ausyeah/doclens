from __future__ import annotations

import hashlib
import sqlite3

import pytest

from doclens.embedding import (
    EmbeddingConfig,
    EmbeddingResult,
    embedding_chunking_version,
    embedding_encoding_version,
)
from doclens.embedding_jobs import run_backfill
from doclens.models import Block, ParsedDocument
from doclens.store import Store
from doclens.vectors import ModelNamespace, VectorWrite


def _document(doc_id: str = "doc", texts: list[str] | None = None) -> ParsedDocument:
    texts = texts or ["first public text", "second public text"]
    return ParsedDocument(
        doc_id=doc_id,
        title=doc_id,
        markdown="\n\n".join(texts),
        blocks=[Block(text=text, page=1, char_start=index * 100, char_end=index * 100 + len(text)) for index, text in enumerate(texts)],
        page_count=1,
    )


def _namespace(version: str = "v1") -> ModelNamespace:
    return ModelNamespace(
        provider="local", model_id="test/model", model_revision="r1", dimension=2,
        normalized=True, embedding_version=version, precision="fp32",
        prefix_version="e5-v1", normalization_version="l2-v1", chunking_version="char-window-v1",
    )


def _write(store: Store, namespace: ModelNamespace, ordinal: int = 0, vector: list[float] | None = None) -> None:
    block = store._conn.execute("SELECT block_id, text FROM blocks WHERE doc_id='doc' AND ordinal=?", (ordinal,)).fetchone()
    store.put_embeddings(namespace, [VectorWrite(
        block_id=block["block_id"], content_hash=hashlib.sha256(block["text"].encode()).hexdigest(),
        vector=vector or [1.0, 0.0],
    )])


def test_namespace_versions_coexist_and_are_not_mixed(store: Store) -> None:
    store.save(_document())
    _write(store, _namespace())
    second = ModelNamespace(**{**_namespace("v2").as_dict(), "precision": "fp16"})
    _write(store, second, vector=[0.0, 1.0])
    assert len(store._conn.execute("SELECT * FROM block_embeddings").fetchall()) == 2
    assert store.vector_candidates(_namespace(), [1.0, 0.0])[0]["score"] == 1.0
    assert store.vector_candidates(second, [0.0, 1.0])[0]["score"] == 1.0
    assert store.embedding_stats(_namespace())["ready"] == 1
    wrong_dimension = ModelNamespace(**{**_namespace().as_dict(), "dimension": 3})
    assert store.vector_candidates(wrong_dimension, [1.0, 0.0, 0.0]) == []


def test_pending_resume_and_force_are_idempotent(store: Store) -> None:
    store.save(_document())
    namespace = _namespace()
    assert len(store.pending_embedding_blocks(namespace)) == 2
    _write(store, namespace)
    assert len(store.pending_embedding_blocks(namespace)) == 1
    assert len(store.pending_embedding_blocks(namespace, force=True)) == 2
    assert len(store.pending_embedding_blocks(namespace, block_ids=[])) == 0


def test_failed_status_and_retry(store: Store) -> None:
    store.save(_document())
    namespace = _namespace()
    _write(store, namespace)
    block = store._conn.execute("SELECT block_id, text FROM blocks WHERE ordinal=1").fetchone()
    store.mark_embedding_failed(namespace, block["block_id"], hashlib.sha256(block["text"].encode()).hexdigest(), "boom")
    assert len(store.pending_embedding_blocks(namespace)) == 0
    assert len(store.pending_embedding_blocks(namespace, retry_failed=True)) == 1
    assert store.embedding_stats(namespace)["failed"] == 1
    assert store.embedding_stats(namespace)["pending"] == 0


def test_clear_only_affects_target_namespace(store: Store) -> None:
    store.save(_document())
    _write(store, _namespace())
    second = ModelNamespace(**{**_namespace().as_dict(), "embedding_version": "v2"})
    _write(store, second)
    assert store.clear_embeddings(_namespace()) == 1
    assert store.vector_candidates(second, [1.0, 0.0])
    assert store._conn.execute("SELECT embedding_content_hash FROM blocks WHERE ordinal=0").fetchone()[0] is not None


class _Provider:
    def __init__(self, config: EmbeddingConfig | None = None) -> None:
        self.config = config or EmbeddingConfig(provider="local", model="test/model")

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        vectors = [[1.0, 0.0] if "first" in text else [0.0, 1.0] for text in texts]
        return EmbeddingResult(
            vectors=vectors, provider="local", model_id="test/model", model_revision="r1",
            dimension=2, precision="fp32", prefix_version="raw-v1",
            chunking_version=embedding_chunking_version(self.config),
            encoding_version="transformers-mean-512",
        )

    def embed_query(self, text: str) -> EmbeddingResult:
        return self.embed_documents([text])


def test_backfill_resumes_after_pause_and_crash_safe_discovery(store: Store) -> None:
    store.save(_document())
    config = EmbeddingConfig(
        provider="local", model="test/model", batch_size=1,
        chunking_version="char-window-v1",
    )
    stopped = [False]
    first = run_backfill(store, _Provider(config), config, should_stop=lambda: stopped[0], max_batches=1)
    assert first["written"] == 1
    store._conn.execute("UPDATE blocks SET embedding_content_hash=NULL")
    store._conn.commit()
    second = run_backfill(store, _Provider(config), config)
    assert second["status"] == "completed"
    assert store.embedding_stats(store.get_embedding_namespace())["ready"] == 2
    third = run_backfill(store, _Provider(config), config)
    assert third["written"] == 0


def test_backfill_rejects_stale_write(store: Store) -> None:
    store.save(_document())

    class StaleProvider(_Provider):
        def __init__(self, config: EmbeddingConfig) -> None:
            super().__init__(config)

        def embed_documents(self, texts: list[str]) -> EmbeddingResult:
            store._conn.execute("UPDATE blocks SET text='changed' WHERE ordinal=0")
            store._conn.commit()
            return super().embed_documents(texts)

    config = EmbeddingConfig(provider="local", model="test/model")
    result = run_backfill(store, StaleProvider(config), config)
    assert result["stale"] >= 1
    candidates = store.vector_candidates(store.get_embedding_namespace(), [1.0, 0.0])
    assert all(hit["text"] != "changed" for hit in candidates)


@pytest.mark.parametrize("count", [2, 4])
def test_force_backfill_terminates_for_exact_batches(store: Store, count: int) -> None:
    store.save(_document(texts=[f"public block {index}" for index in range(count)]))
    config = EmbeddingConfig(provider="local", model="test/model", batch_size=2)
    first = run_backfill(store, _Provider(config), config, force=True)
    assert first["written"] == count
    second = run_backfill(store, _Provider(config), config, force=True)
    assert second["status"] == "completed"
    assert second["batches"] == count // config.batch_size


def test_block_ids_limit_force_backfill(store: Store) -> None:
    store.save(_document(texts=[f"public block {index}" for index in range(4)]))
    config = EmbeddingConfig(provider="local", model="test/model", batch_size=2)
    block_ids = [
        row["block_id"]
        for row in store._conn.execute("SELECT block_id FROM blocks ORDER BY ordinal LIMIT 2")
    ]
    result = run_backfill(store, _Provider(config), config, force=True, block_ids=block_ids)
    assert result["written"] == 2
    assert store.embedding_stats(store.get_embedding_namespace())["ready"] == 2


def test_legacy_single_key_migration_preserves_vectors(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    with Store(path) as store:
        store.save(_document())
        _write(store, _namespace())
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE block_embeddings RENAME TO new_vectors")
    connection.execute(
        "CREATE TABLE block_embeddings (block_id INTEGER PRIMARY KEY REFERENCES blocks(block_id) ON DELETE CASCADE, content_hash TEXT NOT NULL, provider TEXT NOT NULL, model_id TEXT NOT NULL, model_revision TEXT NOT NULL, dimension INTEGER NOT NULL, normalized INTEGER NOT NULL DEFAULT 1, embedding_version TEXT NOT NULL, vector_blob BLOB NOT NULL, status TEXT NOT NULL DEFAULT 'ready', error TEXT, indexed_at REAL NOT NULL DEFAULT 0)"
    )
    connection.execute("INSERT INTO block_embeddings SELECT block_id, content_hash, provider, model_id, model_revision, dimension, normalized, embedding_version, vector_blob, status, error, indexed_at FROM new_vectors")
    connection.execute("DROP TABLE new_vectors")
    connection.commit()
    connection.close()
    with Store(path) as migrated:
        legacy_namespace = ModelNamespace(**{
            **_namespace().as_dict(),
            "prefix_version": "raw-v1",
            "chunking_version": "text-v1",
        })
        assert migrated.embedding_stats(legacy_namespace)["ready"] == 1
        assert len(migrated.vector_candidates(legacy_namespace, [1.0, 0.0])) == 1


def test_composite_legacy_migration_adds_encoding_namespace(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    with Store(path) as store:
        store.save(_document())
        _write(store, _namespace())
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE block_embeddings RENAME TO new_vectors")
    connection.execute(
        "CREATE TABLE block_embeddings (block_id INTEGER NOT NULL, content_hash TEXT NOT NULL, provider TEXT NOT NULL, model_id TEXT NOT NULL, model_revision TEXT NOT NULL, dimension INTEGER NOT NULL, normalized INTEGER NOT NULL DEFAULT 1, embedding_version TEXT NOT NULL, precision TEXT NOT NULL DEFAULT 'fp32', prefix_version TEXT NOT NULL DEFAULT 'raw-v1', normalization_version TEXT NOT NULL DEFAULT 'l2-v1', chunking_version TEXT NOT NULL DEFAULT 'text-v1', vector_blob BLOB NOT NULL, status TEXT NOT NULL DEFAULT 'ready', error TEXT, indexed_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (block_id, provider, model_id, model_revision, dimension, embedding_version, prefix_version, normalization_version, chunking_version))"
    )
    connection.execute(
        "INSERT INTO block_embeddings (block_id, content_hash, provider, model_id, model_revision, dimension, normalized, embedding_version, precision, prefix_version, normalization_version, chunking_version, vector_blob, status, error, indexed_at) SELECT block_id, content_hash, provider, model_id, model_revision, dimension, normalized, embedding_version, precision, prefix_version, normalization_version, chunking_version, vector_blob, status, error, indexed_at FROM new_vectors"
    )
    connection.execute("DROP TABLE new_vectors")
    connection.commit()
    connection.close()
    with Store(path) as migrated:
        columns = {
            row["name"] for row in migrated._conn.execute("PRAGMA table_info(block_embeddings)")
        }
        assert "encoding_version" in columns
        legacy_namespace = ModelNamespace(**{
            **_namespace().as_dict(),
            "encoding_version": "legacy-v0",
        })
        assert migrated.embedding_stats(legacy_namespace)["ready"] == 1
        assert len(migrated.vector_candidates(legacy_namespace, [1.0, 0.0])) == 1
