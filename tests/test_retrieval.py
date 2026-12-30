from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from doclens.citations import CitationVerifier
from doclens.embedding import EmbeddingConfig, EmbeddingError, EmbeddingResult
from doclens.models import Block, ParsedDocument
from doclens.retrieval import RetrievalError, RetrievalRuntime, _fuse, retrieve
from doclens.store import Store
from doclens.vectors import ModelNamespace, VectorWrite


def _document(
    doc_id: str,
    texts: list[str],
    *,
    kinds: list[str] | None = None,
    pages: list[int] | None = None,
) -> ParsedDocument:
    markdown = "\n\n".join(texts)
    blocks = []
    offset = 0
    for index, text in enumerate(texts):
        blocks.append(Block(
            text=text,
            page=pages[index] if pages else index + 1,
            char_start=offset,
            char_end=offset + len(text),
            heading_path=[doc_id],
            kind=kinds[index] if kinds else "text",
        ))
        offset += len(text) + 2
    return ParsedDocument(
        doc_id=doc_id,
        title=doc_id,
        markdown=markdown,
        blocks=blocks,
        headings=[],
        page_count=max(pages or [len(texts)]),
        meta={"source_kind": "image"} if doc_id == "image" else {},
    )


def _namespace(**overrides: object) -> ModelNamespace:
    values = {
        "provider": "local",
        "model_id": "test/model",
        "model_revision": "r1",
        "dimension": 2,
        "normalized": True,
        "embedding_version": "v1",
        "precision": "fp32",
        "prefix_version": "raw-v1",
        "normalization_version": "l2-v1",
        "chunking_version": "test-v1",
        "encoding_version": "test-encoding-v1",
    }
    values.update(overrides)
    return ModelNamespace(**values)


def _config(**overrides: object) -> EmbeddingConfig:
    values = {
        "provider": "local",
        "model": "test/model",
        "dimension": 2,
        "chunking_version": "test-v1",
        "encoding_version": "test-encoding-v1",
    }
    values.update(overrides)
    return EmbeddingConfig(**values)


class _Provider:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.query_calls: list[str] = []
        self.document_calls: list[list[str]] = []
        self.closed = False

    def _result(self, texts: list[str], input_kind: str) -> EmbeddingResult:
        if self.fail:
            raise EmbeddingError("test_failure", "synthetic provider failure")
        vectors = []
        for text in texts:
            if "second" in text:
                vectors.append([0.0, 1.0])
            elif "negative" in text:
                vectors.append([-1.0, 0.0])
            else:
                vectors.append([1.0, 0.0])
        return EmbeddingResult(
            vectors=vectors,
            provider="local",
            model_id="test/model",
            model_revision="r1",
            dimension=2,
            normalized=True,
            precision="fp32",
            prefix_version="raw-v1",
            normalization_version="l2-v1",
            chunking_version="test-v1",
            encoding_version="test-encoding-v1",
            input_kind=input_kind,
        )

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        self.document_calls.append(texts)
        return self._result(texts, "document")

    def embed_query(self, text: str) -> EmbeddingResult:
        self.query_calls.append(text)
        return self._result([text], "query")

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def indexed(store: Store) -> tuple[Store, list[int]]:
    store.save(_document("alpha", [
        "shared alpha first", "shared alpha second", "unrelated negative",
    ]))
    store.save(_document("beta", [
        "shared beta first", "shared beta second", "unrelated other",
    ]))
    store.save(_document(
        "image", ["shared image first"],
        kinds=["image"], pages=[1],
    ))
    block_ids = [
        row["block_id"]
        for row in store._conn.execute("SELECT block_id FROM blocks ORDER BY block_id")
    ]
    namespace = _namespace()
    for index, block_id in enumerate(block_ids):
        block = store._conn.execute("SELECT text FROM blocks WHERE block_id=?", (block_id,)).fetchone()
        vector = [1.0, 0.0]
        if index in {1, 4, 6}:
            vector = [0.0, 1.0]
        elif index in {2, 5}:
            vector = [-1.0, 0.0]
        store.put_embeddings(namespace, [VectorWrite(
            block_id=block_id,
            content_hash=hashlib.sha256(block["text"].encode()).hexdigest(),
            vector=vector,
        )])
    store.set_embedding_namespace(namespace)
    return store, block_ids


