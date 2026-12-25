# -*- coding: utf-8 -*-
"""下载 manifest 中的真实 PDF fixtures，并校验或更新 sha256。

默认读取 ``tests/real/manifest.json``，下载到 ``tests/real/cache/``。
带 ``derived_from`` 的样本会从已缓存 PDF 光栅化生成，用于扫描件等负样本。
PDF 缓存目录必须已加入 ``.gitignore``；不要提交下载的二进制文件。

用法示例::

    python scripts/download_real_fixtures.py
    python scripts/download_real_fixtures.py --force
    python scripts/download_real_fixtures.py --update-hashes
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import httpx


_DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "tests" / "real" / "manifest.json"
_CHUNK_SIZE = 64 * 1024


def _hash_file(path: Path) -> tuple[str, int]:
    """流式计算文件 sha256 与字节数。"""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _download(
    url: str,
    target: Path,
    expected: str | None,
    *,
    update_hashes: bool,
    trust_env: bool,
) -> tuple[str, int]:
    """先校验临时文件，再原子替换目标文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with httpx.stream(
            "GET", url, follow_redirects=True, timeout=120.0, trust_env=trust_env
        ) as response:
            response.raise_for_status()
            with temporary.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=_CHUNK_SIZE):
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
        actual = digest.hexdigest()
        if expected is not None and not update_hashes and actual != expected:
            raise ValueError(
                f"下载 sha256 不匹配: actual={actual}, expected={expected}"
            )
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return actual, size


def _derive_scanned(source: Path, target: Path, pages: list[int]) -> tuple[str, int]:
    """把源 PDF 的指定页光栅化，生成无文本层的扫描件样本。"""
    import pymupdf

    if not source.is_file():
        raise FileNotFoundError(f"派生样本的源 PDF 不存在: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    try:
        with pymupdf.open(str(source)) as src, pymupdf.open() as out:
            for page_idx in pages:
                if page_idx < 0 or page_idx >= src.page_count:
                    raise ValueError(
                        f"派生页码越界: page_idx={page_idx}, source_pages={src.page_count}"
                    )
                page = src.load_page(page_idx)
                pix = page.get_pixmap(dpi=150, alpha=False)
                new_page = out.new_page(width=page.rect.width, height=page.rect.height)
                new_page.insert_image(new_page.rect, stream=pix.tobytes("png"))
            out.save(str(temporary))
        digest, size = _hash_file(temporary)
        temporary.replace(target)
        return digest, size
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _resolve_target(cache_dir: Path, value: Any) -> Path:
    """解析 manifest 中的相对 file 字段。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("manifest 文档缺少有效的 file 字段")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = cache_dir / path
    return path.resolve()


def _expected_hash(entry: dict[str, Any]) -> str | None:
    """读取并校验 manifest 中的可选 sha256。"""
    value = entry.get("sha256")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("sha256 必须是非空十六进制字符串或 null")
    return value.strip().lower()


def _print_file(path: Path, size: int, digest: str) -> str:
    """打印路径、大小与哈希，并返回同一行文本。"""
    line = f"{path} | {size} bytes | sha256={digest}"
    print(line)
    return line


def _write_manifest(path: Path, data: dict[str, Any]) -> None:
    """把更新后的 sha256 写回 manifest。"""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def main(argv: list[str] | None = None) -> int:
    """命令行入口。"""
    parser = argparse.ArgumentParser(description="下载并校验真实 PDF 评测样本")
    parser.add_argument(
        "manifest",
        nargs="?",
        type=Path,
        default=_DEFAULT_MANIFEST,
        help="manifest JSON 路径",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="PDF 缓存目录，默认 manifest 同级的 cache/",
    )
    parser.add_argument(
        "--update-hashes",
        action="store_true",
        help="用本地文件的实际 sha256 更新 manifest",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略已有缓存，强制重新下载",
    )
    parser.add_argument(
        "--trust-env",
        action="store_true",
        help="读取 HTTP_PROXY/HTTPS_PROXY 环境变量（默认直连）",
    )
    args = parser.parse_args(argv)

    manifest_path = args.manifest.expanduser().resolve()
    cache_dir = (
        args.cache_dir.expanduser().resolve()
        if args.cache_dir is not None
        else manifest_path.parent / "cache"
    )
    try:
        with manifest_path.open("r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        if not isinstance(manifest, dict) or not isinstance(
            manifest.get("documents"), list
        ):
            raise ValueError("manifest 必须是包含 documents 列表的 JSON 对象")
    except (OSError, ValueError) as exc:
        print(f"读取 manifest 失败: {exc}", file=sys.stderr)
        return 2

    failures = 0
    hashes_changed = False
    for raw_entry in manifest["documents"]:
        if not isinstance(raw_entry, dict):
            failures += 1
            print("错误: documents 的每一项必须是对象", file=sys.stderr)
            continue
        entry = raw_entry
        document_id = entry.get("id", "unknown")
        try:
            target = _resolve_target(cache_dir, entry.get("file"))
            expected = _expected_hash(entry)

            if target.is_file() and not args.force:
                digest, size = _hash_file(target)
                if expected is not None and not args.update_hashes and digest != expected:
                    raise ValueError(
                        f"缓存 sha256 不匹配: actual={digest}, expected={expected}；"
                        "可使用 --force 重新下载"
                    )
                if args.update_hashes and digest != expected:
                    entry["sha256"] = digest
                    hashes_changed = True
                _print_file(target, size, digest)
                continue

            derived_from = entry.get("derived_from")
            if derived_from is not None:
                source = _resolve_target(cache_dir, derived_from)
                pages = entry.get("pages")
                if not isinstance(pages, list) or not all(
                    isinstance(page, int) and not isinstance(page, bool) for page in pages
                ):
                    raise ValueError("派生样本的 pages 必须是从 0 开始的整数列表")
                digest, size = _derive_scanned(source, target, pages)
            else:
                url = entry.get("url")
                if not isinstance(url, str) or not url.strip():
                    raise ValueError("manifest 文档缺少有效的 url")
                digest, size = _download(
                    url.strip(),
                    target,
                    expected,
                    update_hashes=args.update_hashes,
                    trust_env=args.trust_env,
                )
            if args.update_hashes and digest != expected:
                entry["sha256"] = digest
                hashes_changed = True
            _print_file(target, size, digest)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            failures += 1
            print(f"错误 {document_id}: {exc}", file=sys.stderr)

    if args.update_hashes and hashes_changed:
        try:
            _write_manifest(manifest_path, manifest)
            print(f"已更新 manifest: {manifest_path}")
        except OSError as exc:
            failures += 1
            print(f"写回 manifest 失败: {exc}", file=sys.stderr)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
