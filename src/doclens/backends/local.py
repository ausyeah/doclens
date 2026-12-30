# -*- coding: utf-8 -*-
"""本地文档后端分发器。

``local`` 保持原有的后端标识：PDF 走 PyMuPDF，图片走 RapidOCR。
上层摄取、存储、检索和引用逻辑不需要区分具体文件类型。
"""

from __future__ import annotations

from ..models import ParsedDocument
from ..locators import normalize_min_useful_chars, normalize_ocr_mode
from .local_image import LocalImageBackend, is_image_path
from .local_pdf import LocalPdfBackend


class LocalBackend:
    """根据文件扩展名自动选择 PDF 或图片解析器。"""

    name = "local"

    def __init__(self, *, ocr: str = "off", ocr_min_useful_chars: int = 20) -> None:
        self.ocr = normalize_ocr_mode(ocr)
        self.ocr_min_useful_chars = normalize_min_useful_chars(ocr_min_useful_chars)
        self._pdf = LocalPdfBackend(
            ocr=self.ocr, ocr_min_useful_chars=self.ocr_min_useful_chars
        )
        self._image = LocalImageBackend()

    def parse(
        self,
        source: str,
        *,
        title: str | None = None,
        ocr: str | None = None,
        ocr_min_useful_chars: int | None = None,
    ) -> ParsedDocument:
        if is_image_path(source):
            return self._image.parse(source, title=title)
        options: dict[str, object] = {}
        if ocr is not None:
            options["ocr"] = ocr
        if ocr_min_useful_chars is not None:
            options["ocr_min_useful_chars"] = ocr_min_useful_chars
        return self._pdf.parse(source, title=title, **options)
