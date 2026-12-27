# -*- coding: utf-8 -*-
"""引用自检与证据包测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from doclens.citations import CitationVerifier, _page_text_support
from doclens.models import Block, ParsedDocument
from doclens.pipeline import IngestPipeline
from doclens.store import Store


@pytest.fixture()
def indexed(store: Store, sample_pdf: Path) -> dict:
    """摄入样例 PDF，返回文档 ID。"""
    result = IngestPipeline(store).ingest_file(sample_pdf)
    return result


def test_verify_citation_verified(indexed: dict, store: Store) -> None:
    """正确引用应通过偏移、页码、章节和原 PDF 页面文本检查。"""
    doc_id = indexed["doc_id"]
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."
    hit = store.locate(doc_id, quote, limit=1)[0]

    result = CitationVerifier(store).verify(
        doc_id,
        quote,
        page=hit["page"],
        heading_path=hit["heading_path"],
        char_start=hit["char_start"],
        char_end=hit["char_end"],
    )

    assert result["status"] == "verified"
    assert result["checks"]["offset_exact"] is True
    assert result["checks"]["page_text_match"] is True
    assert result["checks"]["version_current"] is True
    assert result["citation_id"].startswith("cit_")


def test_verify_citation_rejects_wrong_page(indexed: dict, store: Store) -> None:
    """错误页码不能被判为已验证。"""
    result = CitationVerifier(store).verify(
        indexed["doc_id"],
        "Class imbalance is a well known problem in fault diagnosis datasets.",
        page=2,
    )

    assert result["status"] == "unverifiable"
    assert result["checks"]["page_matches_index"] is False


def test_verify_citation_rejects_wrong_offset(indexed: dict, store: Store) -> None:
    """错误字符偏移不能被判为已验证。"""
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."
    hit = store.locate(indexed["doc_id"], quote, limit=1)[0]
    result = CitationVerifier(store).verify(
        indexed["doc_id"],
        quote,
        page=hit["page"],
        char_start=hit["char_start"] + 1,
        char_end=hit["char_end"] + 1,
    )

    assert result["status"] == "unverifiable"
    assert result["checks"]["offset_exact"] is False


def test_verify_citation_rejects_wrong_heading(indexed: dict, store: Store) -> None:
    """错误章节路径不能被判为已验证。"""
    result = CitationVerifier(store).verify(
        indexed["doc_id"],
        "Class imbalance is a well known problem in fault diagnosis datasets.",
        page=1,
        heading_path=["Not a real heading"],
    )

    assert result["status"] == "unverifiable"
    assert result["checks"]["heading_valid"] is False


def test_verify_citation_missing_document(store: Store) -> None:
    """不存在的文档返回 unverifiable，而不是伪造位置。"""
    result = CitationVerifier(store).verify("missing", "some quote")

    assert result["status"] == "unverifiable"
    assert result["checks"]["document_exists"] is False
    assert "document_not_found" in result["warnings"]


def test_verify_citation_marks_ambiguous_quote(store: Store) -> None:
    """同一片段出现在多个页面时返回 warning。"""
    markdown = "same\n\nsame\n"
    doc = ParsedDocument(
        doc_id="duplicate",
        title="Duplicate",
        markdown=markdown,
        blocks=[
            Block(text="same", page=1, char_start=0, char_end=4),
            Block(text="same", page=2, char_start=6, char_end=10),
        ],
        page_count=2,
        backend="local",
    )
    store.save(doc, fingerprint={"sha256": "duplicate", "size": 10})

    result = CitationVerifier(store).verify("duplicate", "same")

    assert result["status"] == "warning"
    assert result["matched_pages"] == [1, 2]
    assert "multiple_occurrences" in result["warnings"]
    assert "multiple_pages" in result["warnings"]


def test_verify_citation_precise_locator_resolves_ambiguity(store: Store) -> None:
    """提供精确页码和偏移后，不应再因其他位置的重复片段降级。"""
    markdown = "same\n\nsame\n"
    doc = ParsedDocument(
        doc_id="duplicate",
        title="Duplicate",
        markdown=markdown,
        blocks=[
            Block(text="same", page=1, char_start=0, char_end=4),
            Block(text="same", page=2, char_start=6, char_end=10),
        ],
        page_count=2,
        backend="local",
    )
    store.save(doc, fingerprint={"sha256": "duplicate", "size": 10})

    result = CitationVerifier(store).verify(
        "duplicate",
        "same",
        page=1,
        char_start=0,
        char_end=4,
    )

    assert result["status"] == "warning"  # 源 PDF 不可用，但不是因为重复片段
    assert result["checks"]["occurrence_unique"] is True
    assert result["checks"]["page_unique"] is True
    assert "multiple_occurrences" not in result["warnings"]
    assert "multiple_pages" not in result["warnings"]


def test_verify_citation_rejects_changed_source(store: Store, sample_pdf: Path) -> None:
    """源 PDF 内容变化后，旧引用必须失效，即使大小和 mtime 被恢复。"""
    import shutil

    source = sample_pdf.parent / "changed.pdf"
    shutil.copyfile(sample_pdf, source)
    ingested = IngestPipeline(store).ingest_file(source)
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."
    verifier = CitationVerifier(store)
    assert verifier.verify(ingested["doc_id"], quote, page=1)["status"] == "verified"

    stat = source.stat()
    data = bytearray(source.read_bytes())
    data[-1] = data[-1] ^ 0xFF
    source.write_bytes(data)
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    result = verifier.verify(ingested["doc_id"], quote, page=1)

    assert result["status"] == "unverifiable"
    assert "source_changed_since_index" in result["warnings"]


def test_verify_citation_marks_superseded_version(store: Store, sample_pdf: Path) -> None:
    """旧版本文档退出 active 后，旧引用应失效。"""
    fingerprint = Store.fingerprint(sample_pdf)
    quote = "Class imbalance is a well known problem."
    for doc_id in ("old-version", "new-version"):
        doc = ParsedDocument(
            doc_id=doc_id,
            title=doc_id,
            markdown=quote + "\n",
            blocks=[
                Block(
                    text=quote,
                    page=1,
                    char_start=0,
                    char_end=len(quote),
                )
            ],
            page_count=1,
            backend="local",
        )
        store.save(
            doc,
            source=str(sample_pdf.resolve()),
            fingerprint=fingerprint,
        )

    result = CitationVerifier(store).verify(
        "old-version", "Class imbalance is a well known problem.", page=1
    )

    assert result["status"] == "unverifiable"
    assert result["checks"]["version_current"] is False
    assert "document_inactive" in result["warnings"]


def test_evidence_bundle_returns_verified_citations(indexed: dict, store: Store) -> None:
    """证据包一次返回原文、上下文、引用 ID 和自检结果。"""
    result = CitationVerifier(store).evidence_bundle(
        "class imbalance", doc_ids=[indexed["doc_id"]], top_k=3, context_chars=40
    )

    assert result["count"] >= 1
    assert result["summary"]["verified"] >= 1
    item = result["evidence"][0]
    assert item["citation_id"].startswith("cit_")
    assert item["page"] == 1
    assert item["context_before"] or item["context_after"]
    assert item["verification"]["status"] == "verified"
    assert item["provenance"]["backend"] == "local"


def test_evidence_bundle_handles_unknown_page(store: Store) -> None:
    """页码未知的块应返回不可验证证据，而不是让整次检索失败。"""
    markdown = "unknown page evidence"
    doc = ParsedDocument(
        doc_id="unknown-page",
        title="Unknown page",
        markdown=markdown,
        blocks=[Block(text=markdown, page=0, char_start=0, char_end=len(markdown))],
        page_count=1,
        backend="mineru_api",
    )
    store.save(doc, fingerprint={"sha256": "unknown-page", "size": len(markdown)})

    result = CitationVerifier(store).evidence_bundle(
        "unknown", doc_ids=[doc.doc_id], top_k=1
    )

    assert result["count"] == 1
    item = result["evidence"][0]
    assert item["page"] == 0
    assert item["verification"]["status"] == "unverifiable"
    assert "page_unknown" in item["verification"]["warnings"]


def test_evidence_bundle_hashes_source_once_per_document(
    indexed: dict, store: Store, monkeypatch
) -> None:
    """单次证据包调用中，每个文档只计算一次源 PDF 哈希。"""
    verifier = CitationVerifier(store)
    original = verifier._source_info
    calls: list[str] = []

    def counted(doc):
        calls.append(doc["doc_id"])
        return original(doc)

    monkeypatch.setattr(verifier, "_source_info", counted)
    result = verifier.evidence_bundle(
        "class imbalance", doc_ids=[indexed["doc_id"]], top_k=3
    )

    assert result["count"] >= 1
    assert calls == [indexed["doc_id"]]


def test_evidence_bundle_validates_limits(store: Store) -> None:
    """证据包拒绝非法数量，避免无界检索。"""
    verifier = CitationVerifier(store)
    with pytest.raises(ValueError):
        verifier.evidence_bundle("x", top_k=0)
    with pytest.raises(ValueError):
        verifier.evidence_bundle("x", context_chars=-1)
    with pytest.raises(ValueError):
        verifier.evidence_bundle("x", doc_ids=[str(index) for index in range(21)])


def test_evidence_bundle_dedupes_doc_ids(indexed: dict, store: Store) -> None:
    """重复文档 ID 不应产生重复证据，空列表返回空结果。"""
    verifier = CitationVerifier(store)
    result = verifier.evidence_bundle(
        "class imbalance", doc_ids=[indexed["doc_id"], indexed["doc_id"]], top_k=5
    )
    citation_ids = [item["citation_id"] for item in result["evidence"]]

    assert len(citation_ids) == len(set(citation_ids))
    assert verifier.evidence_bundle("class imbalance", doc_ids=[])["count"] == 0


def test_citation_id_is_stable(indexed: dict, store: Store) -> None:
    """相同文档版本和字符区间生成相同 citation_id。"""
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."
    hit = store.locate(indexed["doc_id"], quote, limit=1)[0]
    verifier = CitationVerifier(store)
    first = verifier.verify(
        indexed["doc_id"],
        quote,
        page=hit["page"],
        char_start=hit["char_start"],
        char_end=hit["char_end"],
    )
    second = verifier.verify(
        indexed["doc_id"],
        quote,
        page=hit["page"],
        char_start=hit["char_start"],
        char_end=hit["char_end"],
    )

    assert first["citation_id"] == second["citation_id"]


def test_page_text_support_tolerates_pdf_extraction_noise() -> None:
    """连字符和脚注噪声不应把正确页面判成错误页面。"""
    short_passed, _ = _page_text_support(
        "Multiplicative attention.",
        "Multi-\nplicative attention.",
    )
    assert short_passed is True

    passed, coverage = _page_text_support(
        "Dot-product attention is a multiplicative attention mechanism for sequences.",
        "Dot-product (multi-\nplicative) attention is 1 a multiplicative attention mechanism for sequences.",
    )
    assert passed is True
    assert coverage >= 0.9

    wrong_page, _ = _page_text_support(
        "Class imbalance is a well known problem.",
        "Scaled dot-product attention uses queries keys and values.",
    )
    assert wrong_page is False


def test_page_text_support_tolerates_interleaved_columns() -> None:
    """双栏页面原始文本交错时，只要引用词序保持即可通过。"""
    passed, coverage = _page_text_support(
        "alpha beta gamma delta epsilon zeta eta theta iota kappa",
        "alpha beta other gamma delta other epsilon zeta eta theta other iota kappa",
    )
    assert passed is True
    assert coverage == 1.0


def test_page_text_support_rejects_reversed_words() -> None:
    """相同词袋但顺序完全颠倒，不能作为页面文本命中。"""
    passed, _ = _page_text_support(
        "alpha beta gamma delta epsilon zeta eta theta iota kappa",
        "kappa iota theta eta zeta epsilon delta gamma beta alpha",
    )
    assert passed is False



def test_image_citation_uses_bbox_and_source_hash(store: Store, tmp_path: Path) -> None:
    """图片引用通过源哈希、字符偏移和 bbox 校验，不依赖 PDF 页面文本。"""
    source = tmp_path / "shot.png"
    source.write_bytes(b"fake-image")
    text = "Hello image evidence"
    doc = ParsedDocument(
        doc_id="image-doc",
        title="截图",
        markdown=text,
        blocks=[
            Block(
                text=text,
                page=1,
                char_start=0,
                char_end=len(text),
                bbox=[10.0, 20.0, 300.0, 60.0],
                confidence=0.93,
            )
        ],
        page_count=1,
        meta={
            "source_kind": "image",
            "page_sizes": {"1": [1000, 500]},
            "ocr": {"engine": "rapidocr_onnxruntime", "classification": "text_image"},
        },
    )
    store.save(doc, source=str(source), fingerprint=Store.fingerprint(source))

    verifier = CitationVerifier(store)
    receipt = verifier.verify(
        doc.doc_id,
        text,
        page=1,
        char_start=0,
        char_end=len(text),
    )

    assert receipt["status"] == "verified"
    assert receipt["checks"]["bbox_valid"] is True
    assert receipt["checks"]["page_text_match"] is None
    assert receipt["provenance"]["source_kind"] == "image"
    assert receipt["bbox"] == [10.0, 20.0, 300.0, 60.0]

    bundle = verifier.evidence_bundle("Hello", doc_ids=[doc.doc_id], top_k=1)
    assert bundle["evidence"][0]["source_kind"] == "image"
    assert bundle["evidence"][0]["bbox"] == [10.0, 20.0, 300.0, 60.0]


def test_image_citation_warns_on_low_ocr_confidence(store: Store, tmp_path: Path) -> None:
    """低置信度 OCR 引用应保留 warning，而不是伪装成完全可靠。"""
    source = tmp_path / "blurry.png"
    source.write_bytes(b"fake-image")
    text = "blurry text"
    doc = ParsedDocument(
        doc_id="blurry-doc",
        title="模糊截图",
        markdown=text,
        blocks=[
            Block(
                text=text,
                page=1,
                char_start=0,
                char_end=len(text),
                bbox=[10.0, 20.0, 300.0, 60.0],
                confidence=0.42,
            )
        ],
        page_count=1,
        meta={
            "source_kind": "image",
            "page_sizes": {"1": [1000, 500]},
            "ocr": {"engine": "rapidocr_onnxruntime", "classification": "uncertain"},
        },
    )
    store.save(doc, source=str(source), fingerprint=Store.fingerprint(source))

    receipt = CitationVerifier(store).verify(
        doc.doc_id,
        text,
        page=1,
        char_start=0,
        char_end=len(text),
    )

    assert receipt["status"] == "warning"
    assert "ocr_low_confidence" in receipt["warnings"]
    assert "ocr_classification_uncertain" in receipt["warnings"]


def test_image_citation_requires_ocr_provenance(store: Store, tmp_path: Path) -> None:
    """图片引用缺少 OCR 引擎记录时必须判为不可验证。"""
    source = tmp_path / "no-engine.png"
    source.write_bytes(b"fake-image")
    text = "image without engine metadata"
    doc = ParsedDocument(
        doc_id="no-engine-doc",
        title="缺少来源信息",
        markdown=text,
        blocks=[
            Block(
                text=text,
                page=1,
                char_start=0,
                char_end=len(text),
                bbox=[10.0, 20.0, 300.0, 60.0],
                confidence=0.93,
            )
        ],
        page_count=1,
        meta={
            "source_kind": "image",
            "page_sizes": {"1": [1000, 500]},
            "ocr": {"classification": "text_image"},
        },
    )
    store.save(doc, source=str(source), fingerprint=Store.fingerprint(source))

    receipt = CitationVerifier(store).verify(
        doc.doc_id,
        text,
        page=1,
        char_start=0,
        char_end=len(text),
    )

    assert receipt["status"] == "unverifiable"
    assert receipt["checks"]["ocr_engine_recorded"] is False
    assert "ocr_engine_missing" in receipt["warnings"]
