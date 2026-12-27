# -*- coding: utf-8 -*-
"""图片 OCR 后端与自动内容门禁测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from doclens.backends.local_image import (
    LocalImageBackend,
    NonTextImageError,
    classify_ocr,
)


def _item(text: str, confidence: float = 0.95, bbox=None):
    return {
        "text": text,
        "confidence": confidence,
        "bbox": bbox or [10.0, 10.0, 200.0, 40.0],
    }


def _fake_backend(monkeypatch: pytest.MonkeyPatch, items: list[dict]) -> LocalImageBackend:
    backend = LocalImageBackend()
    monkeypatch.setattr(
        backend,
        "_load_and_preprocess",
        lambda source: (object(), 1000, 500, 1.0, 1.0, ["clahe"]),
    )
    monkeypatch.setattr(backend, "_run_ocr", lambda image: items)
    return backend


def test_classify_text_image() -> None:
    gate = classify_ocr(
        [
            _item("这是第一行文字"),
            _item("这是第二行文字"),
        ],
        1000,
        500,
    )
    assert gate["classification"] == "text_image"
    assert gate["should_index"] is True


def test_classify_non_text_image() -> None:
    gate = classify_ocr([], 1000, 500)
    assert gate["classification"] == "non_text"
    assert gate["should_index"] is False


def test_classify_uncertain_image() -> None:
    gate = classify_ocr([_item("short text", confidence=0.3)], 1000, 500)
    assert gate["classification"] == "uncertain"
    assert gate["should_index"] is False


def test_parse_image_preserves_offsets_and_bbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "shot.png"
    source.write_bytes(b"fake-image")
    backend = _fake_backend(
        monkeypatch,
        [
            _item("Hello DocLens", bbox=[10, 10, 300, 50]),
            _item("第二行文字", bbox=[10, 70, 260, 110]),
        ],
    )

    doc = backend.parse(str(source), title="截图")

    assert doc.meta["source_kind"] == "image"
    assert doc.page_count == 1
    assert len(doc.blocks) == 2
    assert doc.blocks[0].bbox == [10.0, 10.0, 300.0, 50.0]
    assert doc.blocks[0].confidence == 0.95
    for block in doc.blocks:
        assert doc.markdown[block.char_start : block.char_end] == block.text


def test_parse_rejects_non_text_image(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "photo.png"
    source.write_bytes(b"fake-image")
    backend = _fake_backend(monkeypatch, [])

    with pytest.raises(NonTextImageError) as exc:
        backend.parse(str(source))
    assert exc.value.classification == "non_text"


def test_inspect_returns_classification_without_indexing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "shot.png"
    source.write_bytes(b"fake-image")
    backend = _fake_backend(monkeypatch, [_item("Hello DocLens")])

    result = backend.inspect(str(source))

    assert result["source_kind"] == "image"
    assert result["classification"]["should_index"] is True
    assert result["blocks"][0]["bbox"] == [10.0, 10.0, 200.0, 40.0]


@pytest.mark.skipif(
    importlib.util.find_spec("rapidocr_onnxruntime") is None
    or importlib.util.find_spec("PIL") is None,
    reason="需要可选 OCR 依赖",
)
def test_real_ocr_integration(tmp_path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    source = tmp_path / "real.png"
    image = Image.new("RGB", (1100, 420), "white")
    draw = ImageDraw.Draw(image)
    font_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    font = ImageFont.truetype(str(font_path), 36) if font_path.exists() else ImageFont.load_default()
    draw.text((50, 50), "DocLens image OCR integration", font=font, fill="black")
    draw.text((50, 130), "可验证图片文字识别", font=font, fill="black")
    image.save(source)

    result = LocalImageBackend().inspect(str(source))

    assert result["classification"]["should_index"] is True
    joined = " ".join(block["text"] for block in result["blocks"])
    assert "DocLens" in joined
