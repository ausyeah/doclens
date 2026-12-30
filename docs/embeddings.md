# Embedding、影子检索与混合检索

DocLens 的默认检索路径仍是 SQLite FTS5。Embedding 是可选投影：`documents`、`blocks`、`headings` 和 `blocks_fts` 的既有语义保持不变，向量写入独立旁表；配置、依赖或推理故障不应影响 FTS 摄入、读取和引用校验。

## 模式与降级

| 模式 | 返回与排序 | embedding 故障时 |
|---|---|---|
| `fts` | 原有 BM25 结果、字段和排序 | 不调用 provider |
| `dense` | 当前 namespace 的余弦相似度结果 | 明确返回错误，不伪装成 FTS |
| `shadow` | 只返回 FTS 结果；可选返回 dense/hybrid 诊断 | 返回 FTS，并在诊断中标记 fallback |
| `hybrid` | BM25 与 dense 各取候选，按 RRF 融合 | 返回 FTS，并在诊断中标记 fallback |

RRF 使用 `1 / (60 + rank)`，避免直接相加 BM25 与 cosine 的不同量纲。所有模式都保留 `doc_id` / `kind` 过滤、页码、字符区间、标题路径、图片 bbox 和 citation 校验元数据。`shadow` 不会改变默认排序；`hybrid` 的分数是 RRF 分数，不是 BM25 或 cosine 分数。

## 安装与本地默认模型

基础安装没有 `torch` / `transformers` 依赖。只有启用本地 provider 时才安装可选依赖：

```powershell
python -m pip install -e ".[local]"
```

本地默认建议为 `intfloat/multilingual-e5-small`：384 维、512 token 上下文、FP32 CPU、MIT 许可。`BAAI/bge-m3` 保留为显式高质量 opt-in，默认 1024 维、8192 token、CLS pooling，不套用 E5 前缀。provider、模型、路径、revision、设备和精度都可替换。

E5-small 使用带尾随空格的 `query: ` / `passage: ` 前缀、mean pooling 和 L2 归一化。长块按 token 窗口切分，E5-small 的每块最多 512 token（包含特殊 token），默认另有 2000 字符上限；不裁剪长块的尾部，分块向量归一化后取均值，再归一化为文档向量。BGE-M3 默认空前缀和 CLS pooling。更换前缀、pooling、精度、分块或编码约定会改变 namespace，旧向量不会被复用。

最小本地配置：

```powershell
$env:DOCLENS_EMBEDDING_PROVIDER = "local"
$env:DOCLENS_EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
$env:DOCLENS_EMBEDDING_DEVICE = "cpu"
$env:DOCLENS_EMBEDDING_PRECISION = "fp32"

doclens embedding status
doclens embedding backfill --max-batches 4
doclens search "federated learning" --mode shadow --diagnostics --json
doclens search "federated learning" --mode hybrid --json
```

模型权重必须已存在于 Transformers 缓存或本地快照中。默认不会在 import 或首次推理时自动下载模型。如需显式允许下载，同时设置不可变 commit revision：

```powershell
$env:DOCLENS_EMBEDDING_ALLOW_MODEL_DOWNLOAD = "1"
$env:DOCLENS_EMBEDDING_REVISION = "<40-character-model-commit>"
```

更可复现的做法是把权重放到仓库外的本地快照，并通过路径配置：

```powershell
$env:DOCLENS_EMBEDDING_MODEL_PATH = "C:\Models\multilingual-e5-small"
$env:DOCLENS_EMBEDDING_REVISION = "local-snapshot-2026-12-28"
```

没有显式 revision 时，本地快照的 revision 由配置和权重文件内容派生；远程模型名必须使用不可变 commit hash。`main` 等可变标签会被拒绝。模型目录中的符号链接文件不参与 revision 计算，部署时应保留完整、可信的本地快照。

### BGE-M3 opt-in

```powershell
$env:DOCLENS_EMBEDDING_PROVIDER = "local"
$env:DOCLENS_EMBEDDING_MODEL = "BAAI/bge-m3"
$env:DOCLENS_EMBEDDING_DEVICE = "cpu"
$env:DOCLENS_EMBEDDING_PRECISION = "fp32"
$env:DOCLENS_EMBEDDING_BATCH_SIZE = "4"
```

