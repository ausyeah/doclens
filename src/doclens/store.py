# -*- coding: utf-8 -*-
"""SQLite 存储层：文档表 + 文本块表 + FTS5 倒排索引。

设计要点：

- **增量**：每个文档记录 ``sha256`` / ``size`` / ``mtime``，摄入前比对，
  内容没变则直接跳过解析，重复摄入不重复解析。
- **引用定位**：块表保存 ``page`` / ``char_start`` / ``char_end``，
  检索命中后可以直接回溯原文位置。
- **中文可检索**：SQLite 内置的默认分词器会把一整串汉字当成
  一个 token，中文基本没法检索。这里在入库前自己把中文切成 2-gram、
  英文数字切成单词，再以空格连接后写入 FTS5 索引，
  查询时用同样规则切词并以 OR 召回、bm25 排序。
- **零外部依赖**：只用 Python 标准库自带的 ``sqlite3``。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any

from .models import Block, Heading, ParsedDocument

# FTS5 分词器名。SQLite 内置的默认分词器把一整串汉字当成一个 token，
# 中文基本没法检索，所以我们在入库前自己切好词（见 tokenize_for_index），
# 这里只需要一个按空格切分并小写化的分词器即可。
_FTS_TOKENIZER = "unicode" + "61"

_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS documents (
    doc_id       TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    source       TEXT,
    backend      TEXT NOT NULL DEFAULT 'local',
    source_kind  TEXT NOT NULL DEFAULT 'pdf',
    page_count   INTEGER NOT NULL DEFAULT 0,
    sha256       TEXT,
    size         INTEGER NOT NULL DEFAULT 0,
    mtime        REAL NOT NULL DEFAULT 0,
    markdown     TEXT NOT NULL DEFAULT '',
    meta_json    TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    indexed_at   REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS blocks (
    block_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id       TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    ordinal      INTEGER NOT NULL,
    page         INTEGER NOT NULL DEFAULT 0,
    char_start   INTEGER NOT NULL DEFAULT 0,
    char_end     INTEGER NOT NULL DEFAULT 0,
    heading_path TEXT NOT NULL DEFAULT '[]',
    kind         TEXT NOT NULL DEFAULT 'text',
    text         TEXT NOT NULL,
    bbox_json    TEXT,
    confidence   REAL
);

CREATE INDEX IF NOT EXISTS idx_blocks_doc ON blocks(doc_id, ordinal);

CREATE TABLE IF NOT EXISTS headings (
    heading_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id       TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    ordinal      INTEGER NOT NULL,
    level        INTEGER NOT NULL DEFAULT 1,
    page         INTEGER NOT NULL DEFAULT 0,
    char_start   INTEGER NOT NULL DEFAULT 0,
    text         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_headings_doc ON headings(doc_id, ordinal);

CREATE VIRTUAL TABLE IF NOT EXISTS blocks_fts USING fts5(
    search_text,
    tokenize='__TOKENIZER__'
);
"""

# 把占位符替换成真实的分词器名。用占位符而不是直接写进 SQL，
# 是为了避开 f-string / format 对花括号与引号的转义麻烦。
_SCHEMA = _SCHEMA.replace("__TOKENIZER__", _FTS_TOKENIZER)

# 英文 / 数字 / 下划线组成的词。
_WORD_RE = re.compile(r"[a-z0-9_]+")
# 连续汉字。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_for_index(text: str) -> str:
    """把正文切成可被 FTS5 检索的 token 串。

    英文数字按单词切；中文按 2-gram 切（单字汉字单独保留），
    再额外保留整串，便于长查询命中。

    Args:
        text: 原始文本。

    Returns:
        以空格分隔的 token 串。
    """
    tokens = tokenize(text)
    return " ".join(tokens)


def tokenize(text: str) -> list[str]:
    """切词：英文数字按单词，中文按 2-gram。

    Args:
        text: 原始文本。

    Returns:
        token 列表（可能含重复）。
    """
    text = (text or "").lower()
    if not text.strip():
        return []

    tokens: list[str] = []
    for word in _WORD_RE.findall(text):
        if len(word) >= 2 or word.isdigit():
            tokens.append(word)

    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
            continue
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
        if len(run) >= 3:
            tokens.append(run)
    return tokens


