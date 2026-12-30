# -*- coding: utf-8 -*-
"""Stable source locators and bounded ingestion-quality helpers."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any


LOCATOR_SCHEMA_VERSION = 1
QUALITY_SCHEMA_VERSION = 1
PDF_COORDINATE_SPACE = "pdf_visible_page_normalized_top_left"
OCR_CONFIDENCE_WARNING_THRESHOLD = 0.6
OCR_LOW_CONFIDENCE_WARNING = "ocr_low_confidence"
OCR_LIMITATIONS = {
    "mathematical_symbol_accuracy": "unmeasured",
    "handwriting_accuracy": "unmeasured",
    "confidence_note": "OCR confidence is not a correctness guarantee.",
}


def normalize_ocr_mode(mode: str) -> str:
    """Validate the PDF OCR fallback policy."""
    normalized = str(mode or "off").strip().lower()
    if normalized not in {"off", "auto", "all"}:
        raise ValueError("ocr 必须是 off、auto 或 all")
    return normalized


def normalize_min_useful_chars(value: int) -> int:
    """Validate the auto-fallback text threshold."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("ocr_min_useful_chars 必须是非负整数")
    return value


def useful_text_char_count(text: str) -> int:
    """Count visible letters and digits, excluding whitespace and punctuation."""
    return sum(1 for char in text if char.isalnum())


def clip_box(
    box: Any,
    width: float,
    height: float,
    *,
    rotation: int | None = None,
) -> list[float]:
    """Clip an axis-aligned box to a visible PDF page and validate its geometry."""
    if width <= 0 or height <= 0 or not isinstance(box, (list, tuple)) or len(box) != 4:
        return [0.0, 0.0, 0.0, 0.0]
    try:
        values = [float(value) for value in box]
    except (TypeError, ValueError):
        return [0.0, 0.0, 0.0, 0.0]
    if not all(math.isfinite(value) for value in values):
        return [0.0, 0.0, 0.0, 0.0]
    x0, y0, x1, y1 = values
    x0, x1 = sorted((max(0.0, min(width, x0)), max(0.0, min(width, x1))))
    y0, y1 = sorted((max(0.0, min(height, y0)), max(0.0, min(height, y1))))
    result = [round(value, 4) for value in (x0, y0, x1, y1)]
    if rotation is not None and rotation % 360:
        result = [round(value * 100) / 100 for value in result]
    return result


def box_is_valid(box: Any, width: float, height: float) -> bool:
    """Return whether a box has positive area inside the page bounds."""
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return False
    try:
        x0, y0, x1, y1 = (float(value) for value in box)
    except (TypeError, ValueError):
        return False
    return (
        all(math.isfinite(value) for value in (x0, y0, x1, y1))
        and 0 <= x0 < x1 <= width + 1e-6
        and 0 <= y0 < y1 <= height + 1e-6
    )


