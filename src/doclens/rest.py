# -*- coding: utf-8 -*-
"""REST 辅助层。

MCP 之外再提供一组普通 HTTP 接口，原因是实际接入方经常不是 MCP 客户端：

- Dify 的 MCP 插件要求 Streamable HTTP，但调试时用 curl 更方便；
- 一些 Agent 框架只支持普通 REST 工具调用；
- ``/health`` 用于探活与容器编排。

REST 摄入默认进入后台任务队列，避免同步解析阻塞事件循环。基于路径的
摄入被限制在 ``allowed_roots`` 内；远程客户端应使用 ``/upload`` 上传文件。
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route
from starlette.concurrency import run_in_threadpool

from . import __version__
from .citations import CitationVerifier
from .embedding import EmbeddingConfig, config_from_env
from .embedding_jobs import EmbeddingBackfillManager
from .backends.base import BackendError, file_access_error
from .jobs import JobManager
from .backends.local_image import IMAGE_SUFFIXES, is_image_path
from .pipeline import IngestPipeline
from .store import Store
from .retrieval import RetrievalRuntime
from .locators import normalize_min_useful_chars, normalize_ocr_mode

_DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_DEFAULT_MAX_PAGES = 500
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _resolve_allowed_path(value: str, allowed_roots: list[Path]) -> Path:
    """把用户路径解析到允许的文档根目录内。"""
    candidate = Path(value).expanduser().resolve()
    for root in allowed_roots:
        root = root.expanduser().resolve()
        if candidate == root or root in candidate.parents:
            return candidate
    raise ValueError("路径不在允许的文档根目录内")


def _validate_pdf(path: Path, max_pages: int) -> int:
    """校验 PDF 文件头、页数和大小上限，返回页数。"""
    if path.suffix.lower() != ".pdf":
        raise ValueError("只支持 PDF 文件")
    try:
        with path.open("rb") as handle:
            if handle.read(5) != b"%PDF-":
                raise ValueError("文件不是有效的 PDF")
    except OSError as exc:
        raise file_access_error(path, exc) from exc
    try:
        import pymupdf
    except ImportError as exc:  # pragma: no cover - 核心依赖总会安装
        raise RuntimeError("缺少 PyMuPDF，无法校验 PDF") from exc
    try:
        with pymupdf.open(stream=path.read_bytes(), filetype="pdf") as doc:
            page_count = doc.page_count
    except Exception as exc:
        error = file_access_error(path, exc, stage="open")
        page_count = None
    else:
        error = None
    if error is not None:
        raise error
    if page_count <= 0:
        raise ValueError("PDF 没有页面")
    if page_count > max_pages:
        raise ValueError(f"PDF 页数 {page_count} 超过上限 {max_pages}")
    return page_count


def _validate_image(path: Path) -> tuple[int, int]:
    """校验图片文件头、尺寸和像素上限，返回宽高。"""
    if not is_image_path(path):
        raise ValueError("不支持的图片格式")
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - 取决于可选依赖
        raise RuntimeError("缺少 Pillow，无法校验图片") from exc
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            width, height = image.size
    except Exception as exc:
        raise ValueError(f"图片解析失败: {exc}") from exc
    if width < 16 or height < 16:
        raise ValueError("图片尺寸过小")
    if width > 10000 or height > 10000 or width * height > 40_000_000:
        raise ValueError("图片尺寸超过安全上限")
    return width, height


def _validate_source(path: Path, max_pages: int) -> int:
    """按文件类型校验 PDF 或图片，PDF 返回页数，图片返回 1。"""
    if is_image_path(path):
        _validate_image(path)
        return 1
    return _validate_pdf(path, max_pages)


def _positive_int(value: Any, default: int, *, maximum: int | None = None) -> int:
    """校验正整数参数，拒绝字符串、布尔值和浮点数 coercion。"""
    if value is None:
        number = default
    elif not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("参数必须是整数")
    else:
        number = value
    if number <= 0:
        raise ValueError("参数必须大于 0")
    if maximum is not None and number > maximum:
        raise ValueError(f"参数不能超过 {maximum}")
    return number


def _optional_int(value: Any, name: str, *, minimum: int) -> int | None:
    """校验可选整数，拒绝布尔值和浮点数。"""
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{name} 必须是大于等于 {minimum} 的整数")
    return value


def _strict_bool(value: Any, name: str) -> bool:
    """校验 JSON 布尔值，避免把字符串 ``"false"`` 当成 True。"""
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须是布尔值")
    return value


def _ocr_options(payload: dict[str, Any]) -> tuple[str | None, int | None]:
    """Validate OCR options from JSON or multipart form data."""
    raw_mode = payload.get("ocr")
    if raw_mode is not None and not isinstance(raw_mode, str):
        raise ValueError("ocr 必须是 off、auto 或 all")
    mode = normalize_ocr_mode(raw_mode) if raw_mode is not None else None
    raw_threshold = payload.get("ocr_min_useful_chars")
    if isinstance(raw_threshold, str):
        try:
            raw_threshold = int(raw_threshold)
        except ValueError as exc:
            raise ValueError("ocr_min_useful_chars 必须是非负整数") from exc
    threshold = (
        normalize_min_useful_chars(raw_threshold)
        if raw_threshold is not None
        else None
    )
    return mode, threshold


def _optional_text(value: Any, name: str) -> str | None:
    """校验可选字符串，去除首尾空白并把空串视为未提供。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} 必须是字符串")
    return value.strip() or None


