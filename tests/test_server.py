# -*- coding: utf-8 -*-
"""MCP 服务器工具的测试。

通过 FastMCP 的内存客户端直接调用工具，验证 18 个工具的契约。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from doclens.models import Block, ParsedDocument
from doclens.server import _format_equation_latex, build_server


@pytest.fixture()
def server(tmp_path: Path):
    """构建一个指向临时库的 MCP 服务器。"""
    s = build_server(tmp_path / "index.db")
    yield s
    store = getattr(s, "doclens_store", None)
    if store is not None:
        store.close()


async def _call(server, tool: str, args: dict) -> object:
    """通过内存客户端调用一个工具。"""
    from fastmcp import Client

    async with Client(server) as client:
        result = await client.call_tool(tool, args)
        return result.data


async def test_tools_are_registered(server) -> None:
    """18 个工具都注册上了。"""
    from fastmcp import Client

    async with Client(server) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    expected = {
        "index_document",
        "inspect_image",
        "list_documents",
        "reindex_document",
        "document_quality",
        "delete_document",
        "search",
        "read_document",
        "document_toc",
        "extract_tables",
        "extract_equations",
        "locate",
        "verify_citation",
        "evidence_bundle",
        "embedding_status",
        "embedding_backfill",
        "embedding_pause",
        "embedding_resume",
    }
    assert names == expected


async def test_embedding_tools_are_explicit_and_persistent(server) -> None:
    assert await _call(server, "embedding_status", {}) == {
        "status": "disabled",
        "provider": "none",
        "model": None,
        "namespace": None,
        "paused": False,
        "stats": {
            "total_blocks": 0,
        },
        "last_run": None,
    }
    assert await _call(server, "embedding_backfill", {}) == {
        "status": "disabled", "job_id": None,
    }
    assert await _call(server, "embedding_pause", {}) == {"status": "paused"}
    assert (await _call(server, "embedding_status", {}))["paused"] is True
    assert await _call(server, "embedding_resume", {}) == {"status": "resumed"}
    assert (await _call(server, "embedding_status", {}))["paused"] is False


async def test_index_and_search(server, sample_pdf: Path) -> None:
    """索引后能检索到。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    hits = await _call(server, "search", {"query": "federated"})
    assert len(hits) >= 1


async def test_index_document_missing_file(server) -> None:
    """文件不存在时返回失败状态而不是抛异常。"""
    result = await _call(server, "index_document", {"path": "nope.pdf"})
    assert result["status"] == "failed"


async def test_index_document_rejects_string_boolean(server, sample_pdf: Path) -> None:
    """MCP 不能把字符串 "false" 当成 True。"""
    with pytest.raises(Exception):
        await _call(
            server,
            "index_document",
            {"path": str(sample_pdf), "force": "false"},
        )


async def test_list_documents(server, sample_pdf: Path) -> None:
    """列出文档。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    assert len(docs) == 1
    assert docs[0]["page_count"] == 2


async def test_read_document(server, sample_pdf: Path) -> None:
    """读取文档正文。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    doc_id = docs[0]["doc_id"]

    result = await _call(server, "read_document", {"doc_id": doc_id})
    assert "Federated learning" in result["text"]


async def test_read_document_missing(server) -> None:
    """读不存在的文档返回错误信息。"""
    result = await _call(server, "read_document", {"doc_id": "nope"})
    assert "error" in result


async def test_document_toc(server, sample_pdf: Path) -> None:
    """取标题目录。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    toc = await _call(server, "document_toc", {"doc_id": docs[0]["doc_id"]})

    texts = [t["text"] for t in toc]
    assert "Introduction" in texts
    assert "Method" in texts


async def test_extract_tables(server, sample_pdf: Path) -> None:
    """抽表格。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    tables = await _call(server, "extract_tables", {"doc_id": docs[0]["doc_id"]})

    assert len(tables) == 1
    assert "0.812" in tables[0]["markdown"]


async def test_extract_equations(server, sample_pdf: Path) -> None:
    """抽公式。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    eqs = await _call(server, "extract_equations", {"doc_id": docs[0]["doc_id"]})

    assert len(eqs) == 2
    assert eqs[0]["latex"].startswith("$$")


async def test_locate(server, sample_pdf: Path) -> None:
    """定位原文。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    hits = await _call(
        server, "locate", {"doc_id": docs[0]["doc_id"], "snippet": "Class imbalance"}
    )
    assert len(hits) == 1
    assert hits[0]["page"] == 1