def test_fts_default_keeps_existing_structure_and_order(indexed) -> None:
    store, _ = indexed
    expected = store.search("shared", limit=4)
    actual = retrieve(store, "shared", provider=None, namespace=None, limit=4)
    assert actual == expected
    assert [hit["block_id"] for hit in actual] == [hit["block_id"] for hit in expected]
    assert set(actual[0]) == {
        "block_id", "doc_id", "title", "page", "char_start", "char_end",
        "heading_path", "kind", "text", "bbox", "confidence", "source_kind", "score",
        "locator",
    }


def test_shadow_preserves_fts_order_and_can_return_diagnostics(indexed) -> None:
    store, _ = indexed
    expected = store.search("shared", limit=4)
    plain = retrieve(
        store, "shared", provider=_Provider(), namespace=_namespace(), mode="shadow",
        limit=4,
    )
    response = retrieve(
        store, "shared", provider=_Provider(), namespace=_namespace(), mode="shadow",
        limit=4, diagnostics=True,
    )
    assert plain == expected
    assert response["results"] == expected
    assert response["fts"] == expected
    assert response["dense"] != expected
    assert response["fallback"] is False
    assert response["namespace"] == _namespace().as_dict()


def test_hybrid_uses_rrf_and_keeps_dense_only_candidates(indexed) -> None:
    store, block_ids = indexed
    response = retrieve(
        store, "shared", provider=_Provider(), namespace=_namespace(), mode="hybrid",
        limit=8, candidate_limit=100, diagnostics=True,
    )
    fts = store.search("shared", limit=100)
    dense = store.vector_candidates(_namespace(), [1.0, 0.0], limit=100)
    expected = _fuse(fts, dense, 60)[:8]
    assert response["results"] == expected
    assert response["hybrid"] == expected
    assert any(hit["block_id"] == block_ids[2] for hit in response["results"])
    assert response["results"][0]["score"] > response["results"][-1]["score"]


def test_rrf_tie_break_is_deterministic() -> None:
    fts = [{"block_id": 2, "score": 4.0}, {"block_id": 1, "score": 3.0}]
    dense = [{"block_id": 1, "score": 0.9}, {"block_id": 2, "score": 0.8}]
    assert [hit["block_id"] for hit in _fuse(fts, dense, 60)] == [1, 2]


def test_doc_and_kind_filters_apply_to_both_rankers(indexed) -> None:
    store, _ = indexed
    for mode in ("fts", "shadow", "hybrid", "dense"):
        response = retrieve(
            store, "shared", provider=_Provider(), namespace=_namespace(), mode=mode,
            doc_id="alpha", kind="text", limit=10, diagnostics=mode in {"shadow", "hybrid"},
        )
        hits = response["results"] if isinstance(response, dict) else response
        assert hits
        assert all(hit["doc_id"] == "alpha" and hit["kind"] == "text" for hit in hits)


@pytest.mark.parametrize("field,value", [
    ("provider", "openai_compatible"),
    ("model_id", "test/other"),
    ("model_revision", "r2"),
    ("dimension", 3),
    ("normalized", False),
    ("precision", "fp16"),
    ("prefix_version", "e5-v1"),
    ("normalization_version", "l2-v2"),
    ("chunking_version", "char-window-v2"),
    ("encoding_version", "transformers-mean-1024"),
])
def test_hybrid_refuses_mixed_namespaces_and_falls_back(indexed, field, value) -> None:
    store, _ = indexed
    provider = _Provider()
    response = retrieve(
        store, "shared", provider=provider, namespace=_namespace(**{field: value}),
        mode="hybrid", diagnostics=True,
    )
    assert response["fallback"] is True
    assert response["error_code"] in {"namespace_mismatch", "dimension_mismatch"}
    assert response["results"] == store.search("shared")
    assert response["dense"] == []


def test_namespace_rejects_actual_provider_metadata_drift(indexed) -> None:
    store, _ = indexed

    class ChangedProvider(_Provider):
        def _result(self, texts: list[str], input_kind: str) -> EmbeddingResult:
            result = super()._result(texts, input_kind)
            result.encoding_version = "changed-encoding"
            return result

    response = retrieve(
        store, "shared", provider=ChangedProvider(), namespace=_namespace(),
        mode="shadow", diagnostics=True,
    )
    assert response["fallback"] is True
    assert response["results"] == store.search("shared")


