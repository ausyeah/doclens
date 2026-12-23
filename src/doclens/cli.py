# -*- coding: utf-8 -*-
"""DocLens 命令行入口。

子命令：

- ``parse``   解析单个 PDF，输出 Markdown（不建索引）
- ``index``   解析并写入索引库
- ``search``  检索索引库
- ``locate``  定位一段原文
- ``serve``   启动 MCP 服务器（stdio / http）
- ``docs``    列出已索引文档
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .pipeline import IngestPipeline, get_backend
from .server import DEFAULT_DB, build_server
from .store import Store


def _cmd_parse(args: argparse.Namespace) -> int:
    """解析单个 PDF 并输出 Markdown。"""
    from .backends.local_pdf import LocalPdfBackend

    backend = LocalPdfBackend()
    parsed = backend.parse(args.pdf)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(parsed.markdown, encoding="utf-8")
        print(f"已写入 {out}（{len(parsed.markdown)} 字符，{parsed.page_count} 页）")
    else:
        sys.stdout.write(parsed.markdown)
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    """解析并写入索引库。"""
    store = Store(args.db)
    backend = get_backend(args.backend)
    pipeline = IngestPipeline(store, backend)
    target = Path(args.path).expanduser()
    if target.is_dir():
        results = pipeline.ingest_dir(target, force=args.force, pattern=args.pattern)
    else:
        results = [pipeline.ingest_file(target, force=args.force)]

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for r in results:
            status = r.get("status", "?")
            mark = {"indexed": "+", "skipped": "=", "failed": "!"}.get(status, "?")
            extra = ""
            if status == "indexed":
                extra = f"  {r.get('page_count')} 页 / {r.get('block_count')} 块 / {r.get('elapsed')}s"
            elif status == "skipped":
                extra = f"  {r.get('reason', '')}"
            else:
                extra = f"  {r.get('reason', '')}"
            print(f"{mark} {r.get('title', '')}  [{status}]{extra}")
    return 0 if all(r.get("status") != "failed" for r in results) else 1


def _cmd_search(args: argparse.Namespace) -> int:
    """检索索引库。"""
    store = Store(args.db)
    hits = store.search(args.query, doc_id=args.doc_id, limit=args.limit, kind=args.kind)
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0
    if not hits:
        print("没有命中")
        return 0
    for h in hits:
        where = f"p{h['page']}"
        if h["heading_path"]:
            where += " · " + " > ".join(h["heading_path"])
        print(f"[{h['score']:.3f}] {h['title']} ({where})")
        print("   " + h["text"][:300].replace("\n", " "))
    return 0


def _cmd_locate(args: argparse.Namespace) -> int:
    """定位一段原文。"""
    store = Store(args.db)
    hits = store.locate(args.doc_id, args.snippet, limit=args.limit)
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0
    if not hits:
        print("没有找到")
        return 1
    for h in hits:
        print(f"p{h['page']}  字符 {h['char_start']}-{h['char_end']}  块内偏移 {h['offset_in_block']}")
        print("   ..." + h["snippet"].replace("\n", " ") + "...")
    return 0


def _cmd_docs(args: argparse.Namespace) -> int:
    """列出已索引文档。"""
    store = Store(args.db)
    docs = store.list_documents()
    if args.json:
        print(json.dumps(docs, ensure_ascii=False, indent=2))
        return 0
    if not docs:
        print("索引库为空")
        return 0
    for d in docs:
        print(f"{d['doc_id']}  {d['title']}  {d['page_count']} 页 / {d['block_count']} 块  [{d['backend']}]")
    return 0


def _cmd_serve(args: argparse.Namespace) -> None:
    """启动 MCP 服务器。"""
    if args.transport == "stdio":
        server = build_server(args.db)
        server.run(transport="stdio")
    else:
        import uvicorn

        from .server import build_http_app

        app = build_http_app(args.db)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


def build_parser() -> argparse.ArgumentParser:
    """构建命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="doclens",
        description="DocLens —— 面向 Agent 的 PDF 文档精读 MCP 服务",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help=f"SQLite 数据库路径（默认 {DEFAULT_DB}）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="解析单个 PDF，输出 Markdown")
    p_parse.add_argument("pdf", help="PDF 路径")
    p_parse.add_argument("--out", help="输出到文件（默认打印到 stdout）")
    p_parse.set_defaults(func=_cmd_parse)

    p_index = sub.add_parser("index", help="解析并写入索引库")
    p_index.add_argument("path", help="PDF 文件或目录")
    p_index.add_argument("--force", action="store_true", help="强制重新解析")
    p_index.add_argument("--pattern", default="*.pdf", help="目录模式下的文件名通配符")
    p_index.add_argument(
        "--backend",
        choices=["local", "mineru_api"],
        default="local",
        help="解析后端，默认本地离线解析",
    )
    p_index.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_index.set_defaults(func=_cmd_index)

    p_search = sub.add_parser("search", help="检索索引库")
    p_search.add_argument("query", help="查询关键词")
    p_search.add_argument("--doc-id", help="限定文档")
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument("--kind", choices=["text", "table", "equation"])
    p_search.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_search.set_defaults(func=_cmd_search)

    p_locate = sub.add_parser("locate", help="定位一段原文")
    p_locate.add_argument("doc_id", help="文档标识")
    p_locate.add_argument("snippet", help="原文片段")
    p_locate.add_argument("--limit", type=int, default=5)
    p_locate.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_locate.set_defaults(func=_cmd_locate)

    p_docs = sub.add_parser("docs", help="列出已索引文档")
    p_docs.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_docs.set_defaults(func=_cmd_docs)

    p_serve = sub.add_parser("serve", help="启动 MCP 服务器")
    p_serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8182)
    p_serve.add_argument("--path", default="/mcp")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行主入口。

    Args:
        argv: 参数列表，留空则读 ``sys.argv``。

    Returns:
        进程退出码。
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
