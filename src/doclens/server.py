# -*- coding: utf-8 -*-
"""DocLens 的 MCP 服务器。

对外暴露 18 个工具，分七组：

- **摄取**：`index_document` / `list_documents` / `reindex_document` / `document_quality` / `delete_document`
- **图片眼睛**：`inspect_image`
- **检索**：`search` / `read_document`
- **精读**：`document_toc` / `extract_tables` / `extract_equations`
- **引用**：`locate` / `verify_citation`
- **证据**：`evidence_bundle`
- **Embedding**：`embedding_status` / `embedding_backfill` / `embedding_pause` / `embedding_resume`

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
from pydantic import StrictBool, StrictInt

from . import __version__
from .backends.base import BackendError
from .citations import CitationVerifier
from .embedding import EmbeddingConfig, config_from_env
from .embedding_jobs import EmbeddingBackfillManager
from .pipeline import IngestPipeline
from .retrieval import RetrievalRuntime
from .store import Store

# 默认数据库位置：用户目录下的 .doclens/index.db
DEFAULT_DB = Path.home() / ".doclens" / "index.db"

INSTRUCTIONS = """DocLens 把 PDF / 文字图片解析成结构化文本，提供带页码或图片区域引用的检索与精读。

典型用法：
1. 先 `list_documents` 看已索引哪些文档；
2. 优先用 `evidence_bundle` 一次获取原文、页码、章节、上下文和引用自检结果；
3. 需要精确定位时用 `locate`，需要复核某条引用时用 `verify_citation`；
4. 用 `read_document` 读取某一段原文；
5. 想直接“看”一张本地文字图片时，用 `inspect_image` 获取自动 OCR 文本、bbox 和置信度；它不描述非文字画面。

