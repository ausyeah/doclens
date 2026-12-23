# -*- coding: utf-8 -*-
"""DocLens 的 MCP 服务器。

对外暴露 9 个工具，分四组：

- **摄取**：`index_document` / `list_documents` / `reindex_document`
- **检索**：`search` / `read_document`
- **精读**：`document_toc` / `extract_tables` / `extract_equations`
- **引用**：`locate`

传输方式有两种：

- **stdio**：给 Claude Code / Cursor / Claude Desktop 用，客户端拉起子进程。
- **Streamable HTTP**：给 Dify 等只支持 HTTP transport 的客户端用，
  单端点 ``POST /mcp``，支持 ``Mcp-Session-Id`` 会话头。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from .backends.base import BackendError
from .pipeline import IngestPipeline
from .store import Store

# 默认数据库位置：用户目录下的 .doclens/index.db
DEFAULT_DB = Path.home() / ".doclens" / "index.db"

INSTRUCTIONS = """DocLens 把 PDF / 论文解析成结构化文本，提供带页码引用的检索与精读。

典型用法：
1. 先 `list_documents` 看已索引哪些文档；
2. 用 `search` 定位相关内容，命中结果自带 `page` 与 `char_start`；
3. 用 `read_document` 读取某一段原文，用 `locate` 把结论回溯到原文位置。

