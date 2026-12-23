# -*- coding: utf-8 -*-
"""生成测试用的 PDF，避免把二进制样本文件塞进仓库。

用 PyMuPDF 造一份带标题层级、表格和公式的 PDF，
结构接近真实论文，足以覆盖解析管线的各条分支。

直接运行：python tests/make_sample_pdf.py [输出路径]
"""

from __future__ import annotations

import sys
from pathlib import Path

import pymupdf


def build(path: str | Path) -> Path:
    """生成测试 PDF。

    Args:
        path: 输出路径。

    Returns:
        实际写入的路径。
    """
    out = Path(path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open()

    # ---- 第 1 页：标题 + 摘要 + 章节 ----
    page = doc.new_page()
    page.insert_text((60, 90), "Knowledge Distillation for Federated Diagnosis", fontsize=19, fontname="hebo")
    page.insert_text((60, 130), "1  Introduction", fontsize=14, fontname="hebo")
    page.insert_text(
        (60, 165),
        "Federated learning enables collaborative model training without sharing raw data.",
        fontsize=10.5,
    )
    page.insert_text(
        (60, 185),
        "We study knowledge distillation under class imbalance for industrial fault diagnosis.",
        fontsize=10.5,
    )
    page.insert_text((60, 225), "1.1  Motivation", fontsize=12, fontname="hebo")
    page.insert_text(
        (60, 255),
        "Class imbalance is a well known problem in fault diagnosis datasets.",
        fontsize=10.5,
    )

    # ---- 第 2 页：表格 + 公式 ----
    page2 = doc.new_page()
    page2.insert_text((60, 90), "2  Method", fontsize=14, fontname="hebo")
    page2.insert_text((60, 130), "2.1  Distillation Loss", fontsize=12, fontname="hebo")
    page2.insert_text((60, 170), "L = alpha * L_ce + beta * L_kd", fontsize=11)
    page2.insert_text((60, 195), "y_hat = softmax(z / T)", fontsize=11)

    # 造一个简单表格：4 行 3 列
    rows = [
        ["Method", "Accuracy", "F1"],
        ["Baseline", "0.812", "0.774"],
        ["Ours", "0.903", "0.881"],
        ["Ours-large", "0.918", "0.896"],
    ]
    x0, y0 = 60, 240
    col_w, row_h = 120, 26
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            rect = pymupdf.Rect(
                x0 + c * col_w, y0 + r * row_h, x0 + (c + 1) * col_w, y0 + (r + 1) * row_h
            )
            page2.draw_rect(rect, color=(0, 0, 0), width=0.8)
            page2.insert_text((rect.x0 + 6, rect.y0 + 17), cell, fontsize=9.5)

    page2.insert_text((60, 380), "3  Experiments", fontsize=14, fontname="hebo")
    page2.insert_text(
        (60, 415),
        "We evaluate on UNSW-NB15 with three seeds and four resampling strategies.",
        fontsize=10.5,
    )

    doc.save(str(out))
    doc.close()
    return out


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "sample.pdf"
    p = build(target)
    print(f"已生成 {p}")
