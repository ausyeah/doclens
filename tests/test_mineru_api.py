# -*- coding: utf-8 -*-
"""MinerU 云后端的测试。

用假的 HTTP 客户端模拟四步流程，不需要真实的 API Key 与网络。
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from doclens.backends.base import BackendError
from doclens.backends.mineru_api import MineruApiBackend, _looks_like_equation


class FakeResponse:
    """假的 httpx 响应。"""

    def __init__(self, status_code: int, payload: Any = None, content: bytes = b"") -> None:
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.text = content.decode("utf-8", errors="replace") if content else ""

    def json(self) -> Any:
        """返回预设的 JSON。"""
        return self._payload


class FakeClient:
    """假的 httpx 客户端，按调用顺序返回预设响应。"""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self._index = 0

    def _next(self, method: str, url: str) -> FakeResponse:
        self.calls.append((method, url))
        resp = self.responses[self._index]
        self._index += 1
        return resp

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        """模拟 POST。"""
        return self._next("POST", url)

    def put(self, url: str, **kwargs: Any) -> FakeResponse:
        """模拟 PUT。"""
        return self._next("PUT", url)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """模拟 GET。"""
        return self._next("GET", url)

    def __enter__(self) -> "FakeClient":
        """支持 ``with``。"""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """退出 ``with``。"""


def _zip_with_markdown(text: str) -> bytes:
    """做一个包含 Markdown 的 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("full.md", text)
        z.writestr("images/fig1.png", b"\x89PNG fake")
    return buf.getvalue()


def _zip_with_payloads(text: str, payloads: dict[str, object]) -> bytes:
    """做一个同时包含 Markdown 和 JSON 结构结果的 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("full.md", text)
        for name, payload in payloads.items():
            z.writestr(name, json.dumps(payload, ensure_ascii=False))
    return buf.getvalue()


SAMPLE_MD = """# Title of Paper

## 1 Introduction

This is the first paragraph of the introduction.

$$ E = mc^2 $$

| Method | Score |
| --- | --- |
| Ours | 0.91 |

## 2 Method

Second paragraph here.
"""

# MinerU 的真实响应结构：状态在 data.extract_result[0].state，
# 压缩包地址在 data.extract_result[0].full_zip_url。
def _poll_done(batch_id: str = "b1") -> dict:
    """构造一个"任务已完成"的轮询响应。"""
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            "batch_id": batch_id,
            "extract_result": [
                {
                    "file_name": "sample.pdf",
                    "state": "done",
                    "err_msg": "",
                    "full_zip_url": "https://dl/r.zip",
                }
            ],
        },
    }


def _poll_failed() -> dict:
    """构造一个"任务失败"的轮询响应。"""
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            "batch_id": "b1",
            "extract_result": [
                {"file_name": "sample.pdf", "state": "failed", "err_msg": "解析失败"}
            ],
        },
    }


def _upload_ok() -> dict:
    """构造一个"申请上传地址成功"的响应。"""
    return {
        "code": 0,
        "msg": "ok",
        "data": {"batch_id": "b1", "file_urls": ["https://up/x"]},
    }


def _patch_client(monkeypatch: pytest.MonkeyPatch, responses: list[FakeResponse]) -> None:
    """把 httpx.Client 换成假的客户端。"""
    import doclens.backends.mineru_api as mod

    monkeypatch.setattr(
        mod.httpx, "Client", lambda **kwargs: FakeClient(responses), raising=True
    )


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """没有配置 Token 时报明确的错。"""
    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)
    backend = MineruApiBackend()
    with pytest.raises(BackendError) as exc:
        backend.parse(str(sample_pdf))
    assert exc.value.stage == "auth"


def test_full_flow(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """四步流程走通，产出可用的 ParsedDocument。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(SAMPLE_MD)),
    ]
    _patch_client(monkeypatch, responses)

    doc = backend.parse(str(sample_pdf))

    assert doc.backend == "mineru_api"
    assert doc.title == "Title of Paper"
    assert doc.page_count >= 1
    assert any(b.text == "This is the first paragraph of the introduction." for b in doc.blocks)


def test_call_sequence(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """调用顺序是：申请地址 → 上传 → 轮询 → 下载。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(SAMPLE_MD)),
    ]
    client = FakeClient(responses)
    import doclens.backends.mineru_api as mod

    monkeypatch.setattr(mod.httpx, "Client", lambda **kwargs: client)

    backend.parse(str(sample_pdf))
    methods = [m for m, _ in client.calls]
    urls = [u for _, u in client.calls]

    assert methods == ["POST", "PUT", "GET", "GET"]
    assert urls[0].endswith("file-urls/batch")
    assert urls[2].endswith("extract-results/batch/b1")
    # 下载走的是 full_zip_url
    assert urls[3] == "https://dl/r.zip"


def test_headings_are_parsed(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """Markdown 里的标题被切成层级结构。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(SAMPLE_MD)),
    ]
    _patch_client(monkeypatch, responses)

    doc = backend.parse(str(sample_pdf))

    levels = {h.text: h.level for h in doc.headings}
    assert levels["Title of Paper"] == 1
    assert levels["1 Introduction"] == 2
    assert levels["2 Method"] == 2


