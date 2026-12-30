# -*- coding: utf-8 -*-
"""解析后端抽象。

一个"后端"负责把一个 PDF（或云端已经解析好的文档）变成
:class:`~doclens.models.ParsedDocument`。上层（分块、索引、检索）
只认这个接口，因此本地离线解析与云 API 解析可以自由替换。
"""

from __future__ import annotations

import errno
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..models import ParsedDocument


@runtime_checkable
class Backend(Protocol):
    """解析后端协议。

    实现类必须提供 ``name`` 属性与 :meth:`parse` 方法。
    """

    name: str

    def parse(self, source: str, *, title: str | None = None) -> ParsedDocument:
        """解析一个文档。

        Args:
            source: 本地文件路径或远程 URL，具体语义由实现决定。
            title: 可选的标题覆盖值。

        Returns:
            解析结果。
        """
        ...


class BackendError(RuntimeError):
    """后端解析失败。

    携带 ``stage`` 字段标明失败阶段，便于 Agent 判断能否重试。
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str = "parse",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, object]:
        """Return a backward-compatible structured failure payload."""
        return {"status": "failed", "reason": str(self), "stage": self.stage, **self.details}


def file_access_error(
    path: str | Path,
    exc: Exception,
    *,
    stage: str = "open",
) -> BackendError:
    """Describe inaccessible or offline cloud-placeholder files without hydration."""
    source = Path(path)
    errno_value = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    message = str(exc)
    combined = f"{type(exc).__name__}: {message}".lower()
    cloud_codes = {-2147024894, -2147024891, -2147024862, -2147024773, -2147024713}
    cloud_markers = (
        "cloud file", "offline", "placeholder", "dehydrated",
        "wps", "onedrive", "cloud files",
    )
    cloud_related = (
        errno_value == errno.EINVAL
        or winerror in {22, *cloud_codes}
        or any(marker in combined for marker in cloud_markers)
    )
    failure_stage = "file_open" if stage in {"open", "read"} else "parse"
    advice = (
        "This looks like a cloud placeholder or unavailable offline file. "
        "Download/open a local copy first, then index that copy; DocLens never "
        "triggers WPS or cloud hydration and does not modify the source file."
        if cloud_related
        else "Check that the source file exists and is readable, then retry with a local copy."
    )
    details: dict[str, object] = {
        "failure_stage": failure_stage,
        "page_count": None,
        "recoverable": True,
        "advice": advice,
        "source": str(source),
        "file_name": source.name,
        "cause_type": type(exc).__name__,
        "errno": errno_value,
        "winerror": winerror,
    }
    if cloud_related:
        details["likely_cloud_placeholder"] = True
    return BackendError(
        f"无法读取本地文件 {source}: {message}。{advice}",
        stage=stage,
        details=details,
    )
