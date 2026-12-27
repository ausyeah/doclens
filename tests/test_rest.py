# -*- coding: utf-8 -*-
"""REST 层测试。

用 Starlette 的 TestClient 直接打接口，不需要真的起服务。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from doclens.server import build_http_app


@pytest.fixture()
def client(tmp_path: Path):
    """构造一个指向临时库的测试客户端。"""
    app = build_http_app(
        tmp_path / "index.db",
        allowed_roots=[tmp_path],
        upload_dir=tmp_path / "uploads",
    )
    with TestClient(app) as c:
        yield c


def _wait_job(client: TestClient, response, *, timeout: float = 10.0) -> dict:
    """等待后台摄入任务结束并返回最终任务记录。"""
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{job_id}").json()
        if job["status"] in {"completed", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"任务超时: {job_id}")


def _index(client: TestClient, path: Path) -> dict:
    """提交路径摄入并等待完成。"""
    return _wait_job(client, client.post("/index", json={"path": str(path)}))


def test_health(client) -> None:
    """探活接口返回 ok。"""
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["document_count"] == 0


def test_index_then_search(client, sample_pdf: Path) -> None:
    """通过 REST 异步摄入并检索。"""
    job = _index(client, sample_pdf)
    assert job["status"] == "completed"
    assert job["result"]["status"] == "indexed"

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


def test_index_rejects_string_boolean(client, sample_pdf: Path) -> None:
    """REST 不能把字符串 "false" 当成 True。"""
    response = client.post(
        "/index",
        json={"path": str(sample_pdf), "force": "false"},
    )
    assert response.status_code == 400
    assert "force" in response.json()["error"]


def test_index_rejects_path_outside_allowed_roots(client, sample_pdf: Path, tmp_path: Path) -> None:
    """允许目录之外的路径不能被索引。"""
    outside = tmp_path.parent / f"{tmp_path.name}_outside.pdf"
    outside.write_bytes(sample_pdf.read_bytes())
    r = client.post("/index", json={"path": str(outside)})
    assert r.status_code == 400
    assert "允许" in r.json()["error"]


def test_index_bad_file(client, tmp_path: Path) -> None:
    """坏文件返回 400 而不是 500。"""
    bad = tmp_path / "bad.pdf"
    bad.write_text("not a pdf", encoding="utf-8")
    r = client.post("/index", json={"path": str(bad)})
    assert r.status_code == 400


def test_page_limit_is_enforced(tmp_path: Path, sample_pdf: Path) -> None:
    """超过页数上限的 PDF 在进入任务队列前被拒绝。"""
    app = build_http_app(
        tmp_path / "index.db",
        allowed_roots=[tmp_path],
        upload_dir=tmp_path / "uploads",
        max_pages=1,
    )
    with TestClient(app) as limited:
        response = limited.post("/index", json={"path": str(sample_pdf)})
    assert response.status_code == 400
    assert "页数" in response.json()["error"]


def test_upload_pdf(client, sample_pdf: Path) -> None:
    """multipart 上传 PDF 后进入后台摄入队列。"""
    with sample_pdf.open("rb") as handle:
        response = client.post(
            "/upload",
            files={"file": ("renamed.pdf", handle, "application/pdf")},
            data={"title": "Uploaded"},
        )
    job = _wait_job(client, response)
    assert job["status"] == "completed"
    assert job["result"]["title"] == "Uploaded"
    assert client.get("/documents").json()["documents"][0]["title"] == "Uploaded"


def test_upload_rejects_non_pdf(client) -> None:
    """非 PDF 上传返回 400。"""
    response = client.post(
        "/upload",
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 400


def test_search_rejects_non_string_filters(client) -> None:
    """非字符串筛选条件应返回 400，而不是触发 SQLite 500。"""
    for payload in (
        {"query": "federated", "doc_id": {"bad": "value"}},
        {"query": "federated", "kind": ["text"]},
    ):
        response = client.post("/search", json=payload)
        assert response.status_code == 400


def test_index_rejects_non_string_title(client, sample_pdf: Path) -> None:
    """标题必须是字符串或 null。"""
    response = client.post(
        "/index", json={"path": str(sample_pdf), "title": {"bad": "value"}}
    )
    assert response.status_code == 400


def test_search_missing_query(client) -> None:
    """缺少 query 返回 400。"""
    r = client.post("/search", json={})
    assert r.status_code == 400


def test_search_rejects_invalid_limit(client) -> None:
    """非法 limit 返回 400，不会触发无限制查询。"""
    for limit in (-1, 0, True, 1.9, "1", 1.0, ""):
        r = client.post("/search", json={"query": "x", "limit": limit})
        assert r.status_code == 400


def test_documents(client, sample_pdf: Path) -> None:
    """列出文档。"""
    _index(client, sample_pdf)
    r = client.get("/documents")
    assert r.status_code == 200
    assert len(r.json()["documents"]) == 1


def test_delete_document(client, sample_pdf: Path) -> None:
    """删除文档后列表和检索都不再返回它。"""
    job = _index(client, sample_pdf)
    doc_id = job["result"]["doc_id"]

    response = client.delete(f"/documents/{doc_id}")

    assert response.status_code == 200
    assert response.json()["status"] == "deleted"
    assert client.get("/documents").json()["documents"] == []
    assert client.post("/search", json={"query": "federated"}).json()["count"] == 0


def test_read_document(client, sample_pdf: Path) -> None:
    """读取文档正文。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]

    r = client.post("/read", json={"doc_id": doc_id})
    assert r.status_code == 200
    assert "Federated learning" in r.json()["text"]


