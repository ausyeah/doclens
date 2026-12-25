# -*- coding: utf-8 -*-
"""真实 PDF 评测框架。

manifest 使用 ``{"documents": [...]}`` 结构，每个文档的 ``file`` 相对
``cache_dir`` 解析；未传 ``cache_dir`` 时默认为 manifest 同级的 ``cache/``。

每个成功解析的文档会输出以下指标：

* ``page_count_ok``：实际页数是否等于预期；预期为 ``null`` 时为 ``None``。
* ``nonempty`` / ``nonempty_ok``：是否非空，以及是否符合 ``expected.nonempty``。
* ``citation_exactness``：字符偏移精确切出块文本的块占比。
* ``snippet_page_accuracy``：预期 snippet 命中且页码正确的占比。
* ``snippet_unique_page_accuracy``：预期 snippet 仅在唯一页面命中的占比。
* ``snippet_ambiguity_rate``：snippet 命中多个页面的占比。
* ``reading_order_accuracy``：``expected.order`` 中相邻 snippet 的块顺序正确率。
* ``table_checks`` / ``equation_checks``：预期 ``contains`` 项的命中率；
  未声明对应预期时为 ``None``，逐项结果放在 ``details`` 中。
* ``empty_page_rate``：没有任何非空块的页面占比。

缺文件或解析失败会在对应文档结果中返回 ``status="error"`` 与 ``error``，
不会静默跳过；其他文档仍会继续评测。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .backends.base import BackendError
from .pipeline import IngestPipeline, get_backend
from .store import Store


_METRIC_NAMES = (
    "page_count_ok",
    "nonempty_ok",
    "citation_exactness",
    "snippet_page_accuracy",
    "snippet_unique_page_accuracy",
    "snippet_ambiguity_rate",
    "reading_order_accuracy",
    "table_checks",
    "equation_checks",
    "empty_page_rate",
)


def _load_manifest(path: Path) -> dict[str, Any]:
    """读取并校验 manifest 的基本结构。"""
    if not path.is_file():
        raise FileNotFoundError(f"manifest 不存在: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list):
        raise ValueError("manifest 必须是包含 documents 列表的 JSON 对象")
    return data


def _resolve_pdf(cache_dir: Path, value: Any) -> Path:
    """把 manifest 中的 file 字段解析为绝对路径。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("manifest 文档缺少有效的 file 字段")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = cache_dir / path
    return path.resolve()


def _normalize_table_for_check(text: str) -> str:
    """忽略 Markdown 表格竖线与空白差异，跨后端比较单元格内容。"""
    return re.sub(r"\s+", " ", text.replace("|", " ")).strip()


def _normalize_equation_for_check(text: str) -> str:
    """归一化 LaTeX 排版差异，便于跨后端比较公式内容。"""
    text = text.strip()
    if text.startswith("$$") and text.endswith("$$"):
        text = text[2:-2]
    elif text.startswith("$") and text.endswith("$"):
        text = text[1:-1]
    text = re.sub(
        r"\\(?:mathrm|operatorname|text|mathbf)\s*\{([^{}]*)\}",
        r"\1",
        text,
    )
    return re.sub(r"[\s{}]", "", text).lower()


def _contains_checks(
    blocks: list[Any], expected: dict[str, Any], key: str, kind: str
) -> tuple[float | None, list[dict[str, Any]]]:
    """检查表格或公式的 contains 预期，返回命中率和逐项结果。"""
    raw = expected.get(key, [])
    if raw is None:
        raw = []
    if isinstance(raw, dict):
        raw = raw.get("contains", [])
    if not isinstance(raw, list):
        raise ValueError(f"expected.{key} 必须是列表或包含 contains 列表的对象")

    checks: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            needle = item
        elif isinstance(item, dict):
            needle = item.get("contains")
        else:
            raise ValueError(f"expected.{key} 的每一项必须是字符串或 contains 对象")
        if not isinstance(needle, str) or not needle:
            raise ValueError(f"expected.{key} 包含空的 contains 项")
        if kind == "equation":
            normalized_needle = _normalize_equation_for_check(needle)
            passed = any(
                block.kind == kind
                and normalized_needle in _normalize_equation_for_check(block.text)
                for block in blocks
            )
        elif kind == "table":
            normalized_needle = _normalize_table_for_check(needle)
            passed = any(
                block.kind == kind
                and normalized_needle in _normalize_table_for_check(block.text)
                for block in blocks
            )
        else:
            passed = any(block.kind == kind and needle in block.text for block in blocks)
        checks.append({"contains": needle, "passed": passed})

    if not checks:
        return None, []
    matched = sum(1 for check in checks if check["passed"])
    return matched / len(checks), checks