def make_pdf_locator(
    *,
    content_sha256: str,
    doc_id: str,
    page: int,
    page_width: float,
    page_height: float,
    rotation: int,
    bbox: Any,
    provenance: str,
    ordinal: int,
    ocr_line_id: str | None = None,
    ocr_group_id: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic, resizing-stable locator for a PDF source region."""
    page_width = round(float(page_width), 4)
    page_height = round(float(page_height), 4)
    if page_width <= 0 or page_height <= 0 or not isinstance(bbox, (list, tuple)):
        bbox = [page_width / 2, page_height / 2, page_width / 2, page_height / 2]
    clipped = clip_box(bbox, page_width, page_height, rotation=rotation)
    valid = box_is_valid(clipped, page_width, page_height)
    normalized = (
        [
            round(clipped[0] / page_width, 8),
            round(clipped[1] / page_height, 8),
            round(clipped[2] / page_width, 8),
            round(clipped[3] / page_height, 8),
        ]
        if valid
        else None
    )
    identity = {
        "schema_version": LOCATOR_SCHEMA_VERSION,
        "doc_id": doc_id,
        "content_sha256": content_sha256,
        "page": page,
        "page_width": page_width,
        "page_height": page_height,
        "rotation": int(rotation or 0),
        "provenance": provenance,
        "bbox": clipped,
        "normalized_bbox": normalized,
        "ocr_line_id": ocr_line_id,
        "ocr_group_id": ocr_group_id,
        "ordinal": ordinal,
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()[:24]
    locator = {
        "schema_version": LOCATOR_SCHEMA_VERSION,
        "locator_id": f"loc_{digest}",
        "doc_id": doc_id,
        "content_sha256": content_sha256,
        "page": page,
        "page_width": page_width,
        "page_height": page_height,
        "rotation": int(rotation or 0),
        "bbox": clipped,
        "bbox_valid": valid,
        "normalized_bbox": normalized,
        "coordinate_space": PDF_COORDINATE_SPACE,
        "provenance": provenance,
        "ordinal": ordinal,
        "page_url": f"/documents/{doc_id}/source#page={page}",
    }
    if ocr_line_id:
        locator["ocr_line_id"] = ocr_line_id
    if ocr_group_id:
        locator["ocr_group_id"] = ocr_group_id
    return locator


def locator_provenance(locator: Any) -> str | None:
    """Read provenance without trusting malformed locator payloads."""
    if isinstance(locator, dict):
        value = locator.get("provenance")
        return value if isinstance(value, str) else None
    return None


def validate_pdf_locator(
    locator: Any,
    *,
    page: int | None = None,
    doc_id: str | None = None,
    content_sha256: str | None = None,
    page_count: int | None = None,
) -> tuple[bool, list[str]]:
    """Validate a persisted PDF locator against its block and document version."""
    if not isinstance(locator, dict):
        return False, ["locator_missing"]
    errors: list[str] = []
    try:
        _locator_id(locator)
    except (TypeError, ValueError):
        return False, ["locator_id_invalid"]
    if locator.get("schema_version") != LOCATOR_SCHEMA_VERSION:
        errors.append("locator_schema_unsupported")
    if locator.get("coordinate_space") != PDF_COORDINATE_SPACE:
        errors.append("locator_coordinate_space_invalid")
    if not isinstance(locator.get("locator_id"), str) or not locator["locator_id"]:
        errors.append("locator_id_missing")
    if page is not None and locator.get("page") != page:
        errors.append("locator_page_mismatch")
    if doc_id is not None and locator.get("doc_id") != doc_id:
        errors.append("locator_document_mismatch")
    if content_sha256 and locator.get("content_sha256") != content_sha256:
        errors.append("locator_source_hash_mismatch")
    width = locator.get("page_width")
    height = locator.get("page_height")
    bbox = locator.get("bbox")
    if (
        not isinstance(width, (int, float))
        or isinstance(width, bool)
        or not isinstance(height, (int, float))
        or isinstance(height, bool)
        or width <= 0
        or height <= 0
        or not box_is_valid(bbox, float(width), float(height))
    ):
        errors.append("locator_bbox_invalid")
    normalized = locator.get("normalized_bbox")
    if (
        not isinstance(normalized, (list, tuple))
        or len(normalized) != 4
        or not all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and 0 <= value <= 1
            for value in normalized
        )
        or not normalized[0] < normalized[2]
        or not normalized[1] < normalized[3]
    ):
        errors.append("locator_normalized_bbox_invalid")
    elif not errors and (
        abs(normalized[0] - float(bbox[0]) / width) > 0.000051 / width + 1e-8
        or abs(normalized[1] - float(bbox[1]) / height) > 0.000051 / height + 1e-8
        or abs(normalized[2] - float(bbox[2]) / width) > 0.000051 / width + 1e-8
        or abs(normalized[3] - float(bbox[3]) / height) > 0.000051 / height + 1e-8
    ):
        errors.append("locator_normalized_bbox_mismatch")
    page = locator.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        errors.append("locator_page_invalid")
    elif page_count is not None and page > page_count:
        errors.append("locator_page_out_of_range")
    rotation = locator.get("rotation")
    if not isinstance(rotation, int) or isinstance(rotation, bool) or rotation not in {0, 90, 180, 270}:
        errors.append("locator_rotation_invalid")
    ordinal = locator.get("ordinal")
    if not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 0:
        errors.append("locator_ordinal_invalid")
    if locator.get("bbox_valid") is not True:
        errors.append("locator_bbox_invalid")
    if locator.get("provenance") not in {"native_text", "native_table", "native_equation", "ocr"}:
        errors.append("locator_provenance_invalid")
    if locator.get("locator_id") != _locator_id(locator):
        errors.append("locator_id_mismatch")
    expected_url = None
    if isinstance(locator.get("doc_id"), str) and isinstance(page, int) and not isinstance(page, bool):
        expected_url = f"/documents/{locator['doc_id']}/source#page={page}"
    if locator.get("page_url") != expected_url:
        errors.append("locator_page_url_invalid")
    return not errors, errors


def _locator_id(locator: dict[str, Any]) -> str:
    """Recompute the canonical locator identifier from its identity fields."""
    identity = {
        key: locator.get(key)
        for key in (
            "schema_version",
            "doc_id",
            "content_sha256",
            "page",
            "page_width",
            "page_height",
            "rotation",
            "provenance",
            "bbox",
            "normalized_bbox",
            "ocr_line_id",
            "ocr_group_id",
            "ordinal",
        )
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()[:24]
    return f"loc_{digest}"
