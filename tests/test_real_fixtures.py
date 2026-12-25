# -*- coding: utf-8 -*-
"""真实 PDF 评测集的可选集成测试。

默认跳过，避免普通单元测试依赖网络和大文件。先运行下载脚本，再设置
``DOCLENS_REAL_PDFS=1`` 即可执行。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from doclens.evaluation import run_evaluation


@pytest.mark.skipif(
    os.environ.get("DOCLENS_REAL_PDFS") != "1",
    reason="设置 DOCLENS_REAL_PDFS=1 并下载真实 PDF 后运行",
)
def test_real_manifest_quality() -> None:
    """真实样本的引用、页码、表格和公式检查必须全部通过。"""
    root = Path(__file__).resolve().parent
    report = run_evaluation(root / "real" / "manifest.json")

    assert report["summary"]["error_count"] == 0
    averages = report["summary"]["averages"]
    assert averages["page_count_ok"] == 1.0
    assert averages["nonempty_ok"] == 1.0
    assert averages["citation_exactness"] == 1.0
    assert averages["snippet_page_accuracy"] == 1.0
    assert averages["reading_order_accuracy"] == 1.0
    assert averages["table_checks"] == 1.0
    assert averages["equation_checks"] == 1.0
