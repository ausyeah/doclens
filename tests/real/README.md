# 真实 PDF 评测样本

`manifest.json` 收录 9 篇公开论文与系统论文。仓库只提交 manifest，不提交 PDF 二进制；运行下载脚本前，确认 `.gitignore` 已忽略 `tests/real/cache/`。

## 下载与校验

在仓库根目录运行：

```powershell
python scripts/download_real_fixtures.py
python scripts/download_real_fixtures.py --force
python scripts/download_real_fixtures.py --update-hashes
```

脚本使用 `httpx` 下载到 `tests/real/cache/`，每个文件都会打印路径、字节数和 sha256。manifest 提供 `sha256` 时会校验；`--update-hashes` 会把实际哈希写回 manifest。已有缓存默认跳过，除非传入 `--force`。

## 运行评测

```powershell
doclens eval tests/real/manifest.json --out data/real-eval.json
```

也可以直接调用 Python API：

```powershell
python -c "from doclens.evaluation import run_evaluation; import json; print(json.dumps(run_evaluation('tests/real/manifest.json'), ensure_ascii=False, indent=2))"
```

每个文档的 `file` 相对缓存目录解析。`expected.page_count` 可为整数或 `null`；`snippets` 使用 `{"text": "...", "page": 1}`；表格与公式预期支持以下两种写法：

```json
{
  "tables": [{"contains": "Ours-large"}],
  "equations": {"contains": ["softmax"]},
  "order": ["Introduction", "Method", "Experiments"]
}
```

`table_checks`、`equation_checks`、`snippet_page_accuracy` 和 `reading_order_accuracy` 是 `0` 到 `1` 的命中率，未声明预期时为 `null`。逐项命中详情位于文档结果的 `details` 中。汇总平均值忽略错误文档与未声明指标。

`scanned-mapreduce.pdf` 是从 MapReduce 前两页派生的无文本层扫描件，用于验证本地后端不会把空解析误报为成功。manifest 用 `derived_from`、`pages` 和 `expected.nonempty=false` 描述这类负样本；下载脚本会自动生成并计算哈希。

如果上游 PDF 更换版本导致页数变化，应核对后更新 `expected.page_count`；下载内容变化时使用 `--update-hashes` 更新哈希。
