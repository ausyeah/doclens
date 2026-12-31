# -*- coding: utf-8 -*-
"""本地离线 PDF 解析后端。

用 PyMuPDF 直接读 PDF，抽取正文、标题层级、表格与公式，
产出结构化 Markdown。纯 CPU、无需网络、无需 API Key，是默认后端。

解析流程：

1. 打开 PDF，逐页收集文本行（带字号、坐标、加粗标记）。
2. 统计正文典型字号（按字符数加权的字号中位数）。
3. 识别文档标题（首页最大字号的那一行）与章节标题。
4. 抽取表格（用 ``find_tables`` 定位结构，再用 words 做几何命中填充单元格）。
5. 产出全文 Markdown + 标题列表 + 块列表。

块列表是检索与引用定位的最小单位：每块都带页码与字符区间，
因此 Agent 拿到的任何一段文字都能回溯到原文位置。
"""

from __future__ import annotations

import hashlib
import errno
import math
import re
import threading
import time
from pathlib import Path
from typing import Any

from ..locators import (
    OCR_CONFIDENCE_WARNING_THRESHOLD,
    OCR_LIMITATIONS,
    QUALITY_SCHEMA_VERSION,
    box_is_valid,
    clip_box,
    make_pdf_locator,
    normalize_min_useful_chars,
    normalize_ocr_mode,
    useful_text_char_count,
)
from ..models import Block, Heading, ParsedDocument
from .base import BackendError, file_access_error
from .local_image import LocalImageBackend, _bbox_from_points, _clean_text, _reading_order

try:  # pragma: no cover - 依赖缺失时给出明确提示
    import pymupdf
except ImportError as exc:  # pragma: no cover
    raise BackendError(
        "未安装 PyMuPDF，请先执行: pip install pymupdf",
        stage="import",
    ) from exc


# 标题字号相对正文的倍数阈值。PDF 没有语义标题，只能靠字号和加粗推断。
_HEADING_SIZE_RATIO = 1.15

# 识别"看起来像标题"的短行：长度不超过该值且不含句末标点。
_HEADING_MAX_LEN = 120

# 明显的句末标点，用于排除正文里的短句被误判成标题。
_SENTENCE_END = "。！？.!?；;，,、"

# 公式常见特征：包含 LaTeX 控制符或行内数学环境。
_LATEX_MARKER = re.compile(r"(\\[a-zA-Z]{2,})|(\$[^$]{3,}\$)|(\\[a-zA-Z]+\{)")
_LATEX_NON_MATH_RE = re.compile(
    r"\\(?:cite|ref|eqref|label|bibliography|bibliographystyle)\b",
    re.IGNORECASE,
)

# 公式行的强特征符号。只含连字符、斜杠的 URL、版权行和代码不应被当成公式。
_STRONG_MATH_CHARS = re.compile(r"[=+∑∏∫√±≤≥≠≈∞∂∇−]")
_NON_EQUATION_RE = re.compile(
    r"(https?://|www\.|<[^>]+>|^\s*//|copyright\b|license\b|;\s*$|\+=|-=|\*=|/=)",
    re.IGNORECASE,
)
_CODE_PATTERN = re.compile(
    r"^\s*(for|while|if|else|return|int|float|double|char|void|def|class|import|from)\b",
    re.IGNORECASE,
)

# 公式行的特征符号集合，用于计算符号密度。
_MATH_CHARS = re.compile(r"[=+\-*/^_<>∑∏∫√±≤≥≠≈∞∂∇]")

# 明显的数学符号。出现在标题里说明这行大概率是公式碎片而不是章节标题。
_MATH_SYMBOLS = "∑∏∫√±≤≥≠≈∞∂∇⊗⊕⇒⇔∈∉⊂⊆"

# 标题里至少要有的"有意义的字符"占比下限。
_MEANINGFUL_RATIO = 0.5

# 可以出现在标题里的字符：汉字、字母、数字。
_MEANINGFUL = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

# 公式判定：符号密度下限。整句里带一个等号的自然语言不会达到这个密度。
_EQUATION_DENSITY = 0.08

# 疑似公式行：整体较短、符号密度高、且不含中文句读。
_CHINESE = re.compile(r"[\u4e00-\u9fff]")

# 行首的章节编号，例如 "1 "、"1.1 "、"2.3.4 "。
# 用前瞻而不是 \S 消费，避免把标题的第一个字吃掉。
_NUMBERING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*\.?)\s+(?=\S)")

# 数学符号集合，用于计算公式行的符号密度。
_MATH_CHARS = re.compile(r"[=+\-*/^_<>∑∏∫√±≤≥≠≈∞∂∇]")

# 含等号但其实是普通句子的模式，例如 "a = b, c = d" 这类散文。
_PROSE_PATTERN = re.compile(r"[a-zA-Z]{3,}\s+(is|are|was|were|equals|means)\b", re.I)


def _normalize_ws(text: str) -> str:
    """把连续空白压成单个空格，并去掉首尾空白。"""
    return re.sub(r"\s+", " ", text).strip()


