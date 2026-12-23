# -*- coding: utf-8 -*-
"""REST 辅助层。

MCP 之外再提供一组普通 HTTP 接口，原因是实际接入方经常不是 MCP 客户端：

- Dify 的 MCP 插件要求 Streamable HTTP，但调试时用 curl 更方便；
- 一些 Agent 框架只支持普通 REST 工具调用；
- ``/health`` 用于探活与容器编排。

这些接口与 MCP 工具共用同一套 ``Store`` 与 ``IngestPipeline``，
不会出现"MCP 能检索、REST 检索不到"的两套逻辑。
"""

from __future__ import annotations

import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .pipeline import IngestPipeline
from .store import Store


def build_rest_routes(store: Store, pipeline: IngestPipeline) -> list[Route]:
    """构造 REST 路由列表。

    Args:
        store: 存储层。
        pipeline: 摄取管线。

    Returns:
        Starlette 路由列表，可直接挂到任意 ASGI 应用上。
    """
    started = time.time()

    async def health(_request: Request) -> JSONResponse:
        """探活接口。"""
        docs = store.list_documents()
        return JSONResponse(
            {
                "status": "ok",
                "uptime_seconds": round(time.time() - started, 3),
                "document_count": len(docs),
                "version": "0.1.0",
            }
        )

    async def documents(_request: Request) -> JSONResponse:
        """列出已索引文档。"""
        return JSONResponse({"documents": store.list_documents()})

    async def search(request: Request) -> JSONResponse:
        """全文检索。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        query = str(payload.get("query") or "")
        if not query:
            return JSONResponse({"error": "缺少 query 参数"}, status_code=400)

        hits = store.search(
            query,
            doc_id=payload.get("doc_id"),
            limit=int(payload.get("limit") or 10),
            kind=payload.get("kind"),
        )
        return JSONResponse({"query": query, "count": len(hits), "results": hits})

    async def index(request: Request) -> JSONResponse:
        """摄入文档。"""
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)

        path = str(payload.get("path") or "")
        if not path:
            return JSONResponse({"error": "缺少 path 参数"}, status_code=400)

        force = bool(payload.get("force"))
        title = payload.get("title")
        try:
            result = pipeline.ingest_file(path, force=force, title=title)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    async def locate(request: Request) -> JSONResponse:
        """定位一段原文。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        doc_id = str(payload.get("doc_id") or "")
        snippet = str(payload.get("snippet") or "")
        if not doc_id or not snippet:
            return JSONResponse({"error": "缺少 doc_id 或 snippet 参数"}, status_code=400)
        hits = store.locate(doc_id, snippet, limit=int(payload.get("limit") or 5))
        return JSONResponse({"count": len(hits), "results": hits})

    async def read(request: Request) -> JSONResponse:
        """读取文档正文。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        doc_id = str(payload.get("doc_id") or "")
        if not doc_id:
            return JSONResponse({"error": "缺少 doc_id 参数"}, status_code=400)

        doc = store.get_document(doc_id)
        if doc is None:
            return JSONResponse({"error": f"文档不存在: {doc_id}"}, status_code=404)

        max_chars = int(payload.get("max_chars") or 8000)
        blocks = store.get_blocks(doc_id)
        text = "\n\n".join(b.text for b in blocks)
        truncated = len(text) > max_chars
        return JSONResponse(
            {
                "doc_id": doc_id,
                "title": doc["title"],
                "page_count": doc["page_count"],
                "truncated": truncated,
                "text": text[:max_chars],
            }
        )

    return [
        Route("/health", health, methods=["GET"]),
        Route("/documents", documents, methods=["GET"]),
        Route("/search", search, methods=["POST"]),
        Route("/index", index, methods=["POST"]),
        Route("/locate", locate, methods=["POST"]),
        Route("/read", read, methods=["POST"]),
    ]
