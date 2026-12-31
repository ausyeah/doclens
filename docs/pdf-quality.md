# PDF OCR、源区域定位与摄取质量

本文记录 P1 后端契约：逐页 OCR 回退、PDF 源区域 locator，以及可持久化的摄取质量报告。FTS5 分词与 embedding 默认值不在本次变更范围内。

## 1. OCR 模式与默认值

本地 PyMuPDF 后端支持 `off`、`auto`、`all` 三种 PDF OCR 模式。默认是 `off`，保持原有行为；未安装可选 OCR 依赖时，原生 PDF 解析仍可正常工作。需要 OCR 时安装现有可选依赖：

```powershell
python -m pip install -e ".[ocr]"
```

OCR 复用图片链路中的 RapidOCR ONNX Runtime，CPU 执行，不引入第二套 OCR 依赖，也不调用云端 OCR。

| 模式 | 行为 |
|---|---|
| `off` | 不运行 OCR；保留原生文本和坐标。没有有用原生文本的页面仍做空白审计。 |
| `auto` | 只对非空白且满足回退条件的页面运行 OCR。 |
| `all` | 对每个非空白页运行 OCR；原生块保留，OCR 块追加，不覆盖原生结果。 |

`auto` 的回退条件如下，任一满足即选中页面：

1. 有用原生字符数为 0；
2. 有用原生字符数小于 `ocr_min_useful_chars`，默认 20；
3. 存在明显未被原生文本框解释的可见墨迹。

“有用字符”指 `str.isalnum()` 为真的字符，包括汉字、字母和数字，不计空白与标点。阈值为 0 不会关闭扫描页回退：没有有用原生文本的页面仍会进入 OCR。

未解释墨迹使用固定采样启发式：在原生行 bbox 外扩 2 个 PDF 点后，若页面外暗像素采样比例至少为 1%，且有用字符数小于外暗像素数除以 5，则判定为需要 OCR。该规则用于发现“少量原生说明文字 + 扫描正文”等混合页，不是准确率保证。

空白页判定基于渲染灰度像素：所有像素灰度值均不小于 245 时视为空白。真正空白的页面在 `auto` 和 `all` 下都不会送入 OCR，也不会生成空文本块。

页面按可见（已应用旋转）方向以 180 DPI 灰度渲染；若最长边超过 5000 像素则降低 DPI。OCR 像素坐标映射回可见 PDF 点坐标后裁剪到页内，非法、零面积、完全越界或空文本结果会被丢弃并计数。最终行按几何阅读顺序稳定排序，并分配确定性的行 ID 与页级 group ID。

## 2. 命令行与 API

```powershell
# 扫描 PDF 自动回退；原生页不会被无谓地重复 OCR
doclens index papers/ --ocr auto

# 只解析并输出 Markdown；JSON 模式同时返回质量报告
doclens parse scanned.pdf --ocr auto --out scanned.md
doclens parse scanned.pdf --ocr auto --json

# 查看已持久化报告，不重新打开或解析源文件
doclens quality <doc_id> --json

# 调整回退阈值；与已索引解析参数不同会触发重新解析
doclens index scanned.pdf --ocr auto --ocr-min-useful-chars 10
```

REST 的 `/index` JSON 请求和 `/upload` multipart 表单接受相同参数：

```json
{
  "path": "D:\\docs\\scanned.pdf",
  "ocr": "auto",
  "ocr_min_useful_chars": 20
}
```

```powershell
curl http://127.0.0.1:8182/upload -F "file=@scanned.pdf" -F "ocr=auto"
curl http://127.0.0.1:8182/documents/<doc_id>/quality
```

MCP 的 `index_document`、`reindex_document` 接受 `ocr` 与 `ocr_min_useful_chars`；`document_quality` 按 `doc_id` 读取报告。CLI、REST 和 MCP 对不存在或已失效文档返回明确错误，不为查看报告而静默重建索引。

## 3. 摄取质量报告

每次本地 PDF 解析都会在文档元数据中保存 `quality_report`。索引写入是事务性的：单页 OCR 失败不会删除原生文本，也不会让已索引版本处于半写入状态；报告随当前文档版本持久化。重复摄入相同内容且解析选项一致时返回 `skipped`，并直接返回原报告，不重复 OCR。

