# -*- coding: utf-8 -*-
"""命令行接口测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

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


def test_search_no_hit(tmp_path: Path, sample_pdf: Path, capsys) -> None:
    """搜不到时给出提示，退出码仍为 0。"""
    db = str(tmp_path / "i.db")
    main(["--db", db, "index", str(sample_pdf)])
    capsys.readouterr()

    assert main(["--db", db, "search", "zzzznotfoundzzzz"]) == 0
    assert "没有命中" in capsys.readouterr().out


def test_help_exits_cleanly(capsys) -> None:
    """--help 能正常输出。"""
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "doclens" in capsys.readouterr().out
