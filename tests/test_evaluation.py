# -*- coding: utf-8 -*-
"""真实 PDF 评测框架测试：使用临时 manifest 与样例 PDF。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from doclens.backends.local_pdf import LocalPdfBackend
from doclens.models import Block, ParsedDocument
from doclens.evaluation import (
    _contains_checks,
    _normalize_equation_for_check,
    _normalize_table_for_check,
    _reading_order_checks,
    _snippet_checks,
    run_evaluation,
)


def _write_manifest(path: Path, *, file: str, expected: dict) -> Path:
    """写一份只含单个文档的临时 manifest。"""
    data = {
        "documents": [
            {
                "id": "sample",
                "title": "Knowledge Distillation for Federated Diagnosis",
                "url": "https://example.invalid/sample.pdf",
                "file": file,
                "tags": ["test"],
                "expected": expected,
            }
        ]
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_run_evaluation_normal(sample_pdf: Path, tmp_path: Path) -> None:
    """正常解析样例 PDF，并汇总各指标。"""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    shutil.copyfile(sample_pdf, cache_dir / "sample.pdf")
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="sample.pdf",
        expected={
            "page_count": 2,
            "snippets": [
                {"text": "Knowledge Distillation for Federated Diagnosis", "page": 1},
                {"text": "Federated learning enables collaborative model training", "page": 1},
            ],
            "order": [
                "Knowledge Distillation for Federated Diagnosis",
                "Federated learning enables collaborative model training",
                "Class imbalance is a well known problem",
                "We evaluate on UNSW-NB15",
            ],
            "tables": [{"contains": "Ours-large"}],
            "equations": [{"contains": "softmax"}],
        },
    )

    result = run_evaluation(manifest)

    document = result["documents"][0]
    assert document["status"] == "ok"
    assert document["error"] is None
    assert document["page_count"] == 2
    assert document["page_count_ok"] is True
    assert document["nonempty"] is True
    assert document["citation_exactness"] == 1.0
    assert document["snippet_page_accuracy"] == 1.0
    assert document["snippet_unique_page_accuracy"] == 1.0
    assert document["snippet_ambiguity_rate"] == 0.0
    assert all(item["unique"] is True for item in document["details"]["snippets"])
    assert all(item["ambiguous"] is False for item in document["details"]["snippets"])
    assert document["reading_order_accuracy"] == 1.0
    assert document["table_checks"] == 1.0
    assert document["equation_checks"] == 1.0
    assert document["empty_page_rate"] == 0.0
    assert document["details"]["citations"]["mismatched_blocks"] == []
    assert result["summary"]["document_count"] == 1
    assert result["summary"]["evaluated_count"] == 1
    assert result["summary"]["error_count"] == 0
    assert result["summary"]["averages"]["citation_exactness"] == 1.0
    assert result["summary"]["averages"]["snippet_page_accuracy"] == 1.0
    assert result["summary"]["averages"]["snippet_unique_page_accuracy"] == 1.0
    assert result["summary"]["averages"]["snippet_ambiguity_rate"] == 0.0


def test_run_evaluation_missing_file_is_reported(sample_pdf: Path, tmp_path: Path) -> None:
    """缺文件时返回明确 error，不静默跳过。"""
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="missing.pdf",
        expected={"page_count": 2, "snippets": []},
    )

    result = run_evaluation(manifest, cache_dir=tmp_path / "cache")

    document = result["documents"][0]
    assert document["status"] == "error"
    assert "PDF 文件不存在" in document["error"]
    assert str(tmp_path / "cache" / "missing.pdf") in document["error"]
    assert document["citation_exactness"] is None
    assert document["snippet_page_accuracy"] is None
    assert document["snippet_unique_page_accuracy"] is None
    assert document["snippet_ambiguity_rate"] is None
    assert result["summary"]["evaluated_count"] == 0
    assert result["summary"]["error_count"] == 1
    assert result["summary"]["averages"]["citation_exactness"] is None
    assert result["summary"]["averages"]["snippet_page_accuracy"] is None
    assert result["summary"]["averages"]["snippet_unique_page_accuracy"] is None
    assert result["summary"]["averages"]["snippet_ambiguity_rate"] is None


def test_citation_exactness_detects_bad_offsets(
    sample_pdf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """字符偏移与块文本不一致时，引用精确率会下降。"""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    shutil.copyfile(sample_pdf, cache_dir / "sample.pdf")
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="sample.pdf",
        expected={"page_count": 2},
    )
    original_parse = LocalPdfBackend.parse

    def broken_parse(self, source: str, *, title: str | None = None):
        """破坏第一个块的起始偏移。"""
        document = original_parse(self, source, title=title)
        document.blocks[0].char_start += 1
        return document

    monkeypatch.setattr(LocalPdfBackend, "parse", broken_parse)

    result = run_evaluation(manifest, cache_dir=cache_dir)

    document = result["documents"][0]
    assert document["status"] == "ok"
    assert 0.0 <= document["citation_exactness"] < 1.0
    assert document["details"]["citations"]["mismatched_blocks"] == [0]


def test_snippet_page_and_contains_checks(sample_pdf: Path, tmp_path: Path) -> None:
    """snippet 页码错误与 contains 部分命中都能被逐项记录。"""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    shutil.copyfile(sample_pdf, cache_dir / "sample.pdf")
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="sample.pdf",
        expected={
            "page_count": None,
            "snippets": [
                {"text": "Knowledge Distillation for Federated Diagnosis", "page": 2}
            ],
            "tables": [{"contains": "Ours-large"}, {"contains": "not-in-table"}],
            "equations": [{"contains": "softmax"}, {"contains": "not-an-equation"}],
        },
    )

    result = run_evaluation(manifest, cache_dir=cache_dir)

    document = result["documents"][0]
    assert document["page_count_ok"] is None
    assert document["snippet_page_accuracy"] == 0.0
    assert document["details"]["snippets"][0]["matched_pages"] == [1]
    assert document["table_checks"] == 0.5
    assert document["equation_checks"] == 0.5
    assert document["details"]["tables"][1]["passed"] is False
    assert document["details"]["equations"][1]["passed"] is False


def test_snippet_ambiguity_is_reported_separately(tmp_path: Path) -> None:
    """同一片段命中多页时，旧指标通过但唯一页指标失败。"""
    import pymupdf

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    pdf = cache_dir / "ambiguous.pdf"
    text = "Repeated snippet across pages"
    doc = pymupdf.open()
    for _ in range(2):
        page = doc.new_page()
        page.insert_text((72, 72), text)
    doc.save(str(pdf))
    doc.close()
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="ambiguous.pdf",
        expected={
            "page_count": 2,
            "snippets": [{"text": text, "page": 1}],
        },
    )

    result = run_evaluation(manifest, cache_dir=cache_dir)

    document = result["documents"][0]
    assert document["status"] == "ok"
    assert document["snippet_page_accuracy"] == 1.0
    assert document["snippet_unique_page_accuracy"] == 0.0
    assert document["snippet_ambiguity_rate"] == 1.0
    detail = document["details"]["snippets"][0]
    assert detail["matched_pages"] == [1, 2]
    assert detail["passed"] is True
    assert detail["unique"] is False
    assert detail["ambiguous"] is True
    assert result["summary"]["averages"]["snippet_page_accuracy"] == 1.0
    assert result["summary"]["averages"]["snippet_unique_page_accuracy"] == 0.0
    assert result["summary"]["averages"]["snippet_ambiguity_rate"] == 1.0


def test_expected_empty_document_is_valid(tmp_path: Path) -> None:
    """扫描件等无文本层文档可以显式声明预期为空。"""
    import pymupdf

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    pdf = cache_dir / "blank.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(pdf))
    doc.close()
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file="blank.pdf",
        expected={"page_count": 1, "nonempty": False, "snippets": []},
    )

    result = run_evaluation(manifest, cache_dir=cache_dir)

    document = result["documents"][0]
    assert document["status"] == "ok"
    assert document["nonempty"] is False
    assert document["nonempty_ok"] is True
    assert document["citation_exactness"] is None
    assert document["snippet_page_accuracy"] is None
    assert document["snippet_unique_page_accuracy"] is None
    assert document["snippet_ambiguity_rate"] is None
    assert document["empty_page_rate"] == 1.0
    assert result["summary"]["averages"]["snippet_page_accuracy"] is None
    assert result["summary"]["averages"]["snippet_unique_page_accuracy"] is None
    assert result["summary"]["averages"]["snippet_ambiguity_rate"] is None


def test_unknown_pages_make_empty_page_rate_unavailable(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path, tmp_path: Path
) -> None:
    """存在未知页码内容时，不应伪造可计算的空页率。"""

    class UnknownPageBackend:
        name = "fake"

        def parse(self, source: str, *, title: str | None = None):
            text = "content with unknown page"
            return ParsedDocument(
                doc_id="unknown-page-eval",
                title=title or "Unknown page",
                markdown=text,
                blocks=[
                    Block(
                        text=text,
                        page=0,
                        char_start=0,
                        char_end=len(text),
                    )
                ],
                page_count=2,
                backend=self.name,
            )

    monkeypatch.setattr(
        "doclens.evaluation.get_backend", lambda _name: UnknownPageBackend()
    )
    manifest = _write_manifest(
        tmp_path / "manifest.json",
        file=str(sample_pdf),
        expected={"page_count": 2, "nonempty": True, "snippets": []},
    )

    result = run_evaluation(
        manifest, backend="fake", cache_dir=tmp_path / "cache"
    )

    document = result["documents"][0]
    assert document["status"] == "ok"
    assert document["nonempty"] is True
    assert document["empty_page_rate"] is None


def test_snippet_checks_include_headings() -> None:
    """MinerU 单独输出的标题也应参与片段页码检查。"""
    heading = SimpleNamespace(text="Attention Is All You Need", page=1)
    score, details = _snippet_checks(
        [],
        {"snippets": [{"text": "Attention Is All You Need", "page": 1}]},
        [heading],
    )
    assert score == 1.0
    assert details[0]["matched_pages"] == [1]
    assert details[0]["unique"] is True
    assert details[0]["ambiguous"] is False


def test_equation_normalization_handles_mineru_spacing() -> None:
    """MinerU 的 LaTeX 空格不应导致公式内容检查失败。"""
    mineru = "$$\n\\mathrm { F F N } ( x ) = \\operatorname* { m a x } ( 0 )\n$$"
    assert _normalize_equation_for_check(mineru).startswith("ffn(x)")


def test_reading_order_checks_include_headings() -> None:
    """标题也参与跨块阅读顺序检查。"""
    blocks = [SimpleNamespace(text="Body text", char_start=20)]
    headings = [SimpleNamespace(text="2 Related Work", char_start=10)]
    score, _ = _reading_order_checks(
        blocks, {"order": ["2 Related Work", "Body text"]}, headings
    )
    assert score == 1.0


def test_table_check_ignores_markdown_separators() -> None:
    """表格检查忽略竖线和空白差异。"""
    blocks = [SimpleNamespace(kind="table", text="|  | Write | Record Append |")]
    score, _ = _contains_checks(blocks, {"tables": ["Write Record Append"]}, "tables", "table")
    assert score == 1.0
    assert _normalize_table_for_check("| A | B |") == "A B"
