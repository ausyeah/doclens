# -*- coding: utf-8 -*-
"""REST 层测试。

用 Starlette 的 TestClient 直接打接口，不需要真的起服务。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from doclens.server import build_http_app


@pytest.fixture()
def client(tmp_path: Path):
    """构造一个指向临时库的测试客户端。"""
    app = build_http_app(tmp_path / "index.db")
    with TestClient(app) as c:
        yield c


def test_health(client) -> None:
    """探活接口返回 ok。"""
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["document_count"] == 0


def test_index_then_search(client, sample_pdf: Path) -> None:
    """通过 REST 摄入并检索。"""
    r = client.post("/index", json={"path": str(sample_pdf)})
    assert r.status_code == 200
    assert r.json()["status"] == "indexed"

    r2 = client.post("/search", json={"query": "federated"})
    assert r2.status_code == 200
    body = r2.json()
    assert body["count"] >= 1
    assert body["results"][0]["page"] == 1


def test_index_missing_path(client) -> None:
    """缺少 path 参数返回 400。"""
    r = client.post("/index", json={})
    assert r.status_code == 400
    assert "path" in r.json()["error"]


def test_index_bad_file(client, tmp_path: Path) -> None:
    """坏文件返回 400 而不是 500。"""
    bad = tmp_path / "bad.pdf"
    bad.write_text("not a pdf", encoding="utf-8")
    r = client.post("/index", json={"path": str(bad)})
    assert r.status_code == 400


def test_search_missing_query(client) -> None:
    """缺少 query 返回 400。"""
    r = client.post("/search", json={})
    assert r.status_code == 400


def test_documents(client, sample_pdf: Path) -> None:
    """列出文档。"""
    client.post("/index", json={"path": str(sample_pdf)})
    r = client.get("/documents")
    assert r.status_code == 200
    assert len(r.json()["documents"]) == 1


def test_read_document(client, sample_pdf: Path) -> None:
    """读取文档正文。"""
    client.post("/index", json={"path": str(sample_pdf)})
    doc_id = client.get("/documents").json()["documents"][0]["doc_id"]

    r = client.post("/read", json={"doc_id": doc_id})
    assert r.status_code == 200
    assert "Federated learning" in r.json()["text"]


def test_read_missing_document(client) -> None:
    """读不存在的文档返回 404。"""
    r = client.post("/read", json={"doc_id": "nope"})
    assert r.status_code == 404


def test_locate(client, sample_pdf: Path) -> None:
    """定位原文。"""
    client.post("/index", json={"path": str(sample_pdf)})
    doc_id = client.get("/documents").json()["documents"][0]["doc_id"]

    r = client.post("/locate", json={"doc_id": doc_id, "snippet": "Class imbalance"})
    assert r.status_code == 200
    assert r.json()["count"] == 1


def test_locate_missing_args(client) -> None:
    """缺少参数返回 400。"""
    r = client.post("/locate", json={"doc_id": "x"})
    assert r.status_code == 400


def test_mcp_endpoint_is_mounted(client) -> None:
    """MCP 端点与 REST 在同一个服务上共存。"""
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1.0"},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert r.status_code == 200
    assert "doclens" in r.text