def test_html_table_becomes_markdown(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """MinerU 的 HTML 表格被转成 Markdown 表格。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    html_md = (
        "# T\n\n"
        '<table><tr><td rowspan=1 colspan=1>Method</td><td rowspan=1 colspan=1>Acc</td></tr>'
        "<tr><td>Ours</td><td>0.91</td></tr></table>\n"
    )
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(html_md)),
    ]
    _patch_client(monkeypatch, responses)

    doc = backend.parse(str(sample_pdf))

    tables = [b for b in doc.blocks if b.kind == "table"]
    assert len(tables) == 1
    assert "| Method | Acc |" in tables[0].text
    assert "0.91" in tables[0].text
    assert "<table" not in doc.markdown


def test_section_number_infers_level(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """编号小节（1.1）即使和父节同为 ## 也能还原出层级差。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    md = "# T\n\n## 1 Intro\n\ntext\n\n## 1.1 Sub\n\nmore\n"
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(md)),
    ]
    _patch_client(monkeypatch, responses)

    doc = backend.parse(str(sample_pdf))

    levels = {h.text: h.level for h in doc.headings}
    assert levels["1 Intro"] == 2
    assert levels["1.1 Sub"] == 3


def test_upload_url_error(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """申请上传地址失败时报错。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    responses = [FakeResponse(500, content=b"server error")]
    _patch_client(monkeypatch, responses)

    with pytest.raises(BackendError) as exc:
        backend.parse(str(sample_pdf))

    assert exc.value.stage == "upload-url"


def test_task_failure_raises(monkeypatch: pytest.MonkeyPatch, sample_pdf: Path) -> None:
    """任务失败时明确报错。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    backend = MineruApiBackend()

    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_failed()),
    ]
    _patch_client(monkeypatch, responses)

    with pytest.raises(BackendError) as exc:
        backend.parse(str(sample_pdf))

    assert exc.value.stage == "poll"


def test_zip_without_markdown_raises() -> None:
    """zip 里没有 Markdown 时报错。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.txt", "no markdown here")
    with pytest.raises(BackendError) as exc:
        MineruApiBackend._unpack(buf.getvalue())
    assert exc.value.stage == "unpack"


def test_unpack_finds_markdown_and_images() -> None:
    """能从 zip 里挑出 Markdown 与图片列表。"""
    text, images = MineruApiBackend._unpack(_zip_with_markdown(SAMPLE_MD))
    assert "# Title of Paper" in text
    assert len(images) == 1
    assert images[0].endswith(".png")


def test_unpack_rejects_bad_zip() -> None:
    """非法 zip 报错。"""
    with pytest.raises(BackendError):
        MineruApiBackend._unpack(b"not a zip at all")


def test_html_table_expands_rowspan_and_colspan() -> None:
    """合并单元格的内容会填满它覆盖的每个位置。"""
    html = """
    <table>
      <tr><th rowspan="2">Method</th><th colspan="2">Score</th></tr>
      <tr><th>Acc</th><th>F1</th></tr>
      <tr><td>Ours</td><td>0.91</td><td>0.88</td></tr>
    </table>
    """
    md = MineruApiBackend._html_table_to_markdown(html)
    rows = [line for line in md.splitlines() if line.startswith("|") and "---" not in line]
    assert rows[0] == "| Method | Score | Score |"
    assert rows[1] == "| Method | Acc | F1 |"
    assert rows[2] == "| Ours | 0.91 | 0.88 |"


def test_table_with_caption_is_classified_as_table() -> None:
    """表格标题与 Markdown 表格同块时仍应识别为表格。"""
    md = (
        "Table 1: Results\n"
        "| Method | Score |\n"
        "| --- | --- |\n"
        "| Ours | 0.91 |\n"
    )
    _, blocks = MineruApiBackend._build_blocks(md)
    assert len(blocks) == 1
    assert blocks[0].kind == "table"


def test_url_is_not_equation() -> None:
    """MinerU 正文里的 URL 不应被误判成公式。"""
    assert not _looks_like_equation(
        "13https://cloudplatform.googleblog.com/2018/06/Cloud-TPU-now-offers-preemptible-pricing-and-globalavailability.html"
    )


def test_content_list_restores_real_pages(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path
) -> None:
    """优先使用 MinerU content_list 的真实页码。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    payload = {
        "sample_content_list.json": [
            {"type": "text", "text": "Title of Paper", "page_idx": 0},
            {"type": "text", "text": "1 Introduction", "page_idx": 0},
            {
                "type": "text",
                "text": "This is the first paragraph of the introduction.",
                "page_idx": 0,
            },
            {"type": "equation", "text": "$$ E = mc^2 $$", "page_idx": 0},
            {
                "type": "table",
                "table_body": "<table><tr><td>Method</td><td>Score</td></tr><tr><td>Ours</td><td>0.91</td></tr></table>",
                "page_idx": 1,
            },
            {"type": "text", "text": "2 Method", "page_idx": 1},
            {"type": "text", "text": "Second paragraph here.", "page_idx": 1},
        ]
    }
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_payloads(SAMPLE_MD, payload)),
    ]
    _patch_client(monkeypatch, responses)

    doc = MineruApiBackend().parse(str(sample_pdf))

    assert doc.page_count == 2
    first = next(b for b in doc.blocks if b.text.startswith("This is the first"))
    second = next(b for b in doc.blocks if b.text == "Second paragraph here.")
    assert first.page == 1
    assert second.page == 2
    assert doc.meta["page_mapping"]["source"] == "mineru_content"
    assert doc.meta["page_mapping"]["unmapped"] == 0


