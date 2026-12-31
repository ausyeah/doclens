"""Build the frozen synthetic retrieval corpus without downloading documents."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from doclens.models import Block, ParsedDocument  # noqa: E402
from doclens.store import Store  # noqa: E402


def build_documents() -> list[ParsedDocument]:
    """Return four synthetic public-text blocks with stable document ordinals."""
    texts = {
        "synthetic-ml": [
            "Federated learning trains a shared model across decentralized devices "
            "without collecting their raw private data. Differential privacy and "
            "secure aggregation reduce disclosure risks.",
            "Vector embeddings map text to dense numeric representations. Semantic "
            "retrieval compares query and passage vectors with cosine similarity, "
            "while exact citation offsets still point back to the source block.",
        ],
        "synthetic-db": [
            "SQLite FTS5 provides full text search with BM25 ranking. Tokenization "
            "affects recall for English words and Chinese character n-grams.",
            "Database transactions group writes atomically. Rollback restores the "
            "previous consistent state after a failure, while commit makes changes durable.",
        ],
    }
    documents = []
    for doc_id, blocks_text in texts.items():
        markdown = "\n\n".join(blocks_text)
        offset = 0
        blocks = []
        for ordinal, text in enumerate(blocks_text):
            blocks.append(Block(
                text=text,
                page=1,
                char_start=offset,
                char_end=offset + len(text),
                heading_path=[doc_id],
                kind="text",
            ))
            offset += len(text) + 2
        documents.append(ParsedDocument(
            doc_id=doc_id,
            title=doc_id,
            markdown=markdown,
            blocks=blocks,
            page_count=1,
        ))
    return documents


def seed_database(db_path: str | Path) -> list[dict]:
    """Insert or replace the synthetic documents and return their summaries."""
    summaries = []
    with Store(db_path) as store:
        for document in build_documents():
            result = store.save(document, source=f"synthetic://{document.doc_id}")
            summaries.append(result)
    return summaries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Optional SQLite database to seed with the synthetic corpus")
    args = parser.parse_args(argv)
    documents = build_documents()
    payload = {
        "documents": [
            {
                "doc_id": document.doc_id,
                "blocks": len(document.blocks),
                "characters": len(document.markdown),
            }
            for document in documents
        ],
        "fixture": str(ROOT / "tests" / "fixtures" / "retrieval_queries.json"),
    }
    if args.db:
        payload["seed_results"] = seed_database(args.db)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
