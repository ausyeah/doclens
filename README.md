# DocLens

**面向 Agent 的可验证 PDF 证据服务。** 把 PDF / 论文解析成结构化 Markdown，为 Agent 提供检索、精读、页码/字符级引用与引用自检能力。

纯 CPU、可离线、增量索引，同时提供 MCP（Streamable HTTP / stdio）与 REST 两种接入方式。Agent 拿到的不仅是原文片段，还有可复核的 `citation_id`、页码、章节和校验状态。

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
                  │  12 个 MCP 工具      │
                  │  + 12 个 REST 接口   │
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

# 获取带引用自检结果的证据包
doclens evidence "class imbalance" --json

# 校验某条引用
doclens verify <doc_id> "Class imbalance is a well known problem..." --page 1 --json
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

DocLens 把这件事做成 Agent 可调用的工具，并且补上了 RAG 里最容易被忽略的一环——**可验证的引用定位**：

```json
{
  "citation_id": "cit_...",
  "text": "Class imbalance is a well known problem in fault diagnosis datasets.",
  "page": 1,
  "char_start": 412,
  "char_end": 491,
  "heading_path": ["论文标题", "Introduction", "Motivation"],
  "verification": {
    "status": "verified",
    "checks": {
      "offset_exact": true,
      "page_text_match": true,
      "version_current": true
    }
  }
}
```

`verify_citation` 会检查字符偏移、块边界、页码、章节路径和文档版本，并在源 PDF 可用时核对页面文本。它验证的是“引用位置是否正确”，不自动证明“结论是否被原文支持”；无法可靠检查时会返回 `warning` 或 `unverifiable`，不会伪装成成功。

---

## MCP 工具

### 摄取

| 工具 | 说明 |
|---|---|
| `index_document` | 索引一个 PDF，内容未变时自动跳过解析 |
| `list_documents` | 列出已索引文档与状态 |
| `reindex_document` | 强制重新解析（后端或参数变更时用） |
| `delete_document` | 删除文档及其块、标题和检索索引 |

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
| `verify_citation` | 校验引用的偏移、页码、章节、版本与源 PDF 页面文本 |

### 证据

| 工具 | 说明 |
|---|---|
| `evidence_bundle` | 一次返回原文、页码、章节、上下文、`citation_id` 与自检状态 |

---

## REST 接口

与 MCP 共用同一套逻辑，方便非 MCP 客户端接入与调试。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 探活 |
| GET | `/documents` | 列出文档，`?include_inactive=true` 可包含历史版本 |
| DELETE | `/documents/{doc_id}` | 删除文档及索引 |
| POST | `/index` | 提交路径摄入任务 `{"path": "..."}`，返回 `202 + job_id` |
| POST | `/upload` | multipart 上传 PDF 并提交摄入任务 |
| GET | `/jobs/{job_id}` | 查询后台任务状态和结果 |
| GET | `/jobs` | 列出全部后台任务 |
| POST | `/search` | 检索 `{"query": "..."}` |
| POST | `/read` | 读取正文，支持 `start_page` / `end_page` |
| POST | `/locate` | 定位原文 `{"doc_id": "...", "snippet": "..."}` |
| POST | `/verify` | 校验引用 `{"doc_id": "...", "quote": "...", "page": 1}` |
| POST | `/evidence` | 获取证据包 `{"query": "...", "doc_ids": ["..."], "top_k": 5}` |
| POST | `/mcp` | MCP Streamable HTTP 端点 |

```powershell
curl http://127.0.0.1:8182/search -X POST -H "Content-Type: application/json" `
  -d '{"query": "federated learning"}'

curl http://127.0.0.1:8182/evidence -X POST -H "Content-Type: application/json" `
  -d '{"query": "class imbalance", "top_k": 3}'

curl http://127.0.0.1:8182/verify -X POST -H "Content-Type: application/json" `
  -d '{"doc_id": "...", "quote": "Class imbalance...", "page": 1}'
```

### 安全摄入与后台任务

REST 的 `/index` 只允许读取 `--allow-root` 指定的目录（默认当前目录），避免远程调用方索引服务器上的任意 PDF。远程客户端应使用 `/upload`：

```powershell
curl http://127.0.0.1:8182/upload -F "file=@paper.pdf" -F "title=My Paper"
# {"job_id":"...","status":"queued"}

