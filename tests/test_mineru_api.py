# -*- coding: utf-8 -*-
"""MinerU 云后端的测试。

用假的 HTTP 客户端模拟四步流程，不需要真实的 API Key 与网络。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest

from doclens.backends.base import BackendError
from doclens.backends.mineru_api import MineruApiBackend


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