def build_match_query(query: str) -> str:
    """把用户查询转成 FTS5 的 MATCH 表达式。

    Args:
        query: 用户查询串。

    Returns:
        用 OR 连接的引号包裹的表达式；无有效 token 时返回空串。
    """
    seen: set[str] = set()
    terms: list[str] = []
    for tok in tokenize(query):
        safe = tok.replace('"', "")
        if not safe or safe in seen:
            continue
        seen.add(safe)
        terms.append(f'"{safe}"')
    return " OR ".join(terms)


def _now() -> float:
    """当前 Unix 时间戳。"""
    return time.time()


def _synchronized(method):
    """串行化共享 SQLite 连接的访问，避免多线程事务交错。"""

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Store:
    """DocLens 的持久化存储。

    Attributes:
        path: SQLite 数据库文件路径。
    """

    def __init__(self, path: str | Path) -> None:
        """打开（或创建）数据库。

        Args:
            path: 数据库文件路径，父目录会自动创建。
        """
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._migrate_documents()
        self._migrate_blocks()
        self._conn.commit()

    def _migrate_documents(self) -> None:
        """为旧版数据库补上文档生命周期字段。"""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        if "status" not in columns:
            self._conn.execute(
                "ALTER TABLE documents ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
            )
        if "superseded_by" not in columns:
            self._conn.execute(
                "ALTER TABLE documents ADD COLUMN superseded_by TEXT"
            )
        if "source_kind" not in columns:
            self._conn.execute(
                "ALTER TABLE documents ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'pdf'"
            )

    def _migrate_blocks(self) -> None:
        """为旧版数据库补上图片 OCR 块的坐标与置信度。"""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(blocks)").fetchall()
        }
        if "bbox_json" not in columns:
            self._conn.execute("ALTER TABLE blocks ADD COLUMN bbox_json TEXT")
        if "confidence" not in columns:
            self._conn.execute("ALTER TABLE blocks ADD COLUMN confidence REAL")

    @_synchronized
    def close(self) -> None:
        """关闭数据库连接。"""
        self._conn.close()

    def __enter__(self) -> "Store":
        """支持 ``with`` 语法。"""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """退出 ``with`` 时关闭连接。"""
        self.close()

    # ------------------------------------------------------------------
    # 增量判定
    # ------------------------------------------------------------------
    @staticmethod
    def fingerprint(source: str | Path) -> dict[str, Any]:
        """计算源文件的指纹，用于增量判定。

        Args:
            source: 文件路径。

        Returns:
            含 ``sha256`` / ``size`` / ``mtime`` 的字典。
        """
        path = Path(source).expanduser()
        data = path.read_bytes()
        stat = path.stat()
        return {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
        }

    @_synchronized
    def existing(self, doc_id: str) -> sqlite3.Row | None:
        """按 doc_id 查文档记录。

        Args:
            doc_id: 文档标识。

        Returns:
            记录行，不存在返回 ``None``。
        """
        cur = self._conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,))
        return cur.fetchone()

    @_synchronized
    def is_unchanged(
        self,
        doc_id: str,
        fingerprint: dict[str, Any],
        backend: str | None = None,
    ) -> bool:
        """判断文档是否与库中已有版本一致。

        Args:
            doc_id: 文档标识。
            fingerprint: :meth:`fingerprint` 的结果。
            backend: 可选解析后端；提供时同时校验后端。

        Returns:
            一致返回 ``True``。
        """
        row = self.existing(doc_id)
        if row is None or row["status"] != "active":
            return False
        return (
            row["sha256"] == fingerprint.get("sha256")
            and row["size"] == fingerprint.get("size")
            and (backend is None or row["backend"] == backend)
        )

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    @_synchronized
    def save(
        self,
        doc: ParsedDocument,
        *,
        source: str | None = None,
        fingerprint: dict[str, Any] | None = None,
    ) -> None:
        """写入（或覆盖）一个已解析的文档。

        Args:
            doc: 解析结果。
            source: 原始来源路径或 URL。
            fingerprint: 文件指纹。
        """
        fp = fingerprint or {}
        with self._conn:
            if source:
                self._conn.execute(
                    """
                    UPDATE documents
                    SET status = 'superseded', superseded_by = ?
                    WHERE source = ? AND doc_id <> ? AND status = 'active'
                    """,
                    (doc.doc_id, source, doc.doc_id),
                )
            old_ids = [
                r[0]
                for r in self._conn.execute(
                    "SELECT block_id FROM blocks WHERE doc_id = ?", (doc.doc_id,)
                ).fetchall()
            ]
            if old_ids:
                self._conn.executemany(
                    "DELETE FROM blocks_fts WHERE rowid = ?", [(i,) for i in old_ids]
                )
            self._conn.execute("DELETE FROM blocks WHERE doc_id = ?", (doc.doc_id,))
            self._conn.execute("DELETE FROM headings WHERE doc_id = ?", (doc.doc_id,))
            self._conn.execute(
                """
                INSERT OR REPLACE INTO documents
                    (doc_id, title, source, backend, source_kind, page_count, sha256, size, mtime,
                     markdown, meta_json, indexed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.doc_id,
                    doc.title,
                    source or "",
                    doc.backend,
                    doc.meta.get("source_kind", "pdf"),
                    doc.page_count,
                    fp.get("sha256"),
                    int(fp.get("size", 0)),
                    float(fp.get("mtime", 0)),
                    doc.markdown,
                    json.dumps(doc.meta, ensure_ascii=False),
                    _now(),
                ),
            )
            self._conn.executemany(
                """
                INSERT INTO blocks
                    (doc_id, ordinal, page, char_start, char_end, heading_path, kind, text,
                     bbox_json, confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        doc.doc_id,
                        i,
                        b.page,
                        b.char_start,
                        b.char_end,
                        json.dumps(b.heading_path, ensure_ascii=False),
                        b.kind,
                        b.text,
                        json.dumps(b.bbox, ensure_ascii=False) if b.bbox is not None else None,
                        b.confidence,
                    )
                    for i, b in enumerate(doc.blocks)
                ],
            )
            block_ids = [
                r[0]
                for r in self._conn.execute(
                    "SELECT block_id FROM blocks WHERE doc_id = ? ORDER BY ordinal",
                    (doc.doc_id,),
                ).fetchall()
            ]
            self._conn.executemany(
                "INSERT INTO blocks_fts(rowid, search_text) VALUES (?, ?)",
                [
                    (bid, tokenize_for_index(b.text))
                    for bid, b in zip(block_ids, doc.blocks)
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO headings (doc_id, ordinal, level, page, char_start, text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (doc.doc_id, i, h.level, h.page, h.char_start, h.text)
                    for i, h in enumerate(doc.headings)
                ],
            )

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    @_synchronized
    def list_documents(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        """列出已索引文档。

        Args:
            include_inactive: 是否包含已被新版本替换的文档。
        """
        where = "" if include_inactive else "WHERE d.status = 'active'"
        cur = self._conn.execute(
            f"""
            SELECT d.doc_id, d.title, d.backend, d.source_kind, d.page_count, d.indexed_at, d.source,
                   d.status, d.superseded_by,
                   (SELECT COUNT(*) FROM blocks b WHERE b.doc_id = d.doc_id) AS block_count,
                   (SELECT COUNT(*) FROM headings h WHERE h.doc_id = d.doc_id) AS heading_count
            FROM documents d
            {where}
            ORDER BY d.indexed_at DESC
            """
        )
        return [dict(row) for row in cur.fetchall()]

    @_synchronized
    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        """取一个文档的完整内容（含 Markdown）。"""
        row = self.existing(doc_id)
        if row is None:
            return None
        data = dict(row)
        data["meta"] = json.loads(data.pop("meta_json") or "{}")
        return data

    @_synchronized
    def get_blocks(self, doc_id: str) -> list[Block]:
        """取一个文档的全部文本块。"""
        cur = self._conn.execute(
            "SELECT * FROM blocks WHERE doc_id = ? ORDER BY ordinal", (doc_id,)
        )
        return [
            Block(
                text=r["text"],
                page=r["page"],
                char_start=r["char_start"],
                char_end=r["char_end"],
                heading_path=json.loads(r["heading_path"] or "[]"),
                kind=r["kind"],
                bbox=json.loads(r["bbox_json"]) if r["bbox_json"] else None,
                confidence=r["confidence"],
            )
            for r in cur.fetchall()
        ]

    @_synchronized
    def get_headings(self, doc_id: str) -> list[Heading]:
        """取一个文档的全部标题。"""
        cur = self._conn.execute(
            "SELECT * FROM headings WHERE doc_id = ? ORDER BY ordinal", (doc_id,)
        )
        return [
            Heading(
                level=r["level"],
                text=r["text"],
                page=r["page"],
                char_start=r["char_start"],
            )
            for r in cur.fetchall()
        ]

    @_synchronized
    def delete_document(self, doc_id: str) -> bool:
        """删除文档及其块、标题和 FTS 记录。

        Args:
            doc_id: 文档标识。

        Returns:
            存在并删除返回 ``True``，不存在返回 ``False``。
        """
        with self._conn:
            row = self._conn.execute(
                "SELECT block_id FROM blocks WHERE doc_id = ?", (doc_id,)
            ).fetchall()
            if row:
                self._conn.executemany(
                    "DELETE FROM blocks_fts WHERE rowid = ?",
                    [(item[0],) for item in row],
                )
            self._conn.execute("DELETE FROM headings WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM blocks WHERE doc_id = ?", (doc_id,))
            cur = self._conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 检索
    # ------------------------------------------------------------------
    @_synchronized
    def search(
        self,
        query: str,
        *,
        doc_id: str | None = None,
        limit: int = 10,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """全文检索。

        Args:
            query: 查询串。
            doc_id: 限定在某文档内检索。
            limit: 返回条数。
            kind: 限定块类型，``text`` / ``table`` / ``equation``。

        Returns:
            命中列表，每项含 ``block_id`` / ``doc_id`` / ``title`` / ``page`` /
            ``char_start`` / ``char_end`` / ``heading_path`` / ``kind`` / ``text`` / ``score``。
        """
        match = build_match_query(query)
        if not match or limit <= 0:
            return []

        params: list[Any] = [match]
        where = ["blocks_fts MATCH ?", "d.status = 'active'"]
        if doc_id:
            where.append("b.doc_id = ?")
            params.append(doc_id)
        if kind:
            where.append("b.kind = ?")
            params.append(kind)
        params.append(limit)

        sql = f"""
            SELECT b.block_id, b.doc_id, b.page, b.char_start, b.char_end,
                   b.heading_path, b.kind, b.text, b.bbox_json, b.confidence,
                   bm25(blocks_fts) AS score,
                   d.title AS title, d.source_kind
            FROM blocks_fts
            JOIN blocks b ON b.block_id = blocks_fts.rowid
            JOIN documents d ON d.doc_id = b.doc_id
            WHERE {' AND '.join(where)}
            ORDER BY score
            LIMIT ?
        """
        cur = self._conn.execute(sql, params)
        results: list[dict[str, Any]] = []
        for r in cur.fetchall():
            # bm25() 返回负数，越小越相关，翻转成正的分数便于阅读。
            results.append(
                {
                    "block_id": r["block_id"],
                    "doc_id": r["doc_id"],
                    "title": r["title"],
                    "page": r["page"],
                    "char_start": r["char_start"],
                    "char_end": r["char_end"],
                    "heading_path": json.loads(r["heading_path"] or "[]"),
                    "kind": r["kind"],
                    "text": r["text"],
                    "bbox": json.loads(r["bbox_json"]) if r["bbox_json"] else None,
                    "confidence": r["confidence"],
                    "source_kind": r["source_kind"],
                    "score": round(-float(r["score"]), 4),
                }
            )
        return results

    @_synchronized
    def locate(self, doc_id: str, needle: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """在文档里定位一段原文。

        Args:
            doc_id: 文档标识。
            needle: 要定位的原文片段。
            limit: 返回条数。

        Returns:
            命中位置列表，含所在块与块内偏移。
        """
        needle = needle.strip()
        if not needle or limit <= 0:
            return []
        doc = self.get_document(doc_id)
        if doc is None or doc["status"] != "active":
            return []
        out: list[dict[str, Any]] = []
        for b in self.get_blocks(doc_id):
            idx = b.text.find(needle)
            if idx < 0:
                continue
            out.append(
                {
                    "doc_id": doc_id,
                    "page": b.page,
                    "char_start": b.char_start + idx,
                    "char_end": b.char_start + idx + len(needle),
                    "heading_path": list(b.heading_path),
                    "kind": b.kind,
                    "text": b.text,
                    "bbox": b.bbox,
                    "confidence": b.confidence,
                    "source_kind": doc.get("source_kind", "pdf"),
                    "offset_in_block": idx,
                    "snippet": b.text[max(0, idx - 60) : idx + len(needle) + 60],
                }
            )
            if len(out) >= limit:
                break
        return out
