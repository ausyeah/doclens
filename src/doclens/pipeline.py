# -*- coding: utf-8 -*-
"""摄取管线：把文件变成可检索的索引条目。

管线负责三件事：

1. **指纹判定**：内容没变就跳过解析（增量）。
2. **后端调用**：把解析交给可插拔的后端。
3. **入库**：写文档、块、标题与 FTS 倒排。
"""

from __future__ import annotations

import errno
import time
import inspect
from pathlib import Path
from typing import Any

from .backends.base import Backend, BackendError, file_access_error
from .backends.local import LocalBackend
from .backends.local_image import IMAGE_SUFFIXES, NonTextImageError
from .locators import normalize_min_useful_chars, normalize_ocr_mode
from .models import ParsedDocument
from .store import Store


def get_backend(
    name: str = "local",
    *,
    ocr: str | None = None,
    ocr_min_useful_chars: int | None = None,
) -> Backend:
    """按名字取后端。

    Args:
        name: 后端标识，``"local"`` 为本地离线解析，
            ``"mineru_api"`` 为 MinerU 云 API 解析。

    Returns:
        后端实例。

    Raises:
        BackendError: 后端名不存在。
    """
    if name == "local":
        options: dict[str, Any] = {}
        if ocr is not None:
            options["ocr"] = ocr
        if ocr_min_useful_chars is not None:
            options["ocr_min_useful_chars"] = ocr_min_useful_chars
        return LocalBackend(**options)
    if name == "mineru_api":
        from .backends.mineru_api import MineruApiBackend

        return MineruApiBackend()
    raise BackendError(
        f"未知后端: {name}（支持 'local' 与 'mineru_api'）", stage="select"
    )


