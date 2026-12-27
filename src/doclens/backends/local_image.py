# -*- coding: utf-8 -*-
"""本地图片文字识别后端。

图片先经过自动内容门禁：空白、非文字或文字过少的图片不会进入索引。
文字图片使用 RapidOCR 识别，并保留原图 bbox 与置信度，随后转换成与 PDF
相同的 ``ParsedDocument`` / ``Block``，复用现有检索与引用链路。
"""

from __future__ import annotations

import hashlib
import re
import statistics
import time
import threading
import unicodedata
from pathlib import Path
from typing import Any

from ..models import Block, Heading, ParsedDocument
from .base import BackendError

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
_MAX_PIXELS = 40_000_000
_MAX_SIDE = 10_000


class NonTextImageError(BackendError):
    """图片未通过自动文字门禁，不应进入索引。"""

    def __init__(
        self,
        message: str,
        *,
        classification: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, stage="image_classification")
        self.classification = classification
        self.details = details or {}


def is_image_path(source: str | Path) -> bool:
    """根据扩展名判断是否为支持的图片格式。"""
    return Path(source).suffix.lower() in IMAGE_SUFFIXES


def _clean_text(value: Any) -> str:
    """归一化 OCR 文本，保证字符偏移与块文本一致。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("\r", "\n").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _bbox_from_points(points: Any) -> list[float]:
    """把 RapidOCR 的四点坐标转换为 ``[x0, y0, x1, y1]``。"""
    xs = [float(point[0]) for point in points]
    ys = [float(point[1]) for point in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def _reading_order(items: list[dict[str, Any]], width: int, height: int) -> list[dict[str, Any]]:
    """对 OCR 块做稳定的阅读顺序排序。

    单栏图片按行排序；明显的左右双栏先左后右，避免逐行交错。
    """
    if not items:
        return []
    heights = [max(1.0, item["bbox"][3] - item["bbox"][1]) for item in items]
    typical = statistics.median(heights)

    # 简单双栏检测：中缝两侧都有足够文本块，且穿过中缝的块很少。
    if width > height * 1.25:
        split = width / 2
        left = [item for item in items if item["bbox"][2] <= split]
        right = [item for item in items if item["bbox"][0] >= split]
        crossing = [item for item in items if item["bbox"][0] < split < item["bbox"][2]]
        if len(left) >= 3 and len(right) >= 3 and len(crossing) <= 1:
            return _reading_order(left, int(split), height) + _reading_order(
                right, int(width - split), height
            )

    ordered = sorted(items, key=lambda item: (item["bbox"][1], item["bbox"][0]))
    lines: list[list[dict[str, Any]]] = []
    line_centers: list[float] = []
    for item in ordered:
        center = (item["bbox"][1] + item["bbox"][3]) / 2
        target = None
        for index, line_center in enumerate(line_centers):
            if abs(center - line_center) <= max(4.0, typical * 0.55):
                target = index
                break
        if target is None:
            lines.append([item])
            line_centers.append(center)
        else:
            lines[target].append(item)
            line_centers[target] = (line_centers[target] * (len(lines[target]) - 1) + center) / len(
                lines[target]
            )
    lines.sort(key=lambda line: min(item["bbox"][1] for item in line))
    return [item for line in lines for item in sorted(line, key=lambda item: item["bbox"][0])]


def classify_ocr(items: list[dict[str, Any]], width: int, height: int) -> dict[str, Any]:
    """根据 OCR 结果自动判断图片是否适合作为文字文档入库。"""
    cleaned = [item for item in items if item["text"].strip()]
    char_count = sum(len(re.sub(r"\s", "", item["text"])) for item in cleaned)
    line_count = len(cleaned)
    longest = max((len(re.sub(r"\s", "", item["text"])) for item in cleaned), default=0)
    mean_confidence = (
        sum(float(item["confidence"]) for item in cleaned) / len(cleaned)
        if cleaned
        else 0.0
    )
    area = sum(
        max(0.0, item["bbox"][2] - item["bbox"][0])
        * max(0.0, item["bbox"][3] - item["bbox"][1])
        for item in cleaned
    )
    coverage = area / max(1, width * height)

    if char_count < 6 or line_count == 0:
        classification = "non_text"
        should_index = False
        reason = "未检测到足够文字，已自动跳过"
    elif char_count >= 12 and (line_count >= 2 or longest >= 16) and mean_confidence >= 0.55:
        classification = "text_image"
        should_index = True
        reason = "检测到文字图片，自动建立索引"
    else:
        classification = "uncertain"
        should_index = char_count >= 8 and mean_confidence >= 0.35
        reason = (
            "文字较少或置信度偏低，仍按文字图片入库并保留警告"
            if should_index
            else "文字置信度不足，已自动跳过"
        )

    return {
        "classification": classification,
        "should_index": should_index,
        "reason": reason,
        "text_chars": char_count,
        "line_count": line_count,
        "longest_line": longest,
        "mean_confidence": round(mean_confidence, 4),
        "text_coverage": round(coverage, 4),
    }


class LocalImageBackend:
    """使用 RapidOCR 的本地图片解析后端。"""

    name = "local"
    _shared_ocr: Any = None
    _shared_lock = threading.RLock()

    def _get_ocr(self) -> Any:
        """延迟加载并共享 RapidOCR，避免每张图片都重新加载模型。"""
        with self._shared_lock:
            if self._shared_ocr is None:
                try:
                    from rapidocr_onnxruntime import RapidOCR
                except ImportError as exc:  # pragma: no cover - 取决于可选依赖
                    raise BackendError(
                        "未安装 RapidOCR，请先执行: pip install -e '.[ocr]'",
                        stage="import",
                    ) from exc
                self._shared_ocr = RapidOCR()
            return self._shared_ocr

    @staticmethod
    def _load_and_preprocess(source: Path) -> tuple[Any, int, int, float, float, list[str]]:
        """读取图片并做轻量预处理，返回处理后的 BGR 数组和缩放信息。"""
        try:
            from PIL import Image, ImageOps
            import cv2
            import numpy as np
        except ImportError as exc:  # pragma: no cover - 取决于可选依赖
            raise BackendError(
                "图片识别需要 Pillow / OpenCV，请先执行: pip install -e '.[ocr]'",
                stage="import",
            ) from exc

        try:
            with Image.open(source) as raw:
                image = ImageOps.exif_transpose(raw).convert("RGB")
        except Exception as exc:
            raise BackendError(f"图片解析失败: {exc}", stage="open") from exc

        width, height = image.size
        if width < 16 or height < 16:
            raise BackendError("图片尺寸过小，无法识别", stage="validate")
        if width > _MAX_SIDE or height > _MAX_SIDE or width * height > _MAX_PIXELS:
            raise BackendError("图片尺寸超过安全上限", stage="validate")

        steps: list[str] = []
        array = np.array(image)
        gray = cv2.cvtColor(array, cv2.COLOR_RGB2GRAY)
        blur_score = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        max_side = max(width, height)
        scale = 1.0
        if max_side > 2400:
            scale = 2400 / max_side
            steps.append("downscale")
        elif max_side < 1400:
            scale = min(1.8, 1400 / max_side)
            steps.append("upscale")

        if scale != 1.0:
            array = cv2.resize(
                array,
                (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA,
            )
        processed_height, processed_width = array.shape[:2]
        sx = processed_width / width
        sy = processed_height / height

        gray = cv2.cvtColor(array, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        if blur_score < 120:
            blurred = cv2.GaussianBlur(enhanced, (0, 0), 1.0)
            enhanced = cv2.addWeighted(enhanced, 1.6, blurred, -0.6, 0)
            steps.append("deblur_sharpen")
        steps.append("clahe")
        bgr = cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)
        return bgr, width, height, sx, sy, steps

    def _run_ocr(self, image: Any) -> list[dict[str, Any]]:
        """执行 OCR 并归一化输出；测试中可 monkeypatch 此方法。"""
        with self._shared_lock:
            result, _elapsed = self._get_ocr()(image)
        items: list[dict[str, Any]] = []
        for row in result or []:
            if not isinstance(row, (list, tuple)) or len(row) < 3:
                continue
            text = _clean_text(row[1])
            if not text:
                continue
            items.append(
                {
                    "text": text,
                    "bbox": _bbox_from_points(row[0]),
                    "confidence": round(float(row[2]), 6),
                }
            )
        return items

    def inspect(self, source: str | Path, *, title: str | None = None) -> dict[str, Any]:
        """自动检查图片内容并返回 OCR 结果，不写入索引。"""
        path = Path(source).expanduser()
        if not path.is_file():
            raise BackendError(f"文件不存在: {path}", stage="open")
        if not is_image_path(path):
            raise BackendError("不支持的图片格式", stage="validate")

        started = time.perf_counter()
        image, width, height, sx, sy, steps = self._load_and_preprocess(path)
        raw_items = self._run_ocr(image)
        items: list[dict[str, Any]] = []
        for item in raw_items:
            x0, y0, x1, y1 = item["bbox"]
            items.append(
                {
                    "text": item["text"],
                    "bbox": [
                        round(x0 / sx, 2),
                        round(y0 / sy, 2),
                        round(x1 / sx, 2),
                        round(y1 / sy, 2),
                    ],
                    "confidence": item["confidence"],
                }
            )
        items = _reading_order(items, width, height)
        classification = classify_ocr(items, width, height)
        return {
            "source_kind": "image",
            "title": title or path.stem,
            "width": width,
            "height": height,
            "classification": classification,
            "blocks": items,
            "preprocessing": steps,
            "elapsed": round(time.perf_counter() - started, 3),
        }

    def parse(self, source: str, *, title: str | None = None) -> ParsedDocument:
        """把通过门禁的文字图片转换成统一文档模型。"""
        path = Path(source).expanduser()
        inspection = self.inspect(path, title=title)
        gate = inspection["classification"]
        if not gate["should_index"]:
            raise NonTextImageError(
                gate["reason"],
                classification=gate["classification"],
                details=inspection,
            )

        doc_title = inspection["title"]
        blocks: list[Block] = []
        cursor = 0
        for item in inspection["blocks"]:
            text = item["text"]
            blocks.append(
                Block(
                    text=text,
                    page=1,
                    char_start=cursor,
                    char_end=cursor + len(text),
                    heading_path=[doc_title],
                    kind="text",
                    bbox=item["bbox"],
                    confidence=item["confidence"],
                )
            )
            cursor += len(text) + 2  # 块之间用两个换行分隔
        markdown = "\n\n".join(block.text for block in blocks)

        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return ParsedDocument(
            doc_id=digest[:16],
            title=doc_title,
            markdown=markdown,
            headings=[Heading(level=1, text=doc_title, page=1, char_start=0)],
            blocks=blocks,
            page_count=1,
            backend=self.name,
            meta={
                "source_kind": "image",
                "page_sizes": {"1": [inspection["width"], inspection["height"]]},
                "ocr": {
                    "engine": "rapidocr_onnxruntime",
                    "classification": gate["classification"],
                    "should_index": True,
                    "reason": gate["reason"],
                    "text_chars": gate["text_chars"],
                    "line_count": gate["line_count"],
                    "mean_confidence": gate["mean_confidence"],
                    "text_coverage": gate["text_coverage"],
                    "preprocessing": inspection["preprocessing"],
                },
            },
        )
