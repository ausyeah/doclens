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
import math
import re
import sqlite3
import threading
import time
import unicodedata
from functools import wraps
from pathlib import Path
from typing import Any

from .models import Block, Heading, ParsedDocument
from .locators import (
    QUALITY_SCHEMA_VERSION,
    OCR_LIMITATIONS,
    normalize_min_useful_chars,
    normalize_ocr_mode,
)
from .vectors import ModelNamespace, VectorWrite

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
    locator_json TEXT,
    confidence   REAL,
    embedding_content_hash TEXT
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

CREATE TABLE IF NOT EXISTS block_embeddings (
    block_id          INTEGER NOT NULL REFERENCES blocks(block_id) ON DELETE CASCADE,
    content_hash      TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model_id          TEXT NOT NULL,
    model_revision    TEXT NOT NULL,
    dimension         INTEGER NOT NULL,
    normalized        INTEGER NOT NULL DEFAULT 1,
    embedding_version TEXT NOT NULL,
    vector_blob       BLOB NOT NULL,
    status            TEXT NOT NULL DEFAULT 'ready',
    error             TEXT,
    indexed_at        REAL NOT NULL DEFAULT 0,
    pending           INTEGER NOT NULL DEFAULT 0,
    precision         TEXT NOT NULL DEFAULT 'fp32',
    prefix_version    TEXT NOT NULL DEFAULT 'raw-v1',
    normalization_version TEXT NOT NULL DEFAULT 'l2-v1',
    chunking_version  TEXT NOT NULL DEFAULT 'text-v1',
    encoding_version   TEXT NOT NULL DEFAULT 'legacy-v0',
    PRIMARY KEY (
        block_id, provider, model_id, model_revision, dimension, normalized,
        embedding_version, precision, prefix_version, normalization_version, chunking_version,
        encoding_version
    )
);

CREATE TABLE IF NOT EXISTS embedding_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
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


def namespace_filter_fields() -> tuple[str, ...]:
    return (
        "provider",
        "model_id",
        "model_revision",
        "dimension",
        "normalized",
        "embedding_version",
        "precision",
        "prefix_version",
        "normalization_version",
        "chunking_version",
        "encoding_version",
    )


def namespace_filter(namespace: ModelNamespace) -> tuple[Any, ...]:
    values = namespace.as_dict()
    return tuple(
        int(values[key]) if key == "normalized" else values[key]
        for key in namespace_filter_fields()
    )


def encode_vector(vector: list[float]) -> bytes:
    """用固定小端 float32 存储，并在查询时严格校验维度。"""
    import struct

    return struct.pack(f"<{len(vector)}f", *vector)


def decode_vector(blob: bytes, dimension: int) -> list[float]:
    import struct

    expected = dimension * 4
    if len(blob) != expected:
        raise ValueError(
            f"向量 blob 维度损坏：期望 {dimension} 维（{expected} 字节），实际 {len(blob)} 字节"
        )
    return list(struct.unpack(f"<{dimension}f", blob))


