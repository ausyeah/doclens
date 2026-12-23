# -*- coding: utf-8 -*-
"""本地离线 PDF 解析后端。

用 PyMuPDF 直接读 PDF，抽取正文、标题层级、表格与公式，
产出结构化 Markdown。纯 CPU、无需网络、无需 API Key，是默认后端。

解析流程：

1. 打开 PDF，逐页收集文本行（带字号、坐标、加粗标记）。
2. 统计正文典型字号（按字符数加权的字号中位数）。
3. 识别文档标题（首页最大字号的那一行）与章节标题。
4. 抽取表格（用 ``find_tables`` 定位结构，再用 words 做几何命中填充单元格）。
5. 产出全文 Markdown + 标题列表 + 块列表。

块列表是检索与引用定位的最小单位：每块都带页码与字符区间，
因此 Agent 拿到的任何一段文字都能回溯到原文位置。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from ..models import Block, Heading, ParsedDocument
from .base import BackendError

try:  # pragma: no cover - 依赖缺失时给出明确提示
    import pymupdf
except ImportError as exc:  # pragma: no cover
    raise BackendError(
        "未安装 PyMuPDF，请先执行: pip install pymupdf",
        stage="import",
    ) from exc


# 标题字号相对正文的倍数阈值。PDF 没有语义标题，只能靠字号和加粗推断。
_HEADING_SIZE_RATIO = 1.15

# 识别"看起来像标题"的短行：长度不超过该值且不含句末标点。
_HEADING_MAX_LEN = 120

# 明显的句末标点，用于排除正文里的短句被误判成标题。
_SENTENCE_END = "。！？.!?；;，,、"

# 公式常见特征：包含 LaTeX 控制符或行内数学环境。
_LATEX_MARKER = re.compile(r"(\\[a-zA-Z]{2,})|(\$[^$]{3,}\$)|(\\[a-zA-Z]+\{)")

# 公式行的特征符号集合，用于计算符号密度。
_MATH_CHARS = re.compile(r"[=+\-*/^_<>∑∏∫√±≤≥≠≈∞∂∇]")

# 明显的数学符号。出现在标题里说明这行大概率是公式碎片而不是章节标题。
_MATH_SYMBOLS = "∑∏∫√±≤≥≠≈∞∂∇⊗⊕⇒⇔∈∉⊂⊆"

# 标题里至少要有的"有意义的字符"占比下限。
_MEANINGFUL_RATIO = 0.5

# 可以出现在标题里的字符：汉字、字母、数字。
_MEANINGFUL = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")

# 公式判定：符号密度下限。整句里带一个等号的自然语言不会达到这个密度。
_EQUATION_DENSITY = 0.08

# 疑似公式行：整体较短、符号密度高、且不含中文句读。
_CHINESE = re.compile(r"[\u4e00-\u9fff]")

# 行首的章节编号，例如 "1 "、"1.1 "、"2.3.4 "。
# 用前瞻而不是 \S 消费，避免把标题的第一个字吃掉。
_NUMBERING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*\.?)\s+(?=\S)")

# 数学符号集合，用于计算公式行的符号密度。
_MATH_CHARS = re.compile(r"[=+\-*/^_<>∑∏∫√±≤≥≠≈∞∂∇]")

# 含等号但其实是普通句子的模式，例如 "a = b, c = d" 这类散文。
_PROSE_PATTERN = re.compile(r"[a-zA-Z]{3,}\s+(is|are|was|were|equals|means)\b", re.I)


def _normalize_ws(text: str) -> str:
    """把连续空白压成单个空格，并去掉首尾空白。"""
    return re.sub(r"\s+", " ", text).strip()


def _hash_bytes(data: bytes) -> str:
    """计算内容的 sha256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def _split_numbering(text: str) -> tuple[str | None, str]:
    """把行首的章节编号拆出来。

    Args:
        text: 原始文本。

    Returns:
        ``(编号, 去掉编号后的文本)``。没有编号时编号为 ``None``。
    """
    m = _NUMBERING_RE.match(text)
    if not m:
        return None, text
    return m.group(1), text[m.end() :]