def test_read_page_range(client, sample_pdf: Path) -> None:
    """REST read 支持页码区间。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]
    r = client.post(
        "/read",
        json={"doc_id": doc_id, "start_page": 2, "end_page": 2, "max_chars": 2000},
    )
    assert r.status_code == 200
    assert "Distillation Loss" in r.json()["text"]
    assert "Federated learning enables" not in r.json()["text"]


def test_read_rejects_coerced_page_numbers(client, sample_pdf: Path) -> None:
    """REST read 拒绝布尔值和浮点数页码。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]
    for value in (True, 1.5, "1"):
        response = client.post(
            "/read",
            json={"doc_id": doc_id, "start_page": value},
        )
        assert response.status_code == 400


def test_read_missing_document(client) -> None:
    """读不存在的文档返回 404。"""
    r = client.post("/read", json={"doc_id": "nope"})
    assert r.status_code == 404


def test_locate(client, sample_pdf: Path) -> None:
    """定位原文。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]
    r = client.post("/locate", json={"doc_id": doc_id, "snippet": "Class imbalance"})
    assert r.status_code == 200
    assert r.json()["count"] == 1


def test_locate_missing_args(client) -> None:
    """缺少参数返回 400。"""
    r = client.post("/locate", json={"doc_id": "x"})
    assert r.status_code == 400


def test_verify_citation(client, sample_pdf: Path) -> None:
    """REST 引用自检返回 verified，错误页码返回 unverifiable。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."

    response = client.post(
        "/verify",
        json={"doc_id": doc_id, "quote": quote, "page": 1},
    )
    wrong_page = client.post(
        "/verify",
        json={"doc_id": doc_id, "quote": quote, "page": 2},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "verified"
    assert wrong_page.status_code == 200
    assert wrong_page.json()["status"] == "unverifiable"


def test_verify_citation_missing_args(client) -> None:
    """引用自检缺少参数时返回 400。"""
    response = client.post("/verify", json={"doc_id": "x"})
    assert response.status_code == 400


def test_evidence_bundle(client, sample_pdf: Path) -> None:
    """REST 证据包返回带自检状态的证据列表。"""
    doc_id = _index(client, sample_pdf)["result"]["doc_id"]

    response = client.post(
        "/evidence",
        json={
            "query": "class imbalance",
            "doc_ids": [doc_id],
            "top_k": 3,
            "context_chars": 40,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1
    assert payload["evidence"][0]["citation_id"].startswith("cit_")
    assert payload["evidence"][0]["verification"]["status"] == "verified"


def test_evidence_bundle_rejects_invalid_limit(client) -> None:
    """证据包拒绝非法 top_k。"""
    for value in (0, True, 1.5, "1", ""):
        response = client.post("/evidence", json={"query": "x", "top_k": value})
        assert response.status_code == 400


def test_job_not_found(client) -> None:
    """未知任务返回 404。"""
    assert client.get("/jobs/nope").status_code == 404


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


def test_http_app_releases_database_on_shutdown(tmp_path: Path) -> None:
    """HTTP 应用关闭后，MCP 与 REST 的 SQLite 连接都应释放。"""
    db_path = tmp_path / "index.db"
    app = build_http_app(db_path, allowed_roots=[tmp_path], upload_dir=tmp_path / "uploads")
    with TestClient(app):
        pass

    db_path.unlink(missing_ok=True)



def _patch_image_ocr(monkeypatch, items: list[dict]) -> None:
    from doclens.backends.local_image import LocalImageBackend

    monkeypatch.setattr("doclens.rest._validate_image", lambda path: (1000, 500))
    monkeypatch.setattr(
        LocalImageBackend,
        "_load_and_preprocess",
        lambda self, source: (object(), 1000, 500, 1.0, 1.0, ["clahe"]),
    )
    monkeypatch.setattr(LocalImageBackend, "_run_ocr", lambda self, image: items)


def test_upload_text_image_and_highlight_source(client, tmp_path: Path, monkeypatch) -> None:
    """文字图片上传后自动入库，并可读取原图用于 bbox 高亮。"""
    _patch_image_ocr(
        monkeypatch,
        [
            {
                "text": "Hello DocLens image",
                "bbox": [10.0, 20.0, 300.0, 60.0],
                "confidence": 0.97,
            },
            {
                "text": "第二行图片文字",
                "bbox": [10.0, 80.0, 260.0, 120.0],
                "confidence": 0.96,
            },
        ],
    )
    response = client.post(
        "/upload",
        files={"file": ("shot.png", b"fake-image", "image/png")},
        data={"title": "截图证据"},
    )
    job = _wait_job(client, response)

    assert job["status"] == "completed"
    assert job["result"]["status"] == "indexed"
    assert job["result"]["source_kind"] == "image"
    docs = client.get("/documents").json()["documents"]
    assert docs[0]["source_kind"] == "image"
    hit = client.post("/search", json={"query": "DocLens"}).json()["results"][0]
    assert hit["bbox"] == [10.0, 20.0, 300.0, 60.0]
    assert hit["confidence"] == 0.97

    source = client.get(f"/documents/{job['result']['doc_id']}/source")
    assert source.status_code == 200
    assert source.headers["content-type"].startswith("image/")


def test_upload_non_text_image_is_auto_skipped(client, monkeypatch) -> None:
    """非文字图片不会创建文档，也不需要用户确认。"""
    _patch_image_ocr(monkeypatch, [])
    response = client.post(
        "/upload",
        files={"file": ("photo.png", b"fake-image", "image/png")},
    )
    job = _wait_job(client, response)

    assert job["status"] == "completed"
    assert job["result"]["status"] == "skipped"
    assert job["result"]["classification"] == "non_text"
    assert client.get("/documents").json()["documents"] == []
    assert not Path(job["path"]).exists()