@pytest.mark.parametrize("mode", ["shadow", "hybrid"])
@pytest.mark.parametrize("provider_kind", ["disabled", "failed"])
def test_runtime_falls_back_with_consistent_diagnostic_shape(indexed, mode, provider_kind) -> None:
    store, _ = indexed
    provider = _Provider(fail=True) if provider_kind == "failed" else None
    runtime = RetrievalRuntime(store, _config())
    if provider_kind == "failed":
        runtime.provider = provider
    response = runtime.search("shared", mode=mode, diagnostics=True)
    assert response["results"] == store.search("shared")
    assert response["fts"] == response["results"]
    assert response["fallback"] is True
    assert response["dense"] == []
    assert response["error"]
    runtime.close()


def test_dense_disabled_and_failed_modes_raise(indexed) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, EmbeddingConfig())
    with pytest.raises(RetrievalError, match="disabled"):
        runtime.search("shared", mode="dense")
    runtime.close()
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider(fail=True)
    with pytest.raises(RetrievalError, match="synthetic provider failure"):
        runtime.search("shared", mode="dense")
    runtime.close()


def test_runtime_discovers_namespace_with_one_query_and_closes_provider(indexed) -> None:
    store, _ = indexed
    store._conn.execute("DELETE FROM embedding_state WHERE key='namespace'")
    store._conn.commit()
    provider = _Provider()
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = provider
    assert runtime.namespace is None
    assert runtime.search("shared", mode="dense")
    assert provider.query_calls == ["shared"]
    assert runtime.namespace == _namespace()
    runtime.close()
    assert provider.closed is True


def test_runtime_uses_saved_namespace_without_model_round_trip(indexed) -> None:
    store, _ = indexed
    provider = _Provider()
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = provider
    assert runtime.search("shared", mode="shadow", diagnostics=True)["namespace"] == _namespace().as_dict()
    assert provider.query_calls == ["shared"]
    runtime.close()


def test_provider_query_encoding_is_required(indexed) -> None:
    store, _ = indexed

    class DocumentQueryProvider(_Provider):
        def _result(self, texts: list[str], input_kind: str) -> EmbeddingResult:
            result = super()._result(texts, "document")
            result.input_kind = "document"
            return result

    response = retrieve(
        store, "shared", provider=DocumentQueryProvider(), namespace=_namespace(),
        mode="hybrid", diagnostics=True,
    )
    assert response["fallback"] is True
    assert response["error_code"] == "query_encoding_mismatch"


@pytest.mark.parametrize("mode", ["fts", "dense", "shadow", "hybrid"])
def test_evidence_preserves_citation_metadata_and_verification(indexed, mode) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider()
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["alpha"], top_k=2,
        retrieval_runtime=runtime, mode=mode,
    )
    assert result["count"] == 2
    for item in result["evidence"]:
        assert item["citation_id"].startswith("cit_")
        assert item["doc_id"] == "alpha"
        assert item["verification"]["status"] == "warning"
        assert item["verification"]["checks"]["offset_exact"] is True
        assert item["verification"]["checks"]["block_offset_valid"] is True
        assert item["heading_path"] == ["alpha"]
        assert store.get_document("alpha")["markdown"][item["char_start"]:item["char_end"]] == item["text"]
    if mode != "fts":
        assert result["retrieval"]["mode"] == mode
        assert result["retrieval"]["fallback"] is False
    runtime.close()


def test_dense_evidence_is_globally_ranked_across_documents(indexed) -> None:
    store, block_ids = indexed
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider()
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["beta", "alpha"], top_k=3,
        retrieval_runtime=runtime, mode="dense",
    )
    assert [item["block_id"] if "block_id" in item else item["text"] for item in result["evidence"]]
    scores = [item["score"] for item in result["evidence"]]
    assert scores == sorted(scores, reverse=True)
    assert all(item["verification"]["status"] == "warning" for item in result["evidence"])
    assert block_ids[0] != block_ids[3]
    runtime.close()


