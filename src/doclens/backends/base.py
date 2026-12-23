# -*- coding: utf-8 -*-
"""解析后端抽象。

一个"后端"负责把一个 PDF（或云端已经解析好的文档）变成
:class:`~doclens.models.ParsedDocument`。上层（分块、索引、检索）
只认这个接口，因此本地离线解析与云 API 解析可以自由替换。
"""

from __future__ import annotations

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

    def __init__(self, message: str, *, stage: str = "parse") -> None:
        super().__init__(message)
        self.stage = stage
