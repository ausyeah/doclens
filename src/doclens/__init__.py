# -*- coding: utf-8 -*-
"""DocLens —— 面向 Agent 的 PDF 文档精读 MCP 服务。

把 PDF / 论文解析成结构化 Markdown，为 Agent 提供带页码引用的检索与精读能力。
纯 CPU、可离线、增量索引，同时提供 MCP（Streamable HTTP / stdio）与 REST 两种接入方式。
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