class IngestPipeline:
    """文档摄取管线。

    Attributes:
        store: 存储层。
        backend: 解析后端。
    """

    def __init__(self, store: Store, backend: Backend | None = None) -> None:
        """初始化管线。

        Args:
            store: 存储层。
            backend: 解析后端，默认本地离线解析。
        """
        self.store = store
        self.backend = backend or LocalBackend()

    def ingest_file(
        self,
        path: str | Path,
        *,
        force: bool = False,
        title: str | None = None,
        ocr: str | None = None,
        ocr_min_useful_chars: int | None = None,
    ) -> dict[str, Any]:
        """摄入一个本地文件。

        Args:
            path: 文件路径。
            force: 为 ``True`` 时忽略增量判定，强制重新解析。
            title: 标题覆盖值。
            ocr: PDF OCR 策略，默认使用后端配置。
            ocr_min_useful_chars: auto 模式的原生有用文本阈值。

        Returns:
            结果字典，含 ``doc_id`` / ``status`` / ``page_count`` /
            ``block_count`` / ``elapsed`` 等。
        """
        src = Path(path).expanduser()
        if not src.exists():
            raise file_access_error(
                src, FileNotFoundError(errno.ENOENT, "文件不存在", str(src)), stage="open"
            )

        try:
            fingerprint = Store.fingerprint(src)
        except OSError as exc:
            raise file_access_error(src, exc) from exc
        # doc_id 由内容哈希派生，因此在解析前就能算出，能先做增量判定。
        doc_id = fingerprint["sha256"][:16]
        parse_options = self._parse_options(
            src,
            ocr=ocr,
            ocr_min_useful_chars=ocr_min_useful_chars,
        )

        if not force and self.store.is_unchanged(
            doc_id,
            fingerprint,
            backend=self.backend.name,
            parse_options=parse_options,
        ):
            row = self.store.existing(doc_id)
            document = self.store.get_document(doc_id) if row else None
            report = self.store.get_quality_report(doc_id) if document else None
            return {
                "doc_id": doc_id,
                "title": row["title"] if row else src.stem,
                "status": "skipped",
                "reason": "内容未变化，跳过重新解析",
                "page_count": row["page_count"] if row else 0,
                "block_count": 0,
                "parse_status": (report or {}).get("parse_status", "unknown"),
                "quality_report": report,
                "elapsed": 0.0,
                "source": str(src.resolve()),
            }

        started = time.perf_counter()
        try:
            overrides: dict[str, Any] = {}
            if ocr is not None:
                overrides["ocr"] = ocr
            if ocr_min_useful_chars is not None:
                overrides["ocr_min_useful_chars"] = ocr_min_useful_chars
            parsed = self.backend.parse(
                str(src), title=title, **self._backend_parse_kwargs(overrides)
            )
        except NonTextImageError as exc:
            return {
                "doc_id": doc_id,
                "title": title or src.stem,
                "status": "skipped",
                "reason": str(exc),
                "source_kind": "image",
                "classification": exc.classification,
                "page_count": 0,
                "block_count": 0,
                "elapsed": round(time.perf_counter() - started, 3),
                "source": str(src.resolve()),
            }
        elapsed = round(time.perf_counter() - started, 3)

        try:
            self.store.save(parsed, source=str(src.resolve()), fingerprint=fingerprint)
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError(
                f"写入索引失败，源文件未修改: {exc}",
                stage="index",
                details={
                    "failure_stage": "index_write",
                    "page_count": parsed.page_count,
                    "recoverable": True,
                    "advice": "Check database write permissions and available disk space, then retry.",
                    "cause_type": type(exc).__name__,
                },
            ) from exc

        return {
            "doc_id": parsed.doc_id,
            "title": parsed.title,
            "status": "indexed",
            "reason": "",
            "page_count": parsed.page_count,
            "block_count": len(parsed.blocks),
            "heading_count": len(parsed.headings),
            "backend": parsed.backend,
            "source_kind": parsed.meta.get("source_kind", "pdf"),
            "parse_status": parsed.meta.get("quality_report", {}).get(
                "parse_status", "complete" if parsed.blocks else "failed"
            ),
            "quality_report": self.store.get_quality_report(parsed.doc_id),
            "elapsed": elapsed,
            "source": str(src.resolve()),
        }

    def ingest_dir(
        self,
        directory: str | Path,
        *,
        force: bool = False,
        pattern: str = "*.pdf",
        include_images: bool = False,
        ocr: str | None = None,
        ocr_min_useful_chars: int | None = None,
    ) -> list[dict[str, Any]]:
        """摄入一个目录下的所有匹配文件。

        Args:
            directory: 目录路径。
            force: 强制重新解析。
            pattern: 文件名通配符。
            include_images: 是否同时扫描图片。
            ocr: PDF OCR 策略。
            ocr_min_useful_chars: auto 模式的原生有用文本阈值。

        Returns:
            每个文件一个结果字典。
        """
        root = Path(directory).expanduser()
        if not root.is_dir():
            raise BackendError(f"不是目录: {root}", stage="scan")
        results: list[dict[str, Any]] = []
        if include_images:
            candidates = [
                item
                for item in sorted(root.rglob("*"))
                if item.is_file()
                and (item.suffix.lower() == ".pdf" or item.suffix.lower() in IMAGE_SUFFIXES)
            ]
        else:
            candidates = [item for item in sorted(root.rglob(pattern)) if item.is_file()]
        for item in candidates:
            if item.is_file():
                try:
                    results.append(
                        self.ingest_file(
                            item,
                            force=force,
                            ocr=ocr,
                            ocr_min_useful_chars=ocr_min_useful_chars,
                        )
                    )
                except BackendError as exc:
                    result = exc.to_dict()
                    result.update({"doc_id": "", "title": item.stem, "source": str(item)})
                    results.append(result)
        return results

    def _parse_options(
        self,
        source: Path,
        *,
        ocr: str | None,
        ocr_min_useful_chars: int | None,
    ) -> dict[str, Any]:
        """Return only options supported by this backend and source type."""
        if not self._supports_ocr_options() or source.suffix.lower() != ".pdf":
            return {}
        mode = normalize_ocr_mode(
            getattr(self.backend, "ocr", "off") if ocr is None else ocr
        )
        threshold = normalize_min_useful_chars(
            getattr(self.backend, "ocr_min_useful_chars", 20)
            if ocr_min_useful_chars is None
            else ocr_min_useful_chars
        )
        return {"ocr": mode, "ocr_min_useful_chars": threshold}

    def _supports_ocr_options(self) -> bool:
        """Keep third-party backends with the original parse signature working."""
        try:
            parameters = inspect.signature(self.backend.parse).parameters
        except (TypeError, ValueError):
            return False
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            return True
        if not {"ocr", "ocr_min_useful_chars"}.issubset(parameters):
            return False
        return "ocr" in parameters or "ocr_min_useful_chars" in parameters

    def _backend_parse_kwargs(self, parse_options: dict[str, Any]) -> dict[str, Any]:
        """Pass only options accepted by the actual bound backend method."""
        if not parse_options:
            return {}
        try:
            parameters = inspect.signature(self.backend.parse).parameters
        except (TypeError, ValueError):
            return {}
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            return dict(parse_options)
        return {
            key: value
            for key, value in parse_options.items()
            if key in parameters
            and parameters[key].kind
            in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
        }
