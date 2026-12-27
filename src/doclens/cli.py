# -*- coding: utf-8 -*-
"""DocLens 命令行入口。

子命令：

- ``parse``   解析单个 PDF 或文字图片，输出 Markdown（不建索引）
- ``inspect`` 自动识别图片文字，不建索引
- ``index``   解析并写入索引库
- ``search``  检索索引库
- ``locate``  定位一段原文
- ``verify``  校验一条引用
- ``evidence`` 获取带自检结果的证据包
- ``eval``    按真实 PDF manifest 运行质量评测
- ``rm``      删除文档及其索引
- ``serve``   启动 MCP 服务器（stdio / http）
- ``docs``    列出已索引文档
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .citations import CitationVerifier
from .pipeline import IngestPipeline, get_backend
from .server import DEFAULT_DB, build_server
from .store import Store


def _cmd_parse(args: argparse.Namespace) -> int:
    """解析单个 PDF 或文字图片并输出 Markdown。"""
    from .backends.local import LocalBackend

    backend = LocalBackend()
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
        results = pipeline.ingest_dir(
            target,
            force=args.force,
            pattern=args.pattern,
            include_images=args.include_images,
        )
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


def _cmd_inspect(args: argparse.Namespace) -> int:
    """自动识别图片文字，不建索引。"""
    from .backends.local_image import LocalImageBackend

    result = LocalImageBackend().inspect(args.image)
    gate = result["classification"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"{gate['classification']} · {gate['text_chars']} 字符 · "
            f"{gate['line_count']} 行 · 置信度 {gate['mean_confidence']:.3f}"
        )
        print(gate["reason"])
        for block in result["blocks"]:
            print(f"- {block['text']}  bbox={block['bbox']}  conf={block['confidence']:.3f}")
    return 0 if gate["should_index"] else 2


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


def _cmd_verify(args: argparse.Namespace) -> int:
    """校验一条引用。"""
    store = Store(args.db)
    verifier = CitationVerifier(store)
    result = verifier.verify(
        args.doc_id,
        args.quote,
        page=args.page,
        heading_path=args.heading,
        char_start=args.char_start,
        char_end=args.char_end,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"状态: {result['status']}")
        print(f"引用: {result['citation_id']}")
        if result["page"] is not None:
            print(f"页码: {result['page']}")
        if result["warnings"]:
            print("警告: " + ", ".join(result["warnings"]))
    return 0 if result["status"] != "unverifiable" else 1


def _cmd_evidence(args: argparse.Namespace) -> int:
    """获取带自检结果的证据包。"""
    store = Store(args.db)
    verifier = CitationVerifier(store)
    result = verifier.evidence_bundle(
        args.query,
        doc_ids=args.doc_id,
        top_k=args.limit,
        context_chars=args.context_chars,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if not result["evidence"]:
        print("没有找到证据")
        return 0
    for item in result["evidence"]:
        status = item["verification"]["status"]
        print(f"[{status}] {item['title']} (p{item['page']})")
        print(f"   {item['citation_id']}  " + item["text"][:300].replace("\n", " "))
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


def _cmd_eval(args: argparse.Namespace) -> int:
    """按真实 PDF manifest 运行质量评测。"""
    from .evaluation import run_evaluation

    report = run_evaluation(
        args.manifest,
        backend=args.backend,
        cache_dir=args.cache_dir,
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    if args.json:
        print(payload)
    else:
        summary = report["summary"]
        print(
            f"评测完成：{summary['evaluated_count']}/{summary['document_count']} 成功，"
            f"{summary['error_count']} 失败"
        )
        for document in report["documents"]:
            if document["status"] != "ok":
                print(f"! {document['id']}: {document['error']}")
                continue
            citation = document["citation_exactness"]
            citation_text = f"{citation:.3f}" if citation is not None else "n/a"
            snippet = document["snippet_page_accuracy"]
            unique_page = document["snippet_unique_page_accuracy"]
            ambiguity = document["snippet_ambiguity_rate"]
            print(
                f"+ {document['id']}: {document['page_count']} 页，"
                f"引用精确率={citation_text}，"
                f"片段页码准确率={snippet if snippet is not None else 'n/a'}，"
                f"唯一页准确率={unique_page if unique_page is not None else 'n/a'}，"
                f"页码歧义率={ambiguity if ambiguity is not None else 'n/a'}"
            )
        if args.out:
            print(f"报告已写入 {args.out}")
    return 1 if report["summary"]["error_count"] else 0


def _cmd_rm(args: argparse.Namespace) -> int:
    """删除文档及其索引。"""
    store = Store(args.db)
    try:
        deleted = store.delete_document(args.doc_id)
    finally:
        store.close()
    if not deleted:
        print(f"文档不存在: {args.doc_id}")
        return 1
    print(f"已删除 {args.doc_id}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> None:
    """启动 MCP 服务器。"""
    if args.transport == "stdio":
        server = build_server(args.db)
        server.run(transport="stdio")
    else:
        import uvicorn

        from .server import build_http_app

        app = build_http_app(
            args.db,
            allowed_roots=args.allow_root,
            upload_dir=args.upload_dir,
            max_upload_bytes=args.max_upload_mb * 1024 * 1024,
            max_pages=args.max_pages,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


def build_parser() -> argparse.ArgumentParser:
    """构建命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="doclens",
        description="DocLens —— 面向 Agent 的可验证 PDF / 图片证据服务",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help=f"SQLite 数据库路径（默认 {DEFAULT_DB}）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="解析单个 PDF 或文字图片，输出 Markdown")
    p_parse.add_argument("pdf", help="PDF 或图片路径")
    p_parse.add_argument("--out", help="输出到文件（默认打印到 stdout）")
    p_parse.set_defaults(func=_cmd_parse)

    p_inspect = sub.add_parser("inspect", help="自动识别图片文字，不建索引")
    p_inspect.add_argument("image", help="图片路径")
    p_inspect.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_index = sub.add_parser("index", help="解析并写入索引库")
    p_index.add_argument("path", help="PDF / 图片文件或目录")
    p_index.add_argument("--force", action="store_true", help="强制重新解析")
    p_index.add_argument("--pattern", default="*.pdf", help="目录模式下的文件名通配符")
    p_index.add_argument(
        "--include-images",
        action="store_true",
        help="目录摄入时同时扫描 PDF 与常见图片格式",
    )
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

    p_verify = sub.add_parser("verify", help="校验一条引用的位置、页码、章节和版本")
    p_verify.add_argument("doc_id", help="文档标识")
    p_verify.add_argument("quote", help="被引用的原文")
    p_verify.add_argument("--page", type=int, help="声称的页码，从 1 开始")
    p_verify.add_argument(
        "--heading",
        action="append",
        help="声称的章节路径，可重复；例如 --heading Introduction --heading Motivation",
    )
    p_verify.add_argument("--char-start", type=int, help="声称的起始字符偏移")
    p_verify.add_argument("--char-end", type=int, help="声称的结束字符偏移")
    p_verify.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_verify.set_defaults(func=_cmd_verify)

    p_evidence = sub.add_parser("evidence", help="获取带引用自检结果的证据包")
    p_evidence.add_argument("query", help="检索语句")
    p_evidence.add_argument(
        "--doc-id", action="append", help="限定文档，可重复；默认检索全部文档"
    )
    p_evidence.add_argument("--limit", type=int, default=5, help="返回条数，默认 5")
    p_evidence.add_argument(
        "--context-chars", type=int, default=120, help="每条证据前后上下文字符数"
    )
    p_evidence.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_evidence.set_defaults(func=_cmd_evidence)

    p_docs = sub.add_parser("docs", help="列出已索引文档")
    p_docs.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_docs.set_defaults(func=_cmd_docs)

    p_eval = sub.add_parser("eval", help="按真实 PDF manifest 运行质量评测")
    p_eval.add_argument("manifest", help="评测 manifest JSON 路径")
    p_eval.add_argument(
        "--backend",
        choices=["local", "mineru_api"],
        default="local",
        help="解析后端，默认本地离线解析",
    )
    p_eval.add_argument("--cache-dir", help="PDF 缓存目录，默认 manifest 同级的 cache/")
    p_eval.add_argument("--out", help="把 JSON 报告写入文件")
    p_eval.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_eval.set_defaults(func=_cmd_eval)

    p_rm = sub.add_parser("rm", help="删除文档及其索引")
    p_rm.add_argument("doc_id", help="要删除的文档 ID")
    p_rm.set_defaults(func=_cmd_rm)

    p_serve = sub.add_parser("serve", help="启动 MCP 服务器")
    p_serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8182)
    p_serve.add_argument("--path", default="/mcp")
    p_serve.add_argument(
        "--allow-root",
        action="append",
        help="REST 路径摄入允许的文档根目录，可重复；默认当前目录",
    )
    p_serve.add_argument("--upload-dir", help="REST 上传目录，默认数据库目录下的 uploads/")
    p_serve.add_argument("--max-upload-mb", type=int, default=50, help="上传大小上限 MB")
    p_serve.add_argument("--max-pages", type=int, default=500, help="单篇 PDF 页数上限")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def _configure_stdio() -> None:
    """让 Windows 控制台也能输出公式符号等非 GBK 字符。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """命令行主入口。

    Args:
        argv: 参数列表，留空则读 ``sys.argv``。

    Returns:
        进程退出码。
    """
    parser = build_parser()
    _configure_stdio()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
