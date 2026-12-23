# -*- coding: utf-8 -*-
"""MCP 服务器工具的测试。

通过 FastMCP 的内存客户端直接调用工具，验证 9 个工具的契约。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from doclens.server import build_server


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
    """9 个工具都注册上了。"""
    from fastmcp import Client

    async with Client(server) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    expected = {
        "index_document",
        "list_documents",
        "reindex_document",
        "search",
        "read_document",
        "document_toc",
        "extract_tables",
        "extract_equations",
        "locate",
    }
    assert expected <= names


async def test_index_and_search(server, sample_pdf: Path) -> None:
    """索引后能检索到。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    hits = await _call(server, "search", {"query": "federated"})
    assert len(hits) >= 1


async def test_index_document_missing_file(server) -> None:
    """文件不存在时返回失败状态而不是抛异常。"""
    result = await _call(server, "index_document", {"path": "nope.pdf"})
    assert result["status"] == "failed"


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


async def test_reindex_document(server, sample_pdf: Path) -> None:
    """强制重新索引。"""
    await _call(server, "index_document", {"path": str(sample_pdf)})
    result = await _call(server, "reindex_document", {"path": str(sample_pdf)})
    assert result["status"] == "indexed"
