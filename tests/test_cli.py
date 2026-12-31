# -*- coding: utf-8 -*-
"""命令行接口测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from doclens import __version__
from doclens.cli import main


def test_parse_writes_markdown(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """parse 子命令把 Markdown 写到文件。"""
    out = tmp_path / "out.md"
    assert main(["--db", str(tmp_path / "i.db"), "parse", str(sample_pdf), "--out", str(out)]) == 0

    content = out.read_text(encoding="utf-8")
    assert content.startswith("# Knowledge Distillation")
    assert "## Introduction" in content


def test_parse_to_stdout(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """parse 子命令默认打印到 stdout。"""
    assert main(["--db", str(tmp_path / "i.db"), "parse", str(sample_pdf)]) == 0
    captured = capsys.readouterr()
    assert "# Knowledge Distillation" in captured.out


def test_index_then_search(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """index 之后能 search。"""
    db = str(tmp_path / "i.db")
    assert main(["--db", db, "index", str(sample_pdf)]) == 0
    capsys.readouterr()

    assert main(["--db", db, "search", "federated"]) == 0
    captured = capsys.readouterr()
    assert "federated" in captured.out.lower()


def test_embedding_disabled_and_pause_commands(tmp_path: Path, capsys, monkeypatch) -> None:
    db = str(tmp_path / "i.db")
    monkeypatch.delenv("DOCLENS_EMBEDDING_PROVIDER", raising=False)
    assert main(["--db", db, "embedding", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert main(["--db", db, "embedding", "backfill"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert main(["--db", db, "embedding", "pause"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert main(["--db", db, "embedding", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["paused"] is True
    assert main(["--db", db, "embedding", "resume"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "resumed"


def test_dense_cli_returns_explicit_disabled_error(tmp_path: Path, capsys) -> None:
    db = str(tmp_path / "i.db")
    assert main(["--db", db, "search", "test", "--mode", "dense", "--json"]) == 2
    assert "disabled" in capsys.readouterr().err


def test_index_json_output(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """index --json 输出合法 JSON。"""
    db = str(tmp_path / "i.db")
    assert main(["--db", db, "index", str(sample_pdf), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["status"] == "indexed"


def test_index_is_incremental_via_cli(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """重复 index 第二次会跳过。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf), "--json"])
    capsys.readouterr()

    main(["--db", db, "index", str(sample_pdf), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["status"] == "skipped"


def test_docs_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """docs 子命令列出文档。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    assert main(["--db", db, "docs"]) == 0
    assert "Knowledge Distillation" in capsys.readouterr().out


def test_locate_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """locate 子命令定位原文。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    main(["--db", db, "docs", "--json"])
    docs = json.loads(capsys.readouterr().out)
    doc_id = docs[0]["doc_id"]

    assert main(["--db", db, "locate", doc_id, "Class imbalance"]) == 0
    assert "Class imbalance" in capsys.readouterr().out


def test_locate_not_found(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """locate 找不到时返回非零退出码。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    main(["--db", db, "docs", "--json"])
    docs = json.loads(capsys.readouterr().out)
    doc_id = docs[0]["doc_id"]

    assert main(["--db", db, "locate", doc_id, "这段话根本不存在"]) == 1


def test_verify_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """verify 子命令输出引用自检结果。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()
    main(["--db", db, "docs", "--json"])
    doc_id = json.loads(capsys.readouterr().out)[0]["doc_id"]
    quote = "Class imbalance is a well known problem in fault diagnosis datasets."

    assert main(["--db", db, "verify", doc_id, quote, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "verified"

    assert main(["--db", db, "verify", doc_id, quote, "--page", "2"]) == 1


def test_evidence_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """evidence 子命令输出证据包。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    assert main(["--db", db, "evidence", "class imbalance", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["count"] >= 1
    assert result["evidence"][0]["verification"]["status"] == "verified"


def test_search_no_hit(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """搜不到时给出提示，退出码仍为 0。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    assert main(["--db", db, "search", "zzzznotfoundzzzz"]) == 0
    assert "没有命中" in capsys.readouterr().out


def test_inspect_command_json(tmp_path: Path, monkeypatch, capsys) -> None:
    """inspect 子命令输出自动图片识别结果。"""
    from doclens.backends.local_image import LocalImageBackend

    monkeypatch.setattr(
        LocalImageBackend,
        "inspect",
        lambda self, path: {
            "source_kind": "image",
            "classification": {"classification": "text_image", "should_index": True},
            "blocks": [],
        },
    )
    source = tmp_path / "shot.png"
    source.write_bytes(b"fake")

    assert main(["inspect", str(source), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["classification"]["should_index"] is True


def test_help_exits_cleanly(capsys) -> None:
    """--help 能正常输出。"""
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "doclens" in capsys.readouterr().out


def test_version_exits_cleanly(capsys) -> None:
    """--version 输出版本号。"""
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_eval_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """eval 子命令输出真实 PDF 评测报告。"""
    import shutil

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    shutil.copyfile(sample_pdf, cache_dir / "sample.pdf")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "id": "sample",
                        "title": "Sample",
                        "file": "sample.pdf",
                        "expected": {
                            "page_count": 2,
                            "snippets": [
                                {"text": "Knowledge Distillation", "page": 1}
                            ],
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert main(["eval", str(manifest), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["evaluated_count"] == 1
    assert report["documents"][0]["citation_exactness"] == 1.0


def test_rm_command(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """rm 子命令删除文档后列表为空。"""
    db = str(tmp_path / "i.db")
    assert main(["--db", db, "index", str(sample_pdf)]) == 0
    capsys.readouterr()

    assert main(["--db", db, "docs", "--json"]) == 0
    doc_id = json.loads(capsys.readouterr().out)[0]["doc_id"]

    assert main(["--db", db, "rm", doc_id]) == 0
    assert "已删除" in capsys.readouterr().out
    assert main(["--db", db, "docs", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