引用时建议带上 `page` 与 `heading_path`，让用户能自己核对。"""


def build_server(db_path: str | os.PathLike[str] | None = None) -> FastMCP:
    """构建 MCP 服务器实例。

    Args:
        db_path: SQLite 数据库路径，默认 ``~/.doclens/index.db``。

    Returns:
        配置好全部工具的 ``FastMCP`` 实例。
    """
    resolved = Path(db_path).expanduser() if db_path else DEFAULT_DB
    store = Store(resolved)
    pipeline = IngestPipeline(store)

    mcp = FastMCP(
        name="doclens",
        instructions=INSTRUCTIONS,
        version="0.1.0",
    )

    # ------------------------------------------------------------------
    # 摄取组
    # ------------------------------------------------------------------
    @mcp.tool
    def index_document(path: str, *, force: bool = False, title: str | None = None) -> dict[str, Any]:
        """索引一个 PDF 文档。

        同一个文件重复索引时，若内容未变化会自动跳过解析（增量）。

        Args:
            path: PDF 文件的本地路径。
            force: 为 true 时忽略增量判定，强制重新解析。
            title: 可选的标题覆盖值。

        Returns:
            含 doc_id、页数、块数、耗时的结果字典。
        """
        try:
            return pipeline.ingest_file(path, force=force, title=title)
        except BackendError as exc:
            return {"status": "failed", "reason": str(exc), "stage": exc.stage}

    @mcp.tool
    def list_documents() -> list[dict[str, Any]]:
        """列出已索引的全部文档。

        Returns:
            每个文档含 doc_id、标题、页数、块数、索引时间。
        """
        return store.list_documents()

    @mcp.tool
    def reindex_document(
        path: str, *, title: str | None = None, backend: str = "local"
    ) -> dict[str, Any]:
        """强制重新解析并索引一个 PDF。

        当解析后端或参数变更、需要刷新已有结果时使用。

        Args:
            path: PDF 文件的本地路径。
            title: 可选的标题覆盖值。
            backend: 解析后端，`local` 为本地离线解析，`mineru_api` 为 MinerU 云 API。

        Returns:
            含 doc_id、页数、块数、耗时的结果字典。
        """
        try:
            from .pipeline import get_backend

            pipe = IngestPipeline(store, get_backend(backend))
            return pipe.ingest_file(path, force=True, title=title)
        except BackendError as exc:
            return {"status": "failed", "reason": str(exc), "stage": exc.stage}

    # ------------------------------------------------------------------
    # 检索组
    # ------------------------------------------------------------------
    @mcp.tool
    def search(
        query: str,
        *,
        doc_id: str | None = None,
        limit: int = 8,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """全文检索已索引的文档。

        每条命中都带 `page`（页码）、`char_start`/`char_end`（字符区间）与
        `heading_path`（所属章节），可以直接回溯原文。

        Args:
            query: 查询关键词，中英文均可。
            doc_id: 限定在某个文档内检索，留空则检索全部。
            limit: 返回条数，默认 8。
            kind: 限定块类型，可选 `text` / `table` / `equation`。

        Returns:
            命中列表，按相关度从高到低排序。
        """
        return store.search(query, doc_id=doc_id, limit=limit, kind=kind)

    @mcp.tool
    def read_document(
        doc_id: str,
        *,
        start_page: int | None = None,
        end_page: int | None = None,
        max_chars: int = 8000,
    ) -> dict[str, Any]:
        """读取文档内容。

        可以按页码区间读取；不指定则从头读取，受 `max_chars` 截断。

        Args:
            doc_id: 文档标识。
            start_page: 起始页码（从 1 开始），留空表示不限。
            end_page: 结束页码（含），留空表示不限。
            max_chars: 最多返回多少字符，默认 8000。

        Returns:
            含标题、页数与正文内容的字典。
        """
        doc = store.get_document(doc_id)
        if doc is None:
            return {"error": f"文档不存在: {doc_id}"}

        blocks = store.get_blocks(doc_id)
        picked = [
            b
            for b in blocks
            if (start_page is None or b.page >= start_page)
            and (end_page is None or b.page <= end_page)
        ]
        text = "\n\n".join(b.text for b in picked)
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars]

        return {
            "doc_id": doc_id,
            "title": doc["title"],
            "page_count": doc["page_count"],
            "start_page": start_page,
            "end_page": end_page,
            "returned_chars": len(text),
            "truncated": truncated,
            "text": text,
        }

    # ------------------------------------------------------------------
    # 精读组
    # ------------------------------------------------------------------
    @mcp.tool
    def document_toc(doc_id: str) -> list[dict[str, Any]]:
        """获取文档的标题层级目录。

        Args:
            doc_id: 文档标识。

        Returns:
            每个标题含层级、文本、页码与字符偏移。
        """
        return [
            {
                "level": h.level,
                "text": h.text,
                "page": h.page,
                "char_start": h.char_start,
            }
            for h in store.get_headings(doc_id)
        ]

    @mcp.tool
    def extract_tables(doc_id: str, *, page: int | None = None) -> list[dict[str, Any]]:
        """抽取文档中的表格。

        Args:
            doc_id: 文档标识。
            page: 只取某一页的表格，留空表示全部。

        Returns:
            每个表格含所在页码与 Markdown 格式的表格文本。
        """
        out: list[dict[str, Any]] = []
        for b in store.get_blocks(doc_id):
            if b.kind != "table":
                continue
            if page is not None and b.page != page:
                continue
            out.append(
                {
                    "page": b.page,
                    "char_start": b.char_start,
                    "char_end": b.char_end,
                    "heading_path": list(b.heading_path),
                    "markdown": b.text,
                }
            )
        return out

    @mcp.tool
    def extract_equations(doc_id: str, *, page: int | None = None) -> list[dict[str, Any]]:
        """抽取文档中的公式。

        Args:
            doc_id: 文档标识。
            page: 只取某一页的公式，留空表示全部。

        Returns:
            每个公式含所在页码、原文与 LaTeX 形式。
        """
        out: list[dict[str, Any]] = []
        for b in store.get_blocks(doc_id):
            if b.kind != "equation":
                continue
            if page is not None and b.page != page:
                continue
            out.append(
                {
                    "page": b.page,
                    "char_start": b.char_start,
                    "char_end": b.char_end,
                    "heading_path": list(b.heading_path),
                    "latex": f"$$ {b.text} $$",
                    "text": b.text,
                }
            )
        return out

    # ------------------------------------------------------------------
    # 引用组
    # ------------------------------------------------------------------
    @mcp.tool
    def locate(doc_id: str, snippet: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """在文档中定位一段原文。

        给出从检索结果里摘出来的句子，这里返回它在原文中的精确位置，
        便于回答时标注页码出处。

        Args:
            doc_id: 文档标识。
            snippet: 要定位的原文片段。
            limit: 最多返回几处，默认 5。

        Returns:
            每处命中含页码、字符区间、所属章节与上下文片段。
        """
        return store.locate(doc_id, snippet, limit=limit)

    # 把 store 挂在 server 上，方便测试与高级用法取用
    mcp.doclens_store = store  # type: ignore[attr-defined]
    mcp.doclens_pipeline = pipeline  # type: ignore[attr-defined]
    return mcp


def build_http_app(db_path: str | os.PathLike[str] | None = None):
    """构造带 REST 路由的 ASGI 应用。

    FastMCP 自带的 ``http_app`` 只挂 MCP 端点。这里把 REST 路由
    一并挂上，使得同一个服务既能接 MCP 客户端，也能被普通 REST 调用方使用。

    Args:
        db_path: SQLite 数据库路径。

    Returns:
        带 lifespan 的 Starlette 应用。
    """
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from .rest import build_rest_routes

    resolved = Path(db_path).expanduser() if db_path else DEFAULT_DB
    store = Store(resolved)
    pipeline = IngestPipeline(store)

    mcp = build_server(resolved)
    mcp_app = mcp.http_app(path="/mcp", transport="http")

    routes = build_rest_routes(store, pipeline)
    routes.append(Mount("/", app=mcp_app))

    app = Starlette(routes=routes, lifespan=mcp_app.lifespan)
    app.state.doclens_store = store  # type: ignore[attr-defined]
    app.state.doclens_pipeline = pipeline  # type: ignore[attr-defined]
    return app


def main() -> None:  # pragma: no cover - 入口
    """命令行入口：按环境变量选择传输方式并启动。"""
    import argparse

    parser = argparse.ArgumentParser(description="DocLens MCP 服务器")
    parser.add_argument(
        "--db",
        default=os.environ.get("DOCLENS_DB", str(DEFAULT_DB)),
        help="SQLite 数据库路径",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default=os.environ.get("DOCLENS_TRANSPORT", "stdio"),
        help="传输方式",
    )
    parser.add_argument("--host", default=os.environ.get("DOCLENS_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DOCLENS_PORT", "8182")))
    parser.add_argument(
        "--path",
        default=os.environ.get("DOCLENS_MCP_PATH", "/mcp"),
        help="HTTP 模式下的 MCP 端点路径",
    )
    args = parser.parse_args()

    if args.transport == "stdio":
        server = build_server(args.db)
        server.run(transport="stdio")
    else:
        import uvicorn

        app = build_http_app(args.db)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()