def test_hybrid_evidence_fuses_across_documents_not_per_document_ranks(indexed) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider()
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["alpha", "beta"], top_k=4,
        retrieval_runtime=runtime, mode="hybrid",
    )
    assert result["count"] == 4
    assert {item["doc_id"] for item in result["evidence"]} == {"alpha", "beta"}
    scores = [item["score"] for item in result["evidence"]]
    assert scores == sorted(scores, reverse=True)
    assert all(item["verification"]["status"] == "warning" for item in result["evidence"])
    runtime.close()


def test_shadow_evidence_keeps_fts_ranking_after_global_merge(indexed) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider()
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["alpha", "beta"], top_k=4,
        retrieval_runtime=runtime, mode="shadow",
    )
    expected = store.search("shared", limit=4)
    assert [item["text"] for item in result["evidence"]] == [hit["text"] for hit in expected]
    runtime.close()


def test_shadow_evidence_preserves_structured_citations(indexed) -> None:
    store, _ = indexed
    with Store(store.path) as scoped:
        scoped._conn.execute("UPDATE blocks SET kind='table' WHERE doc_id='alpha'")
        scoped._conn.commit()
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider()
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["alpha", "beta"], top_k=3,
        retrieval_runtime=runtime, mode="shadow",
    )
    alpha = [item for item in result["evidence"] if item["doc_id"] == "alpha"]
    assert alpha
    for item in alpha:
        assert item["kind"] == "table"
        assert item["verification"]["checks"]["quote_found"] is True
        assert item["verification"]["checks"]["page_text_match"] is None
    runtime.close()


def test_non_fts_evidence_empty_scope_keeps_retrieval_metadata(indexed) -> None:
    store, _ = indexed
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=[], mode="hybrid",
    )
    assert result["count"] == 0
    assert result["evidence"] == []
    assert result["retrieval"] == {
        "mode": "hybrid", "fallback": False, "diagnostics": [],
    }


def test_shadow_evidence_fallback_still_verifies_citations(indexed) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, _config())
    runtime.provider = _Provider(fail=True)
    result = CitationVerifier(store).evidence_bundle(
        "shared", doc_ids=["alpha", "beta"], top_k=3,
        retrieval_runtime=runtime, mode="shadow",
    )
    assert result["count"] == 3
    assert result["retrieval"]["fallback"] is True
    assert all(item["verification"]["status"] == "warning" for item in result["evidence"])
    runtime.close()


@pytest.mark.parametrize("kwargs", [
    {"mode": "unknown"},
    {"limit": 0},
    {"limit": True},
    {"doc_id": " "},
    {"kind": "image"},
    {"candidate_limit": 1, "limit": 2},
    {"rrf_k": -1},
    {"diagnostics": True},
])
def test_retrieval_arguments_are_validated(indexed, kwargs) -> None:
    store, _ = indexed
    options = {"provider": None, "namespace": None}
    options.update(kwargs)
    with pytest.raises(RetrievalError):
        retrieve(store, "shared", **options)


def test_namespace_revision_prefix_matching_is_configuration_only(indexed) -> None:
    store, _ = indexed
    config = _config(revision="614241f")
    from doclens.embedding_jobs import configured_namespace

    full = _namespace(model_revision="614241f622f53c4eeff9890bdc4f31cfecc418b3")
    assert configured_namespace(config, full) == full
    assert configured_namespace(config, _namespace(model_revision="abcdef012345")) is None


def test_unindexed_embedding_version_never_reads_other_namespace(indexed) -> None:
    store, _ = indexed
    response = retrieve(
        store, "shared", provider=_Provider(), namespace=_namespace(embedding_version="v2"),
        mode="hybrid", diagnostics=True,
    )
    assert response["dense"] == []
    assert response["results"] == store.search("shared")
    assert response["fallback"] is False


def test_namespace_matches_after_config_model_path_change_is_rejected(indexed) -> None:
    store, _ = indexed
    runtime = RetrievalRuntime(store, _config())
    assert runtime.status()["ready"] is True
    runtime.config = replace(runtime.config, precision="fp16")
    runtime._refresh_namespace()
    assert runtime.namespace is None
    runtime.close()
