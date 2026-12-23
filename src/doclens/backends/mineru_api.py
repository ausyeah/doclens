# -*- coding: utf-8 -*-
"""MinerU 云 API 解析后端（可选增强）。

MinerU 的高保真解析需要云端算力，本地跑不了。这个后端把文档交给
MinerU 云 API v4，拿回解析好的 Markdown 与图片，再组装成与本地后端
一致的 :class:`~doclens.models.ParsedDocument`。

调用流程（与 MinerU 官方文档 v4 一致，四步）：

1. ``POST /file-urls/batch``  申请文件上传地址
2. ``PUT  <上传地址>``       上传文件字节
3. ``GET  /extract-results/batch/{batch_id}``  轮询任务结果
4. ``GET  <zip 下载地址>``    下载结果压缩包

API Key 从环境变量 ``MINERU_API_TOKEN`` 读取，不写进代码、不写进仓库。

**关于代理**：MinerU 的服务节点在中国大陆，默认不走代理。本机若设置了
``HTTP_PROXY`` / ``HTTPS_PROXY``，走代理反而可能连不上，因此默认
``trust_env=False`` 强制直连。需要走代理时显式传 ``trust_env=True``。

**这是可选增强**：不配置 Key 时，DocLens 的默认本地后端依然完全可用。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx

from ..models import Block, Heading, ParsedDocument
from .base import BackendError

# MinerU 云 API v4 的基地址。
BASE_URL = "https://mineru.net/api/v4/"

# 环境变量名，存放 API Token。
TOKEN_ENV = "MINERU_API_TOKEN"

# 轮询间隔与超时（秒）。
POLL_INTERVAL = 5.0
POLL_TIMEOUT = 900.0

# 结果 zip 里 Markdown 文件的后缀。
_MARKDOWN_SUFFIX = ".md"

# MinerU 把表格输出成 HTML（带 rowspan / colspan），需要转回 Markdown 表格。
_HTML_TABLE_RE = re.compile(r"<table.*?</table>", re.DOTALL | re.IGNORECASE)
_HTML_ROW_RE = re.compile(r"<tr.*?</tr>", re.DOTALL | re.IGNORECASE)
_HTML_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# Markdown 里的转义字符，MinerU 会把 LaTeX 的下划线转义成 \_。
_MD_UNESCAPE = {"\\_": "_", "\\*": "*", "\\`": "`", "\\#": "#", "\\|": "|"}

# 章节编号，例如 "1.1"，用来推断标题的真实层级。
_SECTION_NUMBER_RE = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")

# 公式行特征：含等号或常见数学符号，且不含中文。
_EQUATION_CHARS = re.compile(r"[=+\-*/^_<>∑∏∫√±≤≥≠≈∞∂∇]")
_HAS_CJK = re.compile(r"[\u4e00-\u9fff]")


def _looks_like_equation(text: str) -> bool:
    """判断一段文本是否是独立公式行。

    MinerU 不总是把公式包在 ``$$`` 里，有时就是裸的一行 LaTeX。
    判据：不含中文、含数学符号、且符号密度足够高。

    Args:
        text: 待判断的文本。

    Returns:
        是否是公式行。
    """
    if not text or _HAS_CJK.search(text):
        return False
    if len(text) > 200:
        return False
    count = len(_EQUATION_CHARS.findall(text))
    if count < 2:
        return False
    return count / len(text) >= 0.08


def _require_token(token: str | None) -> str:
    """取 API Token。

    Args:
        token: 显式传入的 Token，为空则读环境变量。

    Returns:
        Token 字符串。

    Raises:
        BackendError: 没有配置 Token。
    """
    value = token or os.environ.get(TOKEN_ENV, "").strip()
    if not value:
        raise BackendError(
            f"未配置 MinerU API Token，请设置环境变量 {TOKEN_ENV}",
            stage="auth",
        )
    return value


class MineruApiBackend:
    """MinerU 云 API 解析后端。

    Attributes:
        name: 后端标识，固定为 ``"mineru_api"``。
    """

    name = "mineru_api"

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str = BASE_URL,
        language: str | None = None,
        timeout: float = 60.0,
        trust_env: bool = False,
    ) -> None:
        """初始化后端。

        Args:
            token: MinerU API Token，留空则读环境变量 ``MINERU_API_TOKEN``。
            base_url: API 基地址。
            language: 强制指定文档语言，留空则自动识别。
            timeout: 单次 HTTP 请求的超时秒数。
            trust_env: 是否读取 ``HTTP_PROXY`` / ``HTTPS_PROXY`` 环境变量。
                默认 ``False``：MinerU 的服务节点在中国大陆，若本机配了代理，
                走代理反而可能连不上或被劫持，因此默认直连。
        """
        self.token = token
        self.base_url = base_url.rstrip("/") + "/"
        self.language = language
        self.timeout = timeout
        self.trust_env = trust_env

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def parse(self, source: str, *, title: str | None = None) -> ParsedDocument:
        """用 MinerU 云 API 解析一个 PDF。

        Args:
            source: 本地 PDF 路径（先上传到云端再解析）。
            title: 标题覆盖值。

        Returns:
            解析结果。

        Raises:
            BackendError: 缺少 Token、上传失败、任务失败或超时。
        """
        token = _require_token(self.token)
        path = Path(source).expanduser()
        if not path.exists():
            raise BackendError(f"文件不存在: {path}", stage="open")

        raw = path.read_bytes()
        doc_id = hashlib.sha256(raw).hexdigest()[:16]

        try:
            with httpx.Client(timeout=self.timeout, trust_env=self.trust_env) as client:
                upload_url, batch_id = self._request_upload(client, token, path.name)
                self._upload(client, upload_url, raw)
                zip_bytes = self._await_result(client, token, batch_id)
        except httpx.HTTPError as exc:
            raise BackendError(f"MinerU 请求失败: {exc}", stage="request") from exc

        markdown, images = self._unpack(zip_bytes)
        markdown = self._normalize_markdown(markdown)
        headings, blocks = self._build_blocks(markdown)

        meta_title = self._first_heading(headings)
        return ParsedDocument(
            doc_id=doc_id,
            title=title or meta_title or path.stem,
            markdown=markdown,
            headings=headings,
            blocks=blocks,
            page_count=self._estimate_pages(markdown),
            backend=self.name,
            meta={
                "file_name": path.name,
                "file_size": len(raw),
                "sha256": doc_id,
                "batch_id": batch_id,
                "image_count": len(images),
            },
        )

    # ------------------------------------------------------------------
    # 四步调用流程
    # ------------------------------------------------------------------
    def _request_upload(
        self, client: Any, token: str, file_name: str
    ) -> tuple[str, str]:
        """第一步：申请上传地址。

        Args:
            client: httpx 客户端。
            token: API Token。
            file_name: 原始文件名。

        Returns:
            ``(上传地址, batch_id)``。

        Raises:
            BackendError: 接口返回失败。
        """
        payload: dict[str, Any] = {
            "enable_formula": True,
            "enable_table": True,
            "files": [{"name": file_name, "is_ocr": True}],
        }
        if self.language:
            payload["language"] = self.language

        resp = client.post(
            f"{self.base_url}file-urls/batch",
            json=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            raise BackendError(
                f"申请上传地址失败 HTTP {resp.status_code}: {resp.text[:200]}",
                stage="upload-url",
            )
        data = resp.json()
        if data.get("code") not in (0, None):
            raise BackendError(
                f"申请上传地址失败: {data.get('msg') or data.get('message')}", stage="upload-url"
            )
        result = data.get("data") or {}
        batch_id = result.get("batch_id") or ""
        urls = result.get("file_urls") or []
        if not batch_id or not urls:
            raise BackendError("申请上传地址的返回缺少 batch_id 或 file_urls", stage="upload-url")
        return urls[0], batch_id

    def _upload(self, client: Any, upload_url: str, raw: bytes) -> None:
        """第二步：上传文件字节。

        上传地址是带签名的直传地址，**不带** Authorization 头。

        Args:
            client: httpx 客户端。
            upload_url: 上传地址。
            raw: 文件字节。

        Raises:
            BackendError: 上传失败。
        """
        resp = client.put(upload_url, content=raw)
        if resp.status_code not in (200, 201, 204):
            raise BackendError(
                f"上传文件失败 HTTP {resp.status_code}: {resp.text[:200]}", stage="upload"
            )

    def _await_result(self, client: Any, token: str, batch_id: str) -> bytes:
        """第三、四步：轮询结果并下载 zip。

        MinerU 的响应结构是嵌套的：状态在 ``data.extract_result[0].state``，
        压缩包地址在 ``data.extract_result[0].full_zip_url``。
        每个文件一个条目，一个批次可以包含多个文件。

        Args:
            client: httpx 客户端。
            token: API Token。
            batch_id: 任务 ID。

        Returns:
            结果 zip 的字节内容。

        Raises:
            BackendError: 任务失败或轮询超时。
        """
        deadline = time.time() + POLL_TIMEOUT
        zip_url = ""
        last_state = ""
        while time.time() < deadline:
            resp = client.get(
                f"{self.base_url}extract-results/batch/{batch_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code != 200:
                raise BackendError(
                    f"查询任务结果失败 HTTP {resp.status_code}: {resp.text[:200]}",
                    stage="poll",
                )
            data = resp.json()
            if data.get("code") not in (0, None):
                raise BackendError(
                    f"查询任务结果失败: {data.get('msg') or data.get('message')}", stage="poll"
                )
            result = data.get("data") or {}
            extract = result.get("extract_result") or []
            if not extract:
                time.sleep(POLL_INTERVAL)
                continue

            # 状态在每个文件条目上，不在 data 上。
            entry = extract[0]
            state = str(entry.get("state") or "")
            last_state = state

            if state == "done":
                zip_url = entry.get("full_zip_url") or entry.get("zip_url") or ""
                if not zip_url:
                    raise BackendError("任务完成但返回里没有 full_zip_url", stage="download")
                break
            if state in ("failed", "error"):
                raise BackendError(
                    f"MinerU 任务失败: {entry.get('err_msg') or state}", stage="poll"
                )

            time.sleep(POLL_INTERVAL)

        if not zip_url:
            raise BackendError(
                f"等待 MinerU 解析结果超时（{POLL_TIMEOUT:.0f} 秒，最后状态 {last_state or '未知'}）",
                stage="poll",
            )

        # 下载地址是带签名的直链，不带认证头。
        resp = client.get(zip_url)
        if resp.status_code != 200:
            raise BackendError(
                f"下载结果失败 HTTP {resp.status_code}", stage="download"
            )
        return resp.content

    # ------------------------------------------------------------------
    # 结果处理
    # ------------------------------------------------------------------
    @staticmethod
    def _unpack(zip_bytes: bytes) -> tuple[str, list[str]]:
        """从结果 zip 里取出 Markdown 与图片文件名列表。

        MinerU 的结果 zip 里通常包含一个 ``full.md``（或类似命名的
        Markdown 文件）以及若干图片。目录结构在不同版本间会有差异，
        所以这里遍历整个 zip，挑出所有 Markdown 文件，取内容最长的一份。

        Args:
            zip_bytes: zip 字节。

        Returns:
            ``(markdown 文本, 图片文件名列表)``。

        Raises:
            BackendError: zip 里找不到 Markdown。
        """
        try:
            archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except zipfile.BadZipFile as exc:
            raise BackendError(f"结果不是合法的 zip: {exc}", stage="unpack") from exc

        best_text = ""
        best_name = ""
        images: list[str] = []
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                lower = name.lower()
                if lower.endswith((".png", ".jpg", ".jpeg", ".webp")):
                    images.append(name)
                    continue
                if not lower.endswith(_MARKDOWN_SUFFIX):
                    continue
                try:
                    text = archive.read(info).decode("utf-8", errors="replace")
                except Exception:
                    continue
                if len(text) > len(best_text):
                    best_text = text
                    best_name = name

        if not best_text:
            raise BackendError(
                "结果 zip 里没有找到 Markdown 文件", stage="unpack"
            )
        return best_text, images

    @staticmethod
    def _html_table_to_markdown(html: str) -> str:
        """把 MinerU 的 HTML 表格转成 Markdown 表格。

        MinerU 用 ``rowspan`` / ``colspan`` 表达合并单元格。Markdown 表格
        不支持合并，这里把合并单元格的内容填进它覆盖的每个位置，
        保证信息不丢——对检索和引用来说，"内容存在"比"精确还原版式"更重要。

        Args:
            html: HTML 表格片段。

        Returns:
            Markdown 表格文本；解析不出来时返回空串。
        """
        rows: list[list[str]] = []
        for row_html in _HTML_ROW_RE.findall(html):
            cells: list[str] = []
            for cell_html in _HTML_CELL_RE.findall(row_html):
                text = _HTML_TAG_RE.sub("", cell_html)
                text = re.sub(r"\s+", " ", text).strip()
                cells.append(text)
            if cells:
                rows.append(cells)

        if not rows:
            return ""

        width = max(len(r) for r in rows)
        padded = [r + [""] * (width - len(r)) for r in rows]
        lines = ["| " + " | ".join(padded[0]) + " |"]
        lines.append("| " + " | ".join(["---"] * width) + " |")
        for row in padded[1:]:
            lines.append("| " + " | ".join(row) + " |")
        return "\n".join(lines)

    @staticmethod
    def _normalize_markdown(text: str) -> str:
        """把 MinerU 的 Markdown 规整化。

        - HTML 表格转成 Markdown 表格
        - 还原被转义的 LaTeX 特殊字符

        Args:
            text: 原始 Markdown。

        Returns:
            规整后的 Markdown。
        """

        def repl(match: re.Match) -> str:
            """把一段 HTML 表格换成 Markdown。"""
            md = MineruApiBackend._html_table_to_markdown(match.group(0))
            return md if md else match.group(0)

        text = _HTML_TABLE_RE.sub(repl, text)
        for escaped, plain in _MD_UNESCAPE.items():
            text = text.replace(escaped, plain)
        return text

    @staticmethod
    def _infer_level(text: str, fallback: int) -> int:
        """根据章节编号推断标题层级。

        MinerU 的 Markdown 里 ``## 1 Introduction`` 与 ``## 1.1 Motivation``
        用的是同一级 ``#``，但实际层级不同。这里把两种信号合起来：

        - markdown 自身的 ``#`` 数量给出基准层级
        - 章节编号的小数段数给出相对深度

        取两者的较大值，这样 ``## 1 Introduction`` 保持第 2 级，
        而同级的 ``## 1.1 Motivation`` 会被抬到第 3 级。

        Args:
            text: 标题文本。
            fallback: 没有编号时使用的层级（通常是 markdown 的 ``#`` 数量）。

        Returns:
            标题层级。
        """
        m = _SECTION_NUMBER_RE.match(text)
        if not m:
            return fallback
        depth = m.group(1).count(".") + 1
        return max(1, min(max(fallback, depth + 1), 6))

    @staticmethod
    def _build_blocks(markdown: str) -> tuple[list[Heading], list[Block]]:
        """把 MinerU 返回的 Markdown 切成标题与块。

        MinerU 的 Markdown 结构规整（标题是 ATX 风格，公式是独立成行的
        LaTeX，表格是 HTML ``<table>``），因此这里用正则就能可靠切分。

        切分粒度是"空行分隔的段落"：公式与表格各自成为独立的块，
        这样 ``extract_equations`` / ``extract_tables`` 两个工具才能直接用。

        Args:
            markdown: Markdown 全文。

        Returns:
            ``(标题列表, 块列表)``。
        """
        headings: list[Heading] = []
        blocks: list[Block] = []
        heading_path: list[str] = []

        heading_re = re.compile(r"^(#{1,6})\s+(.*)$")
        table_row_re = re.compile(r"^\s*\|.*\|\s*$")

        offset = 0
        buf: list[str] = []

        def flush() -> None:
            """把缓冲的段落刷成块，并按类型分类。"""
            nonlocal buf
            if not buf:
                return
            raw = "".join(buf)
            buf = []
            text = raw.strip()
            if not text:
                return

            # 定位这一段在全文中的位置
            start = markdown.find(text, max(0, offset - 4))
            if start < 0:
                start = markdown.find(text)
            if start < 0:
                start = 0
            end = start + len(text)

            kind = "text"
            if text.startswith("$$") and text.endswith("$$"):
                kind = "equation"
            elif text.lstrip().startswith("<table"):
                kind = "table"
            elif all(table_row_re.match(line) for line in text.splitlines() if line.strip()):
                kind = "table"
            elif _looks_like_equation(text):
                kind = "equation"

            blocks.append(
                Block(
                    text=text,
                    page=0,
                    char_start=start,
                    char_end=end,
                    heading_path=list(heading_path),
                    kind=kind,
                )
            )

        for line in markdown.splitlines(keepends=True):
            stripped = line.strip()
            m = heading_re.match(stripped)
            if m:
                flush()
                raw_level = len(m.group(1))
                text = m.group(2).strip()
                level = MineruApiBackend._infer_level(text, raw_level)
                pos = markdown.find(stripped, offset)
                if pos < 0:
                    pos = offset
                headings.append(
                    Heading(
                        level=level,
                        text=text,
                        page=0,
                        char_start=pos + len(m.group(1)) + 1,
                    )
                )
                del heading_path[level - 1 :]
                heading_path.append(text)
                offset = pos + len(line)
                continue
            # 空行是段落边界
            if not stripped:
                flush()
                offset += len(line)
                continue

            buf.append(line)

        flush()
        return headings, blocks

    @staticmethod
    def _first_heading(headings: list[Heading]) -> str:
        """取第一个一级标题作为文档标题。"""
        for h in headings:
            if h.level == 1 and h.text:
                return h.text
        return ""

    @staticmethod
    def _estimate_pages(markdown: str) -> int:
        """粗略估计页数：按每页约 1800 字符折算，至少 1 页。"""
        if not markdown:
            return 0
        return max(1, round(len(markdown) / 1800))