def build_rest_routes(
    store: Store,
    pipeline: IngestPipeline,
    *,
    allowed_roots: list[str | Path] | None = None,
    upload_dir: str | Path | None = None,
    max_upload_bytes: int = _DEFAULT_MAX_UPLOAD_BYTES,
    max_pages: int = _DEFAULT_MAX_PAGES,
    jobs: JobManager | None = None,
    embedding_config: EmbeddingConfig | None = None,
    embedding_jobs: EmbeddingBackfillManager | None = None,
    retrieval: RetrievalRuntime | None = None,
) -> list[Route]:
    """构造 REST 路由列表。

    Args:
        store: 存储层。
        pipeline: 摄取管线，供同步调试与兼容入口使用。
        allowed_roots: 允许通过 ``path`` 摄入的文档根目录。
        upload_dir: 上传文件保存目录。
        max_upload_bytes: 上传文件大小上限。
        max_pages: 单篇 PDF 页数上限。
        jobs: 后台任务管理器；未传时创建。

    Returns:
        Starlette 路由列表，可直接挂到任意 ASGI 应用上。
    """
    started = time.time()
    roots = [Path(item) for item in (allowed_roots or [Path.cwd()])]
    upload_root = Path(upload_dir or (store.path.parent / "uploads")).expanduser().resolve()
    upload_root.mkdir(parents=True, exist_ok=True)
    job_manager = jobs or JobManager(store.path)
    verifier = CitationVerifier(store)
    config = embedding_config or config_from_env()
    runtime = retrieval or RetrievalRuntime(store, config)
    provider = getattr(runtime, "provider", None)
    embeddings = embedding_jobs or EmbeddingBackfillManager(store.path, config, provider=provider)

    async def health(_request: Request) -> JSONResponse:
        """探活接口。"""
        docs = store.list_documents()
        return JSONResponse(
            {
                "status": "ok",
                "uptime_seconds": round(time.time() - started, 3),
                "document_count": len(docs),
                "version": __version__,
            }
        )

    async def documents(request: Request) -> JSONResponse:
        """列出已索引文档，可选包含被替换的历史版本。"""
        include_inactive = request.query_params.get("include_inactive", "").lower() in {
            "1",
            "true",
            "yes",
        }
        return JSONResponse(
            {"documents": store.list_documents(include_inactive=include_inactive)}
        )

    async def search(request: Request) -> JSONResponse:
        """全文检索。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        query = str(payload.get("query") or "")
        if not query:
            return JSONResponse({"error": "缺少 query 参数"}, status_code=400)
        try:
            limit = _positive_int(payload.get("limit"), 10, maximum=100)
            doc_id = _optional_text(payload.get("doc_id"), "doc_id")
            kind = _optional_text(payload.get("kind"), "kind")
            mode = payload.get("mode", "fts")
            if mode not in ("fts", "dense", "shadow", "hybrid"):
                raise ValueError("mode 必须是 fts、dense、shadow 或 hybrid")
            diagnostics = payload.get("diagnostics", False)
            if not isinstance(diagnostics, bool):
                raise ValueError("diagnostics 必须是布尔值")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        try:
            response = await run_in_threadpool(
                runtime.search,
                query, doc_id=doc_id, limit=limit, kind=kind, mode=mode,
                diagnostics=diagnostics,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        hits = response.get("results", response) if isinstance(response, dict) else response
        payload_out: dict[str, Any] = {"query": query, "count": len(hits), "results": hits}
        if isinstance(response, dict):
            payload_out["diagnostics"] = {key: value for key, value in response.items() if key != "results"}
            if response.get("fallback"):
                payload_out["warning"] = "embedding_failed_fts_fallback"
        return JSONResponse(payload_out)

    async def index(request: Request) -> JSONResponse:
        """提交路径摄入任务；路径必须位于允许的文档根目录内。"""
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)

        raw_path = str(payload.get("path") or "")
        if not raw_path:
            return JSONResponse({"error": "缺少 path 参数"}, status_code=400)
        try:
            path = _resolve_allowed_path(raw_path, roots)
            if not path.is_file():
                raise ValueError(f"文件不存在: {path}")
            _validate_source(path, max_pages)
            backend = str(payload.get("backend") or "local")
            if backend not in {"local", "mineru_api"}:
                raise ValueError("未知解析后端")
            if is_image_path(path) and backend != "local":
                raise ValueError("图片目前只支持 local OCR 后端")
            force = _strict_bool(payload.get("force", False), "force")
            title = _optional_text(payload.get("title"), "title")
            ocr_mode, ocr_threshold = _ocr_options(payload)
            job_id = job_manager.submit(
                path,
                title=title,
                force=force,
                backend=backend,
                ocr=ocr_mode,
                ocr_min_useful_chars=ocr_threshold,
            )
        except BackendError as exc:
            return JSONResponse(exc.to_dict(), status_code=400)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(
            {"job_id": job_id, "status": "queued", "path": str(path)},
            status_code=202,
        )

    async def upload(request: Request) -> JSONResponse:
        """上传 PDF 或图片并提交后台摄入任务。

        图片会在后台先进行自动文字门禁，非文字图片不会创建文档。
        """
        try:
            form = await request.form()
        except Exception:
            return JSONResponse({"error": "请求必须是 multipart/form-data"}, status_code=400)
        file = form.get("file")
        if file is None or not hasattr(file, "read"):
            return JSONResponse({"error": "缺少 file 字段"}, status_code=400)

        original_name = Path(str(getattr(file, "filename", "upload.pdf"))).name
        safe_stem = _SAFE_NAME_RE.sub("_", Path(original_name).stem)[:80] or "upload"
        suffix = Path(original_name).suffix.lower()
        if suffix not in {".pdf", *IMAGE_SUFFIXES}:
            return JSONResponse({"error": "只支持 PDF 或图片文件"}, status_code=400)
        target = upload_root / f"{uuid.uuid4().hex}_{safe_stem}{suffix}"
        try:
            data = await file.read(max_upload_bytes + 1)
            if len(data) > max_upload_bytes:
                return JSONResponse(
                    {"error": f"上传文件超过 {max_upload_bytes} 字节上限"},
                    status_code=413,
                )
            target.write_bytes(data)
            _validate_source(target, max_pages)
            title = _optional_text(form.get("title"), "title") or Path(original_name).stem
            ocr_mode, ocr_threshold = _ocr_options(form)
            job_id = job_manager.submit(
                target,
                title=title,
                force=False,
                backend="local",
                cleanup_if_skipped=True,
                ocr=ocr_mode,
                ocr_min_useful_chars=ocr_threshold,
            )
        except BackendError as exc:
            response = JSONResponse(exc.to_dict(), status_code=400)
            target.unlink(missing_ok=True)
            return response
        except (ValueError, RuntimeError) as exc:
            response = JSONResponse({"error": str(exc)}, status_code=400)
            target.unlink(missing_ok=True)
            return response
        except OSError as exc:
            target.unlink(missing_ok=True)
            return JSONResponse({"error": f"保存上传文件失败: {exc}"}, status_code=500)
        return JSONResponse(
            {"job_id": job_id, "status": "queued", "file": target.name},
            status_code=202,
        )

    async def document_source(request: Request) -> FileResponse | JSONResponse:
        """返回当前活跃文档的源文件，供 PDF 页面定位或图片高亮使用。"""
        doc_id = request.path_params["doc_id"]
        doc = store.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return JSONResponse({"error": "文档不存在"}, status_code=404)
        raw_source = doc.get("source")
        source = Path(raw_source).expanduser() if raw_source else None
        if source is None or not source.is_file():
            return JSONResponse({"error": "源文件不可用"}, status_code=404)
        if doc.get("source_kind") not in {"pdf", "image"}:
            return JSONResponse({"error": "该文档没有本地源文件"}, status_code=400)
        try:
            with source.open("rb") as handle:
                source_digest = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    source_digest.update(chunk)
            source_sha256 = source_digest.hexdigest()
        except OSError:
            return JSONResponse({"error": "源文件不可用"}, status_code=404)
        indexed_sha256 = doc.get("sha256")
        if not indexed_sha256 or source_sha256 != indexed_sha256:
            return JSONResponse(
                {
                    "error": "源文件内容已变更，请重新索引后再读取",
                    "reason": "source_changed_since_index",
                    "doc_id": doc_id,
                    "indexed_sha256": indexed_sha256,
                    "source_sha256": source_sha256,
                },
                status_code=409,
            )
        media_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        if doc.get("source_kind") == "pdf":
            media_type = "application/pdf"
        return FileResponse(
            source,
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    async def document_quality(request: Request) -> JSONResponse:
        """Return a bounded persisted ingestion report without reparsing the source."""
        doc_id = request.path_params["doc_id"]
        report = store.get_quality_report(doc_id)
        if report is None:
            return JSONResponse({"error": "文档不存在"}, status_code=404)
        document = store.get_document(doc_id)
        if document is not None and document["status"] != "active":
            return JSONResponse({"error": "文档不存在或已失效"}, status_code=404)
        return JSONResponse(report)

    async def job_status(request: Request) -> JSONResponse:
        """查询单个后台任务。"""
        job = job_manager.get(request.path_params["job_id"])
        if job is None:
            return JSONResponse({"error": "任务不存在"}, status_code=404)
        return JSONResponse(job)

    async def jobs_list(_request: Request) -> JSONResponse:
        """列出全部后台任务。"""
        return JSONResponse({"jobs": job_manager.list()})

    async def delete_document(request: Request) -> JSONResponse:
        """删除文档及其索引。"""
        doc_id = request.path_params["doc_id"]
        if not store.delete_document(doc_id):
            return JSONResponse({"error": f"文档不存在: {doc_id}"}, status_code=404)
        return JSONResponse({"doc_id": doc_id, "status": "deleted"})

    async def locate(request: Request) -> JSONResponse:
        """定位一段原文。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        doc_id = str(payload.get("doc_id") or "")
        snippet = str(payload.get("snippet") or "")
        if not doc_id or not snippet:
            return JSONResponse({"error": "缺少 doc_id 或 snippet 参数"}, status_code=400)
        try:
            limit = _positive_int(payload.get("limit"), 5, maximum=100)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        hits = store.locate(doc_id, snippet, limit=limit)
        return JSONResponse({"count": len(hits), "results": hits})

    async def verify_citation(request: Request) -> JSONResponse:
        """校验一条引用的位置、页码、章节和文档版本。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        doc_id = str(payload.get("doc_id") or "")
        quote = str(payload.get("quote") or payload.get("snippet") or "")
        if not doc_id or not quote:
            return JSONResponse({"error": "缺少 doc_id 或 quote 参数"}, status_code=400)
        try:
            page = _optional_int(payload.get("page"), "page", minimum=1)
            char_start = _optional_int(
                payload.get("char_start"), "char_start", minimum=0
            )
            char_end = _optional_int(payload.get("char_end"), "char_end", minimum=0)
            heading_path = payload.get("heading_path")
            if heading_path is not None and (
                not isinstance(heading_path, list)
                or not all(isinstance(item, str) for item in heading_path)
            ):
                raise ValueError("heading_path 必须是字符串列表")
            result = verifier.verify(
                doc_id,
                quote,
                page=page,
                heading_path=heading_path,
                char_start=char_start,
                char_end=char_end,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    async def evidence_bundle(request: Request) -> JSONResponse:
        """返回带引用自检结果的证据包。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        query = str(payload.get("query") or "")
        if not query:
            return JSONResponse({"error": "缺少 query 参数"}, status_code=400)
        try:
            top_k = _positive_int(
                payload.get("top_k", payload.get("limit")), 5, maximum=20
            )
            raw_context = payload.get("context_chars", 120)
            context_chars = _optional_int(
                120 if raw_context is None else raw_context,
                "context_chars",
                minimum=0,
            )
            if context_chars is None or context_chars > 1000:
                raise ValueError("context_chars 不能超过 1000")
            doc_ids = payload.get("doc_ids")
            if doc_ids is not None and (
                not isinstance(doc_ids, list)
                or not all(isinstance(item, str) and item.strip() for item in doc_ids)
            ):
                raise ValueError("doc_ids 必须是字符串列表")
            if doc_ids is not None and len(doc_ids) > 20:
                raise ValueError("doc_ids 最多包含 20 个文档")
            result = await run_in_threadpool(
                verifier.evidence_bundle,
                query,
                doc_ids=doc_ids,
                top_k=top_k,
                context_chars=context_chars,
                retrieval_runtime=runtime,
                mode=payload.get("mode", "fts"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(result)

    async def read(request: Request) -> JSONResponse:
        """读取文档正文。"""
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        doc_id = str(payload.get("doc_id") or "")
        if not doc_id:
            return JSONResponse({"error": "缺少 doc_id 参数"}, status_code=400)

        doc = store.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return JSONResponse({"error": f"文档不存在: {doc_id}"}, status_code=404)

        try:
            max_chars = _positive_int(payload.get("max_chars"), 8000, maximum=200000)
            start_page = _optional_int(
                payload.get("start_page"), "start_page", minimum=1
            )
            end_page = _optional_int(
                payload.get("end_page"), "end_page", minimum=1
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": f"读取参数无效: {exc}"}, status_code=400)
        if start_page is not None and start_page < 1:
            return JSONResponse({"error": "start_page 必须大于 0"}, status_code=400)
        if end_page is not None and end_page < 1:
            return JSONResponse({"error": "end_page 必须大于 0"}, status_code=400)
        if start_page and end_page and start_page > end_page:
            return JSONResponse({"error": "start_page 不能大于 end_page"}, status_code=400)

        blocks = store.get_blocks(doc_id)
        picked = [
            block
            for block in blocks
            if (start_page is None or block.page >= start_page)
            and (end_page is None or block.page <= end_page)
        ]
        text = "\n\n".join(block.text for block in picked)
        truncated = len(text) > max_chars
        return JSONResponse(
            {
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
                "truncated": truncated,
                "text": text[:max_chars],
            }
        )

    async def embedding_status(_request: Request) -> JSONResponse:
        return JSONResponse(embeddings.status())

    async def embedding_backfill(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)
        try:
            force = _strict_bool(payload.get("force", False), "force")
            retry_failed = _strict_bool(payload.get("retry_failed", False), "retry_failed")
            raw_ids = payload.get("block_ids")
            block_ids = None
            if raw_ids is not None:
                if not isinstance(raw_ids, list) or not all(
                    isinstance(value, int) and not isinstance(value, bool) and value > 0
                    for value in raw_ids
                ):
                    raise ValueError("block_ids 必须是正整数列表")
                block_ids = raw_ids
            max_batches = payload.get("max_batches")
            if max_batches is not None and (
                not isinstance(max_batches, int) or isinstance(max_batches, bool) or max_batches <= 0
            ):
                raise ValueError("max_batches 必须是正整数")
            job_id = embeddings.submit(
                force=force, retry_failed=retry_failed,
                block_ids=block_ids, max_batches=max_batches,
                provider=getattr(runtime, "provider", None),
            )
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if job_id == "disabled":
            return JSONResponse({"status": "disabled", "job_id": None})
        return JSONResponse({"status": "queued", "job_id": job_id}, status_code=202)

    async def embedding_pause(_request: Request) -> JSONResponse:
        embeddings.pause()
        return JSONResponse({"status": "paused"})

    async def embedding_resume(_request: Request) -> JSONResponse:
        embeddings.resume()
        return JSONResponse({"status": "resumed"})

    return [
        Route("/health", health, methods=["GET"]),
        Route("/documents", documents, methods=["GET"]),
        Route("/documents/{doc_id}/source", document_source, methods=["GET"]),
        Route("/documents/{doc_id}/quality", document_quality, methods=["GET"]),
        Route("/documents/{doc_id}", delete_document, methods=["DELETE"]),
        Route("/search", search, methods=["POST"]),
        Route("/index", index, methods=["POST"]),
        Route("/upload", upload, methods=["POST"]),
        Route("/jobs", jobs_list, methods=["GET"]),
        Route("/jobs/{job_id}", job_status, methods=["GET"]),
        Route("/locate", locate, methods=["POST"]),
        Route("/verify", verify_citation, methods=["POST"]),
        Route("/evidence", evidence_bundle, methods=["POST"]),
        Route("/embedding/status", embedding_status, methods=["GET"]),
        Route("/embedding/backfill", embedding_backfill, methods=["POST"]),
        Route("/embedding/pause", embedding_pause, methods=["POST"]),
        Route("/embedding/resume", embedding_resume, methods=["POST"]),
        Route("/read", read, methods=["POST"]),
    ]