class LocalPdfBackend:
    """本地 PDF 解析后端。

    Attributes:
        name: 后端标识，固定为 ``"local"``。
    """

    name = "local"

    def __init__(self, *, keep_images: bool = False) -> None:
        """初始化后端。

        Args:
            keep_images: 是否在 Markdown 中保留表格单元格里的图片引用。
        """
        self.keep_images = keep_images

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def parse(self, source: str, *, title: str | None = None) -> ParsedDocument:
        """解析本地 PDF 文件。

        Args:
            source: PDF 文件路径。
            title: 标题覆盖值。

        Returns:
            解析结果。

        Raises:
            BackendError: 文件不存在、不是 PDF 或解析失败。
        """
        path = Path(source).expanduser()
        if not path.exists():
            raise BackendError(f"文件不存在: {path}", stage="open")
        if path.suffix.lower() != ".pdf":
            raise BackendError(f"只支持 PDF 文件，收到: {path.suffix}", stage="open")

        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise BackendError(f"读取文件失败: {exc}", stage="read") from exc

        doc_id = _hash_bytes(raw)[:16]
        try:
            doc = pymupdf.open(stream=raw, filetype="pdf")
        except Exception as exc:
            raise BackendError(f"无法解析 PDF: {exc}", stage="parse") from exc

        with doc:
            page_count = doc.page_count
            meta_title = (doc.metadata or {}).get("title") or ""
            pages = [self._read_page(doc.load_page(i)) for i in range(page_count)]
            tables = self._read_tables(doc)

        body_size = self._estimate_body_size(pages)
        markdown, headings, blocks = self._assemble(pages, tables, body_size)

        final_title = title or meta_title.strip() or self._fallback_title(headings, path)

        return ParsedDocument(
            doc_id=doc_id,
            title=final_title,
            markdown=markdown,
            headings=headings,
            blocks=blocks,
            page_count=page_count,
            backend=self.name,
            meta={
                "file_name": path.name,
                "file_size": len(raw),
                "sha256": _hash_bytes(raw),
                "body_font_size": round(body_size, 2),
            },
        )

    # ------------------------------------------------------------------
    # 内部步骤
    # ------------------------------------------------------------------
    @staticmethod
    def _read_page(page: Any) -> list[dict[str, Any]]:
        """读取一页的文本行。

        Returns:
            每个元素包含 ``text`` / ``size`` / ``bold`` / ``bbox`` / ``y0``。
        """
        out: list[dict[str, Any]] = []
        try:
            blocks = page.get_text("dict").get("blocks", [])
        except Exception:
            return out

        for blk in blocks:
            if blk.get("type") != 0:
                continue
            for line in blk.get("lines", []):
                spans = line.get("spans", [])
                text = "".join(sp.get("text", "") for sp in spans)
                if not text.strip():
                    continue
                size = max((sp.get("size", 0.0) for sp in spans), default=0.0)
                bold = any("bold" in str(sp.get("font", "")).lower() for sp in spans)
                bbox = line.get("bbox", (0, 0, 0, 0))
                out.append(
                    {
                        "text": text,
                        "size": round(size, 2),
                        "bold": bold,
                        "bbox": [round(float(v), 2) for v in bbox],
                        "y0": float(bbox[1]),
                    }
                )

        out.sort(key=lambda item: (item["y0"], item["bbox"][0]))
        return out

    @staticmethod
    def _read_tables(doc: Any) -> dict[int, list[dict[str, Any]]]:
        """抽取每页的表格。

        PyMuPDF 自带的 ``Table.extract()`` 在某些 PDF 上会把
        ``0.812`` 拆成 ``0812`` 和 ``.``，所以这里只用它来定位表格结构
        （行、列的矩形范围），单元格内容改用 words 做几何命中填充。

        Returns:
            键为页码（1 起），值为该页的表格描述列表。
        """
        result: dict[int, list[dict[str, Any]]] = {}
        for index in range(doc.page_count):
            page = doc.load_page(index)
            try:
                finder = page.find_tables()
                tables = getattr(finder, "tables", None) or []
            except Exception:
                continue
            if not tables:
                continue

            try:
                words = page.get_text("words")
            except Exception:
                words = []

            collected: list[dict[str, Any]] = []
            for tbl in tables:
                rows: list[list[str]] = []
                for row in getattr(tbl, "rows", []) or []:
                    cells: list[str] = []
                    for cell_box in getattr(row, "cells", []) or []:
                        if cell_box is None:
                            cells.append("")
                            continue
                        cells.append(_words_in_box(words, cell_box))
                    rows.append(cells)
                rows = [r for r in rows if any(c.strip() for c in r)]
                if not rows:
                    continue
                collected.append(
                    {
                        "rows": rows,
                        "bbox": [round(float(v), 2) for v in getattr(tbl, "bbox", (0, 0, 0, 0))],
                    }
                )
            if collected:
                result[index + 1] = collected
        return result

    @staticmethod
    def _estimate_body_size(pages: list[list[dict[str, Any]]]) -> float:
        """估算正文的典型字号。

        用字符数加权的字号中位数，比简单平均更稳。
        """
        samples: list[tuple[float, int]] = []
        for page in pages:
            for item in page:
                length = len(item["text"].strip())
                if length:
                    samples.append((item["size"], length))
        if not samples:
            return 11.0
        samples.sort(key=lambda pair: pair[0])
        total = sum(weight for _, weight in samples)
        acc = 0
        for size, weight in samples:
            acc += weight
            if acc >= total / 2:
                return size
        return samples[-1][0]

    @staticmethod
    def _fallback_title(headings: list[Heading], path: Path) -> str:
        """当 PDF 没有标题元数据时的兜底标题。"""
        for heading in headings:
            if heading.level == 1 and heading.text:
                return heading.text
        return path.stem

    def _assemble(
        self,
        pages: list[list[dict[str, Any]]],
        tables: dict[int, list[dict[str, Any]]],
        body_size: float,
    ) -> tuple[str, list[Heading], list[Block]]:
        """把页面数据组装成 Markdown + 标题 + 块。

        Args:
            pages: 每页的文本行。
            tables: 每页的表格。
            body_size: 正文典型字号。

        Returns:
            ``(markdown, headings, blocks)``。
        """
        md_parts: list[str] = []
        headings: list[Heading] = []
        blocks: list[Block] = []
        heading_path: list[str] = []
        char_cursor = 0

        # 首页最大字号的那一行视为文档标题，正文标题层级整体下移一级。
        title_line = self._detect_title_line(pages, body_size)
        level_shift = 1 if title_line is not None else 0

        def emit(text: str) -> None:
            """把一段文本追加到 Markdown 并推进字符游标。"""
            nonlocal char_cursor
            md_parts.append(text)
            char_cursor += len(text)

        def emit_block(
            text: str, prefix: str, suffix: str, kind: str, page: int
        ) -> tuple[int, int]:
            """输出一个块，并让块的字符区间精确指向正文本身。

            块文本与 Markdown 里带前后缀的写法不一致时，直接用偏移计算会差几个字符。
            这里显式记录正文在 Markdown 中的起止位置，保证
            ``markdown[char_start:char_end]`` 恰好等于块文本——引用定位依赖这个性质。

            Args:
                text: 块的纯文本。
                prefix: 紧贴正文之前的前缀（例如 ``"\\n$$ "``）。
                suffix: 紧贴正文之后的后缀（例如 ``" $$\\n\\n"``）。
                kind: 块类型。
                page: 页码。

            Returns:
                正文在 Markdown 中的 ``(起始, 结束)`` 字符偏移。
            """
            emit(prefix)
            start = char_cursor
            emit(text)
            end = char_cursor
            emit(suffix)
            blocks.append(
                Block(
                    text=text,
                    page=page,
                    char_start=start,
                    char_end=end,
                    heading_path=list(heading_path),
                    kind=kind,
                )
            )
            return start, end

        for page_index, page in enumerate(pages, start=1):
            page_tables = tables.get(page_index, [])
            table_bboxes = [t["bbox"] for t in page_tables]

            current_para: list[str] = []

            def flush_paragraph() -> None:
                """把累积的正文行刷成一个块。"""
                nonlocal current_para
                if not current_para:
                    return
                text = _normalize_ws(" ".join(current_para))
                current_para = []
                if not text:
                    return
                emit_block(text, "", "\n\n", "text", page_index)

            def emit_table(tbl: dict[str, Any]) -> None:
                """把一个表格渲染进 Markdown 并登记为块。"""
                md_table = self._render_table(tbl["rows"])
                if not md_table:
                    return
                flush_paragraph()
                emit_block(md_table, "\n", "\n\n", "table", page_index)

            # 把文本行与表格按纵向位置归并，保证输出顺序与原文一致。
            items: list[tuple[float, int, Any]] = []
            for item in page:
                if self._inside_table(item["bbox"], table_bboxes):
                    continue
                items.append((item["y0"], 0, item))
            for tbl in page_tables:
                items.append((tbl["bbox"][1], 1, tbl))
            items.sort(key=lambda triple: (triple[0], triple[1]))

            for _, kind_flag, payload in items:
                if kind_flag == 1:
                    emit_table(payload)
                    continue

                item = payload
                raw = item["text"]
                numbering, stripped = _split_numbering(raw)

                # 文档标题行：单独作为 H1 输出，并从正文里剔除。
                if title_line is not None and item is title_line:
                    flush_paragraph()
                    text = _normalize_ws(stripped)
                    h_start, _ = emit_block(text, "\n# ", "\n\n", "text", page_index)
                    headings.append(
                        Heading(level=1, text=text, page=page_index, char_start=h_start)
                    )
                    heading_path = [text]
                    continue

                level = self._guess_heading_level(
                    stripped, item["size"], body_size, item["bold"], numbering
                )

                if level is not None:
                    flush_paragraph()
                    text = _normalize_ws(stripped)
                    level = min(level + level_shift, 6)
                    hashes = "#" * level
                    h_start, _ = emit_block(text, f"\n{hashes} ", "\n\n", "text", page_index)
                    headings.append(
                        Heading(level=level, text=text, page=page_index, char_start=h_start)
                    )
                    del heading_path[level - 1 :]
                    heading_path.append(text)
                    continue

                # 公式单独成块，不与正文混在一起。
                line_text = _normalize_ws(raw)
                if self._is_equation(line_text):
                    flush_paragraph()
                    emit_block(line_text, "\n$$ ", " $$\n\n", "equation", page_index)
                    continue

                current_para.append(raw.strip())

            flush_paragraph()

        # 去掉首尾空白，但开头被去掉几个字符，所有字符偏移都要同步平移，
        # 否则 ``markdown[char_start:char_end]`` 就对不上块文本了。
        joined = "".join(md_parts)
        stripped = joined.strip()
        lead = len(joined) - len(joined.lstrip())
        if lead:
            for b in blocks:
                b.char_start -= lead
                b.char_end -= lead
            for h in headings:
                h.char_start -= lead

        markdown = stripped + "\n"
        return markdown, headings, blocks

    @staticmethod
    def _detect_title_line(
        pages: list[list[dict[str, Any]]], body_size: float
    ) -> dict[str, Any] | None:
        """识别文档标题行。

        判据：首页上字号明显大于正文的行，且只取最靠上的那一行。

        Args:
            pages: 每页的文本行。
            body_size: 正文典型字号。

        Returns:
            标题行，识别不到返回 ``None``。
        """
        if not pages:
            return None
        first = pages[0]
        if not first:
            return None
        biggest = max(item["size"] for item in first)
        if biggest < body_size * 1.5:
            return None
        candidates = [item for item in first if item["size"] >= biggest - 0.5]
        return candidates[0] if candidates else None

    @staticmethod
    def _guess_heading_level(
        text: str,
        size: float,
        body_size: float,
        bold: bool,
        numbering: str | None,
    ) -> int | None:
        """根据字号、加粗与编号推测标题层级，不是标题则返回 ``None``。

        Args:
            text: 行的文本。
            size: 该行字号。
            body_size: 正文的典型字号。
            bold: 是否加粗。
            numbering: 匹配到的章节编号，例如 ``"3.1"``。

        Returns:
            标题层级（1 起），或 ``None`` 表示这是正文。
        """
        stripped = text.strip()
        if not stripped:
            return None

        # 数学符号密集的行是公式碎片，不是章节标题。
        if any(ch in _MATH_SYMBOLS for ch in stripped):
            return None

        # 标题要由"有意义的字符"主导，否则像 "+ 22" 这种碎片会被误判。
        meaningful = sum(1 for ch in stripped if _MEANINGFUL.search(ch))
        if meaningful / max(len(stripped), 1) < _MEANINGFUL_RATIO:
            return None

        # 有编号的行优先认定为标题，编号的段数决定层级。
        if numbering:
            depth = numbering.rstrip(".").count(".") + 1
            return max(1, min(depth, 6))

        if len(stripped) > _HEADING_MAX_LEN:
            return None
        if stripped[-1] in _SENTENCE_END:
            return None

        is_bigger = size >= body_size * _HEADING_SIZE_RATIO
        is_bold = bold and size >= body_size * 0.95
        if not (is_bigger or is_bold):
            return None

        # 相对正文的倍数映射到层级，最多 4 级。
        if body_size <= 0:
            return 1
        ratio = size / body_size
        if ratio >= 1.8:
            return 1
        if ratio >= 1.45:
            return 2
        if ratio >= 1.25:
            return 3
        return 4

    @staticmethod
    def _inside_table(bbox: list[float], table_bboxes: list[list[float]]) -> bool:
        """判断一个文本行是否落在某个表格区域内。

        Args:
            bbox: 文本行坐标 ``[x0, y0, x1, y1]``。
            table_bboxes: 表格坐标列表。

        Returns:
            是否在表格内。
        """
        if len(bbox) < 4:
            return False
        x0, y0, x1, y1 = bbox[:4]
        for tb in table_bboxes:
            if len(tb) < 4:
                continue
            tx0, ty0, tx1, ty1 = tb[:4]
            cx = (x0 + x1) / 2
            cy = (y0 + y1) / 2
            if tx0 - 2 <= cx <= tx1 + 2 and ty0 - 2 <= cy <= ty1 + 2:
                return True
        return False

    @staticmethod
    def _is_equation(text: str) -> bool:
        """判断一段文本是否疑似独立公式。

        判据：不含中文、不太长、含公式特征符号、且数学符号密度达到阈值。
        密度阈值是关键——只含一个等号的英文句子（如 ``x = 5``）密度不足，
        真正的公式行（``L = alpha * L_ce + beta * L_kd``）才会通过。
        """
        if not text or _CHINESE.search(text):
            return False
        if len(text) > 300 or len(text) < 3:
            return False
        if _PROSE_PATTERN.search(text):
            return False

        math_count = len(_MATH_CHARS.findall(text))
        if math_count == 0:
            return False
        density = math_count / len(text)
        if density < _EQUATION_DENSITY:
            return False
        # 有 LaTeX 标记的直接判定为公式。
        if _LATEX_MARKER.search(text):
            return True
        # 否则要求至少两个数学符号，排除单个等号的普通句子。
        return math_count >= 2

    @staticmethod
    def _render_table(rows: list[list[str]]) -> str:
        """把二维数组渲染成 Markdown 表格。"""
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        padded = [row + [""] * (width - len(row)) for row in rows]
        header = padded[0]
        body = padded[1:] if len(padded) > 1 else []
        lines = ["| " + " | ".join(header) + " |"]
        lines.append("| " + " | ".join(["---"] * width) + " |")
        for row in body:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)


def _words_in_box(words: list[tuple], box: tuple[float, ...]) -> str:
    """取出落在矩形框内的词并按阅读顺序拼成文本。

    Args:
        words: PyMuPDF ``get_text("words")`` 的结果，每项为
            ``(x0, y0, x1, y1, word, block_no, line_no, word_no)``。
        box: 目标矩形 ``(x0, y0, x1, y1)``。

    Returns:
        拼接后的单元格文本，没有命中时返回空串。
    """
    if len(box) < 4:
        return ""
    bx0, by0, bx1, by1 = box[:4]
    picked = [
        w
        for w in words
        if w[0] >= bx0 - 1.5 and w[2] <= bx1 + 1.5 and w[1] >= by0 - 1.5 and w[3] <= by1 + 1.5
    ]
    if not picked:
        return ""
    picked.sort(key=lambda w: (round(w[1], 1), w[0]))
    return " ".join(w[4] for w in picked).strip()