顶层字段包括：

- `schema_version`、`doc_id`、`content_sha256`、`page_count`；
- `native_page_count`、`blank_page_count`、`ocr_page_count`；
- `ocr_attempted_page_count`、`ocr_failed_page_count`、`ocr_empty_page_count`；
- `ocr_bbox_discarded_count`、`ocr_empty_text_discarded_count`、`render_failed_page_count`；
- `native_text_chars`、`ocr_text_chars`、`text_chars`、`block_count`、`ocr_line_count`；
- `ocr_duration_seconds`、`failures`、`ocr_failures`；
- `low_text_warnings`、`low_confidence_warnings`、`warnings_truncated`；
- `parse_status`、`parse_options`、`limitations`。

`text_chars` 是最终 Markdown 长度，可能包含 Markdown 标记和分隔符；`native_text_chars` 与 `ocr_text_chars` 是解析阶段原始文本长度，两者不能直接相加得到 Markdown 长度。

`parse_status` 的含义：

| 状态 | 含义 |
|---|---|
| `complete` | 已产生块，或文档确认全部为空白页；可以同时存在低置信度等非致命警告。 |
| `partial` | 已保留可读取结果，但发生 OCR、渲染、原生文本读取失败，或 OCR 空结果/被丢弃结果。 |
| `failed` | 非空白文档没有产生任何可索引块，且没有更具体的部分失败记录。 |

页面详情最多返回前 100 页，每页包含页码、`source_method`、原生/OCR 文本长度、块数、可见页面尺寸、旋转、空白标记、墨迹比例、OCR 选择/尝试/失败、OCR 耗时、错误、有效 bbox 数与警告。`source_method` 取值包括 `native`、`native+ocr`、`ocr`、`blank`、`no_text`、`ocr_failed`、`ocr_empty`、`failed`。

`visible_ink_fraction` 表示渲染采样中暗像素的比例。完成渲染并测量时返回浮点数值（包括实测空白页的 `0.0`）；没有执行渲染测量时返回 `null`，例如默认 `ocr=off` 且已有足够原生文本的页面。渲染失败也保持 `null`。默认 `off` 模式不会为了填充该字段而强制渲染，消费者不能把 `null` 当成 0 或低墨迹。

警告与失败列表各自最多保留 100 条，并通过 `*_truncated` 标志说明截断；页面截断使用 `pages_truncated` 与 `pages_omitted_count`。总页数与总计数始终覆盖整份文档，不因详情截断而减少。

旧索引没有保存逐页审计信息。读取其报告时返回 `report_status="legacy_summary"`，无法测量的原生/空白/OCR 页数、OCR 行数和耗时为 `null`，不会把未知值伪装成 0。需要完整报告时再重新索引。

### 文件打开失败

文件无法读取或 PyMuPDF 无法打开时，错误中明确包含：

- `failure_stage="file_open"`；
- `page_count=null`，表示页数未知，不是 0 页；
- 原始 `cause_type`、`errno`/`winerror` 与可执行的 `advice`。

该结构化契约适用于 PyMuPDF 打开阶段抛出的所有常规异常，不仅是 `OSError`；真实畸形 PDF 字节产生的打开异常也归一化为 `stage="open"`、`failure_stage="file_open"`，保留原始异常类型和消息，不猜测页数。

对于 `OSError [Errno 22] Invalid argument` 且具有离线/WPS/云占位特征的文件，会标记 `likely_cloud_placeholder=true`，建议先下载或打开为本地副本再索引。DocLens 不触发 WPS 水合，不修改源文件。文件打开失败与页面 OCR 失败是不同阶段，不能互相替代。

## 4. 源区域 locator 契约

本地 PDF 的文本、表格、公式与 OCR 块在原有 `bbox` 之外增加 `locator`。图片 OCR 块继续使用原图像素 `bbox`，不伪造 PDF locator；其他后端也不会自动获得 PDF locator。

坐标空间名称为：

```text
pdf_visible_page_normalized_top_left
```

