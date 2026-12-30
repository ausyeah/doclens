# -*- coding: utf-8 -*-
"""DocLens 的核心数据结构。

所有解析后端（本地 / 云 API）都必须产出 :class:`ParsedDocument`，
下游的分块、索引、检索、引用定位全部只依赖这个结构，
因此新增后端不需要改动上层逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Heading:
    """文档中的一个标题。

    Attributes:
        level: 标题层级，1 表示一级标题。
        text: 标题文本（已去除多余空白）。
        page: 标题所在页码，从 1 开始。
        char_start: 标题在全文 Markdown 中的起始字符偏移。
    """

    level: int
    text: str
    page: int
    char_start: int = 0


@dataclass
class Block:
    """文档中的一个文本块（段落级）。

    这是检索与引用定位的最小单位。每块都带有页码与字符区间，
    因此 Agent 拿到的任何一段文字都能回溯到原文位置。

    Attributes:
        text: 纯文本内容。
        page: 所在页码，从 1 开始。
        char_start: 在全文 Markdown 中的起始字符偏移。
        char_end: 在全文 Markdown 中的结束字符偏移。
        heading_path: 该块所属标题的层级路径，例如 ``["3 方法", "3.1 数据集"]``。
        kind: 块类型，``"text"`` / ``"table"`` / ``"equation"``。
        locator: 可选的稳定源区域定位信息；保留原 ``bbox`` 以兼容图片 OCR。
    """

    text: str
    page: int
    char_start: int = 0
    char_end: int = 0
    heading_path: list[str] = field(default_factory=list)
    kind: str = "text"
    # PDF 块使用可见页面左上角为原点的点坐标；图片 OCR 块使用原图像素坐标。
    bbox: list[float] | None = None
    # OCR 识别置信度；PDF 文本块为 None。
    confidence: float | None = None
    locator: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "text": self.text,
            "page": self.page,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "heading_path": list(self.heading_path),
            "kind": self.kind,
            "bbox": self.bbox,
            "confidence": self.confidence,
            "locator": self.locator,
        }


@dataclass
class ParsedDocument:
    """一个已解析的文档。

    Attributes:
        doc_id: 文档唯一标识，通常由内容哈希派生。
        title: 文档标题，优先取 PDF 元数据，其次取第一个一级标题。
        markdown: 全文 Markdown，是 ``char_start`` / ``char_end`` 的参照坐标系。
        headings: 标题列表，按出现顺序排列。
        blocks: 文本块列表，按出现顺序排列。
        page_count: 总页数。
        backend: 产出该文档的后端标识。
        meta: 额外元数据，例如原始文件名、文件大小。
    """

    doc_id: str
    title: str
    markdown: str
    headings: list[Heading] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    page_count: int = 0
    backend: str = "local"
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典（不含全文，适合列表接口返回）。"""
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "page_count": self.page_count,
            "backend": self.backend,
            "block_count": len(self.blocks),
            "heading_count": len(self.headings),
            "meta": dict(self.meta),
        }
