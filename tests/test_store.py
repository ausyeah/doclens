# -*- coding: utf-8 -*-
"""存储层测试：增量判定、FTS 检索、引用定位。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from doclens.models import Block, Heading, ParsedDocument
from doclens.store import Store, build_match_query, tokenize


def _doc(doc_id: str = "d1", text: str = "hello world") -> ParsedDocument:
    """构造一个最小文档。"""
    return ParsedDocument(
        doc_id=doc_id,
        title="测试文档",
        markdown=text,
        headings=[Heading(level=1, text="第一节", page=1, char_start=0)],
        blocks=[
            Block(text=text, page=1, char_start=0, char_end=len(text), heading_path=["第一节"]),
            Block(
                text="联邦学习与知识蒸馏",
                page=2,
                char_start=len(text),
                char_end=len(text) + 9,
                heading_path=["第一节"],
                kind="text",
            ),
        ],
        page_count=2,
    )


# ----------------------------------------------------------------------
# 分词
# ----------------------------------------------------------------------
def test_tokenize_splits_english_words() -> None:
    """英文按单词切分。"""
    tokens = tokenize("Federated learning enables learning")
    assert "federated" in tokens
    assert "learning" in tokens


def test_tokenize_splits_chinese_into_bigrams() -> None:
    """中文按 2-gram 切分，同时保留整串。"""
    tokens = tokenize("知识蒸馏")
    assert "知识" in tokens
    assert "识蒸" in tokens
    assert "蒸馏" in tokens
    assert "知识蒸馏" in tokens


def test_build_match_query_quotes_terms() -> None:
    """MATCH 表达式用引号包住每个词，避免被当成 FTS5 语法。"""
    q = build_match_query("知识蒸馏")
    assert '"知识"' in q
    assert " OR " in q


def test_build_match_query_empty() -> None:
    """空查询返回空串。"""
    assert build_match_query("   ") == ""


# ----------------------------------------------------------------------
# 存取
# ----------------------------------------------------------------------
def test_save_and_list(store: Store) -> None:
    """保存后能列出来。"""
    store.save(_doc(), source="/tmp/a.pdf")
    docs = store.list_documents()
    assert len(docs) == 1
    assert docs[0]["doc_id"] == "d1"
    assert docs[0]["block_count"] == 2


def test_get_document_returns_markdown(store: Store) -> None:
    """能取回全文与元数据。"""
    store.save(_doc())
    got = store.get_document("d1")
    assert got is not None
    assert got["markdown"] == "hello world"
    assert isinstance(got["meta"], dict)


def test_get_document_missing(store: Store) -> None:
    """不存在的文档返回 None。"""
    assert store.get_document("nope") is None


def test_save_replaces_old_blocks(store: Store) -> None:
    """重复保存同一 doc_id 不会累积旧块。"""
    store.save(_doc())
    store.save(_doc())
    assert len(store.get_blocks("d1")) == 2
    assert len(store.list_documents()) == 1


# ----------------------------------------------------------------------
# 增量判定
# ----------------------------------------------------------------------
def test_fingerprint_is_stable(tmp_path: Path) -> None:
    """同样内容的指纹一致。"""
    f = tmp_path / "a.bin"
    f.write_bytes(b"hello")
    fp1 = Store.fingerprint(f)
    fp2 = Store.fingerprint(f)
    assert fp1 == fp2
    assert len(fp1["sha256"]) == 64


def test_is_unchanged_after_save(store: Store, tmp_path: Path) -> None:
    """保存后指纹判定为未变化。"""
    f = tmp_path / "a.pdf"
    f.write_bytes(b"hello")
    fp = Store.fingerprint(f)
    store.save(_doc(doc_id=fp["sha256"][:16]), fingerprint=fp)
    assert store.is_unchanged(fp["sha256"][:16], fp) is True


def test_is_unchanged_detects_change(store: Store, tmp_path: Path) -> None:
    """内容变了之后判定为已变化。"""
    f = tmp_path / "a.pdf"
    f.write_bytes(b"hello")
    fp = Store.fingerprint(f)
    store.save(_doc(doc_id=fp["sha256"][:16]), fingerprint=fp)
    f.write_bytes(b"different content")
    assert store.is_unchanged(fp["sha256"][:16], Store.fingerprint(f)) is False


# ----------------------------------------------------------------------
# 检索
# ----------------------------------------------------------------------
def test_search_english(store: Store) -> None:
    """英文全文检索能命中。"""
    store.save(_doc())
    hits = store.search("hello")
    assert len(hits) == 1
    assert hits[0]["doc_id"] == "d1"
    assert hits[0]["page"] == 1


def test_search_chinese(store: Store) -> None:
    """中文全文检索能命中——靠的是入库前的 2-gram 切词。"""
    store.save(_doc())
    hits = store.search("知识蒸馏")
    assert len(hits) >= 1
    assert "联邦学习" in hits[0]["text"]


def test_search_chinese_partial(store: Store) -> None:
    """中文部分关键词也能召回。"""
    store.save(_doc())
    assert len(store.search("联邦")) >= 1


def test_search_limit(store: Store) -> None:
    """limit 生效。"""
    store.save(_doc())
    assert len(store.search("hello", limit=1)) == 1


def test_search_filter_by_kind(store: Store) -> None:
    """按块类型过滤生效。"""
    store.save(_doc())
    assert len(store.search("联邦", kind="table")) == 0
    assert len(store.search("联邦", kind="text")) >= 1


def test_search_filter_by_doc(store: Store) -> None:
    """按文档过滤生效。"""
    store.save(_doc())
    store.save(_doc(doc_id="d2"))
    hits = store.search("hello", doc_id="d2")
    assert all(h["doc_id"] == "d2" for h in hits)


def test_search_empty_query(store: Store) -> None:
    """空查询返回空列表而不是报错。"""
    store.save(_doc())
    assert store.search("") == []
    assert store.search("   ") == []


def test_search_returns_citation_fields(store: Store) -> None:
    """命中结果带有引用定位所需的字段。"""
    store.save(_doc())
    hit = store.search("hello")[0]
    for field in ("page", "char_start", "char_end", "heading_path", "doc_id", "title"):
        assert field in hit


# ----------------------------------------------------------------------
# 引用定位
# ----------------------------------------------------------------------
def test_locate_finds_snippet(store: Store) -> None:
    """能定位到原文位置。"""
    store.save(_doc())
    hits = store.locate("d1", "联邦学习")
    assert len(hits) == 1
    assert hits[0]["page"] == 2
    assert hits[0]["offset_in_block"] == 0
    assert hits[0]["char_start"] == len("hello world")


def test_locate_missing_snippet(store: Store) -> None:
    """找不到时返回空列表。"""
    store.save(_doc())
    assert store.locate("d1", "这段话不存在") == []


def test_locate_empty_snippet(store: Store) -> None:
    """空片段返回空列表。"""
    store.save(_doc())
    assert store.locate("d1", "  ") == []


def test_delete_document_removes_blocks_and_fts(store: Store) -> None:
    """删除文档会同时清理块、标题和检索索引。"""
    store.save(_doc())
    assert store.delete_document("d1") is True
    assert store.get_document("d1") is None
    assert store.get_blocks("d1") == []
    assert store.search("hello") == []
    assert store.delete_document("d1") is False


def test_superseded_document_is_not_searchable(store: Store) -> None:
    """被新版本替换的旧文档不再参与检索。"""
    store.save(_doc(doc_id="old"), source="/papers/a.pdf")
    store.save(_doc(doc_id="new"), source="/papers/a.pdf")

    assert len(store.list_documents()) == 1
    assert store.list_documents()[0]["doc_id"] == "new"
    assert store.search("hello", doc_id="old") == []
    assert store.locate("old", "hello") == []
    assert len(store.list_documents(include_inactive=True)) == 2


def test_migrates_legacy_documents_table(tmp_path: Path) -> None:
    """旧版数据库打开时会自动补上生命周期字段。"""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE documents (
            doc_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source TEXT,
            backend TEXT NOT NULL DEFAULT 'local',
            page_count INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT,
            size INTEGER NOT NULL DEFAULT 0,
            mtime REAL NOT NULL DEFAULT 0,
            markdown TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            indexed_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    conn.close()

    with Store(path) as migrated:
        columns = {
            row[1]
            for row in migrated._conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        assert "status" in columns
        assert "superseded_by" in columns
        migrated.save(_doc())
        assert migrated.list_documents()[0]["status"] == "active"



def test_image_bbox_and_confidence_roundtrip(store: Store, tmp_path: Path) -> None:
    """图片块的 bbox 与置信度应完整保存并在检索时返回。"""
    text = "Hello image evidence"
    source = tmp_path / "shot.png"
    source.write_bytes(b"fake-image")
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
        meta={"source_kind": "image", "page_sizes": {"1": [1000, 500]}},
    )
    store.save(doc, source=str(source), fingerprint=Store.fingerprint(source))

    block = store.get_blocks("image-doc")[0]
    assert block.bbox == [10.0, 20.0, 300.0, 60.0]
    assert block.confidence == 0.93
    hit = store.search("Hello")[0]
    assert hit["bbox"] == [10.0, 20.0, 300.0, 60.0]
    assert hit["confidence"] == 0.93
    assert hit["source_kind"] == "image"
    assert store.list_documents()[0]["source_kind"] == "image"