`locator.normalized_bbox = [x0, y0, x1, y1]` 的分母是应用页面旋转后的可见页面尺寸，范围均为 `[0, 1]`；原点在可见页面左上角，x 向右，y 向下。`locator.bbox` 使用同一可见空间的 PDF 点坐标，`page_width`/`page_height` 也对应可见页面。坐标已经应用 `/Rotate`，前端叠加层不应再次旋转这些坐标。

主要字段：

- `schema_version`、`locator_id`、`doc_id`、`content_sha256`；
- `page`（从 1 开始）、`page_width`、`page_height`、`rotation`；
- `bbox`、`bbox_valid`、`normalized_bbox`、`coordinate_space`；
- `provenance`：`native_text` / `native_table` / `native_equation` / `ocr`；
- `ordinal`：当前文档版本中的块顺序；
- `page_url`：`/documents/{doc_id}/source#page={page}`；
- OCR 块额外的 `ocr_line_id` 与页级 `ocr_group_id`。

`locator_id` 由内容哈希、文档、页面几何、provenance、块顺序及 OCR 标识确定。相同内容和解析选项重复解析得到相同 ID；显示尺寸变化时使用 `normalized_bbox` 即可保持相对位置。源文件内容变化、文档被新版本替换，或重新解析改变块顺序时，旧 locator 不应继续视为当前有效证据。

locator 随索引、FTS/向量检索、`locate`、evidence bundle、citation verification、CLI、REST 与 MCP 一起返回。引用校验会重新计算 locator ID，并检查文档/页码、源哈希、provenance、旋转、页面尺寸、bbox 与归一化坐标；被篡改的 locator 会导致校验失败。

OCR 块没有可独立核对的原生 PDF 文本层，因此 `checks.page_text_match` 保持 `null`，并添加 `page_text_check_skipped_for_ocr_block` 警告；源哈希、字符偏移、页码、OCR 引擎、置信度和几何检查仍会执行。OCR 置信度低于 0.6 时添加低置信度警告，但置信度不等于正确率。

`GET /documents/{doc_id}/source` 返回 PDF 或图片原文；PDF 响应可由浏览器或 PDF 查看器打开，`page_url` 的 `#page=` 片段用于后续定位。返回字节前会重新计算当前文件 SHA-256 并与索引记录的 `sha256` 比较：内容一致时保持原有响应元数据；文件缺失或不可读仍返回既有 404；内容不一致或索引缺少哈希时返回 HTTP 409，结构化 `reason="source_changed_since_index"`、`doc_id`、`indexed_sha256` 与 `source_sha256`，不会返回不匹配的字节。当前 Web 控制台尚未实现 PDF 页面区域叠加高亮，本任务只提供上述后端契约；图片高亮保持原有行为。

哈希核对与随后由 `FileResponse` 打开并流式读取文件是两个步骤。普通并发修改若发生在两步之间，仍存在检查到使用（TOCTOU）的残余窗口；本实现不声称绝对原子性。需要严格保证时，后续应引入不可变索引内容副本或等价的 immutable-content 设计。citation verification 会独立重算源哈希，因此源发生变化后仍返回 `source_changed_since_index` 警告。

## 5. 验证边界与已知限制

- 合成回归覆盖 blank、native、scan-only、mixed、旋转、OCR 失败、越界 bbox、增量摄入和各 API 往返；这些不是真实试卷各分支的准确率证据。
- 真实模型 smoke 只使用一页扫描样本，验证执行路径、耗时、几何合法性和 API 往返，不构成全语料基准。
- 目前没有独立人工逐字或公式真值，数学符号、公式结构、手写正确率与 CER 均为 `unmeasured`。平均 OCR 置信度不能解释为正确率。
- 确定性几何排序仍可能弄错跨栏、表格、公式、上下标、极限、矩阵和手写内容的语义顺序或结构。新增手写答案/批改不能直接与公开印刷原版逐字比较。
- 空白与墨迹阈值是启发式规则，尚未用独立标注数据校准；复杂背景、轻墨、裁切或异常页面盒子可能造成误判。
- 单页 OCR 耗时取决于页面尺寸、DPI、文本密度和机器负载；本任务没有执行全语料 OCR，也不承诺固定的每秒页数。