def _vector_hit(row: sqlite3.Row, score: float) -> dict[str, Any]:
    return {
        "block_id": row["block_id"],
        "doc_id": row["doc_id"],
        "title": row["title"],
        "page": row["page"],
        "char_start": row["char_start"],
        "char_end": row["char_end"],
        "heading_path": json.loads(row["heading_path"] or "[]"),
        "kind": row["kind"],
        "text": row["text"],
        "bbox": json.loads(row["bbox_json"]) if row["bbox_json"] else None,
        "locator": json.loads(row["locator_json"]) if row["locator_json"] else None,
        "confidence": row["confidence"],
        "source_kind": row["source_kind"],
        "score": round(float(score), 6),
    }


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
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._initialize()
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.commit()

    def _initialize(self) -> None:
        """串行执行 schema/migration，避免并发打开新库时重复改表。"""
        deadline = time.monotonic() + 30.0
        delay = 0.02
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                with self._conn:
                    self._conn.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA.split(";"):
                        if statement.strip() and not statement.lstrip().upper().startswith("PRAGMA"):
                            self._conn.execute(statement)
                    self._migrate_documents()
                    self._migrate_blocks()
                    self._migrate_vectors()
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.25)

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
        """为旧版数据库补上源区域定位、图片 OCR 坐标和向量内容哈希。"""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(blocks)").fetchall()
        }
        if "bbox_json" not in columns:
            self._conn.execute("ALTER TABLE blocks ADD COLUMN bbox_json TEXT")
        if "locator_json" not in columns:
            self._conn.execute("ALTER TABLE blocks ADD COLUMN locator_json TEXT")
        if "confidence" not in columns:
            self._conn.execute("ALTER TABLE blocks ADD COLUMN confidence REAL")
        if "embedding_content_hash" not in columns:
            self._conn.execute(
                "ALTER TABLE blocks ADD COLUMN embedding_content_hash TEXT"
            )
        for row in self._conn.execute(
            "SELECT block_id, text FROM blocks WHERE embedding_content_hash IS NULL"
        ).fetchall():
            self._conn.execute(
                "UPDATE blocks SET embedding_content_hash=? WHERE block_id=?",
                (hashlib.sha256(row["text"].encode("utf-8")).hexdigest(), row["block_id"]),
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_blocks_embedding_hash ON blocks(embedding_content_hash)"
        )

    def _migrate_vectors(self) -> None:
        """为早期向量旁表补字段；不改动现有文档、块或 FTS 表。"""
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(block_embeddings)").fetchall()
        }
        additions = {
            "pending": "INTEGER NOT NULL DEFAULT 0",
            "precision": "TEXT NOT NULL DEFAULT 'fp32'",
            "prefix_version": "TEXT NOT NULL DEFAULT 'raw-v1'",
            "normalization_version": "TEXT NOT NULL DEFAULT 'l2-v1'",
            "chunking_version": "TEXT NOT NULL DEFAULT 'text-v1'",
            "encoding_version": "TEXT NOT NULL DEFAULT 'legacy-v0'",
        }
        for name, declaration in additions.items():
            if name not in columns:
                self._conn.execute(f"ALTER TABLE block_embeddings ADD COLUMN {name} {declaration}")
        key_columns = [
            row[1]
            for row in self._conn.execute("PRAGMA table_info(block_embeddings)").fetchall()
            if row[5]
        ]
        expected_key = ["block_id", *namespace_filter_fields()]
        if key_columns != expected_key:
            self._conn.execute("ALTER TABLE block_embeddings RENAME TO block_embeddings_legacy")
            self._conn.execute(
                """
                CREATE TABLE block_embeddings (
                    block_id INTEGER NOT NULL REFERENCES blocks(block_id) ON DELETE CASCADE,
                    content_hash TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    model_revision TEXT NOT NULL,
                    dimension INTEGER NOT NULL,
                    normalized INTEGER NOT NULL DEFAULT 1,
                    embedding_version TEXT NOT NULL,
                    vector_blob BLOB NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ready',
                    error TEXT,
                    indexed_at REAL NOT NULL DEFAULT 0,
                    pending INTEGER NOT NULL DEFAULT 0,
                    precision TEXT NOT NULL DEFAULT 'fp32',
                    prefix_version TEXT NOT NULL DEFAULT 'raw-v1',
                    normalization_version TEXT NOT NULL DEFAULT 'l2-v1',
                    chunking_version TEXT NOT NULL DEFAULT 'text-v1',
                    encoding_version TEXT NOT NULL DEFAULT 'legacy-v0',
                    PRIMARY KEY (
                        block_id, provider, model_id, model_revision, dimension, normalized,
                        embedding_version, precision, prefix_version, normalization_version, chunking_version,
                        encoding_version
                    )
                )
                """
            )
            self._conn.execute(
                """
                INSERT INTO block_embeddings (
                    block_id, content_hash, provider, model_id, model_revision, dimension,
                    normalized, embedding_version, vector_blob, status, error, indexed_at,
                    pending, precision, prefix_version, normalization_version, chunking_version,
                    encoding_version
                )
                SELECT block_id, content_hash, provider, model_id, model_revision, dimension,
                       normalized, embedding_version, vector_blob, status, error, indexed_at,
                       pending, precision, prefix_version, normalization_version, chunking_version,
                       encoding_version
                FROM block_embeddings_legacy
                """
            )
            self._conn.execute("DROP TABLE block_embeddings_legacy")
        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_embeddings_namespace
            ON block_embeddings(provider, model_id, model_revision, dimension, normalized,
                                embedding_version, precision, prefix_version, normalization_version,
                                chunking_version, encoding_version, status)
            """
        )
        self._conn.execute("PRAGMA foreign_keys=ON")
        for row in self._conn.execute(
            """
            SELECT e.block_id, b.block_id FROM block_embeddings e
            LEFT JOIN blocks b ON b.block_id = e.block_id
            WHERE b.block_id IS NULL
            """
        ).fetchall():
            self._conn.execute("DELETE FROM block_embeddings WHERE block_id = ?", (row[0],))

    @_synchronized
    def close(self) -> None:
        """关闭数据库连接。"""
        self._conn.close()

    @_synchronized
    def block_content_hashes(self, block_ids: list[int]) -> dict[int, str]:
        if not block_ids:
            return {}
        placeholders = ",".join("?" for _ in block_ids)
        rows = self._conn.execute(
            f"SELECT block_id, text FROM blocks WHERE block_id IN ({placeholders})", block_ids
        ).fetchall()
        return {
            row["block_id"]: hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
            for row in rows
        }

    @_synchronized
    def embedding_block_ids(
        self,
        *,
        namespace: ModelNamespace | None = None,
        block_ids: list[int] | None = None,
        force: bool = False,
        retry_failed: bool = False,
    ) -> list[int]:
        if namespace is None:
            return [
                row["block_id"]
                for row in self.discover_embedding_blocks(
                    block_ids=block_ids, limit=2**63 - 1, force=force
                )
            ]
        return [
            row["block_id"]
            for row in self.pending_embedding_blocks(
                namespace,
                block_ids=block_ids,
                limit=2**63 - 1,
                force=force,
                retry_failed=retry_failed,
            )
        ]

    @_synchronized
    def active_block_count(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM blocks b JOIN documents d ON d.doc_id=b.doc_id WHERE d.status='active'"
            ).fetchone()[0]
        )

    @_synchronized
    def is_embedding_paused(self) -> bool:
        row = self._conn.execute(
            "SELECT value FROM embedding_state WHERE key='paused'"
        ).fetchone()
        return row is not None and row[0] == "1"

    @_synchronized
    def set_embedding_paused(self, paused: bool) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO embedding_state(key, value) VALUES ('paused', ?)",
                ("1" if paused else "0",),
            )

    @_synchronized
    def get_embedding_namespace(self) -> ModelNamespace | None:
        row = self._conn.execute(
            "SELECT value FROM embedding_state WHERE key='namespace'"
        ).fetchone()
        if row is None:
            return None
        try:
            return ModelNamespace(**json.loads(row[0]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    @_synchronized
    def set_embedding_namespace(self, namespace: ModelNamespace) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO embedding_state(key, value) VALUES ('namespace', ?)",
                (json.dumps(namespace.as_dict(), sort_keys=True),),
            )

    @_synchronized
    def get_embedding_job_state(self) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT value FROM embedding_state WHERE key='backfill'"
        ).fetchone()
        if row is None:
            return {}
        try:
            value = json.loads(row[0])
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    @_synchronized
    def set_embedding_job_state(self, state: dict[str, Any]) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO embedding_state(key, value) VALUES ('backfill', ?)",
                (json.dumps(state, ensure_ascii=False, sort_keys=True),),
            )

    @_synchronized
    def pending_embedding_blocks(
        self,
        namespace: ModelNamespace,
        *,
        block_ids: list[int] | None = None,
        limit: int = 16,
        force: bool = False,
        retry_failed: bool = False,
    ) -> list[dict[str, Any]]:
        """取当前 namespace 下缺失、内容变化或允许重试的块。"""
        if limit <= 0:
            return []
        params: list[Any] = []
        where = ["d.status = 'active'"]
        if not force:
            matches = " AND ".join(f"e.{key}=?" for key in namespace_filter_fields())
            where.append(
                "NOT EXISTS (SELECT 1 FROM block_embeddings e WHERE e.block_id=b.block_id "
                f"AND {matches} AND e.status='ready' AND e.content_hash=b.embedding_content_hash "
                ")"
            )
            params.extend(namespace_filter(namespace))
            if not retry_failed:
                failed_matches = " AND ".join(f"e.{key}=?" for key in namespace_filter_fields())
                where.append(
                    f"NOT EXISTS (SELECT 1 FROM block_embeddings e WHERE e.block_id=b.block_id "
                    f"AND {failed_matches} AND e.status='failed' AND e.content_hash=b.embedding_content_hash)"
                )
                params.extend(namespace_filter(namespace))
        if block_ids is not None:
            ids = list(dict.fromkeys(block_ids))
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            where.append(f"b.block_id IN ({placeholders})")
            params.extend(ids)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT b.block_id, b.text, b.embedding_content_hash AS content_hash
            FROM blocks b
            JOIN documents d ON d.doc_id = b.doc_id
            WHERE {' AND '.join(where)}
            ORDER BY b.block_id
            LIMIT ?
            """,
            params,
        ).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            if row["content_hash"] is None:
                row["content_hash"] = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
                self._conn.execute(
                    "UPDATE blocks SET embedding_content_hash=? WHERE block_id=? AND embedding_content_hash IS NULL",
                    (row["content_hash"], row["block_id"]),
                )
        if result:
            self._conn.commit()
        return result

    @_synchronized
    def discover_embedding_blocks(
        self,
        *,
        block_ids: list[int] | None = None,
        limit: int = 16,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """模型尚未加载时先选块，以发现本地 revision 与维度。"""
        where = ["d.status = 'active'"]
        params: list[Any] = []
        if block_ids is not None:
            ids = list(dict.fromkeys(block_ids))
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            where.append(f"b.block_id IN ({placeholders})")
            params.extend(ids)
        params.append(limit)
        rows = self._conn.execute(
            f"""
            SELECT b.block_id, b.text, b.embedding_content_hash AS content_hash
            FROM blocks b JOIN documents d ON d.doc_id=b.doc_id
            WHERE {' AND '.join(where)} ORDER BY b.block_id LIMIT ?
            """,
            params,
        ).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            if row["content_hash"] is None:
                row["content_hash"] = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
        return result

    @_synchronized
    def put_embeddings(self, namespace: ModelNamespace, writes: list[VectorWrite]) -> int:
        """校验身份与维度后幂等写入；同名模型不同版本完整保留。"""
        if not writes:
            return 0
        hashes = self.block_content_hashes([item.block_id for item in writes])
        encoded: list[tuple[Any, ...]] = []
        for item in writes:
            if hashes.get(item.block_id) != item.content_hash:
                raise ValueError(f"块内容已变化，拒绝写入旧向量: {item.block_id}")
            if len(item.vector) != namespace.dimension:
                raise ValueError("向量维度与 namespace 不一致")
            if not all(math.isfinite(value) for value in item.vector):
                raise ValueError("向量含非有限数值")
            norm = math.sqrt(sum(value * value for value in item.vector))
            if namespace.normalized:
                if not math.isfinite(norm) or abs(norm - 1.0) > 1e-3:
                    raise ValueError("normalized 向量范数必须约为 1")
            blob = encode_vector(item.vector)
            encoded.append(
                (
                    item.block_id,
                    item.content_hash,
                    namespace.provider,
                    namespace.model_id,
                    namespace.model_revision,
                    namespace.dimension,
                    int(namespace.normalized),
                    namespace.embedding_version,
                    blob,
                    "ready",
                    None,
                    time.time(),
                    0,
                    namespace.precision,
                    namespace.prefix_version,
                    namespace.normalization_version,
                    namespace.chunking_version,
                    namespace.encoding_version,
                )
            )
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR REPLACE INTO block_embeddings
                    (block_id, content_hash, provider, model_id, model_revision, dimension,
                     normalized, embedding_version, vector_blob, status, error, indexed_at,
                     pending, precision, prefix_version, normalization_version, chunking_version,
                     encoding_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                encoded,
            )
            self._conn.executemany(
                "UPDATE blocks SET embedding_content_hash=? WHERE block_id=?",
                [(item.content_hash, item.block_id) for item in writes],
            )
        return len(encoded)

    @_synchronized
    def mark_embedding_failed(
        self,
        namespace: ModelNamespace,
        block_id: int,
        content_hash: str,
        error: str,
    ) -> None:
        hashes = self.block_content_hashes([block_id])
        if hashes.get(block_id) != content_hash:
            return
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO block_embeddings
                    (block_id, content_hash, provider, model_id, model_revision, dimension,
                     normalized, embedding_version, vector_blob, status, error, indexed_at,
                     pending, precision, prefix_version, normalization_version, chunking_version,
                     encoding_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'failed', ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(
                    block_id, provider, model_id, model_revision, dimension, normalized,
                    embedding_version, precision, prefix_version, normalization_version, chunking_version
                    , encoding_version
                ) DO UPDATE SET
                    content_hash=excluded.content_hash, provider=excluded.provider,
                    model_id=excluded.model_id, model_revision=excluded.model_revision,
                    dimension=excluded.dimension, normalized=excluded.normalized,
                    embedding_version=excluded.embedding_version, status='failed',
                    error=excluded.error, indexed_at=excluded.indexed_at, pending=excluded.pending,
                    precision=excluded.precision, prefix_version=excluded.prefix_version,
                    normalization_version=excluded.normalization_version,
                    chunking_version=excluded.chunking_version,
                    encoding_version=excluded.encoding_version
                """,
                (
                    block_id,
                    content_hash,
                    namespace.provider,
                    namespace.model_id,
                    namespace.model_revision,
                    namespace.dimension,
                    int(namespace.normalized),
                    namespace.embedding_version,
                    b"",
                    error,
                    time.time(),
                    0,
                    namespace.precision,
                    namespace.prefix_version,
                    namespace.normalization_version,
                    namespace.chunking_version,
                    namespace.encoding_version,
                ),
            )

    @_synchronized
    def clear_embeddings(self, namespace: ModelNamespace) -> int:
        """仅清理指定 namespace 的向量；不删除文档或 FTS。"""
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM block_embeddings WHERE " + " AND ".join(
                    f"{key}=?" for key in namespace_filter_fields()
                ),
                list(namespace_filter(namespace)),
            )
            self._conn.execute(
                "UPDATE blocks SET embedding_content_hash=NULL WHERE NOT EXISTS "
                "(SELECT 1 FROM block_embeddings e WHERE e.block_id=blocks.block_id)"
            )
        return cursor.rowcount

    @_synchronized
    def embedding_stats(self, namespace: ModelNamespace | None) -> dict[str, Any]:
        result: dict[str, Any] = {"total_blocks": self.active_block_count()}
        if namespace is None:
            return result
        params = list(namespace_filter(namespace))
        conditions = " AND ".join(f"e.{key}=?" for key in namespace_filter_fields())
        row = self._conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN EXISTS (
                    SELECT 1 FROM block_embeddings e
                    WHERE e.block_id=b.block_id AND e.content_hash=b.embedding_content_hash
                      AND e.status='ready' AND {conditions}
                ) THEN 1 ELSE 0 END) AS ready,
                SUM(CASE WHEN EXISTS (
                    SELECT 1 FROM block_embeddings e
                    WHERE e.block_id=b.block_id AND e.content_hash=b.embedding_content_hash
                      AND e.status='failed' AND {conditions}
                ) THEN 1 ELSE 0 END) AS failed
            FROM blocks b JOIN documents d ON d.doc_id=b.doc_id
            WHERE d.status='active'
            """,
            [*params, *params],
        ).fetchone()
        result.update(ready=int(row["ready"] or 0), failed=int(row["failed"] or 0))
        result["pending"] = max(0, result["total_blocks"] - result["ready"] - result["failed"])
        result["coverage"] = (
            round(result["ready"] / result["total_blocks"], 6)
            if result["total_blocks"]
            else 1.0
        )
        return result

    @_synchronized
    def vector_candidates(
        self,
        namespace: ModelNamespace,
        query_vector: list[float],
        *,
        doc_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """在当前 namespace 内精确扫描余弦相似度，保持零扩展依赖。"""
        if len(query_vector) != namespace.dimension or limit <= 0:
            return []
        params: list[Any] = []
        where = [
            "d.status='active'",
            "b.embedding_content_hash=e.content_hash",
            "e.status='ready'",
            " AND ".join(f"e.{key}=?" for key in namespace_filter_fields()),
        ]
        params.extend(namespace_filter(namespace))
        if doc_id:
            where.append("b.doc_id=?")
            params.append(doc_id)
        if kind:
            where.append("b.kind=?")
            params.append(kind)
        rows = self._conn.execute(
            f"""
            SELECT b.block_id, b.doc_id, b.page, b.char_start, b.char_end,
                    b.heading_path, b.kind, b.text, b.bbox_json, b.locator_json, b.confidence,
                   d.title, d.source_kind, e.vector_blob, e.dimension
            FROM block_embeddings e
            JOIN blocks b ON b.block_id=e.block_id
            JOIN documents d ON d.doc_id=b.doc_id
            WHERE {' AND '.join(where)}
            """,
            params,
        ).fetchall()
        query_norm = math.sqrt(sum(value * value for value in query_vector))
        if not math.isfinite(query_norm) or query_norm <= 0:
            raise ValueError("查询向量无效")
        ranked: list[tuple[float, int, sqlite3.Row]] = []
        for row in rows:
            if row["dimension"] != namespace.dimension:
                continue
            vector = decode_vector(row["vector_blob"], namespace.dimension)
            norm = math.sqrt(sum(value * value for value in vector))
            if not math.isfinite(norm) or norm <= 0:
                continue
            vector = [value / norm for value in vector]
            score = sum(left * right for left, right in zip(vector, query_vector)) / query_norm
            ranked.append((score, row["block_id"], row))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [_vector_hit(row, score) for score, _, row in ranked[:limit]]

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
        parse_options: dict[str, Any] | None = None,
    ) -> bool:
        """判断文档是否与库中已有版本一致。

        Args:
            doc_id: 文档标识。
            fingerprint: :meth:`fingerprint` 的结果。
            backend: 可选解析后端；提供时同时校验后端。
            parse_options: 可选解析参数；变更后必须重新解析。

        Returns:
            一致返回 ``True``。
        """
        row = self.existing(doc_id)
        if row is None or row["status"] != "active":
            return False
        unchanged = (
            row["sha256"] == fingerprint.get("sha256")
            and row["size"] == fingerprint.get("size")
            and (backend is None or row["backend"] == backend)
        )
        if unchanged and parse_options is not None:
            meta = json.loads(row["meta_json"] or "{}")
            stored = meta.get("parse_options") if isinstance(meta, dict) else {}
            stored = stored if isinstance(stored, dict) else {}
            canonical = {
                "ocr": normalize_ocr_mode(stored.get("ocr", "off")),
                "ocr_min_useful_chars": normalize_min_useful_chars(
                    stored.get("ocr_min_useful_chars", 20)
                ),
            }
            requested = {
                "ocr": normalize_ocr_mode(parse_options.get("ocr", "off")),
                "ocr_min_useful_chars": normalize_min_useful_chars(
                    parse_options.get("ocr_min_useful_chars", 20)
                ),
            }
            unchanged = canonical == requested
        return unchanged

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
            self._conn.execute(
                "DELETE FROM block_embeddings WHERE block_id IN "
                "(SELECT block_id FROM blocks WHERE doc_id = ?)",
                (doc.doc_id,),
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
                      bbox_json, locator_json, confidence, embedding_content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        json.dumps(b.locator, ensure_ascii=False) if b.locator is not None else None,
                        b.confidence,
                        hashlib.sha256(b.text.encode("utf-8")).hexdigest(),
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

    def get_quality_report(self, doc_id: str) -> dict[str, Any] | None:
        """Read a bounded persisted report without opening or reparsing the source."""
        document = self.get_document(doc_id)
        if document is None:
            return None
        meta = document.get("meta") if isinstance(document.get("meta"), dict) else {}
        report = meta.get("quality_report")
        if isinstance(report, dict):
            return report
        blocks = self.get_blocks(doc_id)
        pages = sorted({block.page for block in blocks if block.page > 0})
        return {
            "schema_version": QUALITY_SCHEMA_VERSION,
            "doc_id": doc_id,
            "content_sha256": document.get("sha256"),
            "page_count": document["page_count"],
            "block_count": len(blocks),
            "text_chars": len(document.get("markdown") or ""),
            "native_page_count": None,
            "blank_page_count": None,
            "ocr_page_count": None,
            "ocr_line_count": None,
            "ocr_duration_seconds": None,
            "pages": [
                {"page": page, "block_count": sum(1 for block in blocks if block.page == page)}
                for page in pages[:100]
            ],
            "pages_truncated": len(pages) > 100,
            "pages_omitted_count": max(0, len(pages) - 100),
            "parse_status": "complete" if blocks or document["page_count"] == 0 else "unknown",
            "report_status": "legacy_summary",
            "limitations": {
                **dict(OCR_LIMITATIONS),
                "measurements": (
                    "Legacy index has no page audit; blank/OCR/native counts and durations "
                    "are unmeasured. Reindex to obtain a full quality report."
                ),
            },
        }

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
                locator=json.loads(r["locator_json"]) if r["locator_json"] else None,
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
            self._conn.execute(
                "DELETE FROM block_embeddings WHERE block_id IN "
                "(SELECT block_id FROM blocks WHERE doc_id = ?)",
                (doc_id,),
            )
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
                   b.heading_path, b.kind, b.text, b.bbox_json, b.locator_json, b.confidence,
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
                    "locator": json.loads(r["locator_json"]) if r["locator_json"] else None,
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
                    "locator": b.locator,
                    "confidence": b.confidence,
                    "source_kind": doc.get("source_kind", "pdf"),
                    "offset_in_block": idx,
                    "snippet": b.text[max(0, idx - 60) : idx + len(needle) + 60],
                }
            )
            if len(out) >= limit:
                break
        return out