引用时带上 `citation_id`、`page` 与 `heading_path`。`verify_citation` 只验证引用位置，
不证明结论被原文支持；遇到 `warning` 或 `unverifiable` 必须明确告诉用户。"""


def _format_equation_latex(text: str) -> str:
    """把块文本格式化为 LaTeX，避免重复包裹 ``$$``。

    本地后端的块文本不含公式定界符，而 MinerU 的块文本通常已经包含
    ``$$``。这里统一处理两种来源，保证 ``extract_equations`` 不会输出
    ``$$ $$ ... $$ $$``。

    Args:
        text: 公式块文本。

    Returns:
        带一层 ``$$`` 定界符的 LaTeX。
    """
    value = text.strip()
    if value.startswith("$$") and value.endswith("$$"):
        return value
    if value.startswith("$") and value.endswith("$"):
        value = value[1:-1].strip()
    return f"$$ {value} $$"


def build_server(
    db_path: str | os.PathLike[str] | None = None,
    *,
    embedding_config: EmbeddingConfig | None = None,
) -> FastMCP:
    """构建 MCP 服务器实例。

    Args:
        db_path: SQLite 数据库路径，默认 ``~/.doclens/index.db``。

    Returns:
        配置好全部工具的 ``FastMCP`` 实例。
    """
    resolved = Path(db_path).expanduser() if db_path else DEFAULT_DB
    store = Store(resolved)
    pipeline = IngestPipeline(store)
    verifier = CitationVerifier(store)
    config = embedding_config or config_from_env()
    retrieval = RetrievalRuntime(store, config)
    embeddings = EmbeddingBackfillManager(resolved, config, provider=retrieval.provider)

    mcp = FastMCP(
        name="doclens",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    # ------------------------------------------------------------------
    # 摄取组
    # ------------------------------------------------------------------
    @mcp.tool
    def index_document(
        path: str,
        *,
        force: StrictBool = False,
        title: str | None = None,
        ocr: str | None = None,
        ocr_min_useful_chars: StrictInt | None = None,
    ) -> dict[str, Any]:
        """索引一个 PDF 或文字图片。

        同一个文件重复索引时，若内容未变化会自动跳过解析（增量）。

        Args:
            path: PDF 或文字图片的本地路径。
            force: 为 true 时忽略增量判定，强制重新解析。
            title: 可选的标题覆盖值。
            ocr: PDF OCR 策略，`off` / `auto` / `all`；留空使用后端默认值。
            ocr_min_useful_chars: auto 模式的原生有用文本阈值。

        Returns:
            含 doc_id、页数、块数、耗时的结果字典。
        """
        try:
            return pipeline.ingest_file(
                path,
                force=force,
                title=title,
                ocr=ocr,
                ocr_min_useful_chars=ocr_min_useful_chars,
            )
        except (BackendError, ValueError) as exc:
            if isinstance(exc, BackendError):
                return exc.to_dict()
            return {
                "status": "failed",
                "reason": str(exc),
                "stage": getattr(exc, "stage", "parse"),
            }

    @mcp.tool
    def inspect_image(path: str) -> dict[str, Any]:
        """自动识别本地图片中的文字，不写入索引。

        适合没有原生多模态能力的模型：把文字图片作为“眼睛”，返回 OCR 文本、
        原图 bbox、置信度与自动内容分类。它是文字视觉，不描述非文字画面；
        非文字图片不会伪装成成功解析。

        Args:
            path: 本地图片路径，支持 PNG / JPG / WebP / BMP / TIFF。

        Returns:
            含分类、尺寸、文字块、预处理步骤和耗时的字典。
        """
        from .backends.local_image import LocalImageBackend

        try:
            return LocalImageBackend().inspect(path)
        except BackendError as exc:
            return exc.to_dict()

    @mcp.tool
    def list_documents(*, include_inactive: StrictBool = False) -> list[dict[str, Any]]:
        """列出已索引文档。

        Args:
            include_inactive: 是否包含已被新版本替换的历史文档。

        Returns:
            每个文档含 doc_id、标题、页数、块数、索引时间和状态。
        """
        return store.list_documents(include_inactive=include_inactive)

    @mcp.tool
    def reindex_document(
        path: str,
        *,
        title: str | None = None,
        backend: str = "local",
        ocr: str | None = None,
        ocr_min_useful_chars: StrictInt | None = None,
    ) -> dict[str, Any]:
        """强制重新解析并索引一个 PDF 或文字图片。

        当解析后端或参数变更、需要刷新已有结果时使用。

        Args:
            path: PDF 或文字图片的本地路径。
            title: 可选的标题覆盖值。
            backend: 解析后端，`local` 为本地离线解析，`mineru_api` 为 MinerU 云 API。
            ocr: PDF OCR 策略，`off` / `auto` / `all`。
            ocr_min_useful_chars: auto 模式的原生有用文本阈值。

        Returns:
            含 doc_id、页数、块数、耗时的结果字典。
        """
        try:
            from .pipeline import get_backend

            pipe = IngestPipeline(
                store,
                get_backend(
                    backend,
                    ocr=ocr,
                    ocr_min_useful_chars=ocr_min_useful_chars,
                ),
            )
            return pipe.ingest_file(
                path,
                force=True,
                title=title,
                ocr=ocr,
                ocr_min_useful_chars=ocr_min_useful_chars,
            )
        except (BackendError, ValueError) as exc:
            if isinstance(exc, BackendError):
                return exc.to_dict()
            return {
                "status": "failed",
                "reason": str(exc),
                "stage": getattr(exc, "stage", "parse"),
            }

    @mcp.tool
    def document_quality(doc_id: str) -> dict[str, Any]:
        """读取已持久化的摄取质量报告，不重新解析或 OCR 源文件。

        仅返回当前 active 文档；不存在、已删除或已被新版本替换的文档
        都返回 ``status="not_found"``。

        Args:
            doc_id: 文档标识。

        Returns:
            有界的逐文档摄取报告；旧索引可能只提供 legacy_summary。
        """
        report = store.get_quality_report(doc_id)
        if report is None:
            return {"status": "not_found", "doc_id": doc_id}
        document = store.get_document(doc_id)
        if document is None or document["status"] != "active":
            return {"status": "not_found", "doc_id": doc_id}
        return report

    @mcp.tool
    def delete_document(doc_id: str) -> dict[str, Any]:
        """删除文档及其块、标题和检索索引。

        Args:
            doc_id: 文档标识。

        Returns:
            删除状态；文档不存在时返回 ``status="not_found"``。
        """
        deleted = store.delete_document(doc_id)
        return {
            "doc_id": doc_id,
            "status": "deleted" if deleted else "not_found",
        }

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
        mode: str = "fts",
        diagnostics: StrictBool = False,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """全文检索已索引的文档。

        每条命中都带 `page`（页码）、`char_start`/`char_end`（字符区间）与
        `heading_path`（所属章节），可以直接回溯原文。

        Args:
            query: 查询关键词，中英文均可。
            doc_id: 限定在某个文档内检索，留空则检索全部。
            limit: 返回条数，默认 8。
            kind: 限定块类型，可选 `text` / `table` / `equation`。
            mode: 检索模式，可选 `fts` / `dense` / `shadow` / `hybrid`，默认 `fts`。
            diagnostics: shadow/hybrid 是否返回 dense/hybrid 诊断，默认 false。

        Returns:
            命中列表，按相关度从高到低排序。
        """
        try:
            return retrieval.search(
                query,
                doc_id=doc_id,
                limit=limit,
                kind=kind,
                mode=mode,
                diagnostics=diagnostics,
            )
        except ValueError as exc:
            return {"error": str(exc)}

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
        if doc is None or doc["status"] != "active":
            return {"error": f"文档不存在或已失效: {doc_id}"}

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
            "source_kind": doc.get("source_kind", "pdf"),
            "page_sizes": doc.get("meta", {}).get("page_sizes"),
            "blocks": [block.to_dict() for block in picked]
            if doc.get("source_kind") in {"pdf", "image"}
            else None,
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
        doc = store.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return []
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
        doc = store.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return []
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
                    "bbox": b.bbox,
                    "confidence": b.confidence,
                    "locator": b.locator,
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
        doc = store.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return []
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
                    "latex": _format_equation_latex(b.text),
                    "text": b.text,
                    "bbox": b.bbox,
                    "confidence": b.confidence,
                    "locator": b.locator,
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

    @mcp.tool
    def verify_citation(
        doc_id: str,
        quote: str,
        *,
        page: StrictInt | None = None,
        heading_path: list[str] | None = None,
        char_start: StrictInt | None = None,
        char_end: StrictInt | None = None,
    ) -> dict[str, Any]:
        """校验一条引用是否位于它声称的位置。

        检查字符偏移、块边界、页码、章节路径、文档版本，并在源 PDF 可用时
        核对页面文本。该工具不判断结论是否得到原文支持。

        Args:
            doc_id: 文档标识。
            quote: 被引用的原文。
            page: 声称的页码，从 1 开始；留空表示由文档内容推断。
            heading_path: 声称的章节路径；留空表示不做章节校验。
            char_start: 声称的起始字符偏移；与 char_end 同时提供。
            char_end: 声称的结束字符偏移；与 char_start 同时提供。

        Returns:
            含 citation_id、status、checks、warnings 与 provenance 的字典。
            status 为 verified / warning / unverifiable。
        """
        return verifier.verify(
            doc_id,
            quote,
            page=page,
            heading_path=heading_path,
            char_start=char_start,
            char_end=char_end,
        )

    @mcp.tool
    def evidence_bundle(
        query: str,
        *,
        doc_ids: list[str] | None = None,
        top_k: StrictInt = 5,
        context_chars: StrictInt = 120,
        mode: str = "fts",
    ) -> dict[str, Any]:
        """一次返回带自检结果的原文证据包。

        Args:
            query: 检索语句，中英文均可。
            doc_ids: 限定文档列表；不传表示检索全部 active 文档，传空列表返回空结果。
            top_k: 返回证据条数，默认 5，范围 1--20。
            context_chars: 每条证据前后保留的上下文字符数，默认 120。
            mode: 检索模式，可选 `fts` / `dense` / `shadow` / `hybrid`。

        Returns:
            含证据列表、citation_id、页码、章节、上下文、校验状态和来源的字典。
        """
        return verifier.evidence_bundle(
            query,
            doc_ids=doc_ids,
            top_k=top_k,
            context_chars=context_chars,
            retrieval_runtime=retrieval,
            mode=mode,
        )

    @mcp.tool
    def embedding_status() -> dict[str, Any]:
        """查看 embedding 配置、namespace、覆盖率和回填状态。"""
        return embeddings.status()

    @mcp.tool
    def embedding_backfill(
        *, force: StrictBool = False, retry_failed: StrictBool = False,
        block_ids: list[int] | None = None, max_batches: StrictInt | None = None,
    ) -> dict[str, Any]:
        """异步提交 embedding 回填；provider 未配置时明确返回 disabled。"""
        try:
            if max_batches is not None and max_batches <= 0:
                raise ValueError("max_batches must be positive")
            if block_ids is not None and any(value <= 0 for value in block_ids):
                raise ValueError("block_ids must contain positive integers")
            job_id = embeddings.submit(
                force=force, retry_failed=retry_failed,
                block_ids=block_ids, max_batches=max_batches,
            )
        except (ValueError, RuntimeError) as exc:
            return {"status": "failed", "error": str(exc)}
        if job_id == "disabled":
            return {"status": "disabled", "job_id": None}
        return {"status": "queued", "job_id": job_id}

    @mcp.tool
    def embedding_pause() -> dict[str, str]:
        """暂停回填；当前批次完成后停止，已写入向量保留。"""
        embeddings.pause()
        return {"status": "paused"}

    @mcp.tool
    def embedding_resume() -> dict[str, str]:
        """恢复回填；重新提交 backfill 从断点继续。"""
        embeddings.resume()
        return {"status": "resumed"}

    # 把 store 挂在 server 上，方便测试与高级用法取用
    mcp.doclens_store = store  # type: ignore[attr-defined]
    mcp.doclens_pipeline = pipeline  # type: ignore[attr-defined]
    mcp.doclens_verifier = verifier  # type: ignore[attr-defined]
    mcp.doclens_retrieval = retrieval  # type: ignore[attr-defined]
    mcp.doclens_embeddings = embeddings  # type: ignore[attr-defined]
    return mcp


def build_http_app(
    db_path: str | os.PathLike[str] | None = None,
    *,
    allowed_roots: list[str | os.PathLike[str]] | None = None,
    upload_dir: str | os.PathLike[str] | None = None,
    max_upload_bytes: int = 50 * 1024 * 1024,
    max_pages: int = 500,
    embedding_config: EmbeddingConfig | None = None,
):
    """构造带 REST 路由的 ASGI 应用。

    FastMCP 自带的 ``http_app`` 只挂 MCP 端点。这里把 REST 路由
    一并挂上，使得同一个服务既能接 MCP 客户端，也能被普通 REST 调用方使用。

    Args:
        db_path: SQLite 数据库路径。
        allowed_roots: 允许通过 REST ``path`` 摄入的文档根目录。
        upload_dir: REST 上传文件保存目录。
        max_upload_bytes: 上传文件大小上限。
        max_pages: 单篇 PDF 页数上限。

    Returns:
        带 lifespan 的 Starlette 应用。
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount

    from .jobs import JobManager
    from .rest import build_rest_routes
    from .web import build_web_routes

    resolved = Path(db_path).expanduser() if db_path else DEFAULT_DB
    store = Store(resolved)
    pipeline = IngestPipeline(store)
    jobs = JobManager(resolved)

    config = embedding_config or config_from_env()
    mcp = build_server(resolved, embedding_config=config)
    mcp_store = getattr(mcp, "doclens_store", None)
    mcp_app = mcp.http_app(path="/mcp", transport="http")

    routes = build_web_routes() + build_rest_routes(
        store,
        pipeline,
        allowed_roots=allowed_roots,
        upload_dir=upload_dir,
        max_upload_bytes=max_upload_bytes,
        max_pages=max_pages,
        jobs=jobs,
        embedding_config=config,
        embedding_jobs=getattr(mcp, "doclens_embeddings", None),
        retrieval=getattr(mcp, "doclens_retrieval", None),
    )
    routes.append(Mount("/", app=mcp_app))

    @asynccontextmanager
    async def lifespan(app):
        async with mcp_app.lifespan(app):
            try:
                yield
            finally:
                jobs.close()
                retrieval = getattr(mcp, "doclens_retrieval", None)
                if retrieval is not None:
                    retrieval.close()
                embeddings = getattr(mcp, "doclens_embeddings", None)
                if embeddings is not None:
                    embeddings.close()
                store.close()
                if mcp_store is not None and mcp_store is not store:
                    mcp_store.close()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.doclens_store = store  # type: ignore[attr-defined]
    app.state.doclens_pipeline = pipeline  # type: ignore[attr-defined]
    app.state.doclens_jobs = jobs  # type: ignore[attr-defined]
    app.state.doclens_retrieval = getattr(mcp, "doclens_retrieval", None)  # type: ignore[attr-defined]
    app.state.doclens_embeddings = getattr(mcp, "doclens_embeddings", None)  # type: ignore[attr-defined]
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
    parser.add_argument(
        "--allow-root",
        action="append",
        default=None,
        help="REST 路径摄入允许的文档根目录，可重复",
    )
    parser.add_argument("--upload-dir", default=None, help="REST 上传目录")
    parser.add_argument(
        "--max-upload-mb",
        type=int,
        default=int(os.environ.get("DOCLENS_MAX_UPLOAD_MB", "50")),
        help="上传大小上限 MB",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=int(os.environ.get("DOCLENS_MAX_PAGES", "500")),
        help="单篇 PDF 页数上限",
    )
    args = parser.parse_args()

    if args.transport == "stdio":
        server = build_server(args.db)
        server.run(transport="stdio")
    else:
        import uvicorn

        app = build_http_app(
            args.db,
            allowed_roots=args.allow_root,
            upload_dir=args.upload_dir,
            max_upload_bytes=args.max_upload_mb * 1024 * 1024,
            max_pages=args.max_pages,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":  # pragma: no cover
    main()