def _snippet_checks(
    blocks: list[Any], expected: dict[str, Any], headings: list[Any] | None = None
) -> tuple[float | None, list[dict[str, Any]]]:
    """检查 snippet 是否出现在正文块或标题中，并核对所在页码。"""
    raw = expected.get("snippets", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("expected.snippets 必须是列表")

    checks: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("expected.snippets 的每一项必须是 text/page 对象")
        text = item.get("text")
        page = item.get("page")
        if not isinstance(text, str) or not text:
            raise ValueError("expected.snippets 包含空的 text")
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise ValueError("expected.snippets 的 page 必须是大于 0 的整数")
        searchable = [*blocks, *(headings or [])]
        matched_pages = sorted({item.page for item in searchable if text in item.text})
        checks.append(
            {
                "text": text,
                "page": page,
                "matched_pages": matched_pages,
                "passed": page in matched_pages,
                "unique": page in matched_pages and len(matched_pages) == 1,
                "ambiguous": len(matched_pages) > 1,
            }
        )

    if not checks:
        return None, []
    matched = sum(1 for check in checks if check["passed"])
    return matched / len(checks), checks


def _snippet_metric(checks: list[dict[str, Any]], key: str) -> float | None:
    """根据逐项 snippet 结果计算指标；没有 snippet 时返回 None。"""
    if not checks:
        return None
    matched = sum(1 for check in checks if check[key])
    return matched / len(checks)


def _reading_order_checks(
    blocks: list[Any], expected: dict[str, Any], headings: list[Any] | None = None
) -> tuple[float | None, list[dict[str, Any]]]:
    """检查若干 snippet 是否按声明顺序出现在正文块或标题中。"""
    raw = expected.get("order", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("expected.order 必须是字符串列表")

    ordered_items = sorted(
        [(item.char_start, item.text) for item in [*blocks, *(headings or [])]],
        key=lambda item: item[0],
    )
    positions: list[int | None] = []
    checks: list[dict[str, Any]] = []
    for text in raw:
        if not isinstance(text, str) or not text:
            raise ValueError("expected.order 包含空字符串")
        position = next(
            (index for index, (_, item_text) in enumerate(ordered_items) if text in item_text),
            None,
        )
        positions.append(position)
        checks.append({"text": text, "block_index": position, "found": position is not None})

    if not checks:
        return None, []
    pairs = list(zip(positions, positions[1:]))
    if not pairs:
        return (1.0 if positions[0] is not None else 0.0), checks
    passed = sum(
        1
        for left, right in pairs
        if left is not None and right is not None and left < right
    )
    return passed / len(pairs), checks


def _error_result(entry: dict[str, Any], path: Path, exc: Exception) -> dict[str, Any]:
    """构造一份带明确错误信息的文档评测结果。"""
    expected = entry.get("expected")
    expected = expected if isinstance(expected, dict) else {}
    result: dict[str, Any] = {
        "id": entry.get("id", path.stem),
        "title": entry.get("title", path.stem),
        "file": str(path),
        "status": "error",
        "error": str(exc),
        "page_count": None,
        "expected_page_count": expected.get("page_count"),
        "nonempty": None,
        "nonempty_ok": None,
        "citation_exactness": None,
        "snippet_page_accuracy": None,
        "snippet_unique_page_accuracy": None,
        "snippet_ambiguity_rate": None,
        "reading_order_accuracy": None,
        "table_checks": None,
        "equation_checks": None,
        "empty_page_rate": None,
        "details": {},
    }
    return result


def _average(documents: list[dict[str, Any]], key: str) -> float | None:
    """对成功文档中的有效指标求平均值，忽略错误与未声明项。"""
    values: list[float] = []
    for document in documents:
        if document["status"] != "ok":
            continue
        value = document.get(key)
        if value is not None:
            values.append(float(value))
    if not values:
        return None
    return round(sum(values) / len(values), 6)


def run_evaluation(
    manifest_path: str | Path,
    backend: str = "local",
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """按 manifest 评测真实 PDF。

    Args:
        manifest_path: manifest JSON 路径。
        backend: 解析后端名，默认 ``"local"``。
        cache_dir: PDF 缓存目录，默认 manifest 同级的 ``cache/``；
            评测索引保存在该目录的 ``evaluation.db``。

    Returns:
        包含逐文档结果与汇总平均值的字典。单个 PDF 的缺文件、解析失败、
        预期格式错误会记录在对应文档的 ``error`` 字段中。

    Raises:
        FileNotFoundError: manifest 不存在。
        ValueError: manifest 结构错误。
        BackendError: 后端名不存在。
    """
    manifest_file = Path(manifest_path).expanduser().resolve()
    manifest = _load_manifest(manifest_file)
    root = (
        Path(cache_dir).expanduser().resolve()
        if cache_dir is not None
        else manifest_file.parent / "cache"
    )
    root.mkdir(parents=True, exist_ok=True)
    parser = get_backend(backend)

    documents: list[dict[str, Any]] = []
    with Store(root / "evaluation.db") as store:
        pipeline = IngestPipeline(store, backend=parser)
        for raw_entry in manifest["documents"]:
            if not isinstance(raw_entry, dict):
                documents.append(
                    _error_result(
                        {"id": "unknown", "title": "unknown"},
                        root / "unknown.pdf",
                        ValueError("manifest documents 的每一项必须是对象"),
                    )
                )
                continue

            entry = raw_entry
            try:
                path = _resolve_pdf(root, entry.get("file"))
            except ValueError as exc:
                documents.append(
                    _error_result(entry, root / "unknown.pdf", exc)
                )
                continue

            try:
                if not path.is_file():
                    raise FileNotFoundError(f"PDF 文件不存在: {path}")

                # 评测必须运行当前后端，不能复用旧解析结果。
                ingested = pipeline.ingest_file(path, force=True, title=entry.get("title"))
                stored = store.get_document(ingested["doc_id"])
                if stored is None:
                    raise RuntimeError(f"评测索引中缺少文档: {ingested['doc_id']}")
                blocks = store.get_blocks(ingested["doc_id"])
                headings = store.get_headings(ingested["doc_id"])
                markdown = stored["markdown"]
                page_count = int(stored["page_count"])

                expected = entry.get("expected", {})
                if expected is None:
                    expected = {}
                if not isinstance(expected, dict):
                    raise ValueError("expected 必须是对象")
                expected_page_count = expected.get("page_count")
                if expected_page_count is not None and (
                    not isinstance(expected_page_count, int)
                    or isinstance(expected_page_count, bool)
                    or expected_page_count < 0
                ):
                    raise ValueError("expected.page_count 必须是非负整数或 null")

                expected_nonempty = expected.get("nonempty")
                if expected_nonempty is not None and not isinstance(expected_nonempty, bool):
                    raise ValueError("expected.nonempty 必须是布尔值或 null")

                citation_total = len(blocks)
                citation_matched = sum(
                    1
                    for block in blocks
                    if markdown[block.char_start : block.char_end] == block.text
                )
                citation_exactness = (
                    citation_matched / citation_total
                    if citation_total
                    else (None if expected_nonempty is False else 0.0)
                )
                mismatched_blocks = [
                    index
                    for index, block in enumerate(blocks)
                    if markdown[block.char_start : block.char_end] != block.text
                ]

                snippet_accuracy, snippet_details = _snippet_checks(blocks, expected, headings)
                snippet_unique_accuracy = _snippet_metric(snippet_details, "unique")
                snippet_ambiguity_rate = _snippet_metric(snippet_details, "ambiguous")
                order_accuracy, order_details = _reading_order_checks(blocks, expected, headings)
                table_score, table_details = _contains_checks(
                    blocks, expected, "tables", "table"
                )
                equation_score, equation_details = _contains_checks(
                    blocks, expected, "equations", "equation"
                )

                nonempty = bool(markdown.strip()) and any(
                    block.text.strip() for block in blocks
                )
                nonempty_ok = (
                    nonempty if expected_nonempty is None else nonempty == expected_nonempty
                )
                known_nonempty_pages = {
                    block.page
                    for block in blocks
                    if block.text.strip() and 1 <= block.page <= page_count
                }
                has_unknown_pages = any(
                    block.text.strip() and not 1 <= block.page <= page_count
                    for block in blocks
                )
                empty_page_rate = (
                    None
                    if page_count <= 0 or has_unknown_pages
                    else (page_count - len(known_nonempty_pages)) / page_count
                )

                documents.append(
                    {
                        "id": entry.get("id", path.stem),
                        "title": ingested["title"],
                        "file": str(path),
                        "status": "ok",
                        "error": None,
                        "page_count": page_count,
                        "expected_page_count": expected_page_count,
                        "page_count_ok": (
                            page_count == expected_page_count
                            if expected_page_count is not None
                            else None
                        ),
                        "nonempty": nonempty,
                        "nonempty_ok": nonempty_ok,
                        "citation_exactness": citation_exactness,
                        "snippet_page_accuracy": snippet_accuracy,
                        "snippet_unique_page_accuracy": snippet_unique_accuracy,
                        "snippet_ambiguity_rate": snippet_ambiguity_rate,
                        "reading_order_accuracy": order_accuracy,
                        "table_checks": table_score,
                        "equation_checks": equation_score,
                        "empty_page_rate": empty_page_rate,
                        "details": {
                            "citations": {
                                "matched": citation_matched,
                                "total": citation_total,
                                "mismatched_blocks": mismatched_blocks,
                            },
                            "snippets": snippet_details,
                            "reading_order": order_details,
                            "tables": table_details,
                            "equations": equation_details,
                        },
                    }
                )
            except (BackendError, OSError, RuntimeError, TypeError, ValueError) as exc:
                documents.append(_error_result(entry, path, exc))

    evaluated_count = sum(1 for document in documents if document["status"] == "ok")
    return {
        "manifest": str(manifest_file),
        "backend": backend,
        "cache_dir": str(root),
        "documents": documents,
        "summary": {
            "document_count": len(documents),
            "evaluated_count": evaluated_count,
            "error_count": len(documents) - evaluated_count,
            "averages": {
                key: _average(documents, key) for key in _METRIC_NAMES
            },
        },
    }