curl http://127.0.0.1:8182/jobs/<job_id>
# queued → running → completed / failed
```

上传默认限制 50 MB、单篇 500 页，可通过 `--max-upload-mb` 和 `--max-pages` 调整。相同来源路径出现新内容时，旧版本会标记为 `superseded`，不再参与检索；历史版本可通过 `?include_inactive=true` 查看。

---

## Web 控制台

启动 HTTP 服务后，直接打开 <http://127.0.0.1:8182/>：

```powershell
doclens serve --transport http --host 127.0.0.1 --port 8182
```

Web 控制台提供 Codex 风格的对话工作台：左侧管理对话与文档，中间检索 PDF 证据，右侧检查引用。支持本地上传 PDF、后台索引状态、工具调用卡片、`citation_id` 复制、重新校验和原文上下文查看。前端不依赖 CDN 或外部构建工具，MCP 端点仍为 `/mcp`。

---

## 客户端接入

MCP 是 DocLens 推荐的接入方式。客户端会启动 `doclens serve --transport stdio` 子进程，并通过工具调用完成索引、检索、精读和引用复核。

### 1. 先安装并建立索引

```powershell
git clone https://github.com/ausyeah/doclens.git
cd doclens
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

python -m pip install -e .
doclens --version
doclens index "C:\path\to\papers"
doclens docs
```

如果使用虚拟环境，MCP 配置里的 `command` 要写成虚拟环境里的可执行文件路径，例如 Windows 的 `.venv\Scripts\doclens.exe`，而不是只写 `doclens`。

### 2. Claude Code

在项目目录或用户目录执行：

```powershell
claude mcp add doclens -- doclens serve --transport stdio
```

使用虚拟环境时，把 `doclens` 换成完整路径。然后重新加载 Claude Code，确认工具列表中出现 `doclens`。

### 3. Cursor

编辑 `~/.cursor/mcp.json`（Windows 为 `%USERPROFILE%\.cursor\mcp.json`）：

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

保存后重启 Cursor，或在 MCP 设置中重新加载。

### 4. Claude Desktop

编辑 `claude_desktop_config.json`：

- Windows：`%APPDATA%\Claude\claude_desktop_config.json`
- macOS：`~/Library/Application Support/Claude/claude_desktop_config.json`
- Linux：`~/.config/Claude/claude_desktop_config.json`

配置内容：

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

保存后完全退出并重启 Claude Desktop。

### 5. Gemini CLI

编辑 `~/.gemini/settings.json`：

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

### 6. Dify 或其他 HTTP 客户端

先启动 HTTP 服务：

```powershell
doclens serve --transport http --host 127.0.0.1 --port 8182
```

然后在客户端填写：

- Server URL：`http://127.0.0.1:8182/mcp`
- Tools：从服务端自动拉取

HTTP 模式下 REST 与 MCP 共用同一个端口。

### 7. 验证接入

重新加载 MCP 后，可以直接对 Agent 说：

```text
列出 DocLens 中已索引的文档。
```

```text
用 DocLens 的 evidence_bundle 查找 class imbalance 相关证据，
并给每一条证据附上 citation_id、页码和 verification.status。
```

```text
复核这条引用：文档 <doc_id>，原文 “...” ，声称在第 3 页。
如果状态不是 verified，请明确说明原因。
```

### 8. 让 AI 帮你安装

完整可复制提示词见 [docs/ai-install-prompt.md](docs/ai-install-prompt.md)。提示词要求 AI 备份原配置、使用稳定安装目录、验证工具列表，并做一次 `evidence_bundle` 端到端测试。

---

## 与 MinerU Document Explorer 的区别