当前目标机为 16 GiB 内存和 8 GiB RTX 4060 Laptop 显存，默认推荐较轻的 E5-small。BGE-M3 是否可承受压力必须以实际 P95 和峰值内存为准；内存或显存不足时缩小 batch、保留 FTS，或改回 E5-small。

### 设备、批处理与超时

- `device=auto` 在 CUDA 可用时选择 GPU，否则选择 CPU；`cpu` / `cuda` 可强制指定。
- CPU 本地推理要求 `fp32`；GPU 可选 `fp32` / `fp16` / `bf16`。
- 本地推理通过单工作线程串行执行，`batch_size` 控制每个前向批次的文本数。
- `inference_timeout_seconds` 限制调用方等待时间；超时不能中断已经开始的 PyTorch 前向计算，后台任务可能继续运行。
- API provider 支持 `concurrency` 和每分钟请求数限制；本地 provider 不通过增加线程获得更高吞吐。

## OpenAI 兼容 API

API provider 默认关闭。只有显式设置 `DOCLENS_EMBEDDING_ALLOW_API_EGRESS=1` 才会构造可发送请求的 provider；基础 FTS 路径完全不读取密钥或发送文档。

```powershell
$env:DOCLENS_EMBEDDING_PROVIDER = "openai_compatible"
$env:DOCLENS_EMBEDDING_API_BASE = "https://api.openai.com/v1"
$env:DOCLENS_EMBEDDING_MODEL = "text-embedding-3-small"
$env:DOCLENS_EMBEDDING_DIMENSION = "1536"
$env:DOCLENS_EMBEDDING_ALLOW_API_EGRESS = "1"
# 通过密钥管理器注入 DOCLENS_EMBEDDING_API_KEY；不要写入仓库或日志。
```

`api_base` 最后会拼接 `/embeddings`。密钥只从 `DOCLENS_EMBEDDING_API_KEY_ENV` 指定的环境变量读取，默认变量名为 `DOCLENS_EMBEDDING_API_KEY`。请求包含原始块文本或查询、模型名和维度，并带 Bearer 鉴权；响应向量会校验批次、有限值和维度，然后做 L2 归一化。

API 的 `model_revision` 优先使用显式配置，否则使用响应中的 `model`。若服务端只返回会变化的别名，namespace 会随别名变化并拒绝复用旧向量；生产环境应固定供应商支持的不可变 revision。`timeout`、`retries`、`concurrency` 和 `rate_limit` 可配置，当前仅对超时、网络错误、429 和 5xx 重试。

隐私注意事项：

- 允许 API egress 意味着块文本和查询会发送到 `api_base`；本地模型路径不会主动出站。
- 当前没有按文档或敏感级的出站 allowlist，也没有费用预算、熔断或 REST 鉴权。敏感文档应使用本地 provider，或把允许出站的文档放在独立数据库。
- 不要把启用 API provider 的管理端点暴露给不可信网络。自动化测试只使用 dummy key 和 localhost mock server，不调用付费 API。

## 配置项

