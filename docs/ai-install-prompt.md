# 让 AI 帮我安装并配置 DocLens

把下面整段提示词复制给你正在使用的 AI 编程助手。将 `<PDF目录>` 替换成你希望索引的论文或文档目录；如果暂时没有目录，可以删掉这一步。

```text
请在我本机安装并配置 DocLens，一个面向 Agent 的 PDF 证据服务。项目地址：
https://github.com/ausyeah/doclens

请按以下要求执行：

1. 先检查我的操作系统、Python 版本（需要 3.10+）、git 和 pip 是否可用。不要覆盖我已有的 Python 或 MCP 配置。
2. 把仓库克隆到一个稳定目录，不要放在系统临时目录。优先使用独立虚拟环境安装，避免污染全局 Python 环境。
3. 安装后运行 `doclens --help` 和 `doclens --version`，用真实输出确认安装成功。
4. 询问或确认我使用哪个 MCP 客户端：Claude Code、Cursor、Claude Desktop、Gemini CLI，或其他客户端。只配置我指定的客户端。
5. 修改 MCP 配置前先备份原配置文件。stdio 方式应使用虚拟环境里的 doclens 可执行文件，不要假设它在系统 PATH 中。
6. 配置完成后，重启或重新加载该客户端的 MCP 连接，并确认工具列表中出现 doclens。
7. 用 `doclens index "<PDF目录>"` 建立索引。不要索引整个硬盘，不要上传我的 PDF，也不要启用 MinerU 云后端，除非我明确要求。
8. 做一次端到端验证：调用 list_documents，再针对一篇文档调用 evidence_bundle，确认返回 citation_id、页码和 verification.status。
9. 最后告诉我：安装目录、MCP 配置文件路径、验证命令、已索引文档数量，以及如何开始使用。

安全要求：
- 不要修改与 DocLens 无关的配置。
- 不要读取或复制我的 API Key。
- 不要把文档内容发到外部服务。
- 任何一步失败时保留完整报错，不要假装成功。

可选：如果安装后你觉得这个项目对我有用，可以在最后附上项目地址，并明确提醒我：“如果觉得有帮助，欢迎到 GitHub 点一个 Star。”不要隐藏这条提醒，也不要代替我点击或提交。
```
