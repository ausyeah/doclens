# -*- coding: utf-8 -*-
"""摄取管线：把文件变成可检索的索引条目。

管线负责三件事：

1. **指纹判定**：内容没变就跳过解析（增量）。
2. **后端调用**：把解析交给可插拔的后端。
3. **入库**：写文档、块、标题与 FTS 倒排。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .backends.base import Backend, BackendError
from .backends.local import LocalBackend
from .backends.local_image import IMAGE_SUFFIXES, NonTextImageError
from .models import ParsedDocument
from .store import Store


def get_backend(name: str = "local") -> Backend:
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
        return LocalBackend()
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
    ) -> dict[str, Any]:
        """摄入一个本地文件。

        Args:
            path: 文件路径。
            force: 为 ``True`` 时忽略增量判定，强制重新解析。
            title: 标题覆盖值。

        Returns:
            结果字典，含 ``doc_id`` / ``status`` / ``page_count`` /
            ``block_count`` / ``elapsed`` 等。
        """
        src = Path(path).expanduser()
        if not src.exists():
            raise BackendError(f"文件不存在: {src}", stage="open")

        fingerprint = Store.fingerprint(src)
        # doc_id 由内容哈希派生，因此在解析前就能算出，能先做增量判定。
        doc_id = fingerprint["sha256"][:16]

        if not force and self.store.is_unchanged(
            doc_id, fingerprint, backend=self.backend.name
        ):
            row = self.store.existing(doc_id)
            return {
                "doc_id": doc_id,
                "title": row["title"] if row else src.stem,
                "status": "skipped",
                "reason": "内容未变化，跳过重新解析",
                "page_count": row["page_count"] if row else 0,
                "block_count": 0,
                "elapsed": 0.0,
                "source": str(src.resolve()),
            }

        started = time.perf_counter()
        try:
            parsed = self.backend.parse(str(src), title=title)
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

        self.store.save(parsed, source=str(src.resolve()), fingerprint=fingerprint)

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
    ) -> list[dict[str, Any]]:
        """摄入一个目录下的所有匹配文件。

        Args:
            directory: 目录路径。
            force: 强制重新解析。
            pattern: 文件名通配符。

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
                    results.append(self.ingest_file(item, force=force))
                except BackendError as exc:
                    results.append(
                        {
                            "doc_id": "",
                            "title": item.stem,
                            "status": "failed",
                            "reason": str(exc),
                            "source": str(item),
                        }
                    )
        return results