def _hash_bytes(data: bytes) -> str:
    """计算内容的 sha256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def _split_numbering(text: str) -> tuple[str | None, str]:
    """把行首的章节编号拆出来。

    Args:
        text: 原始文本。

    Returns:
        ``(编号, 去掉编号后的文本)``。没有编号时编号为 ``None``。
    """
    m = _NUMBERING_RE.match(text)
    if not m:
        return None, text
    return m.group(1), text[m.end() :]


class LocalPdfBackend:
    """本地 PDF 解析后端。

    Attributes:
        name: 后端标识，固定为 ``"local"``。
    """

    name = "local"

    def __init__(
        self,
        *,
        keep_images: bool = False,
        ocr: str = "off",
        ocr_min_useful_chars: int = 20,
    ) -> None:
        """初始化后端。

        Args:
            keep_images: 是否在 Markdown 中保留表格单元格里的图片引用。
        """
        self.keep_images = keep_images
        self.ocr = normalize_ocr_mode(ocr)
        self.ocr_min_useful_chars = normalize_min_useful_chars(ocr_min_useful_chars)
        self._ocr = LocalImageBackend()
        self._ocr_lock = threading.RLock()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def parse(
        self,
        source: str,
        *,
        title: str | None = None,
        ocr: str | None = None,
        ocr_min_useful_chars: int | None = None,
    ) -> ParsedDocument:
        """解析本地 PDF 文件。

        Args:
            source: PDF 文件路径。
            title: 标题覆盖值。
            ocr: 覆盖后端配置：off、auto 或 all。
            ocr_min_useful_chars: auto 模式的有用原生文本阈值。

        Returns:
            解析结果。

        Raises:
            BackendError: 文件不存在、不是 PDF 或解析失败。
        """
        path = Path(source).expanduser()
        if not path.exists():
            raise file_access_error(
                path, FileNotFoundError(errno.ENOENT, "文件不存在", str(path)), stage="open"
            )
        if path.suffix.lower() != ".pdf":
            raise BackendError(f"只支持 PDF 文件，收到: {path.suffix}", stage="open")

        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise file_access_error(path, exc, stage="read") from exc

        digest = _hash_bytes(raw)
        doc_id = digest[:16]
        ocr_mode = normalize_ocr_mode(self.ocr if ocr is None else ocr)
        min_useful_chars = normalize_min_useful_chars(
            self.ocr_min_useful_chars
            if ocr_min_useful_chars is None
            else ocr_min_useful_chars
        )
        try:
            doc = pymupdf.open(stream=raw, filetype="pdf")
        except Exception as exc:
            raise file_access_error(path, exc, stage="open") from exc

        failures: list[dict[str, Any]] = []
        low_confidence: list[dict[str, Any]] = []
        low_text: list[dict[str, Any]] = []
        render_warnings: list[dict[str, Any]] = []
        with doc:
            page_count = doc.page_count
            meta_title = (doc.metadata or {}).get("title") or ""
            pages = [
                self._read_page(
                    doc.load_page(i),
                    content_sha256=digest,
                    doc_id=doc_id,
                    ocr_mode=ocr_mode,
                    min_useful_chars=min_useful_chars,
                    failures=failures,
                    low_confidence=low_confidence,
                    low_text=low_text,
                    render_warnings=render_warnings,
                )
                for i in range(page_count)
            ]
            tables = self._read_tables(doc)

        body_size = self._estimate_body_size(pages)
        markdown, headings, blocks = self._assemble(
            pages,
            tables,
            body_size,
            doc_id=doc_id,
            content_sha256=digest,
        )
        ocr_duration = round(sum(page["ocr_duration_seconds"] for page in pages), 6)
        report = self._quality_report(
            doc_id=doc_id,
            digest=digest,
            pages=pages,
            blocks=blocks,
            markdown=markdown,
            ocr_mode=ocr_mode,
            min_useful_chars=min_useful_chars,
            ocr_duration=ocr_duration,
            failures=failures,
            low_confidence=low_confidence,
            low_text=low_text,
            render_warnings=render_warnings,
        )

        final_title = title or meta_title.strip() or self._fallback_title(headings, path)

        return ParsedDocument(
            doc_id=doc_id,
            title=final_title,
            markdown=markdown,
            headings=headings,
            blocks=blocks,
            page_count=page_count,
            backend=self.name,
            meta={
                "file_name": path.name,
                "file_size": len(raw),
                "sha256": digest,
                "body_font_size": round(body_size, 2),
                "page_sizes": {
                    str(index): [page["page_width"], page["page_height"]]
                    for index, page in enumerate(pages, start=1)
                },
                "page_rotations": {
                    str(index): page["rotation"] for index, page in enumerate(pages, start=1)
                },
                "parse_options": {
                    "ocr": ocr_mode,
                    "ocr_min_useful_chars": min_useful_chars,
                },
                "ocr": {
                    "engine": "rapidocr_onnxruntime_cpu",
                    "mode": ocr_mode,
                    "min_useful_chars": min_useful_chars,
                    "render_dpi": 180,
                    "limitations": dict(OCR_LIMITATIONS),
                },
                "quality_report": report,
            },
        )

    # ------------------------------------------------------------------
    # 内部步骤
    # ------------------------------------------------------------------
    def _read_page(
        self,
        page: Any,
        *,
        content_sha256: str,
        doc_id: str,
        ocr_mode: str,
        min_useful_chars: int,
        failures: list[dict[str, Any]],
        low_confidence: list[dict[str, Any]],
        low_text: list[dict[str, Any]],
        render_warnings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """读取一页的原生文本、可见几何与可选 OCR 结果。

        Returns:
           页面字典包含原生行、旋转后的可见尺寸、空白审计与 OCR 块。
        """
        out: list[dict[str, Any]] = []
        native_error: str | None = None
        try:
            blocks = page.get_text("dict").get("blocks", [])
        except Exception as exc:
            blocks = []
            native_error = f"{type(exc).__name__}: {exc}"

        rotation_matrix = page.rotation_matrix
        for blk in blocks:
            if blk.get("type") != 0:
                continue
            for line in blk.get("lines", []):
                spans = line.get("spans", [])
                text = "".join(sp.get("text", "") for sp in spans)
                if not text.strip():
                    continue
                size = max((sp.get("size", 0.0) for sp in spans), default=0.0)
                bold = any("bold" in str(sp.get("font", "")).lower() for sp in spans)
                unrotated_bbox = [
                    round(float(v), 2) for v in line.get("bbox", (0, 0, 0, 0))
                ]
                visible_rect = pymupdf.Rect(unrotated_bbox) * rotation_matrix
                out.append(
                    {
                        "text": text,
                        "size": round(size, 2),
                        "bold": bold,
                        "bbox": unrotated_bbox,
                        "visible_bbox": [round(float(v), 4) for v in visible_rect],
                        "y0": float(unrotated_bbox[1]),
                        "page_width": float(page.rect.width),
                    }
                )

        out.sort(
            key=lambda item: (
                item.get("visible_bbox", item["bbox"])[1],
                item.get("visible_bbox", item["bbox"])[0],
            )
        )
        page_number = page.number + 1
        page_width = float(page.rect.width)
        page_height = float(page.rect.height)
        native_text = "".join(item["text"] for item in out)
        useful_chars = useful_text_char_count(native_text)
        page_info: dict[str, Any] = {
            "page": page_number,
            "lines": out,
            "page_width": page_width,
            "page_height": page_height,
            "rotation": int(page.rotation or 0),
            "native_text": native_text,
            "native_useful_chars": useful_chars,
            "is_blank": False,
            "visible_ink_fraction": None,
            "ocr_items": [],
            "ocr_bbox_discarded": 0,
            "ocr_empty_text_discarded": 0,
            "ocr_selected": False,
            "ocr_attempted": False,
            "ocr_failed": False,
            "ocr_error": None,
            "render_failed": False,
            "native_error": native_error,
            "ocr_duration_seconds": 0.0,
        }
        if native_error:
            failures.append(
                {"page": page_number, "stage": "native_text", "reason": native_error}
            )
        needs_render = ocr_mode != "off" or useful_chars == 0
        ink: dict[str, Any] | None = None
        pixmap: Any = None
        if needs_render:
            try:
                pixmap = self._render_page(page)
                ink = self._inspect_pixmap(pixmap)
                page_info["is_blank"] = ink["blank"]
                page_info["visible_ink_fraction"] = ink["dark_fraction"]
            except Exception as exc:
                page_info["render_failed"] = True
                render_error = f"{type(exc).__name__}: {exc}"
                failures.append(
                    {"page": page_number, "stage": "render", "reason": render_error}
                )
                render_warnings.append(
                    {"page": page_number, "code": "page_render_failed", "reason": render_error}
                )
        selected = bool(
            ocr_mode != "off"
            and not page_info["is_blank"]
            and not page_info["render_failed"]
            and (
                ocr_mode == "all"
                or useful_chars == 0
                or useful_chars < min_useful_chars
                or self._low_native_coverage(page, out, useful_chars, pixmap)
            )
        )
        page_info["ocr_selected"] = selected
        if not selected:
            if useful_chars < min_useful_chars:
                low_text.append(
                    {
                        "page": page_number,
                        "code": "low_native_text",
                        "useful_chars": useful_chars,
                        "threshold": min_useful_chars,
                    }
                )
            return page_info

        ocr_started = time.perf_counter()
        try:
            if pixmap is None:
                raise RuntimeError("page render did not produce pixels")
            image = self._pixmap_to_bgr(pixmap)
            with self._ocr_lock:
                raw_items = self._ocr._run_ocr(image)
            items = self._normalize_ocr_items(
                raw_items,
                page_width=page_width,
                page_height=page_height,
                render_width=pixmap.width,
                render_height=pixmap.height,
                discarded=page_info,
            )
            items = _reading_order(items, page_width, page_height)
        except Exception as exc:
            page_info["ocr_failed"] = True
            page_info["ocr_error"] = f"{type(exc).__name__}: {exc}"
            failures.append(
                {
                    "page": page_number,
                    "stage": "ocr",
                    "reason": page_info["ocr_error"],
                }
            )
        else:
            items = self._assign_ocr_ids(
                items,
                content_sha256=content_sha256,
                page_number=page_number,
                low_confidence=low_confidence,
            )
            ocr_useful_chars = useful_text_char_count(
                "".join(item["text"] for item in items)
            )
            if ocr_useful_chars < 6:
                low_text.append(
                    {
                        "page": page_number,
                        "code": "low_ocr_text",
                        "useful_chars": ocr_useful_chars,
                    }
                )
            if not items:
                low_text.append(
                    {
                        "page": page_number,
                        "code": "ocr_empty",
                        "useful_chars": ocr_useful_chars,
                    }
                )
            page_info["ocr_items"] = items
        finally:
            page_info["ocr_duration_seconds"] = round(
                time.perf_counter() - ocr_started, 6
            )

        if useful_chars < min_useful_chars:
            low_text.append(
                {
                    "page": page_number,
                    "code": "low_native_text",
                    "useful_chars": useful_chars,
                    "threshold": min_useful_chars,
                }
            )
        page_info["ocr_attempted"] = True
        return page_info

    @staticmethod
    def _pixmap_to_bgr(pixmap: Any) -> Any:
        """Convert rendered grayscale pixels to RapidOCR's BGR ndarray input."""
        try:
            import cv2
            import numpy as np
        except ImportError as exc:  # pragma: no cover - 取决于可选依赖
            raise BackendError(
                "PDF OCR 需要 OpenCV / NumPy，请先执行: pip install -e '.[ocr]'",
                stage="import",
            ) from exc
        gray = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
            pixmap.height, pixmap.width, pixmap.n
        )
        if pixmap.n != 1:
            gray = cv2.cvtColor(gray, cv2.COLOR_RGB2GRAY)
        return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

    @classmethod
    def _assign_ocr_ids(
        cls,
        items: list[dict[str, Any]],
        *,
        content_sha256: str,
        page_number: int,
        low_confidence: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Assign deterministic OCR line/group IDs in final reading order."""
        for index, item in enumerate(items):
            item["ocr_line_id"] = (
                f"ocr_{content_sha256[:16]}_p{page_number}_l{index + 1:04d}"
            )
            item["ocr_group_id"] = f"ocr_{content_sha256[:16]}_p{page_number}"
            if item["confidence"] < OCR_CONFIDENCE_WARNING_THRESHOLD:
                low_confidence.append(
                    {
                        "page": page_number,
                        "code": "ocr_low_confidence",
                        "ocr_line_id": item["ocr_line_id"],
                        "confidence": item["confidence"],
                    }
                )
        return items

    @staticmethod
    def _render_page(page: Any) -> Any:
        """以受控像素上限渲染可见（已旋转）页面。"""
        max_side = max(float(page.rect.width), float(page.rect.height))
        dpi = 180
        if max_side * dpi / 72 > 5000:
            dpi = max(36, int(5000 * 72 / max_side))
        return page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)

    @staticmethod
    def _inspect_pixmap(pixmap: Any) -> dict[str, Any]:
        """用采样像素区分空白页与含可见内容的页面。"""
        width, height, samples = pixmap.width, pixmap.height, pixmap.samples
        stride = max(1, int((width * height) ** 0.5 / 512))
        dark = 0
        total = 0
        for y in range(0, height, stride):
            for x in range(0, width, stride):
                value = samples[y * width + x]
                dark += value < 245
                total += 1
        fraction = dark / max(1, total)
        return {
            "blank": min(samples, default=255) >= 245,
            "dark_fraction": round(fraction, 6),
        }

    @staticmethod
    def _low_native_coverage(
        page: Any,
        lines: list[dict[str, Any]],
        useful_chars: int,
        pixmap: Any | None,
    ) -> bool:
        """Detect substantial visible ink not explained by native text boxes.

        Ordinary text, headers and anti-aliased glyph edges stay inside slightly
        expanded line boxes. A scanned body with a short native caption instead
        leaves many dark pixels outside those boxes and needs OCR fallback.
        """
        if useful_chars <= 0 or pixmap is None or not lines:
            return False
        width, height = float(page.rect.width), float(page.rect.height)
        samples = pixmap.samples
        sx, sy = width / max(1, pixmap.width), height / max(1, pixmap.height)
        native_boxes = [
            (
                max(0.0, (item["visible_bbox"][0] - 2.0) / sx),
                max(0.0, (item["visible_bbox"][1] - 2.0) / sy),
                min(float(pixmap.width), (item["visible_bbox"][2] + 2.0) / sx),
                min(float(pixmap.height), (item["visible_bbox"][3] + 2.0) / sy),
            )
            for item in lines
        ]
        stride = max(1, int((pixmap.width * pixmap.height) ** 0.5 / 512))
        outside_dark = 0
        sampled_total = 0
        for y in range(0, pixmap.height, stride):
            for x in range(0, pixmap.width, stride):
                sampled_total += 1
                if samples[y * pixmap.width + x] >= 245:
                    continue
                if not any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in native_boxes):
                    outside_dark += 1
        outside_fraction = outside_dark / max(1, sampled_total)
        return outside_fraction >= 0.01 and useful_chars < outside_dark / 5

    @staticmethod
    def _normalize_ocr_items(
        items: list[dict[str, Any]],
        *,
        page_width: float,
        page_height: float,
        render_width: int,
        render_height: int,
        discarded: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """把渲染像素坐标映射到可见 PDF 点坐标并裁剪到页内。"""
        sx = page_width / max(1, render_width)
        sy = page_height / max(1, render_height)
        normalized: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                discarded["ocr_bbox_discarded"] += 1
                continue
            text = _clean_text(str(item.get("text") or ""))
            raw_bbox = item.get("bbox")
            if not isinstance(raw_bbox, (list, tuple)) or len(raw_bbox) != 4:
                discarded["ocr_bbox_discarded"] += 1
                continue
            try:
                x0, y0, x1, y1 = (float(value) for value in raw_bbox)
            except (TypeError, ValueError):
                discarded["ocr_bbox_discarded"] += 1
                continue
            if (
                not all(value == value and abs(value) != float("inf") for value in (x0, y0, x1, y1))
                or x1 <= x0
                or y1 <= y0
            ):
                discarded["ocr_bbox_discarded"] += 1
                continue
            bbox = clip_box(
                [x0 * sx, y0 * sy, x1 * sx, y1 * sy], page_width, page_height
            )
            if not box_is_valid(bbox, page_width, page_height):
                discarded["ocr_bbox_discarded"] += 1
                continue
            if not text:
                discarded["ocr_empty_text_discarded"] += 1
                continue
            try:
                confidence = float(item.get("confidence", 0.0))
            except (TypeError, ValueError):
                confidence = 0.0
            if not math.isfinite(confidence):
                confidence = 0.0
            normalized.append(
                {
                    "text": text,
                    "bbox": bbox,
                    "confidence": round(max(0.0, min(1.0, confidence)), 6),
                }
            )
        return normalized

    @staticmethod
    def _read_tables(doc: Any) -> dict[int, list[dict[str, Any]]]:
        """抽取每页的表格。

        PyMuPDF 自带的 ``Table.extract()`` 在某些 PDF 上会把
        ``0.812`` 拆成 ``0812`` 和 ``.``，所以这里只用它来定位表格结构
        （行、列的矩形范围），单元格内容改用 words 做几何命中填充。

        Returns:
            键为页码（1 起），值为该页的表格描述列表。
        """
        result: dict[int, list[dict[str, Any]]] = {}
        for index in range(doc.page_count):
            page = doc.load_page(index)
            try:
                finder = page.find_tables()
                tables = getattr(finder, "tables", None) or []
            except Exception:
                continue
            if not tables:
                continue

            try:
                words = page.get_text("words")
            except Exception:
                words = []

            collected: list[dict[str, Any]] = []
            for tbl in tables:
                rows: list[list[str]] = []
                for row in getattr(tbl, "rows", []) or []:
                    cells: list[str] = []
                    for cell_box in getattr(row, "cells", []) or []:
                        if cell_box is None:
                            cells.append("")
                            continue
                        cells.append(_words_in_box(words, cell_box))
                    rows.append(cells)
                rows = [r for r in rows if any(c.strip() for c in r)]
                if not rows:
                    continue
                collected.append(
                    {
                        "rows": rows,
                        "bbox": [round(float(v), 2) for v in getattr(tbl, "bbox", (0, 0, 0, 0))],
                        "visible_bbox": [
                            round(float(v), 4)
                            for v in pymupdf.Rect(
                                getattr(tbl, "bbox", (0, 0, 0, 0))
                            )
                            * page.rotation_matrix
                        ],
                        "page_width": float(page.rect.width),
                        "page_height": float(page.rect.height),
                        "rotation": int(page.rotation or 0),
                    }
                )
            if collected:
                result[index + 1] = collected
        return result

    @staticmethod
    def _estimate_body_size(pages: list[list[dict[str, Any]]]) -> float:
        """估算正文的典型字号。

        用字符数加权的字号中位数，比简单平均更稳。
        """
        samples: list[tuple[float, int]] = []
        for page in pages:
            for item in page["lines"]:
                length = len(item["text"].strip())
                if length:
                    samples.append((item["size"], length))
        if not samples:
            return 11.0
        samples.sort(key=lambda pair: pair[0])
        total = sum(weight for _, weight in samples)
        acc = 0
        for size, weight in samples:
            acc += weight
            if acc >= total / 2:
                return size
        return samples[-1][0]

    @staticmethod
    def _quality_report(
        *,
        doc_id: str,
        digest: str,
        pages: list[dict[str, Any]],
        blocks: list[Block],
        markdown: str,
        ocr_mode: str,
        min_useful_chars: int,
        ocr_duration: float,
        failures: list[dict[str, Any]],
        low_confidence: list[dict[str, Any]],
        low_text: list[dict[str, Any]],
        render_warnings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """构建有界、可复现的逐文档摄取质量报告。"""
        page_reports: list[dict[str, Any]] = []
        max_pages = 100
        max_warning_entries = 100
        for info in pages[:max_pages]:
            number = info["page"]
            page_blocks = [block for block in blocks if block.page == number]
            ocr_text = "".join(item["text"] for item in info["ocr_items"])
            has_native = bool(info["native_text"].strip())
            has_ocr = bool(info["ocr_items"])
            if info["render_failed"] and not has_native:
                source_method = "failed"
            elif info["ocr_failed"] and not has_native:
                source_method = "ocr_failed"
            elif info["ocr_attempted"] and not has_native and not has_ocr:
                source_method = "ocr_empty"
            elif has_native and has_ocr:
                source_method = "native+ocr"
            elif has_ocr:
                source_method = "ocr"
            elif has_native:
                source_method = "native"
            elif info["is_blank"]:
                source_method = "blank"
            else:
                source_method = "no_text"
            warnings = [entry["code"] for entry in low_text if entry["page"] == number]
            if any(entry["page"] == number for entry in low_confidence):
                warnings.append("ocr_low_confidence")
            if info["ocr_failed"]:
                warnings.append("ocr_failed")
            if info["render_failed"]:
                warnings.append("page_render_failed")
            if info["native_error"]:
                warnings.append("native_text_failed")
            if info["ocr_bbox_discarded"]:
                warnings.append("ocr_bbox_discarded")
            if info["ocr_empty_text_discarded"]:
                warnings.append("ocr_empty_text_discarded")
            if source_method == "no_text":
                warnings.append("text_not_extracted")
            valid_boxes = sum(
                1
                for block in page_blocks
                if block.locator
                and box_is_valid(
                    block.locator["bbox"], info["page_width"], info["page_height"]
                )
            ) if page_blocks else 0
            page_reports.append(
                {
                    "page": number,
                    "source_method": source_method,
                    "native_text_chars": len(info["native_text"]),
                    "native_useful_chars": info["native_useful_chars"],
                    "ocr_text_chars": len(ocr_text),
                    "ocr_line_count": len(info["ocr_items"]),
                    "ocr_bbox_discarded": info["ocr_bbox_discarded"],
                    "ocr_empty_text_discarded": info["ocr_empty_text_discarded"],
                    "text_chars": len(info["native_text"]) + len(ocr_text),
                    "block_count": len(page_blocks),
                    "page_width": round(info["page_width"], 4),
                    "page_height": round(info["page_height"], 4),
                    "rotation": info["rotation"],
                    "is_blank": info["is_blank"],
                    "visible_ink_fraction": info["visible_ink_fraction"],
                    "ocr_selected": info["ocr_selected"],
                    "ocr_attempted": info["ocr_attempted"],
                    "ocr_failed": info["ocr_failed"],
                    "ocr_error": info["ocr_error"],
                    "ocr_duration_seconds": info["ocr_duration_seconds"],
                    "native_error": info["native_error"],
                    "bbox_valid": valid_boxes == len(page_blocks),
                    "valid_bbox_count": valid_boxes,
                    "warnings": sorted(set(warnings)),
                }
            )
        native_pages = sum(1 for info in pages if info["native_text"].strip())
        blank_pages = sum(1 for info in pages if info["is_blank"])
        ocr_pages = sum(1 for info in pages if info["ocr_items"])
        ocr_lines = sum(len(info["ocr_items"]) for info in pages)
        ocr_empty = sum(
            1
            for info in pages
            if info["ocr_attempted"] and not info["ocr_failed"] and not info["ocr_items"]
        )
        ocr_bbox_discarded = sum(info["ocr_bbox_discarded"] for info in pages)
        ocr_empty_text_discarded = sum(
            info["ocr_empty_text_discarded"] for info in pages
        )
        partial = bool(
            failures
            or render_warnings
            or ocr_empty
            or ocr_bbox_discarded
            or ocr_empty_text_discarded
        )
        return {
            "schema_version": QUALITY_SCHEMA_VERSION,
            "doc_id": doc_id,
            "content_sha256": digest,
            "page_count": len(pages),
            "native_page_count": native_pages,
            "blank_page_count": blank_pages,
            "ocr_page_count": ocr_pages,
            "ocr_attempted_page_count": sum(1 for info in pages if info["ocr_attempted"]),
            "ocr_empty_page_count": ocr_empty,
            "ocr_bbox_discarded_count": ocr_bbox_discarded,
            "ocr_empty_text_discarded_count": ocr_empty_text_discarded,
            "ocr_failed_page_count": sum(1 for info in pages if info["ocr_failed"]),
            "render_failed_page_count": sum(
                1 for info in pages if info["render_failed"]
            ),
            "ocr_line_count": ocr_lines,
            "text_chars": len(markdown),
            "native_text_chars": sum(len(info["native_text"]) for info in pages),
            "ocr_text_chars": sum(
                len("".join(item["text"] for item in info["ocr_items"])) for info in pages
            ),
            "block_count": len(blocks),
            "ocr_duration_seconds": ocr_duration,
            "ocr_failures": [
                entry for entry in failures if entry["stage"] == "ocr"
            ][:max_warning_entries],
            "failures": failures[:max_warning_entries],
            "ocr_failures_truncated": sum(
                1 for entry in failures if entry["stage"] == "ocr"
            ) > max_warning_entries,
            "failures_truncated": len(failures) > max_warning_entries,
            "low_text_warnings": low_text[:max_warning_entries],
            "low_confidence_warnings": low_confidence[:max_warning_entries],
            "warnings_truncated": bool(
                len(low_text) > max_warning_entries
                or len(low_confidence) > max_warning_entries
                or len(failures) > max_warning_entries
                or len(render_warnings) > max_warning_entries
            ),
            "pages": page_reports,
            "pages_truncated": len(pages) > max_pages,
            "pages_omitted_count": max(0, len(pages) - max_pages),
            "parse_status": "partial" if partial else (
                "complete" if blocks or blank_pages == len(pages) else "failed"
            ),
            "parse_options": {
                "ocr": ocr_mode,
                "ocr_min_useful_chars": min_useful_chars,
            },
            "limitations": dict(OCR_LIMITATIONS),
        }

    @staticmethod
    def _fallback_title(headings: list[Heading], path: Path) -> str:
        """当 PDF 没有标题元数据时的兜底标题。"""
        for heading in headings:
            if heading.level == 1 and heading.text:
                return heading.text
        return path.stem

    @staticmethod
    def _ordered_page_items(
        page: list[dict[str, Any]],
        tables: list[dict[str, Any]],
    ) -> list[tuple[int, Any]]:
        """按真实阅读顺序合并一页的文本行与表格。

        单栏页面保持纵向顺序；双栏页面先读左栏再读右栏。跨栏标题、
        通栏表格等宽元素作为分隔符，避免把整页简单按 y 坐标交错。

        Args:
            page: 一页的文本行。
            tables: 一页的表格。

        Returns:
            ``(类型标记, 内容)`` 列表，类型 0 表示文本行，1 表示表格。
        """
        line_items: list[tuple[int, Any]] = []
        table_bboxes = [
            table.get("visible_bbox", table.get("bbox", [])) for table in tables
        ]
        for item in page:
            if LocalPdfBackend._inside_table(
                item.get("visible_bbox", item.get("bbox", [])), table_bboxes
            ):
                continue
            line_items.append((0, item))
        table_items = [(1, tbl) for tbl in tables]
        all_items = line_items + table_items
        if not all_items:
            return []

        width = max(
            [float(item.get("page_width", 0.0)) for _, item in line_items]
            + [
                float(item.get("visible_bbox", item.get("bbox", [0, 0, 0, 0]))[2])
                for _, item in all_items
            ]
            + [1.0]
        )

        def item_bbox(item: dict[str, Any]) -> list[float]:
            return item.get("visible_bbox", item.get("bbox", [0.0, 0.0, 0.0, 0.0]))

        # 在页面中部寻找一条纵向空白：左侧和右侧都有足够多文本行，
        # 且穿过这条线的文本行很少。通栏标题不参与投票。
        best_split: float | None = None
        best_score = -1.0
        sizes = sorted(
            float(item["size"]) for _, item in line_items if float(item.get("size", 0)) > 0
        )
        median_size = sizes[len(sizes) // 2] if sizes else 0.0
        start = int(width * 0.25)
        stop = int(width * 0.75)
        for split in range(start, stop + 1, 2):
            left = 0
            right = 0
            crossing = 0
            for _, item in line_items:
                x0, _, x1, _ = item_bbox(item)
                if x1 - x0 > width * 0.65:
                    continue
                if median_size and float(item.get("size", 0)) > median_size * 1.3:
                    continue
                if x1 <= split + 2:
                    left += 1
                elif x0 >= split - 2:
                    right += 1
                else:
                    crossing += 1
            if left < 3 or right < 3:
                continue
            score = min(left, right) - crossing
            if score > best_score:
                best_score = score
                best_split = float(split)

        if best_split is None or best_score < 2:
            return sorted(all_items, key=lambda pair: (item_bbox(pair[1])[1], pair[0]))

        def is_full_width(item: dict[str, Any]) -> bool:
            """判断文本行或表格是否通栏。"""
            x0, _, x1, _ = item_bbox(item)
            return (
                (x0 < best_split - 4 and x1 > best_split + 4)
                or (x1 - x0) > width * 0.65
            )

        # 通栏元素把页面切成若干纵向区段；每个区段内部再按栏排序。
        sections: list[list[tuple[int, Any]]] = []
        current: list[tuple[int, Any]] = []
        for kind, item in sorted(
            all_items, key=lambda pair: (item_bbox(pair[1])[1], pair[0])
        ):
            if is_full_width(item):
                if current:
                    sections.append(current)
                current = [(kind, item)]
            else:
                current.append((kind, item))
        if current:
            sections.append(current)

        ordered: list[tuple[int, Any]] = []
        for section in sections:
            full: list[tuple[int, Any]] = []
            left: list[tuple[int, Any]] = []
            right: list[tuple[int, Any]] = []
            for kind, item in section:
                if is_full_width(item):
                    full.append((kind, item))
                    continue
                center_x = (item_bbox(item)[0] + item_bbox(item)[2]) / 2
                if center_x < best_split:
                    left.append((kind, item))
                else:
                    right.append((kind, item))
            ordered.extend(sorted(full, key=lambda pair: item_bbox(pair[1])[1]))
            ordered.extend(sorted(left, key=lambda pair: item_bbox(pair[1])[1]))
            ordered.extend(sorted(right, key=lambda pair: item_bbox(pair[1])[1]))
        return ordered

    def _assemble(
        self,
        pages: list[dict[str, Any]],
        tables: dict[int, list[dict[str, Any]]],
        body_size: float,
        *,
        doc_id: str | None = None,
        content_sha256: str | None = None,
    ) -> tuple[str, list[Heading], list[Block]]:
        """把页面数据组装成 Markdown + 标题 + 块。

        Args:
            pages: 每页的文本行。
            tables: 每页的表格。
            body_size: 正文典型字号。
            doc_id: 源定位中的文档标识。
            content_sha256: 源文件内容摘要。

        Returns:
            ``(markdown, headings, blocks)``。
        """
        md_parts: list[str] = []
        headings: list[Heading] = []
        blocks: list[Block] = []
        block_ordinal = 0
        heading_path: list[str] = []
        char_cursor = 0
        source_sha256 = content_sha256 or ""

        # 首页最大字号的那一行视为文档标题，正文标题层级整体下移一级。
        title_line = self._detect_title_line(pages, body_size)
        level_shift = 1 if title_line is not None else 0

        def emit(text: str) -> None:
            """把一段文本追加到 Markdown 并推进字符游标。"""
            nonlocal char_cursor
            md_parts.append(text)
            char_cursor += len(text)

        def emit_block(
            text: str,
            prefix: str,
            suffix: str,
            kind: str,
            page: int,
            *,
            bbox: list[float] | None = None,
            provenance: str | None = None,
            ocr_item: dict[str, Any] | None = None,
        ) -> tuple[int, int]:
            """输出一个块，并让块的字符区间精确指向正文本身。

            块文本与 Markdown 里带前后缀的写法不一致时，直接用偏移计算会差几个字符。
            这里显式记录正文在 Markdown 中的起止位置，保证
            ``markdown[char_start:char_end]`` 恰好等于块文本——引用定位依赖这个性质。

            Args:
                text: 块的纯文本。
                prefix: 紧贴正文之前的前缀（例如 ``"\\n$$ "``）。
                suffix: 紧贴正文之后的后缀（例如 ``" $$\\n\\n"``）。
                kind: 块类型。
                page: 页码。
                bbox: 可见页面点坐标。
                provenance: native_text、native_table、native_equation 或 ocr。
                ocr_item: OCR 行元数据。

            Returns:
                正文在 Markdown 中的 ``(起始, 结束)`` 字符偏移。
            """
            nonlocal block_ordinal
            emit(prefix)
            start = char_cursor
            emit(text)
            end = char_cursor
            emit(suffix)
            locator = None
            if doc_id and bbox is not None:
                page_info = pages[page - 1]
                locator = make_pdf_locator(
                    content_sha256=source_sha256,
                    doc_id=doc_id,
                    page=page,
                    page_width=page_info["page_width"],
                    page_height=page_info["page_height"],
                    rotation=page_info["rotation"],
                    bbox=bbox,
                    provenance=provenance or "native_text",
                    ordinal=block_ordinal,
                    ocr_line_id=(ocr_item or {}).get("ocr_line_id"),
                    ocr_group_id=(ocr_item or {}).get("ocr_group_id"),
                )
            blocks.append(
                Block(
                    text=text,
                    page=page,
                    char_start=start,
                    char_end=end,
                    heading_path=list(heading_path),
                    kind=kind,
                    bbox=list(bbox) if bbox is not None else None,
                    confidence=(ocr_item or {}).get("confidence"),
                    locator=locator,
                )
            )
            block_ordinal += 1
            return start, end

        for page_index, page in enumerate(pages, start=1):
            page_tables = tables.get(page_index, [])
            page_width = page["page_width"]
            page_height = page["page_height"]

            current_para: list[str] = []
            paragraph_boxes: list[list[float]] = []

            def flush_paragraph() -> None:
                """把累积的正文行刷成一个块。"""
                nonlocal current_para
                if not current_para:
                    return
                boxes = list(paragraph_boxes)
                paragraph_boxes.clear()
                text = _normalize_ws(" ".join(current_para))
                current_para = []
                if not text:
                    return
                bbox = [
                    min(box[0] for box in boxes),
                    min(box[1] for box in boxes),
                    max(box[2] for box in boxes),
                    max(box[3] for box in boxes),
                ]
                emit_block(
                    text,
                    "",
                    "\n\n",
                    "text",
                    page_index,
                    bbox=bbox,
                    provenance="native_text",
                )

            def emit_table(tbl: dict[str, Any]) -> None:
                """把一个表格渲染进 Markdown 并登记为块。"""
                md_table = self._render_table(tbl["rows"])
                if not md_table:
                    return
                flush_paragraph()
                emit_block(
                    md_table,
                    "\n",
                    "\n\n",
                    "table",
                    page_index,
                    bbox=tbl["visible_bbox"],
                    provenance="native_table",
                )

            # 文本行与表格按真实阅读顺序归并：单栏按纵向，双栏先左栏后右栏。
            items = self._ordered_page_items(page["lines"], page_tables)

            for kind_flag, payload in items:
                if kind_flag == 1:
                    emit_table(payload)
                    continue

                item = payload
                raw = item["text"]
                numbering, stripped = _split_numbering(raw)

                # 文档标题行：单独作为 H1 输出，并从正文里剔除。
                if title_line is not None and item is title_line:
                    flush_paragraph()
                    text = _normalize_ws(stripped)
                    h_start, _ = emit_block(
                        text,
                        "\n# ",
                        "\n\n",
                        "text",
                        page_index,
                        bbox=item["visible_bbox"],
                        provenance="native_text",
                    )
                    headings.append(
                        Heading(level=1, text=text, page=page_index, char_start=h_start)
                    )
                    heading_path = [text]
                    continue

                level = self._guess_heading_level(
                    stripped, item["size"], body_size, item["bold"], numbering
                )

                if level is not None:
                    flush_paragraph()
                    text = _normalize_ws(stripped)
                    level = min(level + level_shift, 6)
                    hashes = "#" * level
                    h_start, _ = emit_block(
                        text,
                        f"\n{hashes} ",
                        "\n\n",
                        "text",
                        page_index,
                        bbox=item["visible_bbox"],
                        provenance="native_text",
                    )
                    headings.append(
                        Heading(level=level, text=text, page=page_index, char_start=h_start)
                    )
                    del heading_path[level - 1 :]
                    heading_path.append(text)
                    continue

                # 公式单独成块，不与正文混在一起。
                line_text = _normalize_ws(raw)
                if self._is_equation(line_text):
                    flush_paragraph()
                    emit_block(
                        line_text,
                        "\n$$ ",
                        " $$\n\n",
                        "equation",
                        page_index,
                        bbox=item["visible_bbox"],
                        provenance="native_equation",
                    )
                    continue

                current_para.append(raw.strip())
                paragraph_boxes.append(item["visible_bbox"])

            flush_paragraph()
            for item in page["ocr_items"]:
                emit_block(
                    item["text"],
                    "",
                    "\n\n",
                    "text",
                    page_index,
                    bbox=item["bbox"],
                    provenance="ocr",
                    ocr_item=item,
                )

        # 去掉首尾空白，但开头被去掉几个字符，所有字符偏移都要同步平移，
        # 否则 ``markdown[char_start:char_end]`` 就对不上块文本了。
        joined = "".join(md_parts)
        stripped = joined.strip()
        lead = len(joined) - len(joined.lstrip())
        if lead:
            for b in blocks:
                b.char_start -= lead
                b.char_end -= lead
            for h in headings:
                h.char_start -= lead

        markdown = stripped + "\n"
        return markdown, headings, blocks

    @staticmethod
    def _detect_title_line(
        pages: list[dict[str, Any]], body_size: float
    ) -> dict[str, Any] | None:
        """识别文档标题行。

        判据：首页上字号明显大于正文的行，且只取最靠上的那一行。

        Args:
            pages: 每页的文本行。
            body_size: 正文典型字号。

        Returns:
            标题行，识别不到返回 ``None``。
        """
        if not pages:
            return None
        first = pages[0]["lines"]
        if not first:
            return None
        biggest = max(item["size"] for item in first)
        if biggest < body_size * 1.5:
            return None
        candidates = [item for item in first if item["size"] >= biggest - 0.5]
        return candidates[0] if candidates else None

    @staticmethod
    def _guess_heading_level(
        text: str,
        size: float,
        body_size: float,
        bold: bool,
        numbering: str | None,
    ) -> int | None:
        """根据字号、加粗与编号推测标题层级，不是标题则返回 ``None``。

        Args:
            text: 行的文本。
            size: 该行字号。
            body_size: 正文的典型字号。
            bold: 是否加粗。
            numbering: 匹配到的章节编号，例如 ``"3.1"``。

        Returns:
            标题层级（1 起），或 ``None`` 表示这是正文。
        """
        stripped = text.strip()
        if not stripped:
            return None

        # 数学符号密集的行是公式碎片，不是章节标题。
        if any(ch in _MATH_SYMBOLS for ch in stripped):
            return None

        # 标题要由"有意义的字符"主导，否则像 "+ 22" 这种碎片会被误判。
        meaningful = sum(1 for ch in stripped if _MEANINGFUL.search(ch))
        if meaningful / max(len(stripped), 1) < _MEANINGFUL_RATIO:
            return None

        # 有编号的行优先认定为标题，编号的段数决定层级。
        if numbering:
            depth = numbering.rstrip(".").count(".") + 1
            return max(1, min(depth, 6))

        if len(stripped) > _HEADING_MAX_LEN:
            return None
        if stripped[-1] in _SENTENCE_END:
            return None

        is_bigger = size >= body_size * _HEADING_SIZE_RATIO
        is_bold = bold and size >= body_size * 0.95
        if not (is_bigger or is_bold):
            return None

        # 相对正文的倍数映射到层级，最多 4 级。
        if body_size <= 0:
            return 1
        ratio = size / body_size
        if ratio >= 1.8:
            return 1
        if ratio >= 1.45:
            return 2
        if ratio >= 1.25:
            return 3
        return 4

    @staticmethod
    def _inside_table(bbox: list[float], table_bboxes: list[list[float]]) -> bool:
        """判断一个文本行是否落在某个表格区域内。

        Args:
            bbox: 文本行坐标 ``[x0, y0, x1, y1]``。
            table_bboxes: 表格坐标列表。

        Returns:
            是否在表格内。
        """
        if len(bbox) < 4:
            return False
        x0, y0, x1, y1 = bbox[:4]
        for tb in table_bboxes:
            if len(tb) < 4:
                continue
            tx0, ty0, tx1, ty1 = tb[:4]
            cx = (x0 + x1) / 2
            cy = (y0 + y1) / 2
            if tx0 - 2 <= cx <= tx1 + 2 and ty0 - 2 <= cy <= ty1 + 2:
                return True
        return False

    @staticmethod
    def _is_equation(text: str) -> bool:
        """判断一段文本是否疑似独立公式。

        判据：不含中文、不太长、含公式特征符号、且数学符号密度达到阈值。
        密度阈值是关键——只含一个等号的英文句子（如 ``x = 5``）密度不足，
        真正的公式行（``L = alpha * L_ce + beta * L_kd``）才会通过。
        """
        if not text or _CHINESE.search(text):
            return False
        if len(text) > 300 or len(text) < 3:
            return False
        if _PROSE_PATTERN.search(text) or _NON_EQUATION_RE.search(text):
            return False
        if _CODE_PATTERN.search(text):
            return False
        if text.endswith("-"):
            return False
        if _LATEX_NON_MATH_RE.search(text):
            return False
        if _LATEX_MARKER.search(text):
            return True

        math_count = len(_MATH_CHARS.findall(text))
        if math_count == 0:
            return False
        density = math_count / len(text)
        if density < _EQUATION_DENSITY:
            return False
        # 至少有一个强数学符号，避免把 URL、破折号、斜杠等误判为公式。
        if not _STRONG_MATH_CHARS.search(text):
            return False
        return math_count >= 2

    @staticmethod
    def _render_table(rows: list[list[str]]) -> str:
        """把二维数组渲染成 Markdown 表格。"""
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        padded = [row + [""] * (width - len(row)) for row in rows]
        header = padded[0]
        body = padded[1:] if len(padded) > 1 else []
        lines = ["| " + " | ".join(header) + " |"]
        lines.append("| " + " | ".join(["---"] * width) + " |")
        for row in body:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)


def _words_in_box(words: list[tuple], box: tuple[float, ...]) -> str:
    """取出落在矩形框内的词并按阅读顺序拼成文本。

    Args:
        words: PyMuPDF ``get_text("words")`` 的结果，每项为
            ``(x0, y0, x1, y1, word, block_no, line_no, word_no)``。
        box: 目标矩形 ``(x0, y0, x1, y1)``。

    Returns:
        拼接后的单元格文本，没有命中时返回空串。
    """
    if len(box) < 4:
        return ""
    bx0, by0, bx1, by1 = box[:4]
    picked = [
        w
        for w in words
        if w[0] >= bx0 - 1.5 and w[2] <= bx1 + 1.5 and w[1] >= by0 - 1.5 and w[3] <= by1 + 1.5
    ]
    if not picked:
        return ""
    picked.sort(key=lambda w: (round(w[1], 1), w[0]))
    return " ".join(w[4] for w in picked).strip()