所有配置通过 `DOCLENS_EMBEDDING_*` 环境变量读取。provider 未设置或为 `none` / `disabled` / `off` 时，embedding 明确返回 disabled。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `DOCLENS_EMBEDDING_PROVIDER` | `none` | `none`、`local` 或 `openai_compatible` |
| `DOCLENS_EMBEDDING_MODEL` | 空；local 选 E5-small | 模型名，可被 `MODEL_PATH` 替代 |
| `DOCLENS_EMBEDDING_MODEL_PATH` | 空 | 本地快照目录 |
| `DOCLENS_EMBEDDING_REVISION` | 空 | 不可变 commit 或本地快照版本 |
| `DOCLENS_EMBEDDING_DIMENSION` | 自动 | 期望维度；API 必须显式设置 |
| `DOCLENS_EMBEDDING_DEVICE` | `auto` | `auto`、`cpu`、`cuda` |
| `DOCLENS_EMBEDDING_PRECISION` | `fp32` | `fp32`、`fp16`、`bf16` |
| `DOCLENS_EMBEDDING_BATCH_SIZE` | `16` | 每批文本数 |
| `DOCLENS_EMBEDDING_MAX_LENGTH` | E5 512；BGE-M3 8192 | token 上限，包含特殊 token |
| `DOCLENS_EMBEDDING_MAX_CHUNK_CHARS` | `2000` | 本地分块的字符上限 |
| `DOCLENS_EMBEDDING_POOLING` | E5 `mean`；BGE-M3 `cls` | 本地 pooling |
| `DOCLENS_EMBEDDING_QUERY_PREFIX` | 按模型建议 | 查询前缀 |
| `DOCLENS_EMBEDDING_PASSAGE_PREFIX` | 按模型建议 | 文档前缀 |
| `DOCLENS_EMBEDDING_PREFIX_VERSION` | 按模型建议 | 前缀约定版本 |
| `DOCLENS_EMBEDDING_CHUNKING_VERSION` | 自动 | 分块版本覆盖值 |
| `DOCLENS_EMBEDDING_NORMALIZATION_VERSION` | `l2-v1` | 归一化版本 |
| `DOCLENS_EMBEDDING_ENCODING_VERSION` | 自动 | 编码/pooling 版本覆盖值 |
| `DOCLENS_EMBEDDING_INPUT_VERSION` | 空 | 本地输入约定版本 |
| `DOCLENS_EMBEDDING_VERSION` | `v1` | 向量格式版本 |
| `DOCLENS_EMBEDDING_LOCAL_FILES_ONLY` | `false` | 强制只读本地模型文件 |
| `DOCLENS_EMBEDDING_ALLOW_MODEL_DOWNLOAD` | `false` | 显式允许 Transformers 下载缺失模型 |
| `DOCLENS_EMBEDDING_TRUST_REMOTE_CODE` | `false` | 是否允许模型仓库远程代码 |
| `DOCLENS_EMBEDDING_TIMEOUT` | `30` | API 请求超时秒数 |
| `DOCLENS_EMBEDDING_INFERENCE_TIMEOUT` | `120` | 本地推理等待超时秒数 |
| `DOCLENS_EMBEDDING_RETRIES` | `2` | API 重试次数 |
| `DOCLENS_EMBEDDING_CONCURRENCY` | `1` | API 批处理并发数 |
| `DOCLENS_EMBEDDING_RATE_LIMIT` | `0` | 每分钟请求数；0 表示不限速 |
| `DOCLENS_EMBEDDING_API_BASE` | 空 | OpenAI 兼容 API 根地址 |
| `DOCLENS_EMBEDDING_API_KEY_ENV` | `DOCLENS_EMBEDDING_API_KEY` | 密钥所在环境变量名 |
| `DOCLENS_EMBEDDING_ALLOW_API_EGRESS` | `false` | 显式允许文本出站 |

## 异步回填

回填使用独立线程和 SQLite 连接，不占用文档摄取 worker。新文档的 FTS 索引立即可用；向量不会自动同步生成，新增或更新文档后需要重新提交 backfill。任务状态持久化在 `embedding_state` 表中，进程重启后可继续查询覆盖率并重新提交。

CLI：

```powershell
doclens embedding status
doclens embedding backfill
doclens embedding backfill --max-batches 4 --block-id 12,13
doclens embedding backfill --retry-failed
doclens embedding backfill --force
doclens embedding pause
doclens embedding resume
```

- 默认跳过当前 namespace 中内容哈希未变的 ready 向量，重复执行是幂等的。
- 内容变化的块会重新回填；旧内容向量不会参与查询。
- 失败项记录在旁表中，默认不反复重试；`--retry-failed` 才重新选取。
- `--force` 重算当前 namespace 的向量；`--max-batches` 用于控制单次运行规模。
- 暂停是持久化标记。当前批次完成后停止，已写入结果保留；恢复只清除标记，需要重新提交 backfill。

REST：

```text
GET  /embedding/status
POST /embedding/backfill  {"max_batches": 4, "retry_failed": false}
POST /embedding/pause
POST /embedding/resume
```

`/embedding/backfill` 可接受 `force`、`retry_failed`、正整数 `block_ids` 列表和正整数 `max_batches`。已配置时返回 `202` 和 `job_id`，状态通过 `/embedding/status` 查看；未配置时返回 `200 {"status":"disabled","job_id":null}`。

MCP 工具同名：`embedding_status`、`embedding_backfill`、`embedding_pause`、`embedding_resume`。`embedding_backfill` 返回 queued job ID 或 disabled，不等待推理完成。

