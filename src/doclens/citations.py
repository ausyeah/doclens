# -*- coding: utf-8 -*-
"""引用自检与证据包。

引用自检只回答“这段文字是否位于它声称的位置”，不判断结论是否被原文支持。
检查过程尽量使用确定性规则：字符偏移、块边界、页码、章节路径、文档版本，
以及原 PDF 页面文本。无法可靠检查时会返回 ``warning`` 或 ``unverifiable``，
不会用一个看似精确的置信度掩盖失败。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .store import Store
from .retrieval import reciprocal_rank_fusion
from .locators import (
    OCR_CONFIDENCE_WARNING_THRESHOLD,
    locator_provenance,
    validate_pdf_locator,
)


_PAGE_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


def _normalize_page_text(text: str, *, join_line_hyphens: bool = False) -> str:
    """归一化 PDF 页面文本，仅用于页面包含关系检查。"""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\u00ad", "")
    replacement = "" if join_line_hyphens else "-"
    text = re.sub(
        r"(?<=[a-z])-\s+(?=[a-z])",
        replacement,
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.split()).casefold()


def _page_text_support(quote: str, page_text: str) -> tuple[bool, float]:
    """按归一化词序列评估原文片段来自某页的支持程度。

    PDF 抽取可能在连字符、脚注和公式位置插入额外内容，因此不使用严格子串匹配。
    短片段要求连续完整命中；长片段允许少量抽取噪声，但要求有序覆盖率达到 90%。
    """
    quote_tokens = _PAGE_TOKEN_RE.findall(_normalize_page_text(quote))
    if not quote_tokens:
        return False, 0.0
    best_passed = False
    best_coverage = 0.0
    for join_hyphens in (False, True):
        page_tokens = _PAGE_TOKEN_RE.findall(
            _normalize_page_text(page_text, join_line_hyphens=join_hyphens)
        )
        if not page_tokens:
            continue
        matcher = SequenceMatcher(None, quote_tokens, page_tokens, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
        coverage = matched / len(quote_tokens)
        if len(quote_tokens) <= 8:
            passed = matcher.find_longest_match().size == len(quote_tokens)
        else:
            passed = coverage >= 0.9
        best_passed = best_passed or passed
        best_coverage = max(best_coverage, coverage)
    return best_passed, round(best_coverage, 4)


def _citation_id(doc_id: str, sha256: str | None, start: int | None, end: int | None, quote: str) -> str:
    """为引用生成稳定 ID，绑定文档版本与字符区间。"""
    payload = {
        "doc_id": doc_id,
        "sha256": sha256,
        "char_start": start,
        "char_end": end,
        "quote": quote,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return "cit_" + hashlib.sha256(raw).hexdigest()[:24]


class CitationVerifier:
    """对库中的引用执行确定性检查。"""

    def __init__(self, store: Store) -> None:
        """初始化验证器。

        Args:
            store: 文档存储实例。
        """
        self.store = store
        self._cache_lock = threading.RLock()
        self._page_text_cache: dict[tuple[str, str, int], list[str]] = {}

    def _source_info(
        self, doc: dict[str, Any]
    ) -> tuple[Path | None, str | None, str | None]:
        """读取源 PDF 并计算内容哈希，不复用跨调用的元数据缓存。

        Windows 的 ``st_ctime_ns`` 是创建时间，不能用于检测原地改写；因此每次
        外部引用校验都重新计算哈希，证据包内部再按文档复用一次结果。
        """
        source = doc.get("source")
        if not source:
            return None, None, "source_unavailable"
        path = Path(source).expanduser()
        if not path.is_file():
            return None, None, "source_unavailable"
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None, None, "source_unavailable"
        expected = doc.get("sha256")
        if expected and digest != expected:
            return None, None, "source_changed_since_index"
        if not expected:
            return None, None, "source_hash_unavailable"
        return path, digest, None

    def _page_text(self, path: Path, digest: str, page: int) -> list[str] | None:
        """读取原 PDF 某一页的全文与文本块，并按文件版本缓存。"""
        key = (str(path.resolve()), digest, page)
        with self._cache_lock:
            cached = self._page_text_cache.get(key)
        if cached is not None:
            return cached
        try:
            import pymupdf
        except ImportError:  # pragma: no cover - 核心依赖总会安装
            return None
        try:
            with pymupdf.open(str(path)) as pdf:
                if page < 1 or page > pdf.page_count:
                    return None
                pdf_page = pdf[page - 1]
                texts = [pdf_page.get_text("text")]
                texts.extend(
                    block[4]
                    for block in pdf_page.get_text("blocks")
                    if len(block) > 4 and block[4].strip()
                )
        except Exception:
            return None
        with self._cache_lock:
            self._page_text_cache[key] = texts
        return texts

    def verify(
        self,
        doc_id: str,
        quote: str,
        *,
        page: int | None = None,
        heading_path: list[str] | None = None,
        char_start: int | None = None,
        char_end: int | None = None,
        _source_info: tuple[Path | None, str | None, str | None] | None = None,
    ) -> dict[str, Any]:
        """校验一条引用。

        Args:
            doc_id: 文档标识。
            quote: 被引用的原文。
            page: 声称的页码，从 1 开始；留空表示由文档内容推断。
            heading_path: 声称的章节路径；留空表示不做章节校验。
            char_start: 声称的起始字符偏移；与 ``char_end`` 同时提供。
            char_end: 声称的结束字符偏移；与 ``char_start`` 同时提供。
            _source_info: 内部预取的源文件信息，供证据包避免重复哈希。

        Returns:
            含引用 ID、位置、检查项、状态和警告的字典。

        Raises:
            ValueError: 参数格式不正确。
        """
        if not isinstance(doc_id, str) or not doc_id.strip():
            raise ValueError("doc_id 不能为空")
        if not isinstance(quote, str) or not quote.strip():
            raise ValueError("quote 不能为空")
        doc_id = doc_id.strip()
        quote = quote.strip()
        if page is not None and (
            not isinstance(page, int) or isinstance(page, bool) or page < 1
        ):
            raise ValueError("page 必须是大于 0 的整数")
        if (char_start is None) != (char_end is None):
            raise ValueError("char_start 和 char_end 必须同时提供")
        for name, value in (("char_start", char_start), ("char_end", char_end)):
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                raise ValueError(f"{name} 必须是非负整数")
        if char_start is not None and char_end is not None and char_end <= char_start:
            raise ValueError("char_end 必须大于 char_start")
        if heading_path is not None and (
            not isinstance(heading_path, list)
            or not all(isinstance(item, str) for item in heading_path)
        ):
            raise ValueError("heading_path 必须是字符串列表")

        doc = self.store.get_document(doc_id)
        if doc is None:
            return {
                "citation_id": _citation_id(doc_id, None, char_start, char_end, quote),
                "doc_id": doc_id,
                "title": None,
                "quote": quote,
                "page": page,
                "char_start": char_start,
                "char_end": char_end,
                "heading_path": heading_path,
                "kind": None,
                "bbox": None,
                "confidence": None,
                "locator": None,
                "source_kind": None,
                "status": "unverifiable",
                "checks": {"document_exists": False},
                "warnings": ["document_not_found"],
                "matched_pages": [],
                "all_matched_pages": [],
                "occurrence_count": 0,
                "all_occurrence_count": 0,
                "provenance": {},
            }

        markdown = doc["markdown"]
        blocks = self.store.get_blocks(doc_id)
        occurrences: list[dict[str, Any]] = []
        cursor = 0
        while True:
            start = markdown.find(quote, cursor)
            if start < 0:
                break
            end = start + len(quote)
            block = next(
                (
                    item
                    for item in blocks
                    if item.char_start <= start and end <= item.char_end
                ),
                None,
            )
            if block is not None:
                occurrences.append(
                    {
                        "char_start": start,
                        "char_end": end,
                        "page": block.page,
                        "heading_path": list(block.heading_path),
                        "kind": block.kind,
                        "block": block,
                    }
                )
            cursor = start + 1

        all_occurrences = list(occurrences)
        filtered = list(occurrences)
        if page is not None:
            filtered = [item for item in filtered if item["page"] == page]
        if heading_path is not None:
            filtered = [
                item for item in filtered if item["heading_path"] == heading_path
            ]
        if char_start is not None and char_end is not None:
            filtered = [
                item
                for item in filtered
                if item["char_start"] == char_start and item["char_end"] == char_end
            ]
        has_locator = page is not None or heading_path is not None or char_start is not None
        scoped_occurrences = filtered if has_locator else all_occurrences
        all_matched_pages = sorted({item["page"] for item in all_occurrences})
        matched_pages = sorted({item["page"] for item in scoped_occurrences})

        primary = filtered[0] if filtered else (occurrences[0] if occurrences else None)
        resolved_page = page if page is not None else (primary["page"] if primary else None)
        resolved_start = (
            char_start
            if char_start is not None
            else (primary["char_start"] if primary else None)
        )
        resolved_end = (
            char_end
            if char_end is not None
            else (primary["char_end"] if primary else None)
        )
        resolved_heading = (
            heading_path
            if heading_path is not None
            else (primary["heading_path"] if primary else None)
        )
        resolved_kind = primary["kind"] if primary else None

        offset_exact: bool | None = None
        if char_start is not None and char_end is not None:
            offset_exact = (
                0 <= char_start < char_end <= len(markdown)
                and markdown[char_start:char_end] == quote
            )

        page_in_range = bool(
            resolved_page is not None
            and 1 <= resolved_page <= int(doc["page_count"])
        )
        page_matches_index = (
            (page in all_matched_pages) if page is not None else None
        )
        heading_valid = (
            any(item["heading_path"] == heading_path for item in occurrences)
            if heading_path is not None
            else None
        )
        block_offset_valid = bool(
            primary
            and markdown[primary["block"].char_start : primary["block"].char_end]
            == primary["block"].text
        )

        meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
        source_kind = doc.get("source_kind") or meta.get("source_kind", "pdf")
        primary_bbox = primary["block"].bbox if primary else None
        primary_confidence = primary["block"].confidence if primary else None
        primary_locator = primary["block"].locator if primary else None
        primary_provenance = locator_provenance(primary_locator)
        is_ocr_pdf_block = source_kind == "pdf" and primary_provenance == "ocr"
        locator_valid: bool | None = None
        locator_errors: list[str] = []
        if primary and primary_locator is not None and source_kind == "pdf":
            locator_valid, locator_errors = validate_pdf_locator(
                primary_locator,
                page=primary["page"],
                doc_id=doc_id,
                content_sha256=doc.get("sha256"),
                page_count=int(doc["page_count"]),
            )
        bbox_valid: bool | None = None
        if source_kind == "image" and primary:
            page_sizes = meta.get("page_sizes") or {}
            page_size = page_sizes.get(str(primary["page"]))
            if primary_bbox and isinstance(page_size, list) and len(page_size) == 2:
                x0, y0, x1, y1 = primary_bbox
                width, height = float(page_size[0]), float(page_size[1])
                bbox_valid = (
                    0 <= x0 < x1 <= width
                    and 0 <= y0 < y1 <= height
                )
            else:
                bbox_valid = False
        if locator_valid is not None:
            bbox_valid = locator_valid

        warnings: list[str] = []
        if len(scoped_occurrences) > 1:
            warnings.append("multiple_occurrences")
        if len(matched_pages) > 1:
            warnings.append("multiple_pages")
        if primary and primary["page"] == 0:
            warnings.append("page_unknown")
        if doc["status"] != "active":
            warnings.append("document_inactive")
        if source_kind == "image":
            ocr_meta = meta.get("ocr") if isinstance(meta.get("ocr"), dict) else {}
            if ocr_meta.get("classification") == "uncertain":
                warnings.append("ocr_classification_uncertain")
            if primary_confidence is not None and primary_confidence < 0.6:
                warnings.append("ocr_low_confidence")
            if not ocr_meta.get("engine"):
                warnings.append("ocr_engine_missing")
            if bbox_valid is False:
                warnings.append("bbox_invalid")
        if source_kind == "pdf" and primary_locator is not None:
            if not locator_valid:
                warnings.append("locator_invalid")
            expected_provenance = {
                "table": {"native_table"},
                "equation": {"native_equation"},
                "text": {"native_text", "ocr"},
            }.get(primary["kind"], set())
            if primary_provenance not in expected_provenance:
                warnings.append("locator_provenance_mismatch")
            if is_ocr_pdf_block:
                if primary_confidence is None or not 0 <= primary_confidence <= 1:
                    warnings.append("ocr_confidence_invalid")
                elif primary_confidence < OCR_CONFIDENCE_WARNING_THRESHOLD:
                    warnings.append("ocr_low_confidence")
                if not isinstance(meta.get("ocr"), dict) or not meta["ocr"].get("engine"):
                    warnings.append("ocr_engine_missing")

        page_text_match: bool | None = None
        page_text_coverage: float | None = None
        source_changed = False
        if primary:
            source, source_digest, source_warning = (
                _source_info if _source_info is not None else self._source_info(doc)
            )
            if source_warning:
                warnings.append(source_warning)
                source_changed = source_warning == "source_changed_since_index"
            elif source_kind == "image":
                # 图片没有 PDF 文本层；引用通过源哈希、OCR 块与 bbox 校验。
                pass
            elif is_ocr_pdf_block:
                warnings.append("page_text_check_skipped_for_ocr_block")
            elif primary["kind"] in {"table", "equation"}:
                warnings.append("page_text_check_skipped_for_structured_block")
            elif resolved_page and page_in_range and source is not None and source_digest:
                page_texts = self._page_text(source, source_digest, resolved_page)
                if page_texts is None:
                    warnings.append("page_text_unavailable")
                else:
                    best_match = False
                    best_coverage = 0.0
                    for page_text in page_texts:
                        matched, coverage = _page_text_support(quote, page_text)
                        best_match = best_match or matched
                        best_coverage = max(best_coverage, coverage)
                    page_text_match = best_match
                    page_text_coverage = round(best_coverage, 4)

        checks = {
            "document_exists": True,
            "version_current": doc["status"] == "active",
            "quote_found": bool(occurrences),
            "occurrence_unique": len(scoped_occurrences) == 1,
            "offset_exact": offset_exact,
            "page_in_range": page_in_range,
            "page_matches_index": page_matches_index,
            "page_unique": len(matched_pages) == 1,
            "page_text_match": page_text_match,
            "page_text_coverage": page_text_coverage,
            "heading_valid": heading_valid,
            "block_offset_valid": block_offset_valid,
        }
        if source_kind == "image":
            ocr_meta = meta.get("ocr") if isinstance(meta.get("ocr"), dict) else {}
            checks.update(
                {
                    "bbox_valid": bbox_valid,
                    "ocr_confidence": primary_confidence,
                    "ocr_engine_recorded": bool(ocr_meta.get("engine")),
                }
            )
        if source_kind == "pdf" and primary_locator is not None:
            ocr_meta = meta.get("ocr") if isinstance(meta.get("ocr"), dict) else {}
            checks.update(
                {
                    "locator_valid": locator_valid,
                    "locator_provenance": primary_provenance,
                    "ocr_confidence": primary_confidence if is_ocr_pdf_block else None,
                    "ocr_engine_recorded": bool(ocr_meta.get("engine"))
                    if is_ocr_pdf_block
                    else None,
                }
            )

        fatal = False
        if doc["status"] != "active":
            fatal = True
        if not occurrences or not filtered or primary is None:
            fatal = True
        if offset_exact is False:
            fatal = True
        if page is not None and not page_matches_index:
            fatal = True
        if heading_path is not None and not heading_valid:
            fatal = True
        if primary and not block_offset_valid:
            fatal = True
        if resolved_page is not None and not page_in_range:
            fatal = True
        if page_text_match is False:
            fatal = True
        if source_changed:
            fatal = True
        if source_kind == "image" and bbox_valid is False:
            fatal = True
        if source_kind == "image" and not checks["ocr_engine_recorded"]:
            fatal = True
        if primary_locator is not None and source_kind == "pdf":
            if locator_valid is False or "locator_provenance_mismatch" in warnings:
                fatal = True
            if is_ocr_pdf_block and (
                not checks["ocr_engine_recorded"]
                or "ocr_confidence_invalid" in warnings
            ):
                fatal = True

        if fatal:
            status = "unverifiable"
        elif warnings:
            status = "warning"
        else:
            status = "verified"

        return {
            "citation_id": _citation_id(
                doc_id, doc.get("sha256"), resolved_start, resolved_end, quote
            ),
            "doc_id": doc_id,
            "title": doc["title"],
            "quote": quote,
            "page": resolved_page,
            "char_start": resolved_start,
            "char_end": resolved_end,
            "heading_path": resolved_heading,
            "kind": resolved_kind,
            "bbox": primary_bbox,
            "confidence": primary_confidence,
            "locator": primary_locator,
            "source_kind": source_kind,
            "status": status,
            "checks": checks,
            "warnings": warnings,
            "matched_pages": matched_pages,
            "all_matched_pages": all_matched_pages,
            "occurrence_count": len(scoped_occurrences),
            "all_occurrence_count": len(all_occurrences),
            "provenance": {
                "backend": doc["backend"],
                "source_kind": source_kind,
                "source": doc["source"],
                "content_sha256": doc.get("sha256"),
                "indexed_at": doc.get("indexed_at"),
                "page_mapping": meta.get("page_mapping"),
                "page_sizes": meta.get("page_sizes"),
                "ocr": meta.get("ocr"),
            },
        }

    def evidence_bundle(
        self,
        query: str,
        *,
        doc_ids: list[str] | None = None,
        top_k: int = 5,
        context_chars: int = 120,
        retrieval_runtime: Any = None,
        mode: str = "fts",
    ) -> dict[str, Any]:
        """检索并打包一组带自检结果的证据。

        Args:
            query: 检索语句。
            doc_ids: 限定文档列表；``None`` 表示检索全部 active 文档，空列表返回空结果。
            top_k: 最终返回的证据条数，范围 1--20。
            context_chars: 每条证据前后保留的上下文字符数，范围 0--1000。

        Returns:
            含证据列表、汇总状态和警告的字典。

        Raises:
            ValueError: 参数格式不正确。
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query 不能为空")
        if mode not in ("fts", "dense", "shadow", "hybrid"):
            raise ValueError("mode 必须是 fts、dense、shadow 或 hybrid")
        if not isinstance(top_k, int) or isinstance(top_k, bool) or not 1 <= top_k <= 20:
            raise ValueError("top_k 必须是 1 到 20 之间的整数")
        if (
            not isinstance(context_chars, int)
            or isinstance(context_chars, bool)
            or not 0 <= context_chars <= 1000
        ):
            raise ValueError("context_chars 必须是 0 到 1000 之间的整数")
        if doc_ids is not None:
            if not isinstance(doc_ids, list) or not all(
                isinstance(item, str) and item.strip() for item in doc_ids
            ):
                raise ValueError("doc_ids 必须是字符串列表")
            if len(doc_ids) > 20:
                raise ValueError("doc_ids 最多包含 20 个文档")
            doc_ids = list(dict.fromkeys(item.strip() for item in doc_ids))

        query = query.strip()
        if doc_ids == []:
            result: dict[str, Any] = {
                "query": query,
                "count": 0,
                "summary": {"verified": 0, "warning": 0, "unverifiable": 0},
                "warnings": [],
                "evidence": [],
            }
            if mode != "fts":
                result["retrieval"] = {
                    "mode": mode,
                    "fallback": False,
                    "diagnostics": [],
                }
            return result

        warnings: list[str] = []
        if doc_ids is None:
            search_targets: list[str | None] = [None]
        else:
            search_targets = doc_ids
            known_docs = {
                item["doc_id"]: item
                for item in self.store.list_documents(include_inactive=True)
            }
            for target in doc_ids:
                doc = known_docs.get(target)
                if doc is None:
                    warnings.append(f"document_not_found:{target}")
                elif doc["status"] != "active":
                    warnings.append(f"document_inactive:{target}")

        hits: list[dict[str, Any]] = []
        fts_hits: list[dict[str, Any]] = []
        dense_hits: list[dict[str, Any]] = []
        diagnostics: list[dict[str, Any]] = []
        fallback = False
        for target in search_targets:
            if retrieval_runtime is None or mode == "fts":
                hits.extend(self.store.search(query, doc_id=target, limit=top_k))
                continue
            candidate_limit = max(20, top_k)
            response = retrieval_runtime.search(
                query, doc_id=target, limit=candidate_limit, mode=mode,
                candidate_limit=candidate_limit,
                diagnostics=mode in {"shadow", "hybrid"},
            )
            if mode == "dense":
                hits.extend(response)
                continue
            diagnostics.append(response)
            fallback = fallback or response["fallback"]
            hits.extend(response["results"])
            fts_hits.extend(response.get("fts", []))
            dense_hits.extend(response.get("dense", []))
        if mode == "fts":
            hits.sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)
        elif mode == "dense":
            hits.sort(key=lambda item: (-float(item["score"]), item["block_id"]))
        elif mode == "hybrid" and dense_hits:
            hits = reciprocal_rank_fusion(fts_hits, dense_hits)
        else:
            hits.sort(key=lambda item: float(item.get("score", 0.0)), reverse=True)
        hits = hits[:top_k]

        evidence: list[dict[str, Any]] = []
        counts = {"verified": 0, "warning": 0, "unverifiable": 0}
        hit_doc_ids = {hit["doc_id"] for hit in hits}
        documents = {
            doc_id: self.store.get_document(doc_id) for doc_id in hit_doc_ids
        }
        source_infos = {
            doc_id: (self._source_info(doc) if doc is not None else None)
            for doc_id, doc in documents.items()
        }
        for hit in hits:
            receipt = self.verify(
                hit["doc_id"],
                hit["text"],
                page=hit["page"] if hit["page"] > 0 else None,
                heading_path=hit["heading_path"],
                char_start=hit["char_start"],
                char_end=hit["char_end"],
                _source_info=source_infos.get(hit["doc_id"]),
            )
            doc = documents.get(hit["doc_id"])
            markdown = doc["markdown"] if doc else ""
            start = hit["char_start"]
            end = hit["char_end"]
            context_before = markdown[max(0, start - context_chars) : start]
            context_after = markdown[end : end + context_chars]
            counts[receipt["status"]] += 1
            if receipt["status"] != "verified":
                warnings.append(f"citation_{receipt['status']}:{receipt['citation_id']}")
            evidence.append(
                {
                    "citation_id": receipt["citation_id"],
                    "doc_id": hit["doc_id"],
                    "title": hit["title"],
                    "page": hit["page"],
                    "char_start": hit["char_start"],
                    "char_end": hit["char_end"],
                    "heading_path": hit["heading_path"],
                    "kind": hit["kind"],
                    "text": hit["text"],
                    "bbox": hit.get("bbox"),
                    "confidence": hit.get("confidence"),
                    "locator": hit.get("locator"),
                    "source_kind": hit.get("source_kind"),
                    "score": hit["score"],
                    "context_before": context_before,
                    "context_after": context_after,
                    "verification": {
                        "status": receipt["status"],
                        "checks": receipt["checks"],
                        "warnings": receipt["warnings"],
                    },
                    "provenance": receipt["provenance"],
                }
            )

        result = {
            "query": query,
            "count": len(evidence),
            "summary": counts,
            "warnings": warnings,
            "evidence": evidence,
        }
        if mode != "fts":
            result["retrieval"] = {
                "mode": mode,
                "fallback": fallback,
                "diagnostics": diagnostics,
            }
        return result
