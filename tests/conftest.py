# -*- coding: utf-8 -*-
"""pytest 公共夹具。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# 保证从源码目录导入 doclens，即使没有 pip install -e .
SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from doclens.store import Store  # noqa: E402


@pytest.fixture()
def sample_pdf(tmp_path: Path) -> Path:
    """生成一份测试 PDF 并返回其路径。"""
    from make_sample_pdf import build

    return build(tmp_path / "sample.pdf")


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    """提供一个空的临时存储实例。"""
    s = Store(tmp_path / "index.db")
    yield s
    s.close()