async def test_verify_citation(server, sample_pdf: Path) -> None:
    """MCP 引用自检返回 verified，错误页码返回 unverifiable。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    doc_id = docs[0]["doc_id"]
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."
    hits = await _call(server, "locate", {"doc_id": doc_id, "snippet": quote})

    result = await _call(
        server,
        "verify_citation",
        {
            "doc_id": doc_id,
            "quote": quote,
            "page": hits[0]["page"],
            "heading_path": hits[0]["heading_path"],
            "char_start": hits[0]["char_start"],
            "char_end": hits[0]["char_end"],
        },
    )
    wrong_page = await _call(
        server,
        "verify_citation",
        {"doc_id": doc_id, "quote": quote, "page": 2},
    )

    assert result["status"] == "verified"
    assert wrong_page["status"] == "unverifiable"


async def test_verify_citation_rejects_boolean_page(server) -> None:
    """MCP 参数校验不能把布尔值当作页码。"""
    with pytest.raises(Exception):
        await _call(
            server,
            "verify_citation",
            {"doc_id": "x", "quote": "quote", "page": True},
        )


async def test_evidence_bundle(server, sample_pdf: Path) -> None:
    """MCP 证据包返回引用 ID 和自检状态。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})

    result = await _call(
        server,
        "evidence_bundle",
        {"query": "class imbalance", "doc_ids": [docs[0]["doc_id"]], "top_k": 3},
    )

    assert result["count"] >= 1
    assert result["evidence"][0]["citation_id"].startswith("cit_")
    assert result["evidence"][0]["verification"]["status"] == "verified"


async def test_superseded_document_is_not_readable(server) -> None:
    """旧版文档不能通过精读工具继续作为当前内容返回。"""
    old_text = "old version content"
    new_text = "new version content"
    old = ParsedDocument(
        doc_id="old",
        title="Old",
        markdown=old_text,
        blocks=[Block(text=old_text, page=1, char_start=0, char_end=len(old_text))],
        page_count=1,
    )
    new = ParsedDocument(
        doc_id="new",
        title="New",
        markdown=new_text,
        blocks=[Block(text=new_text, page=1, char_start=0, char_end=len(new_text))],
        page_count=1,
    )
    store = server.doclens_store
    store.save(old, source="/same.pdf", fingerprint={"sha256": "old", "size": 1})
    store.save(new, source="/same.pdf", fingerprint={"sha256": "new", "size": 1})

    result = await _call(server, "read_document", {"doc_id": "old"})
    assert "error" in result
    assert await _call(server, "document_toc", {"doc_id": "old"}) == []
    assert await _call(server, "extract_tables", {"doc_id": "old"}) == []
    assert await _call(server, "extract_equations", {"doc_id": "old"}) == []


async def test_reindex_document(server, sample_pdf: Path) -> None:
    """强制重新索引。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    result = await _call(server, "reindex_document", {"path": str(sample_pdf)})
    assert result["status"] == "indexed"


def test_format_equation_latex_avoids_double_wrapping() -> None:
    """MinerU 已带 $$ 的公式不会被再次包裹。"""
    assert _format_equation_latex("$$ E = mc^2 $$") == "$$ E = mc^2 $$"
    assert _format_equation_latex("$E = mc^2$") == "$$ E = mc^2 $$"
    assert _format_equation_latex("E = mc^2") == "$$ E = mc^2 $$"


async def test_delete_document_tool(server, sample_pdf: Path) -> None:
    """MCP 删除工具会清理文档和检索结果。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    docs = await _call(server, "list_documents", {})
    doc_id = docs[0]["doc_id"]

    result = await _call(server, "delete_document", {"doc_id": doc_id})

    assert result["status"] == "deleted"
    assert await _call(server, "list_documents", {}) == []
    assert await _call(server, "search", {"query": "federated"}) == []



async def test_inspect_image_tool(server, tmp_path: Path, monkeypatch) -> None:
    """inspect_image 给非多模态模型提供自动 OCR 文本与 bbox。"""
    from doclens.backends.local_image import LocalImageBackend

    source = tmp_path / "shot.png"
    source.write_bytes(b"fake-image")
    monkeypatch.setattr(
        LocalImageBackend,
        "inspect",
        lambda self, path: {
            "source_kind": "image",
            "classification": {"classification": "text_image", "should_index": True},
            "blocks": [
                {
                    "text": "Hello image",
                    "bbox": [1.0, 2.0, 30.0, 40.0],
                    "confidence": 0.98,
                }
            ],
        },
    )

    result = await _call(server, "inspect_image", {"path": str(source)})

    assert result["classification"]["should_index"] is True
    assert result["blocks"][0]["text"] == "Hello image"
    assert result["blocks"][0]["bbox"] == [1.0, 2.0, 30.0, 40.0]
    assert await _call(server, "list_documents", {}) == []