def test_content_list_v2_restores_pages(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path
) -> None:
    """兼容按页组织的 content_list_v2 列表结构。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    payload = {
        "sample_content_list_v2.json": [
            [{"type": "text", "text": "Title of Paper"}],
            [{"type": "text", "text": "Second paragraph here."}],
        ]
    }
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_payloads(SAMPLE_MD, payload)),
    ]
    _patch_client(monkeypatch, responses)

    doc = MineruApiBackend().parse(str(sample_pdf))

    second = next(b for b in doc.blocks if b.text == "Second paragraph here.")
    assert second.page == 2
    assert doc.meta["page_mapping"]["source"] == "mineru_content"


def test_pdf_text_fallback_restores_pages(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path
) -> None:
    """没有结构化页码时，用原 PDF 文本做兜底映射。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    md = """# Knowledge Distillation for Federated Diagnosis

Federated learning enables collaborative model training without sharing raw data.

Class imbalance is a well known problem in fault diagnosis datasets.

We evaluate on UNSW-NB15 with three seeds and four resampling strategies.
"""
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(md)),
    ]
    _patch_client(monkeypatch, responses)

    doc = MineruApiBackend().parse(str(sample_pdf))

    assert doc.page_count == 2
    blocks = {b.text: b for b in doc.blocks}
    assert blocks["Federated learning enables collaborative model training without sharing raw data."].page == 1
    assert blocks["Class imbalance is a well known problem in fault diagnosis datasets."].page == 1
    assert blocks["We evaluate on UNSW-NB15 with three seeds and four resampling strategies."].page == 2
    assert doc.meta["page_mapping"]["source"] == "pdf_text"
    assert doc.meta["page_mapping"]["unmapped"] == 0


def test_page_mapping_rejects_reordered_tokens() -> None:
    """乱序词袋不能把片段映射到错误页面。"""
    assert MineruApiBackend._match_page(
        "alpha beta gamma delta epsilon",
        [("epsilon delta gamma beta alpha", 1)],
        ["unrelated page text"],
    ) == 0


def test_page_mapping_rejects_ambiguous_exact_match() -> None:
    """相同文本出现在多个页面时保留未知页码，而不是猜第一页。"""
    assert MineruApiBackend._match_page(
        "repeated exact sentence",
        [("repeated exact sentence", 1), ("repeated exact sentence", 2)],
        [],
    ) == 0


def test_unknown_page_stays_zero(
    monkeypatch: pytest.MonkeyPatch, sample_pdf: Path
) -> None:
    """无法可靠映射时保留 page=0，而不是伪造页码。"""
    monkeypatch.setenv("MINERU_API_TOKEN", "test-token")
    md = "# T\n\nThis sentence does not appear anywhere in the source PDF.\n"
    responses = [
        FakeResponse(200, _upload_ok()),
        FakeResponse(200),
        FakeResponse(200, _poll_done()),
        FakeResponse(200, content=_zip_with_markdown(md)),
    ]
    _patch_client(monkeypatch, responses)

    doc = MineruApiBackend().parse(str(sample_pdf))

    block = next(b for b in doc.blocks if b.text.startswith("This sentence"))
    assert block.page == 0
    assert doc.meta["page_mapping"]["unmapped"] >= 1
