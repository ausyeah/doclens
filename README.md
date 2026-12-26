<div align="center">

<img src="src/doclens/web/favicon.svg" width="76" height="76" alt="DocLens logo">

# DocLens

**A verifiable PDF evidence layer for agents.**<br>
面向 Agent 的可验证 PDF 证据服务：把 PDF / 论文解析成结构化证据，让每一次引用都能回到原文。

[![CI](https://github.com/ausyeah/doclens/actions/workflows/ci.yml/badge.svg)](https://github.com/ausyeah/doclens/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-compatible-8b5cf6)](https://modelcontextprotocol.io/)
[![License](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.2.0-0ea5e9)](https://github.com/ausyeah/doclens)

</div>

<p align="center">
  <img src="docs/images/ui-overview.png" alt="DocLens Web Console — self-attention search with five evidence items" width="100%">
</p>

<p align="center"><em>检索 <code>self-attention</code>：一次返回 5 条原文证据，4 条 verified、1 条 warning，并可直接打开引用检查器。</em></p>

---

## 项目定位

大模型读 PDF 时，常见做法只有两种：

1. 把全文塞进上下文：成本高、容易漏，而且很难定位来源；
2. 让模型自己抽取文本：容易破坏双栏顺序、表格和公式，引用也难以复核。

DocLens 把这条链路做成一个可被 Agent 调用的服务：

> **不只返回文本片段，而是返回带有页码、字符区间、章节、`citation_id` 和校验状态的原文证据。**

默认路径纯 CPU、可离线，不依赖向量数据库或嵌入模型；同时支持 MCP、REST 和 Web 控制台三种使用方式。

| 普通 PDF RAG | DocLens |
|---|---|
| 返回若干文本 chunk | 返回可回查的 evidence bundle |
| 页码和引用靠模型手工拼接 | 页码、字符区间、章节随证据一起返回 |
| 引用是否存在无法自动确认 | 确定性检查引用位置、版本和源 PDF |
| 解析、检索、引用彼此割裂 | 解析 → 索引 → 检索 → 校验一体化 |
| 通常需要 embedding / 向量库 | 默认使用 SQLite FTS5，轻量离线 |

---

## 核心能力

### 双解析后端，统一文档模型

- **PyMuPDF**：默认后端，本地离线、零配置、CPU 运行；
- **MinerU API**：可选高保真后端，适合复杂版式、表格和公式；
- 两个后端都输出同一个 `ParsedDocument`：Markdown、标题、文本块、页码和字符区间；
- 上层检索与引用逻辑不依赖具体解析器，新增后端不需要改动上层代码。

### 中英文全文检索

- SQLite **FTS5** 倒排索引；
- 中文按 **2-gram** 切分，英文和数字按单词切分；
- 查询使用 OR 召回、**BM25** 排序；
- 不依赖中文分词库，也不需要常驻 GPU 模型。

### 可验证引用

每条证据都可以携带：

- 原文片段；
- 页码；
- 字符区间 `char_start` / `char_end`；
- 章节路径 `heading_path`；
- `citation_id`；
- 校验状态与来源信息。

`citation_id` 绑定文档内容哈希和字符区间。文档更新后，旧版本会被标记为 `superseded`，旧引用不会继续被当作当前有效证据。

### MCP + REST + Web

- **12 个 MCP 工具**：推荐给 Claude Code、Cursor、Gemini CLI 等 Agent 客户端；
- **12 个 REST 接口**：方便 Dify、后端服务和自定义应用接入；
- **Web 控制台**：上传 PDF、查看检索结果、检查引用、回读原文；
- MCP 支持 `stdio` 和 Streamable HTTP 两种传输方式。

### 工程化

- 内容哈希判重，未变化文档跳过解析；
- 安全上传：目录白名单、文件大小和页数限制；
- 异步索引任务：`queued → running → completed / failed`；
- 文档版本管理：新内容替换旧版本，历史版本默认不参与检索；
- 前端不依赖 CDN 或构建工具，静态资源随 Python 包一起分发。

---

## Web 控制台

启动 HTTP 服务：

```powershell
doclens --db data/doclens.db serve --transport http --host 127.0.0.1 --port 8182
```

打开 <http://127.0.0.1:8182/>。

<p align="center">
  <img src="docs/images/citation-inspector.png" alt="DocLens citation inspector" width="100%">
</p>

引用检查器会展示：

- 原文证据与校验状态；
- 文档、页码、字符区间和章节；
- `citation_id`；
- 文档存在、版本、偏移、页码、页面文本等确定性检查；
- 来源文件、内容哈希和索引时间。

<p align="center">
  <img src="docs/images/ui-light.png" alt="DocLens light theme and responsive layout" width="100%">
</p>

控制台支持深色 / 浅色主题、移动端侧边栏、PDF 拖拽上传、浏览器本地对话历史，以及 IME 安全的 Enter 发送。

---

## 架构

<p align="center">
  <img src="docs/images/architecture.png" alt="DocLens architecture" width="100%">
</p>

核心数据流：

```text
PDF
  → PyMuPDF / MinerU 解析
  → ParsedDocument（Markdown + blocks + headings + page mapping）
  → 内容哈希判重与增量索引
  → SQLite + FTS5
  → search / read / locate
  → evidence_bundle
  → citation_id + verification
  → MCP / REST / Web
```

### 模块划分

| 模块 | 职责 |
|---|---|
| `backends/` | 将不同 PDF 解析器适配为统一文档模型 |
| `pipeline.py` | 文件摄取、哈希判重、分块与索引 |
| `models.py` | `Heading`、`Block`、`ParsedDocument` 数据结构 |
| `store.py` | SQLite 文档、文本块、标题与 FTS5 索引 |
| `citations.py` | 引用定位、证据包与确定性校验 |
| `server.py` | MCP 工具定义与 Agent 使用指引 |
| `rest.py` | REST API、上传、后台任务与安全限制 |
| `web/` | 无构建步骤的 Web 控制台 |
| `evaluation.py` | 真实 PDF 评测框架 |

---

## 快速开始

### 1. 安装

需要 Python 3.10 或更高版本。

```powershell
git clone https://github.com/ausyeah/doclens.git
cd doclens

python -m pip install -e .
```

开发环境：

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

### 2. 命令行使用

```powershell
# 解析单个 PDF，输出 Markdown
doclens parse paper.pdf --out paper.md

# 建立索引；重复执行会自动跳过未变化文件
doclens index papers/

# 全文检索
doclens search "知识蒸馏"

# 获取带引用自检结果的证据包
doclens evidence "class imbalance" --json

# 校验某条引用
doclens verify <doc_id> "Class imbalance is a well known problem..." --page 1 --json
```

### 3. 启动 Web 控制台

```powershell
doclens --db data/doclens.db serve --transport http --host 127.0.0.1 --port 8182
```

然后打开 <http://127.0.0.1:8182/>，上传 PDF 或检索已索引文档。

### 4. 接入 MCP

Claude Code：

```powershell
claude mcp add doclens -- doclens serve --transport stdio
```

Cursor / Claude Desktop 配置：

```json
{
  "mcpServers": {
    "doclens": {
      "command": "doclens",
      "args": ["serve", "--transport", "stdio"]
    }
  }
}
```

如果使用虚拟环境，`command` 应写虚拟环境中的可执行文件完整路径，例如 Windows 下的 `.venv\Scripts\doclens.exe`。

更多安装提示词见 [`docs/ai-install-prompt.md`](docs/ai-install-prompt.md)。

---

## MCP 工具

### 摄取与管理

| 工具 | 说明 |
|---|---|
| `index_document` | 索引一个 PDF，内容未变时自动跳过解析 |
| `list_documents` | 列出已索引文档与状态 |
| `reindex_document` | 强制重新解析 |
| `delete_document` | 删除文档及其块、标题和检索索引 |

### 检索与精读

| 工具 | 说明 |
|---|---|
| `search` | 中英文全文检索，支持文档范围与数量限制 |
| `read_document` | 读取正文，支持页码范围 |
| `document_toc` | 获取标题层级与页码 |
| `extract_tables` | 提取表格，支持按页码过滤 |
| `extract_equations` | 提取公式，支持按页码过滤 |

### 定位与证据

| 工具 | 说明 |
|---|---|
| `locate` | 在文档中定位原文片段 |
| `verify_citation` | 校验引用的偏移、页码、章节、版本与源 PDF |
| `evidence_bundle` | 一次返回原文、页码、章节、上下文、`citation_id` 与自检状态 |

---

## REST API

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | 健康检查 |
| `GET` | `/documents` | 列出文档 |
| `DELETE` | `/documents/{doc_id}` | 删除文档 |
| `POST` | `/search` | 全文检索 |
| `POST` | `/index` | 索引白名单目录中的 PDF |
| `POST` | `/upload` | 上传 PDF 并创建异步索引任务 |
| `GET` | `/jobs` | 列出后台任务 |
| `GET` | `/jobs/{job_id}` | 查询任务状态和结果 |
| `POST` | `/read` | 读取正文 |
| `POST` | `/locate` | 定位原文片段 |
| `POST` | `/verify` | 校验引用 |
| `POST` | `/evidence` | 获取证据包 |

示例：

```powershell
curl http://127.0.0.1:8182/search -X POST -H "Content-Type: application/json" `
  -d '{"query": "federated learning"}'

curl http://127.0.0.1:8182/evidence -X POST -H "Content-Type: application/json" `
  -d '{"query": "class imbalance", "top_k": 3}'
```

### 安全上传

REST 的 `/index` 只允许读取启动时 `--allow-root` 指定的目录，避免远程调用方索引服务器任意路径。远程客户端应使用 `/upload`：

```powershell
curl http://127.0.0.1:8182/upload -F "file=@paper.pdf" -F "title=My Paper"
```

上传默认限制 50 MB、单篇 500 页，可通过 `--max-upload-mb` 和 `--max-pages` 调整。

---

## 证据包与引用校验

一次 `evidence_bundle` 调用返回的不只是文本：

```json
{
  "citation_id": "cit_2769d05213e4dd103a604565",
  "title": "Attention Is All You Need",
  "page": 6,
  "char_start": 16756,
  "char_end": 16774,
  "heading_path": ["Attention Is All You Need", "Introduction", "Why Self-Attention"],
  "text": "Why Self-Attention",
  "verification": {
    "status": "verified",
    "checks": {
      "document_exists": true,
      "version_current": true,
      "quote_found": true,
      "offset_exact": true,
      "page_in_range": true,
      "page_matches_index": true,
      "page_text_match": true,
      "heading_valid": true,
      "block_offset_valid": true
    }
  },
  "provenance": {
    "backend": "local",
    "content_sha256": "bdfaa68d8984f0dc...",
    "page_mapping": null
  }
}
```

### 校验状态

| 状态 | 含义 |
|---|---|
| `verified` | 所有可执行的确定性检查通过 |
| `warning` | 引用存在，但存在多页匹配、源文件不可用或结构化块无法整页比对等歧义 |
| `unverifiable` | 偏移、页码、章节、版本或页面文本检查失败 |

### 校验边界

DocLens 验证的是：

> **引用位置是否正确、原文是否存在、版本是否当前。**

它不自动证明：

> **模型结论是否真的被原文支持。**

答案级可靠性仍需要额外的标注集、检索评测或事实核查模块。

### 页面文本检查

源 PDF 可用时，校验器会读取对应页面，使用归一化词序列覆盖率核对原文，并结合 PDF 文本块处理连字符、脚注和双栏交错带来的抽取噪声。表格和公式块会跳过整页文本包含检查，避免 Markdown 与 PDF 原始阅读顺序不同造成误报。

---

## 真实 PDF 评测

评测集包含 **8 篇真实论文 + 1 个扫描件负样本**，覆盖单栏、双栏、表格、公式、代码和阅读顺序。PDF 原文只下载到本地缓存，不提交到 Git。

| 指标 | 本次结果 |
|---|---:|
| 文档解析成功 | 9 / 9 |
| 页数检查 | 100% |
| 非空 / 负样本行为 | 100% |
| 字符偏移一致 | 873 / 873（100%） |
| 标注片段页码准确率 | 100% |
| 阅读顺序准确率 | 100% |
| 预设表格检查项通过率 | 100% |
| 预设公式检查项通过率 | 100% |
| 片段唯一页准确率 | 81.25% |
| 片段页码歧义率 | 18.75% |

> 唯一页准确率不是 100%，因为部分片段会同时出现在摘要和正文。系统会保留这种真实歧义并返回 `warning`，而不是强行伪装成唯一命中。

运行评测：

```powershell
python scripts/download_real_fixtures.py
doclens eval tests/real/manifest.json --out data/real-eval.json
```

自动化测试共 **177 项**：默认运行 **176 项通过、1 项跳过**；跳过项是可选的真实 PDF 集成测试，需要下载样本并设置 `DOCLENS_REAL_PDFS=1` 后运行。CI 在 Ubuntu / Windows × Python 3.10 / 3.12 上执行测试和打包检查。

---

## 设计细节

### 可插拔解析后端

`Backend` 协议只要求实现：

```python
parse(source) -> ParsedDocument
```

上层分块、索引、检索和引用只依赖 `ParsedDocument`，因此新增 OCR 或其他文档解析器时，不需要修改检索和校验逻辑。

### 增量索引

文档指纹取 `(sha256, size)`。指纹一致时直接跳过解析；`doc_id` 由内容哈希派生，因此解析前就能判断是否已经索引。

### 中文检索

SQLite 默认分词器会把一整串汉字当作一个 token。DocLens 在入库前将中文切成 2-gram，例如：

```text
机器学习 → 机器 / 器学 / 学习
```

查询时使用同样规则，以 OR 召回、BM25 排序。

### 精确字符偏移

块是检索与引用的最小单位。每个块都保证：

```python
markdown[block.char_start:block.char_end] == block.text
```

这条不变量由单元测试和真实 PDF 评测共同守护。

### 表格抽取

PyMuPDF 的表格结构定位和单元格文本填充分开处理，避免部分 PDF 中 `0.812` 被拆成 `0812` 和 `.`。MinerU 返回的 HTML 表格会转换为 Markdown，并展开合并单元格覆盖的内容。

---

## 与 MinerU 的关系

DocLens 不是 MinerU 的替代品。

- **MinerU** 负责高保真文档解析；
- **DocLens** 负责把解析结果变成可检索、可回查、可校验的 Agent 证据；

MinerU 是可选后端之一。默认 PyMuPDF 路径完全可以脱离 MinerU 运行。

---

## 路线图

- [ ] OCR 后端，支持扫描件 PDF
- [ ] 可选 embedding 检索与重排序
- [ ] 页面级 bbox 坐标与原文高亮
- [ ] 更大规模、带人工标注的检索与事实性评测集
- [ ] 多租户、鉴权和生产级部署配置
- [ ] 分布式后台任务与可观测性

---

## 已知限制

- 扫描件（无文本层）本地后端无法抽取内容，需要 OCR 或 MinerU；
- 复杂多栏、交错栏或强版式 PDF 仍可能出现阅读顺序错误；
- MinerU 无法可靠映射页码的块会保留 `page=0`，并记录未映射数量；
- 当前保留字符级偏移，但没有页面内 bbox 坐标；
- `verify_citation` 验证引用位置，不判断结论是否得到原文支持；
- 源 PDF 不可用或哈希缺失时，页面文本检查会降级为 `warning`；
- 当前异步任务是单机实现，不是分布式任务系统。

---

## 贡献

欢迎提交 Issue 和 Pull Request。提交前请确保：

```powershell
python -m pytest
python -m build
```

## License

[MIT](LICENSE)
