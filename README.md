# DocLens

**面向 Agent 的 PDF 文档精读 MCP 服务。** 把 PDF / 论文解析成结构化 Markdown，为 Agent 提供带页码引用的检索与精读能力。

纯 CPU、可离线、增量索引，同时提供 MCP（Streamable HTTP / stdio）与 REST 两种接入方式。

```
┌──────────────┐   ┌──────────────┐   ┌──────────────┐
│ Claude Code  │   │   Cursor     │   │    Dify      │
│ Claude Desktop│  │  Gemini CLI  │   │ (只支持 HTTP) │
└──────┬───────┘   └──────┬───────┘   └──────┬───────┘
       │  stdio            │  stdio            │ Streamable HTTP
       └───────────────────┴───────────────────┘
                           ▼
                  ┌────────────────────┐
                  │    DocLens Server  │
                  │  9 个 MCP 工具      │
                  │  + 6 个 REST 接口   │
                  └─────────┬──────────┘
                            ▼
        ┌───────────────────┴───────────────────┐
        ▼                                       ▼
┌────────────────┐                    ┌────────────────────┐
│ backend: local │                    │ backend: mineru_api│
│ PyMuPDF 离线   │                    │ MinerU 云 API v4   │
│ 默认，零配置   │                    │ 可选，高保真       │
└────────┬───────┘                    └─────────┬──────────┘
         └───────────────────┬───────────────────┘
                             ▼
                  ┌────────────────────┐
                  │  SQLite + FTS5     │
                  │  文档 / 块 / 倒排   │
                  └────────────────────┘
```

---

## 快速开始

```powershell
git clone https://github.com/ausyeah/doclens.git
cd doclens
pip install -e .
```

本地开发目录：`C:\Users\26315\projects\doclens\`

```powershell
# 解析单个 PDF，输出 Markdown
doclens parse paper.pdf --out paper.md

# 建立索引（重复执行会自动跳过没变的文件）
doclens index papers/

# 检索
doclens search "知识蒸馏"
```

启动 MCP 服务：

```powershell
# stdio（Claude Code / Cursor / Claude Desktop）
doclens serve --transport stdio

# Streamable HTTP（Dify 等只支持 HTTP 的客户端）
doclens serve --transport http --host 127.0.0.1 --port 8182
```

---

## 它解决什么问题

Agent 读 PDF 通常只有两种笨办法：把全文塞进上下文（贵且容易漏），或者自己写正则抠文本（脆且会丢表格公式）。

DocLens 把这件事做成 Agent 可调用的工具，并且补上了 RAG 里最容易被忽略的一环——**引用定位**：

```json
{
  "text": "Class imbalance is a well known problem in fault diagnosis datasets.",
  "page": 1,
  "char_start": 412,
  "char_end": 491,
  "heading_path": ["论文标题", "Introduction", "Motivation"]
}
```

Agent 拿到的每一段文字都能回答"在第几页、属于哪一节"，可以直接引用，用户也能自己核对。

---

## MCP 工具

### 摄取

| 工具 | 说明 |
|---|---|
| `index_document` | 索引一个 PDF，内容未变时自动跳过解析 |
| `list_documents` | 列出已索引文档与状态 |
| `reindex_document` | 强制重新解析（后端或参数变更时用） |

### 检索

| 工具 | 说明 |
|---|---|
| `search` | 全文检索，中英文均可，返回带页码引用的片段 |
| `read_document` | 按页码区间或全文读取正文 |

### 精读

| 工具 | 说明 |
|---|---|
| `document_toc` | 标题层级目录 |
| `extract_tables` | 表格抽取（Markdown 格式） |
| `extract_equations` | 公式抽取（LaTeX 格式） |

### 引用

| 工具 | 说明 |
|---|---|
| `locate` | 给定原文片段，返回精确位置（页码 + 字符区间 + 上下文） |

---

## REST 接口

与 MCP 共用同一套逻辑，方便非 MCP 客户端接入与调试。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 探活 |
| GET | `/documents` | 列出文档 |
| POST | `/index` | 摄入文档 `{"path": "..."}` |
| POST | `/search` | 检索 `{"query": "..."}` |
| POST | `/read` | 读取正文 `{"doc_id": "..."}` |
| POST | `/locate` | 定位原文 `{"doc_id": "...", "snippet": "..."}` |
| POST | `/mcp` | MCP Streamable HTTP 端点 |

```powershell
curl http://127.0.0.1:8182/search -X POST -H "Content-Type: application/json" `
  -d '{"query": "federated learning"}'
```

---

## 客户端接入

### Claude Code / Cursor / Claude Desktop（stdio）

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

### Dify（Streamable HTTP）

Dify 的 MCP 插件只支持 HTTP transport，因此在 Dify 里填：

- Server URL：`http://<host>:8182/mcp`
- Tools：从服务端自动拉取