## Namespace、迁移与回滚

向量主键和查询条件包含：

```text
provider + model_id + model_revision + dimension + normalized
+ embedding_version + precision + prefix_version + normalization_version
+ chunking_version + encoding_version
```

每条记录还保存 `block_id`、`content_hash`、`vector_blob`、`status`、`error` 和 `indexed_at`。查询要求文档仍为 active、块内容哈希一致、状态为 ready、namespace 和维度完全匹配；blob 长度也必须与维度一致。P0 使用小端 float32 blob 和精确余弦扫描，不要求编译或加载 SQLite 向量扩展。

切换到新模型或新约定时，旧 namespace 向量保留，但不会参与当前查询。回填建立新 namespace；切回旧配置后可重新使用仍然有效的旧向量。

回滚步骤：

1. 将客户端请求的 `mode` 改回 `fts`，或移除检索模式参数；默认行为立即恢复。
2. 设置 `DOCLENS_EMBEDDING_PROVIDER=none` 并重启服务，彻底关闭 provider 构建和查询。
3. 如正在回填，先执行 `embedding pause`；无需删除向量即可安全回滚。
4. 需要回收空间时，先备份数据库，再仅清理确认不用的 namespace；不要删除 `documents`、`blocks`、`headings` 或 `blocks_fts`。

如果只需要撤销新模型，恢复旧模型配置和 revision，再执行 backfill；不要手工混用不同 namespace 的 blob。

## 检索评测

```powershell
python scripts/build_retrieval_fixture.py --db data/retrieval-smoke.db
doclens --db data/retrieval-smoke.db eval-retrieval `
  tests/fixtures/retrieval_queries.json --k 2 --out data/retrieval-eval.json
```

fixture 是冻结的 4 条合成公开文本查询，相关块用稳定 `doc_id` + `ordinal` 标注。报告对 `fts`、`dense`、`shadow`、`hybrid` 分别计算 Recall@k、MRR@k、NDCG@k、P50/P95 延迟和错误，并保留每条查询的命中块 ID。未配置 provider 时 dense 的 disabled 和 shadow/hybrid 的 FTS fallback 都会记为错误；CLI 因而返回非零退出码，这是如实报告而非伪造成功。

这些数字只验证评测链路和小样本行为，不是用户 PDF 上的质量提升证明。当前 4 个查询不足以估计稳定的 P95；冷模型加载会计入首次 dense 查询，而后续模式可能使用热模型。正式选型需要按语言、文档类型和精确术语分层扩大标注集。

## 本地 benchmark 入口

`scripts/benchmark_local_embedding.py` 提供外部 benchmark 可调用的最小入口，只使用脚本内置的合成公开文本，不读取用户 PDF，不调用 API：

```powershell
python scripts/benchmark_local_embedding.py `
  --model-path C:\Models\multilingual-e5-small `
  --device cpu --precision fp32 --batch-size 8 `
  --iterations 10 --warmup 1 --out data\e5-benchmark.json
```

默认不下载模型；只有显式 `--allow-model-download` 且提供不可变 `--revision` 才允许下载远程模型。输出包含实际设备、revision、维度、冷启动、文档批次和在线查询的 P50/P95、L2 范数，以及 Windows 峰值工作集。它测量的是项目 provider 路径，不是模型排行榜或 SLA。

最小 Python 调用：

```python
from doclens.embedding import build_embedding_provider, suggested_local_config

provider = build_embedding_provider(suggested_local_config(
    model_path=r"C:\Models\multilingual-e5-small",
    revision="local-snapshot-2026-12-28",
    device="cpu",
))
try:
    documents = provider.embed_documents(["public synthetic passage"])
    query = provider.embed_query("public synthetic question")
finally:
    provider.close()
```

## 已知边界

- P0 没有 ANN 索引、query cache、reranker、Office 解析或扫描 PDF OCR 回退。
- 本地模型目录、下载权限、驱动和 CUDA 兼容性由部署方负责；默认安装保持轻量。
- 当前回填管理器每个进程最多运行一个任务，任务队列不是分布式的；重启后需重新提交未完成范围。
- 暂停不能中断正在执行的模型前向；API 超时和本地推理超时都不保证取消底层工作。
- REST/MCP 管理端点沿用项目现有信任模型，没有新增鉴权、租户隔离或费用预算。
