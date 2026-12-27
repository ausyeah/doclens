# -*- coding: utf-8 -*-
"""摄取管线测试：增量跳过、强制重解析、目录摄入。"""

from __future__ import annotations

from pathlib import Path

from doclens.backends.base import BackendError
from doclens.pipeline import IngestPipeline, get_backend
from doclens.store import Store


def test_get_backend_local() -> None:
    """能取到本地后端。"""
    assert get_backend("local").name == "local"


def test_get_backend_unknown() -> None:
    """未知后端名报错。"""
    try:
        get_backend("nope")
        raise AssertionError("应该抛 BackendError")
    except BackendError:
        pass


def test_ingest_file(store: Store, sample_pdf: Path) -> None:
    """摄入文件后状态为 indexed。"""
    pipeline = IngestPipeline(store)
    result = pipeline.ingest_file(sample_pdf)

    assert result["status"] == "indexed"
    assert result["page_count"] == 2
    assert result["block_count"] > 0
    assert len(result["doc_id"]) == 16


def test_ingest_is_incremental(store: Store, sample_pdf: Path) -> None:
    """重复摄入同一文件会被跳过——这是增量的核心行为。"""
    pipeline = IngestPipeline(store)
    first = pipeline.ingest_file(sample_pdf)
    second = pipeline.ingest_file(sample_pdf)

    assert first["status"] == "indexed"
    assert second["status"] == "skipped"
    assert second["doc_id"] == first["doc_id"]
    assert second["elapsed"] == 0.0


def test_backend_change_forces_reindex(store: Store, sample_pdf: Path) -> None:
    """内容没变但解析后端变化时，不能误判为可跳过。"""
    from doclens.backends.local_pdf import LocalPdfBackend

    class OtherBackend:
        name = "other"

        def parse(self, source: str, *, title: str | None = None):
            document = LocalPdfBackend().parse(source, title=title)
            document.backend = self.name
            return document

    IngestPipeline(store, LocalPdfBackend()).ingest_file(sample_pdf)
    result = IngestPipeline(store, OtherBackend()).ingest_file(sample_pdf)

    assert result["status"] == "indexed"
    assert result["backend"] == "other"


def test_force_reindex(store: Store, sample_pdf: Path) -> None:
    """force=True 时强制重新解析。"""
    pipeline = IngestPipeline(store)
    pipeline.ingest_file(sample_pdf)
    forced = pipeline.ingest_file(sample_pdf, force=True)

    assert forced["status"] == "indexed"
    assert forced["elapsed"] > 0


def test_ingest_changed_file_reindexes(store: Store, sample_pdf: Path) -> None:
    """文件内容变了之后会重新解析。"""
    pipeline = IngestPipeline(store)
    pipeline.ingest_file(sample_pdf)

    # 改文件内容，制造新的 doc_id
    sample_pdf.write_bytes(sample_pdf.read_bytes() + b"\n% modified\n")
    result = pipeline.ingest_file(sample_pdf)

    assert result["status"] == "indexed"
    active = store.list_documents()
    all_docs = store.list_documents(include_inactive=True)
    assert len(active) == 1
    assert len(all_docs) == 2
    old = next(doc for doc in all_docs if doc["doc_id"] != result["doc_id"])
    assert old["status"] == "superseded"
    assert old["superseded_by"] == result["doc_id"]


def test_ingest_missing_file(store: Store, tmp_path: Path) -> None:
    """文件不存在时抛 BackendError。"""
    pipeline = IngestPipeline(store)
    try:
        pipeline.ingest_file(tmp_path / "nope.pdf")
        raise AssertionError("应该抛 BackendError")
    except BackendError as exc:
        assert exc.stage == "open"


def test_ingest_dir(store: Store, sample_pdf: Path, tmp_path: Path) -> None:
    """能摄入整个目录。"""
    import shutil

    folder = tmp_path / "papers"
    folder.mkdir()
    shutil.copy(sample_pdf, folder / "a.pdf")

    pipeline = IngestPipeline(store)
    results = pipeline.ingest_dir(folder)

    assert len(results) == 1
    assert results[0]["status"] == "indexed"


def test_ingest_dir_reports_failures(store: Store, tmp_path: Path) -> None:
    """目录里的坏文件被标记为 failed 而不是让整批崩掉。"""
    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "broken.pdf").write_text("not a pdf", encoding="utf-8")

    pipeline = IngestPipeline(store)
    results = pipeline.ingest_dir(folder)

    assert len(results) == 1
    assert results[0]["status"] == "failed"
    assert results[0]["reason"]


def test_ingest_not_a_dir(store: Store, sample_pdf: Path) -> None:
    """目标不是目录时报错。"""
    pipeline = IngestPipeline(store)
    try:
        pipeline.ingest_dir(sample_pdf)
        raise AssertionError("应该抛 BackendError")
    except BackendError as exc:
        assert exc.stage == "scan"


def test_ingested_document_is_searchable(store: Store, sample_pdf: Path) -> None:
    """摄入后立刻可以检索到内容。"""
    pipeline = IngestPipeline(store)
    pipeline.ingest_file(sample_pdf)

    hits = store.search("federated")
    assert len(hits) >= 1
    assert hits[0]["page"] == 1



def test_ingest_image_auto_skips_non_text(store: Store, tmp_path: Path, monkeypatch) -> None:
    """非文字图片自动跳过，不创建文档。"""
    from doclens.backends.local_image import LocalImageBackend

    source = tmp_path / "photo.png"
    source.write_bytes(b"fake-image")
    monkeypatch.setattr(
        LocalImageBackend,
        "inspect",
        lambda self, path, title=None: {
            "source_kind": "image",
            "title": title or "photo",
            "width": 1000,
            "height": 500,
            "classification": {
                "classification": "non_text",
                "should_index": False,
                "reason": "未检测到足够文字，已自动跳过",
            },
            "blocks": [],
            "preprocessing": [],
        },
    )

    result = IngestPipeline(store).ingest_file(source)

    assert result["status"] == "skipped"
    assert result["classification"] == "non_text"
    assert store.list_documents() == []