### Gemini CLI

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

---

## 与 MinerU Document Explorer 的区别

官方 [MinerU Document Explorer](https://github.com/opendatalab/MinerU-Document-Explorer) 是同一赛道上的成熟项目（★650+，MIT）。DocLens 不是它的替代品，定位不同：

| | MinerU Document Explorer（官方） | DocLens（本项目） |
|---|---|---|
| 语言 | TypeScript / Node | Python |
| 形态 | 重型知识引擎（检索 + 精读 + Wiki 摄取，15 个工具） | 轻量精读服务（9 个工具） |
| 依赖 | QMD：本地嵌入模型 + 重排序模型常驻 VRAM | 纯 CPU，无重模型 |
| 冷启动 | 5–15 秒 | 秒级 |
| 部署 | 需要 Node + 显存 | `pip install` 即可 |
| 引用定位 | 非核心能力 | 每个片段都带页码 + 字符区间 |
| 增量索引 | 侧重知识库演进 | 内容哈希级增量，重复摄入不重复解析 |
| 解析后端 | MinerU 为主 | 本地 PyMuPDF（默认）/ MinerU 云 API（可选） |

一句话：**要重型知识引擎和 Wiki 协作，用官方的；要轻量、可离线、带精确引用、能在任何一台笔记本上跑，用 DocLens。**

---

## 设计要点

### 可插拔解析后端

`Backend` 协议只有一个方法 `parse(source) -> ParsedDocument`。上层（分块、索引、检索、引用）只依赖这个结构，因此加一个新后端不需要动上层代码。

- `LocalPdfBackend`：PyMuPDF 离线解析，默认后端，零配置
- `MineruApiBackend`：MinerU 云 API v4，高保真，需要 `MINERU_API_TOKEN`

启用云端后端：

```bash
export MINERU_API_TOKEN=<你的 token>
doclens index papers/ --backend mineru_api
```

**MinerU 云端注意两点**：

1. **默认直连**。MinerU 的服务节点在中国大陆，本机若配了 `HTTP_PROXY` / `HTTPS_PROXY`，走代理反而可能连不上，因此客户端默认 `trust_env=False` 强制直连。需要走代理时传 `trust_env=True`。
2. **响应结构是嵌套的**：任务状态在 `data.extract_result[0].state`，压缩包地址在 `data.extract_result[0].full_zip_url`。轮询时按这个结构取值，状态流转是 `waiting-file` → `running` → `done` / `failed`。

### 增量索引

文档指纹取 `(sha256, size)`。指纹一致就直接跳过解析——重复摄入一批论文不会重复消耗时间。`doc_id` 由内容哈希派生，因此解析之前就能算出，可以先判增量再解析。

### 中文可检索

SQLite 内置的 FTS5 分词器会把一整串汉字当成一个 token，中文基本没法检索。DocLens 在入库前自己把中文切成 2-gram、英文数字切成单词，写入索引；查询时用同样规则切词并以 OR 召回、bm25 排序。中文检索因此开箱可用，不依赖任何中文分词库。

### 精确的字符偏移

块（block）是检索与引用的最小单位。每个块都保证 `markdown[char_start:char_end]` 恰好等于块文本——这有专门的单元测试守着，因为引用定位全靠这个性质。

### 表格抽取

PyMuPDF 自带的 `Table.extract()` 在部分 PDF 上会把 `0.812` 拆成 `0812` 和 `.`。DocLens 只用 `find_tables()` 定位表格结构（行列矩形），单元格内容改用 words 做几何命中填充，实测数值完整。

MinerU 云端返回的是 HTML `<table>`（带 `rowspan` / `colspan`），则转成 Markdown 表格，合并单元格的内容会填进它覆盖的每个位置——对检索和引用来说"内容存在"比"精确还原版式"更重要。

---

## 开发

```powershell
pip install -e ".[dev]"
pytest
```

测试覆盖：Markdown 转换、标题层级、表格与公式抽取、字符偏移精度、增量跳过、中文检索、引用定位、MCP 工具契约、REST 接口、MinerU 四步流程（用假 HTTP 客户端，不需要 Key）。

CI 在 Ubuntu + Windows、Python 3.10 + 3.12 上跑。

---

## 已知限制

- 扫描件（无文本层）本地后端解析不出内容，需要 OCR 或走 MinerU 云后端
- 数学公式密集的 PDF 里，本地后端的标题判定仍可能把公式碎片误判为标题（不影响正文抽取与检索，只影响目录树整洁度）
- MinerU 云后端按段落估算页数，不是精确页数
- 块级偏移精确到字符，但没有保留页面内 bbox 坐标

---

## License

MIT
