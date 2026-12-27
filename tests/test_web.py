# -*- coding: utf-8 -*-
"""Web 控制台路由测试。"""

from __future__ import annotations

from starlette.testclient import TestClient

from doclens.server import build_http_app


def test_web_console_is_served(tmp_path) -> None:
    """根路径返回 DocLens 控制台。"""
    app = build_http_app(tmp_path / "index.db", allowed_roots=[tmp_path])
    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert "DocLens" in response.text
    assert 'id="composer"' in response.text
    assert 'id="inspector"' in response.text
    assert "image/png" in response.text
    assert "上传 PDF 或图片" in response.text
    assert "检索模式" in response.text
    assert "不调用 LLM 生成回答" in response.text


def test_web_assets_are_served(tmp_path) -> None:
    """前端静态资源随包提供并可访问。"""
    app = build_http_app(tmp_path / "index.db", allowed_roots=[tmp_path])
    with TestClient(app) as client:
        script = client.get("/ui/app.js")
        styles = client.get("/ui/styles.css")
        missing = client.get("/ui/missing.js")

    assert script.status_code == 200
    assert "evidence_bundle" in script.text
    assert "source_kind" in script.text
    assert "image-evidence-highlight" in script.text
    assert "deleteDocument" in script.text
    assert styles.status_code == 200
    assert ".app-shell" in styles.text
    assert missing.status_code == 404
