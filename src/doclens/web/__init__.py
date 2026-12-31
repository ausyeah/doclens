# -*- coding: utf-8 -*-
"""DocLens 本地 Web 控制台。"""

from __future__ import annotations

from importlib.resources import files

from starlette.responses import Response
from starlette.routing import Route

_ASSET_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "pdf-highlight.js": "text/javascript; charset=utf-8",
    "pdf-viewer.js": "text/javascript; charset=utf-8",
    "pdf.mjs": "text/javascript; charset=utf-8",
    "pdf.worker.mjs": "text/javascript; charset=utf-8",
    "styles.css": "text/css; charset=utf-8",
    "favicon.svg": "image/svg+xml",
    "LICENSE.pdfjs": "text/plain; charset=utf-8",
}


def _read_asset(name: str) -> str:
    """从包资源中读取前端静态文件。"""
    return files(__package__).joinpath(name).read_text(encoding="utf-8")


def build_web_routes() -> list[Route]:
    """构造 Web 控制台路由，不影响现有 ``/mcp`` 与 REST 接口。"""

    async def index(_request) -> Response:
        return Response(
            _read_asset("index.html"),
            media_type=_ASSET_TYPES["index.html"],
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    async def asset(request) -> Response:
        name = request.path_params["asset_name"]
        media_type = _ASSET_TYPES.get(name)
        if media_type is None:
            return Response("Not found", status_code=404)
        return Response(
            _read_asset(name),
            media_type=media_type,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    return [
        Route("/", index, methods=["GET"]),
        Route("/ui/{asset_name}", asset, methods=["GET"]),
    ]
