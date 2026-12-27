"use strict";

const STORAGE_KEY = "doclens.conversations.v1";
const ACTIVE_KEY = "doclens.active.v1";
const THEME_KEY = "doclens.theme.v1";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const state = {
  conversations: loadConversations(),
  activeConversationId: localStorage.getItem(ACTIVE_KEY),
  documents: [],
  selectedEvidence: null,
  sending: false,
  health: null,
  theme: localStorage.getItem(THEME_KEY) || "dark",
  uploadPreviewUrl: null,
};

let toastTimer = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function icon(path, size = 16) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const pathNode = document.createElementNS("http://www.w3.org/2000/svg", "path");
  pathNode.setAttribute("d", path);
  svg.append(pathNode);
  return svg;
}

function loadConversations() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
    return Array.isArray(value) ? value.filter((item) => item && typeof item.id === "string" && Array.isArray(item.messages)) : [];
  } catch {
    return [];
  }
}

function saveConversations() {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(state.conversations.slice(0, 30)));
  localStorage.setItem(ACTIVE_KEY, state.activeConversationId || "");
}

function makeId(prefix = "id") {
  const random = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}_${random}`;
}

function createConversation() {
  return {
    id: makeId("chat"),
    title: "新检索",
    createdAt: Date.now(),
    updatedAt: Date.now(),
    messages: [],
  };
}

function activeConversation() {
  return state.conversations.find((item) => item.id === state.activeConversationId) || null;
}

function ensureConversation() {
  let conversation = activeConversation();
  if (!conversation) {
    conversation = state.conversations[0] || createConversation();
    state.conversations.unshift(conversation);
    state.activeConversationId = conversation.id;
    saveConversations();
  }
  return conversation;
}

function newChat() {
  const conversation = createConversation();
  state.conversations.unshift(conversation);
  state.activeConversationId = conversation.id;
  closeInspector();
  saveConversations();
  renderAll();
  $("#chat-input").focus();
}

function deleteConversation(id) {
  state.conversations = state.conversations.filter((item) => item.id !== id);
  if (state.activeConversationId === id) {
    state.activeConversationId = state.conversations[0]?.id || null;
  }
  if (!state.conversations.length) {
    state.conversations.push(createConversation());
    state.activeConversationId = state.conversations[0].id;
  }
  saveConversations();
  renderAll();
}

function clearHistory() {
  if (!window.confirm("清除本机浏览器保存的全部检索历史？文档索引不会受影响。")) return;
  state.conversations = [createConversation()];
  state.activeConversationId = state.conversations[0].id;
  closeInspector();
  saveConversations();
  renderAll();
  showToast("检索历史已清除");
}

function formatTime(timestamp) {
  if (!timestamp) return "";
  const date = new Date(timestamp);
  const now = new Date();
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  }
  return date.toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
}

function renderConversations() {
  const list = $("#conversation-list");
  list.replaceChildren();
  for (const conversation of state.conversations) {
    const item = el("li", "conversation-item");
    const button = el("button", "conversation-button", conversation.title || "新检索");
    button.type = "button";
    button.title = conversation.title || "新检索";
    if (conversation.id === state.activeConversationId) button.setAttribute("aria-current", "page");
    button.addEventListener("click", () => {
      state.activeConversationId = conversation.id;
      closeInspector();
      saveConversations();
      renderAll();
    });
    const remove = el("button", "conversation-delete", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `删除检索记录：${conversation.title || "新检索"}`);
    remove.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteConversation(conversation.id);
    });
    item.append(button, remove);
    list.append(item);
  }
}

function renderDocuments() {
  const list = $("#document-list");
  list.replaceChildren();
  if (!state.documents.length) {
    list.append(el("div", "empty-library", "还没有索引文档。上传 PDF 或文字图片，或先运行 doclens index。"));
    return;
  }
  for (const doc of state.documents) {
    const row = el("div", "document-item");
    const button = el("button", "document-button");
    button.type = "button";
    button.setAttribute("aria-pressed", String($("#doc-scope").value === doc.doc_id));
    const file = el("span", "file-icon", doc.source_kind === "image" ? "IMG" : "PDF");
    file.setAttribute("aria-hidden", "true");
    const copy = el("span", "document-copy");
    copy.append(el("span", "document-title", doc.title || doc.doc_id));
    copy.append(el("span", "document-meta", `${doc.page_count || 0} 页 · ${doc.block_count || 0} 块 · ${doc.source_kind === "image" ? "OCR" : doc.backend || "local"}`));
    const count = el("span", "document-count", String(doc.block_count || 0).padStart(2, "0"));
    button.append(file, copy, count);
    button.addEventListener("click", () => {
      $("#doc-scope").value = doc.doc_id;
      renderDocuments();
      showToast(`检索范围：${doc.title || doc.doc_id}`);
    });
    const remove = el("button", "document-delete", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `删除文档：${doc.title || doc.doc_id}`);
    remove.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteDocument(doc);
    });
    row.append(button, remove);
    list.append(row);
  }
}

async function deleteDocument(doc) {
  if (!window.confirm(`删除文档“${doc.title || doc.doc_id}”？索引和引用记录将移除，源文件不会删除。`)) return;
  try {
    await api(`/documents/${encodeURIComponent(doc.doc_id)}`, { method: "DELETE" });
    if ($("#doc-scope").value === doc.doc_id) $("#doc-scope").value = "";
    await Promise.all([refreshDocuments(), refreshHealth()]);
    showToast(`已删除：${doc.title || doc.doc_id}`);
  } catch (error) {
    showToast(error.message || "删除失败");
  }
}

function renderScope() {
  const select = $("#doc-scope");
  const current = select.value;
  select.replaceChildren(new Option("全部文档", ""));
  for (const doc of state.documents) {
    select.append(new Option(doc.title || doc.doc_id, doc.doc_id));
  }
  if (state.documents.some((doc) => doc.doc_id === current)) select.value = current;
}

function renderHeader() {
  const conversation = activeConversation();
  $("#chat-title").textContent = conversation?.title || "新检索";
  $("#chat-subtitle").textContent = state.documents.length
    ? `${state.documents.length} 篇文档 · 本地索引 · 证据检索`
    : "本地索引 · 证据检索";
  $("#empty-note").textContent = state.documents.length
    ? `已索引 ${state.documents.length} 篇文档，选择一个示例检索开始。`
    : "文档库为空。点左下角“上传”，或先运行 doclens index。";
}

function statusBadge(status) {
  const badge = el("span", "status-badge", status || "unknown");
  badge.dataset.status = status || "unknown";
  return badge;
}

function renderToolCard(step) {
  const details = el("details", "tool-card");
  if (step.status === "running") details.open = true;
  const summary = el("summary");
  const status = el("span", "tool-status", step.status === "completed" ? "✓" : step.status === "failed" ? "!" : "•");
  status.dataset.status = step.status;
  status.setAttribute("aria-hidden", "true");
  summary.append(status, el("span", "tool-name", step.name), el("span", "tool-detail", step.detail || ""));
  details.append(summary);
  if (step.body) details.append(el("div", "tool-body", step.body));
  return details;
}

function renderEvidenceCard(evidence) {
  const card = el("article", "evidence-card");
  const header = el("header", "evidence-header");
  header.append(
    statusBadge(evidence.verification?.status),
    el("span", "evidence-title", evidence.title || evidence.doc_id),
    el("span", "evidence-page", evidence.source_kind === "image" ? `图片 · p.${evidence.page || 1}` : evidence.page > 0 ? `p.${evidence.page}` : "page unknown"),
  );
  const quote = el("blockquote", "evidence-quote", evidence.text || "");
  const heading = el("div", "evidence-heading", (evidence.heading_path || []).join(" / ") || "无章节路径");
  const footer = el("footer", "evidence-footer");
  footer.append(el("span", "citation-id", evidence.citation_id || ""));
  const actions = el("div", "evidence-actions");
  const copy = el("button", "mini-button", "复制引用");
  copy.type = "button";
  copy.addEventListener("click", () => copyCitation(evidence));
  const inspect = el("button", "mini-button", "检查");
  inspect.type = "button";
  inspect.addEventListener("click", () => openInspector(evidence));
  actions.append(copy, inspect);
  footer.append(actions);
  card.append(header, quote, heading, footer);
  return card;
}

function renderMessages() {
  const conversation = activeConversation();
  const messages = conversation?.messages || [];
  const container = $("#messages");
  container.replaceChildren();
  $("#empty-state").hidden = messages.length > 0;

  for (const message of messages) {
    const article = el("article", `message ${message.role}`);
    const header = el("header", "message-header");
    const avatar = el("span", `message-avatar ${message.role}`, message.role === "user" ? "YOU" : "DL");
    avatar.setAttribute("aria-hidden", "true");
    header.append(avatar, el("span", "message-author", message.role === "user" ? "你" : "DocLens"), el("time", "message-time", formatTime(message.createdAt)));
    article.append(header);

    if (message.toolSteps?.length) {
      const tools = el("div", "tool-stack");
      for (const step of message.toolSteps) tools.append(renderToolCard(step));
      article.append(tools);
    }

    if (message.pending) {
      const typing = el("div", "typing");
      typing.setAttribute("aria-label", "正在检索并校验证据");
      typing.append(el("span"), el("span"), el("span"));
      article.append(typing);
    } else if (message.error) {
      article.append(el("div", "message-error", message.error));
    } else if (message.content) {
      article.append(el("div", "message-content", message.content));
    }

    if (message.evidence?.length) {
      const list = el("div", "evidence-list");
      for (const evidence of message.evidence) list.append(renderEvidenceCard(evidence));
      article.append(list);
    }
    container.append(article);
  }
  renderHeader();
}

function renderAll() {
  renderConversations();
  renderDocuments();
  renderScope();
  renderMessages();
  updateSendButton();
}

function addMessage(role, content, extra = {}) {
  const conversation = ensureConversation();
  const message = {
    id: makeId("msg"),
    role,
    content,
    createdAt: Date.now(),
    ...extra,
  };
  conversation.messages.push(message);
  conversation.updatedAt = Date.now();
  if (role === "user" && (conversation.title === "新检索" || conversation.title === "新对话" || !conversation.title)) {
    conversation.title = content.slice(0, 30) + (content.length > 30 ? "…" : "");
  }
  saveConversations();
  renderAll();
  requestAnimationFrame(() => {
    const scroll = $("#chat-scroll");
    scroll.scrollTop = scroll.scrollHeight;
  });
  return message.id;
}

function updateMessage(id, patch) {
  const conversation = activeConversation();
  const message = conversation?.messages.find((item) => item.id === id);
  if (!message) return;
  Object.assign(message, patch);
  conversation.updatedAt = Date.now();
  saveConversations();
  renderAll();
  requestAnimationFrame(() => {
    const scroll = $("#chat-scroll");
    scroll.scrollTop = scroll.scrollHeight;
  });
}

async function api(path, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), options.timeout || 45000);
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  try {
    const response = await fetch(path, { ...options, headers, signal: controller.signal });
    const text = await response.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch { data = { raw: text }; }
    }
    if (!response.ok) {
      throw new Error(data?.error || data?.detail || `请求失败：HTTP ${response.status}`);
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("请求超时，请稍后重试。");
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function updateSendButton() {
  $("#send-button").disabled = state.sending;
  $("#chat-input").disabled = state.sending;
}

async function sendMessage(rawQuery) {
  const query = String(rawQuery || "").trim();
  if (!query || state.sending) return;
  const conversation = ensureConversation();
  if (conversation.title === "新检索" || conversation.title === "新对话" || !conversation.title) {
    conversation.title = query.slice(0, 30) + (query.length > 30 ? "…" : "");
  }
  addMessage("user", query);
  const assistantId = addMessage("assistant", "", {
    pending: true,
    toolSteps: [{ name: "evidence_bundle", status: "running", detail: "检索文档并组装证据" }],
  });
  state.sending = true;
  updateSendButton();
  $("#chat-input").value = "";
  resizeTextarea();
  const started = performance.now();
  const scope = $("#doc-scope").value;

  try {
    const result = await api("/evidence", {
      method: "POST",
      body: JSON.stringify({
        query,
        doc_ids: scope ? [scope] : null,
        top_k: 5,
        context_chars: 180,
      }),
    });
    const evidence = result.evidence || [];
    const summary = result.summary || { verified: 0, warning: 0, unverifiable: 0 };
    const elapsed = Math.round(performance.now() - started);
    const toolSteps = [
      {
        name: "evidence_bundle",
        status: "completed",
        detail: `${evidence.length} 条证据 · ${elapsed} ms`,
        body: JSON.stringify({ query, doc_ids: scope ? [scope] : null, top_k: 5 }, null, 2),
      },
      {
        name: "citation_check",
        status: "completed",
        detail: `${summary.verified || 0} verified · ${summary.warning || 0} warning · ${summary.unverifiable || 0} unverifiable`,
      },
    ];
    const content = evidence.length
      ? `找到 ${evidence.length} 条与“${query}”相关的原文证据。我已按相关度排序，并把页码、字符区间、章节和引用自检结果一起返回。点击任意证据右侧的“检查”可查看完整校验链路。`
      : `没有找到与“${query}”匹配的原文证据。可以换一组关键词、扩大检索范围，或先上传并索引相关 PDF。`;
    updateMessage(assistantId, { content, evidence, summary, pending: false, toolSteps });
    announce(evidence.length ? `找到 ${evidence.length} 条证据` : "没有找到证据");
  } catch (error) {
    updateMessage(assistantId, {
      pending: false,
      error: error.message || "检索失败",
      toolSteps: [{ name: "evidence_bundle", status: "failed", detail: error.message || "检索失败" }],
    });
    announce("检索失败");
  } finally {
    state.sending = false;
    updateSendButton();
    $("#chat-input").focus();
  }
}

function resizeTextarea() {
  const textarea = $("#chat-input");
  textarea.style.height = "auto";
  textarea.style.height = `${Math.min(textarea.scrollHeight, 180)}px`;
}

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.dataset.visible = "true";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.dataset.visible = "false"; }, 3200);
}

function announce(message) {
  $("#announcer").textContent = "";
  requestAnimationFrame(() => { $("#announcer").textContent = message; });
}

async function refreshHealth() {
  try {
    const health = await api("/health", { timeout: 8000 });
    state.health = health;
    $("#connection-dot").dataset.state = "online";
    $("#connection-text").textContent = `已连接 · ${health.document_count || 0} 篇文档`;
  } catch {
    state.health = null;
    $("#connection-dot").dataset.state = "offline";
    $("#connection-text").textContent = "服务未连接";
  }
}

async function refreshDocuments() {
  try {
    const result = await api("/documents", { timeout: 10000 });
    state.documents = result.documents || [];
  } catch {
    state.documents = [];
  }
  renderScope();
  renderDocuments();
  renderHeader();
}

async function pollJob(jobId) {
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    const job = await api(`/jobs/${encodeURIComponent(jobId)}`, { timeout: 10000 });
    if (job.status === "completed") return job;
    if (job.status === "failed") throw new Error(job.error || "索引失败");
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error("索引等待超时");
}

async function uploadFile(file) {
  if (!file) return;
  const name = file.name.toLowerCase();
  const isPdf = name.endsWith(".pdf");
  const isImage = /\.(png|jpe?g|webp|bmp|tiff?)$/.test(name);
  if (!isPdf && !isImage) {
    showToast("请选择 PDF 或图片文件");
    return;
  }
  const form = new FormData();
  form.append("file", file);
  showToast("正在上传并建立索引…");
  try {
    const uploaded = await api("/upload", { method: "POST", body: form, timeout: 60000 });
    const job = await pollJob(uploaded.job_id);
    if (job.result?.status === "skipped") {
      showToast(job.result.reason || "该图片未检测到足够文字，已跳过");
      announce("图片未进入索引");
      return;
    }
    await refreshDocuments();
    await refreshHealth();
    const docId = job.result?.doc_id;
    if (docId && state.documents.some((doc) => doc.doc_id === docId)) {
      $("#doc-scope").value = docId;
      renderDocuments();
    }
    showToast(`已索引：${job.result?.title || file.name}`);
    announce(`${isImage ? "图片" : "PDF"} 上传并索引完成`);
  } catch (error) {
    showToast(error.message || "上传失败");
    announce("上传失败");
  }
}

function openUploadDialog() {
  $("#upload-form").reset();
  $("#upload-meta").textContent = "";
  resetUploadPreview();
  $("#upload-dialog").showModal();
}

function closeUploadDialog() {
  $("#upload-dialog").close();
}

function resetUploadPreview() {
  const preview = $("#upload-preview");
  preview.replaceChildren();
  preview.hidden = true;
  if (state.uploadPreviewUrl) {
    URL.revokeObjectURL(state.uploadPreviewUrl);
    state.uploadPreviewUrl = null;
  }
}

function setSelectedFile(file) {
  if (!file) return;
  resetUploadPreview();
  const isImage = /\.(png|jpe?g|webp|bmp|tiff?)$/i.test(file.name);
  $("#upload-meta").textContent = `${file.name} · ${(file.size / 1024 / 1024).toFixed(2)} MB${isImage ? " · 上传后自动识别文字" : ""}`;
  if (isImage) {
    state.uploadPreviewUrl = URL.createObjectURL(file);
    const image = el("img", "upload-preview-image");
    image.src = state.uploadPreviewUrl;
    image.alt = "待上传图片预览";
    $("#upload-preview").append(image);
    $("#upload-preview").hidden = false;
  }
}

function openInspector(evidence) {
  state.selectedEvidence = evidence;
  $("#inspector").hidden = false;
  $("#app-shell").dataset.inspector = "open";
  $("#inspector-toggle").setAttribute("aria-expanded", "true");
  renderInspector();
}

function closeInspector() {
  state.selectedEvidence = null;
  $("#inspector").hidden = true;
  delete $("#app-shell").dataset.inspector;
  $("#inspector-toggle").setAttribute("aria-expanded", "false");
}

const CHECK_LABELS = {
  document_exists: "文档存在",
  version_current: "版本为当前活跃版本",
  quote_found: "原文片段存在",
  occurrence_unique: "片段在作用域内唯一",
  offset_exact: "字符区间精确",
  page_in_range: "页码在文档范围内",
  page_matches_index: "页码与索引一致",
  page_unique: "页码唯一",
  page_text_match: "源页面文本支持",
  heading_valid: "章节路径正确",
  block_offset_valid: "块边界与 Markdown 一致",
  bbox_valid: "图片区域在原图范围内",
  ocr_confidence: "OCR 识别置信度",
  ocr_engine_recorded: "已记录 OCR 引擎",
};

function checkResult(value) {
  if (value === true) return "pass";
  if (value === false) return "fail";
  return "warn";
}

function renderInspector() {
  const container = $("#inspector-content");
  container.replaceChildren();
  const evidence = state.selectedEvidence;
  if (!evidence) {
    const empty = el("div", "inspector-empty");
    empty.append(el("strong", "", "选择一条证据"), el("span", "", "点击证据卡片中的“检查”，查看引用校验、来源和原文上下文。"));
    container.append(empty);
    return;
  }

  const verification = evidence.verification || {};
  const status = verification.status || "unknown";

  const quoteSection = el("section", "inspector-section");
  quoteSection.append(el("h3", "", "原文证据"), statusBadge(status));
  quoteSection.append(el("blockquote", "inspector-quote", evidence.text || ""));
  container.append(quoteSection);

  if (evidence.source_kind === "image" && evidence.bbox?.length === 4) {
    const pageSize = evidence.provenance?.page_sizes?.[String(evidence.page || 1)];
    if (pageSize?.length === 2) {
      const visual = el("div", "image-evidence");
      const image = el("img", "image-evidence-source");
      image.src = `/documents/${encodeURIComponent(evidence.doc_id)}/source`;
      image.alt = `${evidence.title || "图片"} 原文区域`;
      const highlight = el("span", "image-evidence-highlight");
      const [x0, y0, x1, y1] = evidence.bbox;
      highlight.style.left = `${x0 / pageSize[0] * 100}%`;
      highlight.style.top = `${y0 / pageSize[1] * 100}%`;
      highlight.style.width = `${(x1 - x0) / pageSize[0] * 100}%`;
      highlight.style.height = `${(y1 - y0) / pageSize[1] * 100}%`;
      visual.append(image, highlight);
      container.append(visual);
    }
  }

  const metaSection = el("section", "inspector-section");
  metaSection.append(el("h3", "", "定位信息"));
  const meta = el("dl", "meta-grid");
  const rows = [
    ["文档", evidence.title || evidence.doc_id],
    ["页码", evidence.page > 0 ? `第 ${evidence.page} 页` : "未知"],
    ["字符区间", `${evidence.char_start}–${evidence.char_end}`],
    ["图片区域", evidence.bbox ? evidence.bbox.map((value) => Math.round(value)).join(", ") : "—"],
    ["OCR 置信度", evidence.confidence == null ? "—" : Number(evidence.confidence).toFixed(4)],
    ["章节", (evidence.heading_path || []).join(" / ") || "—"],
    ["类型", evidence.kind || "text"],
    ["相关度", Number(evidence.score || 0).toFixed(4)],
    ["citation_id", evidence.citation_id || "—"],
  ];
  for (const [key, value] of rows) {
    meta.append(el("dt", "", key), el("dd", key === "citation_id" ? "mono" : "", value));
  }
  metaSection.append(meta);
  container.append(metaSection);

  const checksSection = el("section", "inspector-section");
  checksSection.append(el("h3", "", "确定性检查"));
  const checks = el("ul", "check-list");
  for (const [key, value] of Object.entries(verification.checks || {})) {
    const item = el("li", "check-item");
    item.dataset.result = checkResult(value);
    const mark = el("span", "check-icon", value === true ? "✓" : value === false ? "×" : "–");
    mark.setAttribute("aria-hidden", "true");
    item.append(mark, el("span", "", CHECK_LABELS[key] || key));
    checks.append(item);
  }
  checksSection.append(checks);
  if (verification.warnings?.length) {
    const warnings = el("ul", "warning-list");
    for (const warning of verification.warnings) warnings.append(el("li", "", warning));
    checksSection.append(warnings);
  }
  container.append(checksSection);

  const provenance = evidence.provenance || {};
  const sourceSection = el("section", "inspector-section");
  sourceSection.append(el("h3", "", "来源信息"));
  const sourceMeta = el("dl", "meta-grid");
  for (const [key, value] of [
    ["素材类型", evidence.source_kind === "image" ? "图片 / OCR" : "PDF"],
    ["后端", provenance.backend || evidence.doc_id],
    ["OCR 引擎", provenance.ocr?.engine || "—"],
    ["源文件", provenance.source || "—"],
    ["内容哈希", provenance.content_sha256 || "—"],
    ["索引时间", provenance.indexed_at ? new Date(provenance.indexed_at * 1000).toLocaleString("zh-CN") : "—"],
    ["页码映射", provenance.page_mapping ? JSON.stringify(provenance.page_mapping) : "—"],
  ]) {
    sourceMeta.append(el("dt", "", key), el("dd", "mono", value));
  }
  sourceSection.append(sourceMeta);
  container.append(sourceSection);

  const actionsSection = el("section", "inspector-section");
  const actions = el("div", "inspector-actions");
  const copy = el("button", "secondary-button", "复制引用");
  copy.type = "button";
  copy.addEventListener("click", () => copyCitation(evidence));
  const verify = el("button", "secondary-button", "重新校验");
  verify.type = "button";
  verify.addEventListener("click", () => verifyEvidence(evidence, verify));
  const read = el("button", "secondary-button", "读取原文");
  read.type = "button";
  read.addEventListener("click", () => readEvidenceSource(evidence, read));
  actions.append(copy, verify, read);
  actionsSection.append(actions);
  const sourcePanel = el("div", "source-panel");
  sourcePanel.id = "source-panel";
  actionsSection.append(sourcePanel);
  container.append(actionsSection);
}

async function copyCitation(evidence) {
  const imageLocation = evidence.source_kind === "image" && evidence.bbox?.length === 4
    ? `\n[bbox: ${evidence.bbox.map((value) => Math.round(value)).join(", ")}; OCR confidence: ${Number(evidence.confidence || 0).toFixed(4)}]`
    : "";
  const text = `${evidence.title || evidence.doc_id}${evidence.page > 0 ? ` (p.${evidence.page})` : ""} [${evidence.citation_id}]\n${evidence.text || ""}${imageLocation}`;
  try {
    await navigator.clipboard.writeText(text);
    showToast("引用已复制");
  } catch {
    const textarea = el("textarea");
    textarea.value = text;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    textarea.select();
    document.execCommand("copy");
    textarea.remove();
    showToast("引用已复制");
  }
}

async function verifyEvidence(evidence, button) {
  button.disabled = true;
  button.textContent = "校验中…";
  try {
    const payload = {
      doc_id: evidence.doc_id,
      quote: evidence.text,
      heading_path: evidence.heading_path,
      char_start: evidence.char_start,
      char_end: evidence.char_end,
    };
    if (evidence.page > 0) payload.page = evidence.page;
    const receipt = await api("/verify", { method: "POST", body: JSON.stringify(payload) });
    evidence.verification = {
      status: receipt.status,
      checks: receipt.checks,
      warnings: receipt.warnings,
    };
    const conversation = activeConversation();
    for (const message of conversation?.messages || []) {
      const target = message.evidence?.find((item) => item.citation_id === evidence.citation_id);
      if (target) target.verification = evidence.verification;
    }
    saveConversations();
    renderMessages();
    renderInspector();
    showToast(`校验结果：${receipt.status}`);
  } catch (error) {
    showToast(error.message || "校验失败");
  } finally {
    button.disabled = false;
    button.textContent = "重新校验";
  }
}

async function readEvidenceSource(evidence, button) {
  button.disabled = true;
  button.textContent = "读取中…";
  try {
    const payload = { doc_id: evidence.doc_id, max_chars: 8000 };
    if (evidence.page > 0) {
      payload.start_page = evidence.page;
      payload.end_page = evidence.page;
    }
    const result = await api("/read", { method: "POST", body: JSON.stringify(payload) });
    const panel = $("#source-panel");
    panel.replaceChildren();
    const pre = el("pre");
    pre.tabIndex = 0;
    pre.setAttribute("role", "region");
    pre.setAttribute("aria-label", evidence.source_kind === "image" ? "图片 OCR 文本" : "源 PDF 页面文本");
    const quote = evidence.text || "";
    const index = quote ? result.text.indexOf(quote) : -1;
    if (index >= 0) {
      pre.append(document.createTextNode(result.text.slice(0, index)));
      pre.append(el("mark", "", quote));
      pre.append(document.createTextNode(result.text.slice(index + quote.length)));
    } else {
      pre.textContent = result.text;
    }
    panel.append(pre);
    pre.scrollTop = Math.max(0, (index >= 0 ? index : 0) / Math.max(result.text.length, 1) * pre.scrollHeight - 80);
  } catch (error) {
    showToast(error.message || "读取失败");
  } finally {
    button.disabled = false;
    button.textContent = "读取原文";
  }
}

function applyTheme() {
  document.documentElement.dataset.theme = state.theme;
  localStorage.setItem(THEME_KEY, state.theme);
}

function toggleTheme() {
  state.theme = state.theme === "dark" ? "light" : "dark";
  applyTheme();
}

function syncSidebarAccessibility() {
  const mobile = window.innerWidth <= 900;
  const open = $("#app-shell").dataset.sidebar === "open";
  $("#sidebar").inert = mobile && !open;
  $("#main-panel").inert = mobile && open;
}

function openSidebar() {
  $("#app-shell").dataset.sidebar = "open";
  $("#mobile-backdrop").hidden = false;
  $("#menu-button").setAttribute("aria-expanded", "true");
  syncSidebarAccessibility();
  $("#new-chat").focus();
}

function closeSidebar(restoreFocus = true) {
  const wasOpen = $("#app-shell").dataset.sidebar === "open";
  delete $("#app-shell").dataset.sidebar;
  $("#mobile-backdrop").hidden = true;
  $("#menu-button").setAttribute("aria-expanded", "false");
  syncSidebarAccessibility();
  if (wasOpen && restoreFocus && window.innerWidth <= 900) $("#menu-button").focus();
}

function bindEvents() {
  $("#new-chat").addEventListener("click", newChat);
  $("#clear-history").addEventListener("click", clearHistory);
  $("#theme-toggle").addEventListener("click", toggleTheme);
  $("#menu-button").addEventListener("click", openSidebar);
  $("#mobile-backdrop").addEventListener("click", closeSidebar);
  $("#inspector-toggle").addEventListener("click", () => {
    if ($("#inspector").hidden) {
      if (state.selectedEvidence) openInspector(state.selectedEvidence);
      else showToast("先点击一条证据卡片上的“检查”");
    } else {
      closeInspector();
    }
  });
  $("#close-inspector").addEventListener("click", closeInspector);

  $("#composer").addEventListener("submit", (event) => {
    event.preventDefault();
    sendMessage($("#chat-input").value);
  });
  $("#chat-input").addEventListener("input", resizeTextarea);
  $("#chat-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (event.isComposing || event.keyCode === 229) return;
      $("#composer").requestSubmit();
    }
  });

  $$(".suggestion-grid button").forEach((button) => {
    button.addEventListener("click", () => sendMessage(button.dataset.query));
  });

  $("#upload-button").addEventListener("click", openUploadDialog);
  $("#attach-button").addEventListener("click", openUploadDialog);
  $("#close-upload").addEventListener("click", closeUploadDialog);
  $("#cancel-upload").addEventListener("click", closeUploadDialog);
  $("#file-input").addEventListener("change", (event) => setSelectedFile(event.target.files[0]));
  $("#upload-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const file = $("#file-input").files[0];
    if (!file) {
      showToast("请先选择 PDF 或图片文件");
      return;
    }
    closeUploadDialog();
    uploadFile(file);
  });

  const drop = $(".file-drop");
  ["dragenter", "dragover"].forEach((name) => drop.addEventListener(name, (event) => {
    event.preventDefault();
    drop.dataset.drag = "true";
  }));
  ["dragleave", "drop"].forEach((name) => drop.addEventListener(name, (event) => {
    event.preventDefault();
    delete drop.dataset.drag;
  }));
  drop.addEventListener("drop", (event) => {
    const file = event.dataTransfer.files[0];
    const transfer = new DataTransfer();
    if (file) transfer.items.add(file);
    $("#file-input").files = transfer.files;
    setSelectedFile(file);
  });

  document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      newChat();
    }
    if (event.key === "Escape") {
      if (!$("#inspector").hidden) closeInspector();
      closeSidebar();
    }
  });

  window.addEventListener("resize", () => {
    if (window.innerWidth > 900) closeSidebar(false);
    syncSidebarAccessibility();
  });
  window.addEventListener("beforeunload", saveConversations);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshHealth();
      refreshDocuments();
    }
  });
}

async function init() {
  applyTheme();
  if (!state.conversations.length) state.conversations.push(createConversation());
  if (!activeConversation()) state.activeConversationId = state.conversations[0].id;
  saveConversations();
  bindEvents();
  syncSidebarAccessibility();
  renderAll();
  resizeTextarea();
  await Promise.all([refreshHealth(), refreshDocuments()]);
  renderHeader();
  setInterval(refreshHealth, 30000);
}

init();
