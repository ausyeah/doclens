from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from doclens.embedding import EmbeddingConfig, EmbeddingResult
from doclens.retrieval_evaluation import (
    load_fixture,
    ranking_metrics,
    run_retrieval_evaluation,
)
from doclens.store import Store
from scripts.build_retrieval_fixture import build_documents, seed_database


FIXTURE = Path(__file__).parent / "fixtures" / "retrieval_queries.json"


def test_ranking_metrics_have_known_values() -> None:
    metrics = ranking_metrics([11, 22, 33], {22, 44}, 2)
    assert metrics["recall"] == 0.5
    assert metrics["mrr"] == 0.5
    assert metrics["ndcg"] == pytest.approx((1 / math.log2(3)) / (1 + 1 / math.log2(3)))
    assert ranking_metrics([11, 22], set(), 2) == {"recall": 0.0, "mrr": 0.0, "ndcg": 0.0}
    metrics = ranking_metrics([11, 22, 33], {11, 33}, 3)
    assert metrics["recall"] == 1.0
    assert metrics["mrr"] == 1.0
    assert metrics["ndcg"] == pytest.approx(
        (1.0 + 1.0 / math.log2(4)) / (1.0 + 1.0 / math.log2(3))
    )


@pytest.mark.parametrize("payload", [
    {},
    {"queries": []},
    {"queries": [{"query": "x", "relevant": []}]},
    {"queries": [{"query": "x", "relevant": [{"doc_id": "d", "ordinal": True}]}]},
])
def test_fixture_validation_rejects_malformed_queries(tmp_path, payload) -> None:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        load_fixture(path)


def test_frozen_fixture_is_valid() -> None:
    queries = load_fixture(FIXTURE)
    assert len(queries) == 4
    assert all(query["relevant"] for query in queries)


def test_disabled_dense_errors_and_shadow_fallback_are_reported(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "index.db"
    seed_database(db_path)
    monkeypatch.setattr("doclens.retrieval_evaluation.config_from_env", lambda: EmbeddingConfig())
    report = run_retrieval_evaluation(db_path, FIXTURE, k=2)
    assert report["query_count"] == 4
    assert report["summary"]["fts"]["error_count"] == 0
    assert report["summary"]["dense"]["error_count"] == 4
    assert report["summary"]["shadow"]["error_count"] == 4
    assert report["summary"]["hybrid"]["error_count"] == 4
    assert all(error["error"] == "fts_fallback" for error in report["errors"] if error["mode"] == "shadow")
    for summary in report["summary"].values():
        assert summary["queries"] == 4
        assert summary["p50_ms"] >= 0
        assert summary["p95_ms"] >= summary["p50_ms"]
        assert 0 <= summary["recall_at_k"] <= 1
        assert 0 <= summary["mrr_at_k"] <= 1
        assert 0 <= summary["ndcg_at_k"] <= 1


def test_fixture_documents_have_exact_offsets(tmp_path) -> None:
    db_path = tmp_path / "index.db"
    documents = build_documents()
    seed_database(db_path)
    with Store(db_path) as store:
        for document in documents:
            saved = store.get_document(document.doc_id)
            assert saved["markdown"] == document.markdown
            for block in document.blocks:
                assert saved["markdown"][block.char_start:block.char_end] == block.text
                row = store._conn.execute(
                    "SELECT block_id FROM blocks WHERE doc_id=? AND ordinal=?",
                    (document.doc_id, document.blocks.index(block)),
                ).fetchone()
                assert row is not None


def test_frozen_fixture_all_modes_execute_with_synthetic_provider(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "index.db"
    seed_database(db_path)
    config = EmbeddingConfig(
        provider="local",
        model="synthetic/test",
        dimension=2,
        chunking_version="synthetic-chunking-v1",
        encoding_version="synthetic-encoding-v1",
    )

    class Provider:
        def _result(self, texts: list[str], input_kind: str) -> EmbeddingResult:
            vectors = []
            for text in texts:
                if "SQLite" in text or "transactions" in text:
                    vectors.append([0.0, 1.0])
                else:
                    vectors.append([1.0, 0.0])
            return EmbeddingResult(
                vectors=vectors,
                provider="local",
                model_id="synthetic/test",
                model_revision="r1",
                dimension=2,
                precision="fp32",
                prefix_version="raw-v1",
                chunking_version=config.chunking_version,
                encoding_version=config.encoding_version,
                input_kind=input_kind,
            )

        def embed_documents(self, texts: list[str]) -> EmbeddingResult:
            return self._result(texts, "document")

        def embed_query(self, text: str) -> EmbeddingResult:
            return self._result([text], "query")

        def close(self) -> None:
            return None

    from doclens.embedding_jobs import run_backfill

    with Store(db_path) as store:
        result = run_backfill(store, Provider(), config)
    assert result["status"] == "completed"
    monkeypatch.setattr("doclens.retrieval_evaluation.config_from_env", lambda: config)
    monkeypatch.setattr("doclens.embedding.build_embedding_provider", lambda config: Provider())
    report = run_retrieval_evaluation(db_path, FIXTURE, k=2)
    assert report["errors"] == []
    assert set(report["summary"]) == {"fts", "dense", "shadow", "hybrid"}
    for mode in ("fts", "shadow"):
        rows = report["summary"][mode]["details"]
        assert all(not row["error"] for row in rows)
    for summary in report["summary"].values():
        assert summary["p50_ms"] is not None
        assert summary["p95_ms"] is not None
    assert "not a quality estimate" in report["notes"][0]