官方 [MinerU Document Explorer](https://github.com/opendatalab/MinerU-Document-Explorer) 是同一赛道上的成熟项目（★650+，MIT）。DocLens 不是它的替代品，定位不同：

| | MinerU Document Explorer（官方） | DocLens（本项目） |
|---|---|---|
| 语言 | TypeScript / Node | Python |
| 形态 | 重型知识引擎（检索 + 精读 + Wiki 摄取，15 个工具） | 轻量证据服务（检索 + 精读 + 引用自检，12 个工具） |
| 依赖 | QMD：本地嵌入模型 + 重排序模型常驻 VRAM | 纯 CPU，无重模型 |
| 冷启动 | 5–15 秒 | 秒级 |
| 部署 | 需要 Node + 显存 | `pip install` 即可 |
| 引用定位 | 非核心能力 | 每个片段都带页码 + 字符区间，并支持确定性引用自检 |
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

### 可验证引用

`verify_citation` 在字符偏移不变量之上增加确定性检查：页码范围、预期页命中、页码唯一性、章节路径、文档版本和源 PDF 页面文本。`citation_id` 绑定内容哈希与字符区间，文档更新后旧引用会失效。

`evidence_bundle` 把检索、上下文和引用自检合成一次调用，Agent 可以直接传播 `citation_id`，减少手工复制页码和偏移造成的错误。页面文本检查使用归一化词序列覆盖率，并结合 PDF 文本块，容忍连字符、脚注和双栏交错带来的抽取噪声。校验状态分为：

- `verified`：全部确定性检查通过；
- `warning`：引用存在，但有多页匹配、源文件不可用等歧义；
- `unverifiable`：偏移、页码、章节、版本或页面文本检查失败。

### 表格抽取

PyMuPDF 自带的 `Table.extract()` 在部分 PDF 上会把 `0.812` 拆成 `0812` 和 `.`。DocLens 只用 `find_tables()` 定位表格结构（行列矩形），单元格内容改用 words 做几何命中填充，实测数值完整。

MinerU 云端返回的是 HTML `<table>`（带 `rowspan` / `colspan`），则转成 Markdown 表格，合并单元格的内容会填进它覆盖的每个位置——对检索和引用来说"内容存在"比"精确还原版式"更重要。

---

## 开发

```powershell
pip install -e ".[dev]"
pytest
```

测试覆盖：Markdown 转换、标题层级、表格与公式抽取、字符偏移精度、引用自检、证据包、增量跳过、中文检索、MCP 工具契约、REST 接口、MinerU 四步流程（用假 HTTP 客户端，不需要 Key）。

CI 在 Ubuntu + Windows、Python 3.10 + 3.12 上跑。

### 真实 PDF 评测

仓库额外维护一份真实论文评测清单，覆盖单栏/双栏、表格、公式、代码和扫描件。PDF 原文只下载到本地缓存，不提交到 Git：

```powershell
python scripts/download_real_fixtures.py
doclens eval tests/real/manifest.json --out data/real-eval.json
```

评测指标包括页数、非空文档、字符区间精确率、片段页码准确率、片段唯一页准确率、片段歧义率、阅读顺序准确率、表格/公式命中率和空页率。扫描件使用 `expected.nonempty=false` 作为负样本，验证无文本层文档不会被误报为成功解析。

其中 `snippet_page_accuracy` 只要求预期页出现在命中页中；`snippet_unique_page_accuracy` 进一步要求片段只对应一个页面，`snippet_ambiguity_rate` 用来暴露重复片段带来的页码歧义。

---

## 已知限制

- 扫描件（无文本层）本地后端解析不出内容，需要 OCR 或走 MinerU 云后端
- 复杂多栏、交错栏或强版式 PDF 仍可能出现阅读顺序错误；当前支持常见双栏的几何分栏
- MinerU 优先使用结构化 `page_idx`，缺失时回退到原 PDF 文本对齐；无法可靠映射的块保留 `page=0`，并在 `meta.page_mapping` 中记录未映射数量
- 块级偏移精确到字符，但没有保留页面内 bbox 坐标
- `verify_citation` 验证的是引用位置，不判断结论是否得到原文支持；答案级可靠性需要单独的标注集和评测
- 源 PDF 不可用或哈希缺失时，页面文本检查会降级为 `warning`；源 PDF 内容与索引哈希不一致时返回 `unverifiable`。表格和公式块跳过整页文本包含检查，因为 Markdown 与 PDF 原始阅读顺序可能不同

---

如果 DocLens 对你有帮助，欢迎点一个 [GitHub Star](https://github.com/ausyeah/doclens)。

## License

MIT
