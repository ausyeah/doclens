# -*- coding: utf-8 -*-
"""本地 PDF 解析后端的测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from doclens.backends.base import BackendError
from doclens.backends.local_pdf import LocalPdfBackend


def test_parse_sample_pdf(sample_pdf: Path) -> None:
    """能解析出标题、正文、表格与公式。"""
    backend = LocalPdfBackend()
    doc = backend.parse(str(sample_pdf))

    assert doc.page_count == 2
    assert doc.title == "Knowledge Distillation for Federated Diagnosis"
    assert doc.markdown.startswith("# Knowledge Distillation")
    assert "## Introduction" in doc.markdown
    assert "### Distillation Loss" in doc.markdown
    assert "## Experiments" in doc.markdown


def test_headings_have_levels(sample_pdf: Path) -> None:
    """标题层级正确，且编号被正确剥离。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    levels = {h.text: h.level for h in doc.headings}

    assert levels["Introduction"] == 2
    assert levels["Motivation"] == 3
    assert levels["Method"] == 2
    assert levels["Distillation Loss"] == 3
    assert levels["Experiments"] == 2

    # 编号不应残留在标题文本里
    for h in doc.headings:
        assert not h.text.startswith("1 ")


def test_tables_are_extracted(sample_pdf: Path) -> None:
    """表格被抽出来且单元格内容完整。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    tables = [b for b in doc.blocks if b.kind == "table"]

    assert len(tables) == 1
    table = tables[0]
    assert "| Method | Accuracy | F1 |" in table.text
    assert "0.812" in table.text
    assert "0.774" in table.text
    assert "Ours-large" in table.text


def test_equations_are_separate_blocks(sample_pdf: Path) -> None:
    """公式被识别成独立的 equation 块，而不是混进正文。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    equations = [b for b in doc.blocks if b.kind == "equation"]

    assert len(equations) == 2
    assert "L = alpha" in equations[0].text
    assert "y_hat = softmax" in equations[1].text
    # 公式不应同时出现在普通正文块里
    text_blocks = " ".join(b.text for b in doc.blocks if b.kind == "text")
    assert "L = alpha" not in text_blocks


def test_table_keeps_document_order(sample_pdf: Path) -> None:
    """表格出现在它原来的位置，而不是被堆到页尾。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    kinds = [b.kind for b in doc.blocks]
    # 表格在 "Experiments" 之前
    table_idx = kinds.index("table")
    exp_idx = next(
        i for i, b in enumerate(doc.blocks) if "We evaluate on UNSW" in b.text
    )
    assert table_idx < exp_idx


def test_block_offsets_match_markdown(sample_pdf: Path) -> None:
    """每个块的字符区间能精确切出块文本——引用定位依赖这个性质。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    for b in doc.blocks:
        assert 0 <= b.char_start < b.char_end <= len(doc.markdown)
        assert doc.markdown[b.char_start : b.char_end] == b.text, (
            f"块偏移不匹配: {b.kind} {b.text[:40]!r}"
        )


def test_heading_offsets_match_markdown(sample_pdf: Path) -> None:
    """标题的字符偏移指向标题文本本身。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    for h in doc.headings:
        assert doc.markdown[h.char_start : h.char_start + len(h.text)] == h.text


def test_heading_path_tracks_section(sample_pdf: Path) -> None:
    """块的 heading_path 记录了它所属的章节路径。"""
    doc = LocalPdfBackend().parse(str(sample_pdf))
    motivation = next(b for b in doc.blocks if "Class imbalance" in b.text)
    assert motivation.heading_path[-1] == "Motivation"
    assert "Introduction" in motivation.heading_path


def test_missing_file_raises(tmp_path: Path) -> None:
    """文件不存在时抛 BackendError。"""
    with pytest.raises(BackendError):
        LocalPdfBackend().parse(str(tmp_path / "nope.pdf"))


def test_non_pdf_raises(tmp_path: Path) -> None:
    """非 PDF 文件被拒绝。"""
    fake = tmp_path / "a.txt"
    fake.write_text("hello", encoding="utf-8")
    with pytest.raises(BackendError):
        LocalPdfBackend().parse(str(fake))


def test_doc_id_is_content_hash(sample_pdf: Path, tmp_path: Path) -> None:
    """doc_id 由内容哈希派生，同样的内容得到同样的 id。"""
    backend = LocalPdfBackend()
    d1 = backend.parse(str(sample_pdf))
    d2 = backend.parse(str(sample_pdf))
    assert d1.doc_id == d2.doc_id
    assert len(d1.doc_id) == 16


def test_two_column_reading_order(tmp_path: Path) -> None:
    """双栏页面先读完整左栏，再读右栏，而不是按行交错。"""
    import pymupdf

    pdf = tmp_path / "two_column.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((50, 60), "Two Column Reading Order Test", fontsize=18, fontname="hebo")
    left_lines = ["LEFT TOP SENTENCE", "LEFT MIDDLE SENTENCE", "LEFT BOTTOM SENTENCE"]
    right_lines = ["RIGHT TOP SENTENCE", "RIGHT MIDDLE SENTENCE", "RIGHT BOTTOM SENTENCE"]
    for idx, text in enumerate(left_lines):
        page.insert_text((50, 140 + idx * 45), text, fontsize=10.5)
    for idx, text in enumerate(right_lines):
        page.insert_text((320, 140 + idx * 45), text, fontsize=10.5)
    doc.save(str(pdf))
    doc.close()

    parsed = LocalPdfBackend().parse(str(pdf))

    positions = [parsed.markdown.index(text) for text in left_lines + right_lines]
    assert positions == sorted(positions), parsed.markdown


@pytest.mark.parametrize(
    "text",
    [
        "http://image-net.org/challenges/LSVRC/2015/",
        "Copyright 2003 ACM 1-58113-757-5/03/0010 ...$5.00",
        "// key: document name",
        '"<html>..."',
        "It obtains new state-of-the-art re-",
        "result += ParseInt(v);",
        'Table *T = OpenOrDie("/bigtable/web/webtable");',
        "for (int i = 1; i < argc; i++) {",
        r"\cite{foo}",
        r"\ref{fig:1}",
        r"\label{eq:1}",
    ],
)
def test_non_equation_lines_are_not_misclassified(text: str) -> None:
    """URL、版权行、代码和带破折号的正文不应被当成公式。"""
    assert not LocalPdfBackend._is_equation(text)
