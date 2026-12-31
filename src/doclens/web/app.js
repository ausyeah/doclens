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
  documentStatus: "idle",
  documentError: null,
  selectedEvidence: null,
  sending: false,
  searchSequence: 0,
  documentSequence: 0,
  healthSequence: 0,
  resizeSequence: 0,
  emptyEntrancePlayed: false,
  inspectorGeneration: 0,
  inspectorError: "",
  inspectorOpener: null,
  inspectorEvidenceId: "",
  sidebarOpener: null,
  inspectorOverlaySeen: false,
  viewportWidth: 0,
  uploadPhase: "idle",
  uploadError: "",
  health: null,
  theme: localStorage.getItem(THEME_KEY) || "dark",
  uploadPreviewUrl: null,
  metricValues: { documents: 0, evidence: 0, verified: 0 },
  dragConversationId: null,
};

let toastTimer = null;
let toastMessage = "";
let motionMedia = null;
let forcedColorsMedia = null;
let motionReducedState = false;
let forcedColorsState = false;
const motionAnimations = new Map();
const messageSnapshots = new WeakMap();
const toolSnapshots = new WeakMap();
const evidenceSnapshots = new WeakMap();
let scopeSnapshot = "";
const metricAnimations = new Map();
const copyFeedbackTimers = new Map();
let uploadOrbAnimation = null;
let entranceTimer = null;
let pointerFrame = false;
let pointerTarget = null;
let pointerIdleTimer = null;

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
    return normalizeConversations(Array.isArray(value) ? value : []);
  } catch {
    return [];
  }
}

function normalizeConversations(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((item) => item && typeof item === "object" && Array.isArray(item.messages)).map((conversation) => ({
    ...conversation,
    id: typeof conversation.id === "string" && conversation.id ? conversation.id : makeId("chat"),
    messages: conversation.messages.filter((message) => message && typeof message === "object").map((message) => ({
      ...message,
      id: typeof message.id === "string" && message.id ? message.id : makeId("msg"),
      ...(Array.isArray(message.toolSteps) ? {
        toolSteps: message.toolSteps.filter((step) => step && typeof step === "object").map((step) => ({
          ...step,
          id: typeof step.id === "string" && step.id ? step.id : makeId("step"),
        })),
      } : {}),
      ...(Array.isArray(message.evidence) ? {
        evidence: normalizeEvidenceList(message.evidence),
      } : {}),
    })),
  }));
}

function normalizeEvidenceList(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((evidence) => evidence && typeof evidence === "object").map((evidence) => ({
    ...evidence,
    id: typeof evidence.id === "string" && evidence.id ? evidence.id : makeId("evidence"),
  }));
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
  state.searchSequence += 1;
  state.sending = false;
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
  state.searchSequence += 1;
  state.sending = false;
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
  const existing = new Map([...list.children].map((item) => [item.dataset.conversationId, item]));
  const seen = new Set();
  for (const [index, conversation] of state.conversations.entries()) {
    seen.add(conversation.id);
    let item = existing.get(conversation.id);
    if (!item) {
      item = el("li", "conversation-item");
      item.dataset.conversationId = conversation.id;
      const button = el("button", "conversation-button");
      button.type = "button";
      button.setAttribute("aria-keyshortcuts", "Alt+ArrowUp Alt+ArrowDown");
      button.addEventListener("click", () => {
        state.activeConversationId = conversation.id;
        state.searchSequence += 1;
        state.sending = false;
        closeInspector();
        saveConversations();
        renderAll();
      });
      button.addEventListener("keydown", (event) => {
        if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
        event.preventDefault();
        const moved = moveConversation(conversation.id, event.key === "ArrowUp" ? -1 : 1);
        if (moved) {
          const movedItem = $$(".conversation-item").find((node) => node.dataset.conversationId === conversation.id);
          movedItem?.querySelector(".conversation-button")?.focus();
        }
      });
      const remove = el("button", "conversation-delete", "×");
      remove.type = "button";
      remove.addEventListener("click", (event) => {
        event.stopPropagation();
        deleteConversation(conversation.id);
      });
      const grip = el("span", "conversation-grip");
      grip.setAttribute("aria-hidden", "true");
      item.draggable = true;
      item.addEventListener("dragstart", (event) => {
        state.dragConversationId = conversation.id;
        item.dataset.dragging = "true";
        if (event.dataTransfer) {
          event.dataTransfer.effectAllowed = "move";
          event.dataTransfer.setData("text/plain", conversation.id);
        }
      });
      item.addEventListener("dragend", () => {
        state.dragConversationId = null;
        delete item.dataset.dragging;
        for (const node of $$(".conversation-item")) delete node.dataset.drop;
      });
      item.addEventListener("dragover", (event) => {
        if (!state.dragConversationId || state.dragConversationId === conversation.id) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        item.dataset.drop = "true";
      });
      item.addEventListener("dragleave", () => delete item.dataset.drop);
      item.addEventListener("drop", (event) => {
        event.preventDefault();
        delete item.dataset.drop;
        const sourceId = event.dataTransfer?.getData("text/plain") || state.dragConversationId;
        if (!sourceId) return;
        const rect = typeof item.getBoundingClientRect === "function" ? item.getBoundingClientRect() : null;
        const after = rect ? event.clientY > rect.top + rect.height / 2 : false;
        reorderConversation(sourceId, conversation.id, after ? "after" : "before");
        state.dragConversationId = null;
      });
      item.append(grip, button, remove);
    }
    const button = item.querySelector(".conversation-button");
    const remove = item.querySelector(".conversation-delete");
    setText(button, conversation.title || "新检索");
    button.title = conversation.title || "新检索";
    if (conversation.id === state.activeConversationId) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
    remove.setAttribute("aria-label", `删除检索记录：${conversation.title || "新检索"}`);
    if (list.children[index] !== item) list.insertBefore(item, list.children[index] || null);
    /* Measured after the row is in the document: a detached node reports zero
       widths, so the fade would be missing on the first paint. */
    syncTruncation(button);
  }
  for (const [id, item] of existing) if (!seen.has(id)) item.remove();
}

function setText(node, text) {
  if (node && node.textContent !== String(text)) node.textContent = String(text);
}

/* Long titles are cut by the layout, not by a stored ellipsis character: the
   flag lets the stylesheet fade the last glyphs out instead of showing a
   bare "…". */
function syncTruncation(node) {
  if (!node || typeof node.scrollWidth !== "number" || typeof node.clientWidth !== "number") return;
  if (node.scrollWidth > node.clientWidth + 1) node.dataset.truncated = "true";
  else delete node.dataset.truncated;
}

/* The fade depends on a measured width, so it has to follow the rail: the
   observer re-measures the rows whenever the rail is resized or the drawer
   is toggled, which keeps the first paint and a later resize identical. */
function observeTruncation(root) {
  if (!root || typeof ResizeObserver !== "function") return;
  const observer = new ResizeObserver(() => {
    for (const node of $$(".conversation-button", root)) syncTruncation(node);
  });
  observer.observe(root);
}

function formatMetricValue(value) {
  return Math.max(0, Math.round(Number(value) || 0)).toLocaleString("zh-CN");
}

function setMetricValue(key, nextValue) {
  const targets = $$(`[data-metric="${key}"]`);
  const safeValue = Math.max(0, Math.round(Number(nextValue) || 0));
  const previous = Number(state.metricValues[key] ?? 0);
  state.metricValues[key] = safeValue;
  if (!targets.length) return;
  for (const node of targets) {
    node.dataset.value = String(safeValue);
    metricAnimations.get(node)?.cancel?.();
    metricAnimations.delete(node);
    if (previous === safeValue || motionSuppressed()) {
      setText(node, formatMetricValue(safeValue));
      continue;
    }
    const started = performance.now();
    const duration = 420;
    const tick = (timestamp) => {
      if (!node.isConnected) return;
      const now = typeof timestamp === "number" ? timestamp : performance.now();
      const progress = Math.min(1, Math.max(0, (now - started) / duration));
      const eased = 1 - (1 - progress) ** 3;
      node.textContent = formatMetricValue(previous + (safeValue - previous) * eased);
      if (progress < 1) {
        const handle = requestAnimationFrame(tick);
        metricAnimations.set(node, { cancel: () => cancelAnimationFrame(handle) });
      } else {
        node.textContent = formatMetricValue(safeValue);
        metricAnimations.delete(node);
      }
    };
    tick(started);
  }
}

function renderMetrics() {
  const conversation = activeConversation();
  const evidence = (conversation?.messages || []).flatMap((message) => message.evidence || []);
  const verified = evidence.filter((item) => item.verification?.status === "verified").length;
  setMetricValue("documents", state.documents.length);
  setMetricValue("evidence", evidence.length);
  setMetricValue("verified", verified);
  const summary = $("#metric-summary");
  if (summary) setText(summary, `${state.documents.length} 篇文档，${evidence.length} 条证据，${verified} 条已验证`);
}

function prepareHeroTitle() {
  const title = $("#empty-title");
  if (!title || title.dataset.prepared === "true") return;
  title.setAttribute("aria-label", title.textContent.replace(/\s+/g, " ").trim());
  title.dataset.prepared = "true";
}

/* Pointer halo: a single local glow follows the cursor. The position is written
   to CSS variables inside one rAF-throttled callback, so a still page costs no
   frames and reduced-motion / forced-colors switch the layer off entirely. */
function stopPointerHalo() {
  const halo = $("#pointer-halo");
  if (halo) delete halo.dataset.active;
  pointerTarget = null;
  if (pointerIdleTimer) {
    clearTimeout(pointerIdleTimer);
    pointerIdleTimer = null;
  }
}

function applyPointerHalo() {
  pointerFrame = false;
  const halo = $("#pointer-halo");
  const target = pointerTarget;
  pointerTarget = null;
  if (!halo || !target || motionSuppressed()) return;
  halo.style.setProperty("--pointer-x", `${target.x}px`);
  halo.style.setProperty("--pointer-y", `${target.y}px`);
  halo.dataset.active = "true";
  if (pointerIdleTimer) clearTimeout(pointerIdleTimer);
  pointerIdleTimer = setTimeout(() => {
    pointerIdleTimer = null;
    if (halo.isConnected) delete halo.dataset.active;
  }, 1600);
}

function trackPointer(event) {
  if (motionSuppressed()) return;
  pointerTarget = { x: event.clientX, y: event.clientY };
  if (pointerFrame) return;
  pointerFrame = true;
  requestAnimationFrame(applyPointerHalo);
}

function setCopyFeedback(evidenceKey, stateName) {
  if (!evidenceKey) return;
  const buttons = $$(".copy-button, [data-action='copy']").filter((button) => button.dataset.copyId === evidenceKey);
  for (const button of buttons) {
    const label = button.querySelector(".copy-label");
    button.dataset.state = stateName;
    const text = stateName === "success" ? "已复制" : stateName === "error" ? "复制失败" : stateName === "pending" ? "复制中…" : "复制引用";
    if (label) setText(label, text);
    else setText(button, text);
  }
  clearTimeout(copyFeedbackTimers.get(evidenceKey));
  if (stateName === "success" || stateName === "error") {
    copyFeedbackTimers.set(evidenceKey, setTimeout(() => {
      for (const button of $$(".copy-button, [data-action='copy']").filter((item) => item.dataset.copyId === evidenceKey)) {
        button.dataset.state = "idle";
        const label = button.querySelector(".copy-label");
        if (label) setText(label, "复制引用");
        else setText(button, "复制引用");
      }
      copyFeedbackTimers.delete(evidenceKey);
    }, 1600));
  }
}

function moveConversation(id, offset) {
  const index = state.conversations.findIndex((item) => item.id === id);
  const target = index + Number(offset);
  if (index < 0 || !Number.isFinite(target) || target < 0 || target >= state.conversations.length || target === index) return false;
  const [item] = state.conversations.splice(index, 1);
  state.conversations.splice(target, 0, item);
  saveConversations();
  renderConversations();
  return true;
}

function reorderConversation(sourceId, targetId, position = "before") {
  if (!sourceId || !targetId || sourceId === targetId) return false;
  const sourceIndex = state.conversations.findIndex((item) => item.id === sourceId);
  let targetIndex = state.conversations.findIndex((item) => item.id === targetId);
  if (sourceIndex < 0 || targetIndex < 0) return false;
  const [item] = state.conversations.splice(sourceIndex, 1);
  if (sourceIndex < targetIndex) targetIndex -= 1;
  const insertIndex = position === "after" ? targetIndex + 1 : targetIndex;
  state.conversations.splice(Math.max(0, insertIndex), 0, item);
  saveConversations();
  renderConversations();
  return true;
}

function updateUploadSteps(phase) {
  const order = ["uploading", "indexing", "verifying"];
  const current = order.indexOf(phase);
  $$(".upload-step").forEach((step, index) => {
    if (phase === "success") step.dataset.state = "done";
    else if (current >= 0 && index < current) step.dataset.state = "done";
    else if (current >= 0 && index === current) step.dataset.state = "active";
    else step.dataset.state = "";
  });
}

function syncUploadOrb(phase) {
  const orb = $("#upload-orb");
  if (!orb) return;
  const busy = ["uploading", "indexing", "verifying"].includes(phase);
  orb.dataset.spinning = String(busy);
  if (uploadOrbAnimation) {
    uploadOrbAnimation.cancel?.();
    uploadOrbAnimation = null;
  }
  if (busy && !motionSuppressed() && typeof orb.animate === "function") {
    uploadOrbAnimation = orb.animate([
      { transform: "rotate(0deg)" },
      { transform: "rotate(360deg)" },
    ], { duration: 1400, iterations: Infinity, easing: "linear" });
  }
}

function documentLibraryView(snapshot) {
  const documents = snapshot.documents || [];
  const status = snapshot.documentStatus ?? snapshot.status ?? "idle";
  if (status === "loading") {
    return {
      status: "loading",
      message: documents.length ? "正在刷新文档库…" : "正在读取文档库…",
      showRetry: false,
    };
  }
  if (status === "error") {
    return documents.length
      ? { status: "stale", message: "无法刷新文档库，显示上次数据。", showRetry: true }
      : { status: "unavailable", message: "无法读取文档库。请检查服务后重试。", showRetry: true };
  }
  if (status === "idle") return { status: "idle", message: "尚未读取文档库。", showRetry: false };
  if (!documents.length) {
    return { status: "empty", message: "还没有索引文档。上传 PDF 或文字图片，或先运行 doclens index。", showRetry: false };
  }
  return { status: "ready", message: "", showRetry: false };
}

function reduceDocumentRefresh(current, action) {
  if (!action || typeof action !== "object") return current;
  const documents = current.documents || [];
  if (action.type === "loading") {
    return { ...current, documentStatus: "loading", documentError: null };
  }
  if (action.type === "success") {
    return {
      ...current,
      documents: Array.isArray(action.documents) ? action.documents : [],
      documentStatus: "ready",
      documentError: null,
    };
  }
  if (action.type === "error") {
    return {
      ...current,
      documentStatus: "error",
      documentError: documents.length
        ? { message: "无法刷新文档库，显示上次数据。", cause: action.error }
        : action.error || { status: 503 },
    };
  }
  return current;
}

function reconcileChildren(container, orderedNodes) {
  orderedNodes = [...new Set(orderedNodes)];
  for (const child of [...container.children]) {
    if (!orderedNodes.includes(child)) child.remove();
  }
  for (let index = 0; index < orderedNodes.length; index += 1) {
    const node = orderedNodes[index];
    if (container.children[index] === node) continue;
    const reference = container.children[index] || null;
    if (node.parentElement === container && typeof container.moveBefore === "function") {
      try {
        container.moveBefore(node, reference);
        continue;
      } catch {}
    }
    container.insertBefore(node, reference);
  }
}

function renderDocuments() {
  const list = $("#document-list");
  const view = documentLibraryView(state);
  list.setAttribute("aria-busy", String(view.status === "loading"));
  const existing = new Map([...list.children].filter((item) => item.dataset.documentId).map((item) => [item.dataset.documentId, item]));
  const seen = new Set();
  const orderedRows = [];
  for (const doc of state.documents) {
    seen.add(doc.doc_id);
    let row = existing.get(doc.doc_id);
    if (!row) {
      row = el("div", "document-item");
      row.dataset.documentId = doc.doc_id;
      const button = el("button", "document-button");
      button.type = "button";
      button.addEventListener("click", () => {
        $("#doc-scope").value = doc.doc_id;
        renderDocuments();
        showToast(`检索范围：${doc.title || doc.doc_id}`);
      });
      const file = el("span", "file-icon");
      file.setAttribute("aria-hidden", "true");
      const copy = el("span", "document-copy");
      copy.append(el("span", "document-title"), el("span", "document-meta"));
      const count = el("span", "document-count");
      button.append(file, copy, count);
      const remove = el("button", "document-delete", "×");
      remove.type = "button";
      remove.addEventListener("click", (event) => {
        event.stopPropagation();
        deleteDocument(doc);
      });
      row.append(button, remove);
    }
    const button = row.querySelector(".document-button");
    button.setAttribute("aria-pressed", String($("#doc-scope").value === doc.doc_id));
    setText(row.querySelector(".file-icon"), doc.source_kind === "image" ? "IMG" : "PDF");
    setText(row.querySelector(".document-title"), doc.title || doc.doc_id);
    setText(row.querySelector(".document-meta"), `${doc.page_count || 0} 页 · ${doc.block_count || 0} 块 · ${doc.source_kind === "image" ? "OCR" : doc.backend || "local"}`);
    setText(row.querySelector(".document-count"), String(doc.block_count || 0).padStart(2, "0"));
    row.querySelector(".document-delete").setAttribute("aria-label", `删除文档：${doc.title || doc.doc_id}`);
    orderedRows.push(row);
  }
  for (const [id, row] of existing) if (!seen.has(id)) row.remove();

  const skeletonRows = view.status === "loading" && !orderedRows.length
    ? Array.from({ length: 3 }, () => {
        const row = el("div", "skeleton-row");
        row.setAttribute("aria-hidden", "true");
        return row;
      })
    : [];
  const status = list.querySelector(".library-status");
  if (view.message) {
    const note = status || el("div", "library-status");
    note.dataset.state = view.status;
    if (!note.querySelector(".library-status-message")) note.append(el("span", "library-status-message"));
    setText(note.querySelector(".library-status-message"), view.message);
    if (view.showRetry) note.setAttribute("role", "status");
    else note.removeAttribute("role");
    if (view.showRetry && !note.querySelector("button")) {
      const retry = el("button", "text-button library-retry", "重试");
      retry.type = "button";
      retry.addEventListener("click", refreshDocuments);
      note.append(retry);
    }
    if (!view.showRetry) note.querySelector("button")?.remove();
    reconcileChildren(list, [note, ...skeletonRows, ...orderedRows]);
  } else {
    status?.remove();
    reconcileChildren(list, [...skeletonRows, ...orderedRows]);
  }
  renderMetrics();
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
  const snapshot = JSON.stringify(state.documents.map((doc) => [doc.doc_id, doc.title || doc.doc_id]));
  if (snapshot !== scopeSnapshot) {
    select.replaceChildren(new Option("全部文档", ""));
    for (const doc of state.documents) select.append(new Option(doc.title || doc.doc_id, doc.doc_id));
    scopeSnapshot = snapshot;
  }
  if (state.documents.some((doc) => doc.doc_id === current)) select.value = current;
}

function renderHeader() {
  const conversation = activeConversation();
  const view = documentLibraryView(state);
  const title = $("#chat-title");
  setText(title, conversation?.title || "新检索");
  syncTruncation(title);
  setText($("#chat-subtitle"), state.documents.length
    ? `${state.documents.length} 篇文档 · 本地索引 · 证据检索`
    : "本地索引 · 证据检索");
  setText($("#empty-note"), view.status === "empty"
    ? "文档库为空。点左下角“上传”，或先运行 doclens index。"
    : view.status === "ready"
      ? `已索引 ${state.documents.length} 篇文档，选择一个示例检索开始。`
      : view.message);
}

function statusBadge(status) {
  const badge = el("span", "status-badge", status || "unknown");
  badge.dataset.status = status || "unknown";
  return badge;
}

function renderToolCard(step) {
  const previous = toolSnapshots.get(step);
  const details = previous?.node || el("details", "tool-card");
  if (!previous) details.open = step.status === "running";
  details.dataset.stepId = step.id || "";
  if (!previous) {
    const summary = el("summary");
    const status = el("span", "tool-status");
    status.setAttribute("aria-hidden", "true");
    summary.append(status, el("span", "tool-name"), el("span", "tool-detail"));
    details.append(summary, el("div", "tool-body"));
  }
  const status = details.querySelector(".tool-status");
  status.dataset.status = step.status;
  setText(status, step.status === "completed" ? "✓" : step.status === "failed" ? "!" : "•");
  setText(details.querySelector(".tool-name"), step.name || "");
  setText(details.querySelector(".tool-detail"), step.detail || "");
  const body = details.querySelector(".tool-body");
  body.hidden = !step.body;
  setText(body, step.body || "");
  toolSnapshots.set(step, { node: details });
  return details;
}

function renderEvidenceCard(evidence) {
  const previous = evidenceSnapshots.get(evidence);
  const card = previous?.node || el("article", "evidence-card");
  card.dataset.evidenceId = evidence.id || "";
  if (!previous) {
    const header = el("header", "evidence-header");
    header.append(
      statusBadge(evidence.verification?.status),
      el("span", "evidence-title"),
      el("span", "evidence-page"),
    );
    const quote = el("blockquote", "evidence-quote");
    const heading = el("div", "evidence-heading");
    const footer = el("footer", "evidence-footer");
    footer.append(el("span", "citation-id"), el("div", "evidence-actions"));
    const actions = footer.querySelector(".evidence-actions");
    const copy = el("button", "mini-button copy-button");
    copy.type = "button";
    copy.dataset.copyId = evidence.id || evidence.citation_id || "";
    const copyGlyph = el("span", "copy-glyph");
    copyGlyph.setAttribute("aria-hidden", "true");
    copy.append(copyGlyph, el("span", "copy-label", "复制引用"));
    copy.addEventListener("click", () => {
      state.selectedEvidence = evidence;
      copyCitation(evidence);
    });
    const inspect = el("button", "mini-button", "检查");
    inspect.type = "button";
    inspect.addEventListener("click", () => openInspector(evidence));
    const locate = el("button", "mini-button pdf-locate-button", "查看原文定位");
    locate.type = "button";
    locate.setAttribute("aria-haspopup", "dialog");
    locate.setAttribute("aria-controls", "pdf-viewer");
    locate.addEventListener("click", () => openPdfLocator(evidence, locate));
    actions.append(copy, inspect, locate);
    card.append(header, quote, heading, footer);
  }
  const badge = card.querySelector(".status-badge");
  badge.dataset.status = evidence.verification?.status || "unknown";
  card.dataset.status = evidence.verification?.status || "unknown";
  setText(badge, evidence.verification?.status || "unknown");
  setText(card.querySelector(".evidence-title"), evidence.title || evidence.doc_id || "");
  setText(card.querySelector(".evidence-page"), evidence.source_kind === "image" ? `图片 · p.${evidence.page || 1}` : evidence.page > 0 ? `p.${evidence.page}` : "page unknown");
  setText(card.querySelector(".evidence-quote"), evidence.text || "");
  setText(card.querySelector(".evidence-heading"), (evidence.heading_path || []).join(" / ") || "无章节路径");
  setText(card.querySelector(".citation-id"), evidence.citation_id || "");
  card.querySelector(".pdf-locate-button").hidden = evidence.source_kind !== "pdf";
  const manual = card.querySelector(".manual-copy");
  reconcileChildren(card, [card.querySelector(".evidence-header"), card.querySelector(".evidence-quote"), card.querySelector(".evidence-heading"), card.querySelector(".evidence-footer"), ...(manual ? [manual] : [])]);
  evidenceSnapshots.set(evidence, { node: card });
  return card;
}

function renderMessages() {
  const conversation = activeConversation();
  const messages = conversation?.messages || [];
  const container = $("#messages");
  const existing = new Map([...container.children].map((article) => [article.dataset.messageId, article]));
  const seen = new Set();
  const orderedArticles = [];
  const emptyState = $("#empty-state");
  emptyState.hidden = messages.length > 0;
  if (!messages.length && !state.emptyEntrancePlayed) {
    state.emptyEntrancePlayed = true;
    emptyState.dataset.entrance = "play";
    const title = emptyState.querySelector("h2");
    const clearEntrance = (event) => {
      if (event?.animationName && event.animationName !== "empty-title-in") return;
      delete emptyState.dataset.entrance;
      title?.removeEventListener?.("animationend", clearEntrance);
      if (entranceTimer) {
        clearTimeout(entranceTimer);
        entranceTimer = null;
      }
    };
    title?.addEventListener?.("animationend", clearEntrance);
    entranceTimer = setTimeout(clearEntrance, 700);
  }

  for (const message of messages) {
    seen.add(message.id);
    let article = existing.get(message.id);
    const previous = messageSnapshots.get(message);
    if (!article) {
      article = el("article", `message ${message.role}`);
      article.dataset.messageId = message.id || "";
      const header = el("header", "message-header");
      const avatar = el("span", `message-avatar ${message.role}`);
      avatar.setAttribute("aria-hidden", "true");
      header.append(avatar, el("span", "message-author"), el("time", "message-time"));
      article.append(header, el("div", "tool-stack"), el("div", "message-body"), el("div", "result-summary"), el("div", "evidence-list"));
    } else if (previous?.role !== message.role) {
      article.className = `message ${message.role}`;
      article.querySelector(".message-avatar").className = `message-avatar ${message.role}`;
    }
    setText(article.querySelector(".message-avatar"), message.role === "user" ? "YOU" : "DL");
    setText(article.querySelector(".message-author"), message.role === "user" ? "你" : "DocLens");
    setText(article.querySelector(".message-time"), formatTime(message.createdAt));
    article.querySelector(".message-time").dateTime = message.createdAt ? new Date(message.createdAt).toISOString() : "";

    const tools = article.querySelector(".tool-stack");
    tools.hidden = !message.toolSteps?.length;
    const oldTools = new Map([...tools.children].map((node) => [node.dataset.stepId, node]));
    const seenTools = new Set();
    const orderedTools = [];
    for (const step of message.toolSteps || []) {
      seenTools.add(step.id);
      orderedTools.push(renderToolCard(step));
    }
    for (const [id, node] of oldTools) if (!seenTools.has(id)) node.remove();
    reconcileChildren(tools, orderedTools);

    const body = article.querySelector(".message-body");
    const bodyKind = message.pending ? "pending" : message.error ? "error" : message.content ? "content" : "empty";
    let bodyNode = body.children[0];
    if (!bodyNode || bodyNode.dataset.kind !== bodyKind) {
      if (bodyKind === "pending") bodyNode = el("div", "typing", "正在检索并校验证据…");
      else if (bodyKind === "error") bodyNode = el("div", "message-error", message.error || "检索失败");
      else if (bodyKind === "content") bodyNode = el("div", "message-content", message.content);
      else bodyNode = el("div");
      bodyNode.dataset.kind = bodyKind;
      if (bodyKind === "pending") bodyNode.setAttribute("role", "status");
      body.replaceChildren(bodyNode);
    } else if (bodyKind === "error") {
      setText(bodyNode, message.error || "检索失败");
    } else if (bodyKind === "content") {
      setText(bodyNode, message.content);
    }

    const summary = article.querySelector(".result-summary");
    if (summary) {
      summary.hidden = !message.summary;
      if (message.summary) {
        const items = [
          ["verified", "已验证", message.summary.verified || 0],
          ["warning", "需注意", message.summary.warning || 0],
          ["unverifiable", "无法验证", message.summary.unverifiable || 0],
        ];
        const oldChips = new Map([...summary.children].map((node) => [node.dataset.status, node]));
        const orderedChips = items.map(([status, label, count]) => {
          const chip = oldChips.get(status) || el("span", "summary-chip");
          chip.dataset.status = status;
          setText(chip, `${label} ${count}`);
          return chip;
        });
        reconcileChildren(summary, orderedChips);
      }
    }

    const evidenceList = article.querySelector(".evidence-list");
    evidenceList.hidden = !message.evidence?.length;
    const oldEvidence = new Map([...evidenceList.children].map((node) => [node.dataset.evidenceId, node]));
    const seenEvidence = new Set();
    const orderedEvidence = [];
    for (const evidence of message.evidence || []) {
      seenEvidence.add(evidence.id);
      orderedEvidence.push(renderEvidenceCard(evidence));
    }
    for (const [id, node] of oldEvidence) if (!seenEvidence.has(id)) node.remove();
    reconcileChildren(evidenceList, orderedEvidence);
    messageSnapshots.set(message, { node: article, role: message.role });
    orderedArticles.push(article);
  }
  for (const [id, article] of existing) if (!seen.has(id)) article.remove();
  reconcileChildren(container, orderedArticles);
  if (state.selectedEvidence && state.selectedEvidence.id) {
    const current = messages.flatMap((message) => message.evidence || []).find((evidence) => evidence.id === state.selectedEvidence.id);
    if (current) state.selectedEvidence = current;
  }
  renderHeader();
  renderMetrics();
}

function shouldAutoScroll({ reason, previousEvidenceCount = 0, nextEvidenceCount = 0 } = {}) {
  if (reason === "user" || reason === "bottom") return true;
  return reason === "result" && previousEvidenceCount === 0 && nextEvidenceCount > 0;
}

function scrollToBottomIfNeeded(reason, previousEvidenceCount = 0, nextEvidenceCount = 0) {
  if (!shouldAutoScroll({ reason, previousEvidenceCount, nextEvidenceCount })) return;
  const scroll = $("#chat-scroll");
  scroll.scrollTop = scroll.scrollHeight;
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
    conversation.title = content;
  }
  saveConversations();
  renderAll();
  scrollToBottomIfNeeded("user");
  return message.id;
}

function updateMessage(id, patch, conversation = activeConversation(), options = {}) {
  if (!conversation || conversation.messages.findIndex((item) => item.id === id) < 0) return;
  const message = conversation?.messages.find((item) => item.id === id);
  if (!message) return;
  const previousEvidenceCount = message.evidence?.length || 0;
  Object.assign(message, patch);
  conversation.updatedAt = Date.now();
  saveConversations();
  if (conversation === activeConversation()) {
    renderMessages();
    if (!options.preserveScroll) {
      scrollToBottomIfNeeded(options.reason || "background", previousEvidenceCount, message.evidence?.length || 0);
    }
  }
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
      const error = new Error(data?.error || data?.detail || `请求失败：HTTP ${response.status}`);
      error.status = response.status;
      throw error;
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
  const send = $("#send-button");
  send.disabled = state.sending;
  if (state.sending) send.dataset.state = "busy";
  else delete send.dataset.state;
  const sendLabel = send.querySelector?.(".send-label");
  if (sendLabel) setText(sendLabel, state.sending ? "检索中" : "检索");
  else setText(send, state.sending ? "检索中…" : "检索↗");
  $("#chat-input").readOnly = state.sending;
  $("#chat-input").setAttribute("aria-disabled", String(state.sending));
  $("#composer").setAttribute("aria-busy", String(state.sending));
  $("#composer").setAttribute("aria-disabled", String(state.sending));
  $("#attach-button").disabled = state.sending;
  $("#doc-scope").disabled = state.sending;
  $$(".suggestion-grid button").forEach((button) => { button.disabled = state.sending; });
}

function canStartSearch(query, sending = state.sending) {
  return Boolean(String(query || "").trim()) && !sending;
}

async function sendMessage(rawQuery) {
  const query = String(rawQuery || "").trim();
  if (!canStartSearch(query)) return;
  const conversation = ensureConversation();
  const sequence = ++state.searchSequence;
  if (conversation.title === "新检索" || conversation.title === "新对话" || !conversation.title) {
    conversation.title = query;
  }
  state.sending = true;
  updateSendButton();
  addMessage("user", query);
  const runningStepId = makeId("step");
  const assistantId = addMessage("assistant", "", {
    pending: true,
    toolSteps: [{ id: runningStepId, name: "evidence_bundle", status: "running", detail: "检索文档并组装证据" }],
  });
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
    const evidence = normalizeEvidenceList(result.evidence || []);
    const summary = result.summary || { verified: 0, warning: 0, unverifiable: 0 };
    const elapsed = Math.round(performance.now() - started);
    const toolSteps = [
      {
        id: runningStepId,
        name: "evidence_bundle",
        status: "completed",
        detail: `${evidence.length} 条证据 · ${elapsed} ms`,
        body: JSON.stringify({ query, doc_ids: scope ? [scope] : null, top_k: 5 }, null, 2),
      },
      {
        id: makeId("step"),
        name: "citation_check",
        status: "completed",
        detail: `${summary.verified || 0} verified · ${summary.warning || 0} warning · ${summary.unverifiable || 0} unverifiable`,
      },
    ];
    const content = evidence.length
      ? `找到 ${evidence.length} 条与“${query}”相关的原文证据。我已按相关度排序，并把页码、字符区间、章节和引用自检结果一起返回。点击任意证据右侧的“检查”可查看完整校验链路。`
      : `没有找到与“${query}”匹配的原文证据。可以换一组关键词、扩大检索范围，或先上传并索引相关 PDF。`;
    updateMessage(assistantId, { content, evidence, summary, pending: false, toolSteps }, conversation, { reason: "result" });
    if (sequence === state.searchSequence) announce(evidence.length ? `找到 ${evidence.length} 条证据` : "没有找到证据");
  } catch (error) {
    updateMessage(assistantId, {
      pending: false,
      error: error.message || "检索失败",
      toolSteps: [{ id: runningStepId, name: "evidence_bundle", status: "failed", detail: error.message || "检索失败" }],
    }, conversation, { reason: "result" });
    if (sequence === state.searchSequence) announce("检索失败");
  } finally {
    if (sequence === state.searchSequence) {
      state.sending = false;
      updateSendButton();
    }
  }
}

function resizeTextarea() {
  const textarea = $("#chat-input");
  textarea.style.height = "auto";
  textarea.style.height = `${Math.min(textarea.scrollHeight, 180)}px`;
}

function showToast(message) {
  const toast = $("#toast");
  if (toastMessage === message && toast.dataset.visible === "true") return;
  toastMessage = message;
  setText(toast, message);
  toast.dataset.visible = "true";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.dataset.visible = "false";
    toastMessage = "";
  }, 3200);
}

function announce(message) {
  $("#announcer").textContent = "";
  setTimeout(() => { $("#announcer").textContent = message; }, 0);
}

async function refreshHealth() {
  const sequence = ++state.healthSequence;
  try {
    const health = await api("/health", { timeout: 8000 });
    if (sequence !== state.healthSequence) return;
    state.health = health;
    $("#connection-dot").dataset.state = "online";
    $("#connection-text").textContent = `已连接 · ${health.document_count || 0} 篇文档`;
  } catch {
    if (sequence !== state.healthSequence) return;
    state.health = null;
    $("#connection-dot").dataset.state = "offline";
    $("#connection-text").textContent = "服务未连接";
  }
}

async function refreshDocuments() {
  const sequence = ++state.documentSequence;
  Object.assign(state, reduceDocumentRefresh(state, { type: "loading" }));
  renderDocuments();
  renderHeader();
  try {
    const result = await api("/documents", { timeout: 10000 });
    if (sequence !== state.documentSequence) return;
    Object.assign(state, reduceDocumentRefresh(state, { type: "success", documents: result.documents || [] }));
  } catch (error) {
    if (sequence !== state.documentSequence) return;
    Object.assign(state, reduceDocumentRefresh(state, { type: "error", error }));
  } finally {
    if (sequence === state.documentSequence) {
      renderScope();
      renderDocuments();
      renderHeader();
    }
  }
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
  if (!["idle", "success", "error"].includes(state.uploadPhase)) return;
  const dialog = $("#upload-dialog");
  if (!dialog.open) dialog.showModal();
  setUploadPhase("uploading");
  setUploadError("");
  const name = file.name.toLowerCase();
  const isPdf = name.endsWith(".pdf");
  const isImage = /\.(png|jpe?g|webp|bmp|tiff?)$/.test(name);
  if (!isPdf && !isImage) {
    setUploadError("请选择 PDF 或图片文件", "idle");
    return;
  }
  const form = new FormData();
  form.append("file", file);
  try {
    const uploaded = await api("/upload", { method: "POST", body: form, timeout: 60000 });
    setUploadPhase("indexing");
    const job = await pollJob(uploaded.job_id);
    setUploadPhase("verifying");
    if (job.result?.status === "skipped") {
      setUploadPhase("success");
      $("#upload-status").textContent = job.result.reason || "该图片未检测到足够文字，已跳过";
      announce("图片未进入索引");
      return;
    }
    await refreshDocuments();
    await refreshHealth();
    setUploadPhase("success");
    const docId = job.result?.doc_id;
    if (docId && state.documents.some((doc) => doc.doc_id === docId)) {
      $("#doc-scope").value = docId;
      renderDocuments();
    }
    announce(`${isImage ? "图片" : "PDF"} 上传并索引完成`);
  } catch (error) {
    setUploadError(error.message || "上传失败");
    announce("上传失败");
  } finally {
    if (state.uploadPhase !== "success") setUploadPhase(state.uploadError ? "error" : "idle");
  }
}

function openUploadDialog() {
  if (!["idle", "success", "error"].includes(state.uploadPhase)) return;
  $("#upload-form").reset();
  $("#upload-meta").textContent = "";
  setUploadError("");
  setUploadPhase("idle");
  resetUploadPreview();
  $("#upload-dialog").showModal();
}

function closeUploadDialog() {
  if (!["idle", "success", "error"].includes(state.uploadPhase)) return;
  setUploadError("");
  resetUploadPreview();
  $("#upload-dialog").close();
}

function setUploadPhase(phase) {
  const labels = {
    idle: "准备上传",
    uploading: "上传中…",
    indexing: "索引中…",
    verifying: "校验中…",
    success: "已索引",
    error: "上传失败",
  };
  const terminal = ["idle", "success", "error"];
  const previousBusy = !terminal.includes(state.uploadPhase);
  const busy = !["idle", "success", "error"].includes(phase);
  const dialog = $("#upload-dialog");
  const focusWillBeDisabled = document.activeElement?.matches(
    "#confirm-upload, #close-upload, #cancel-upload, #file-input"
  );
  state.uploadPhase = phase;
  $("#upload-status").textContent = labels[phase] || labels.idle;
  $("#upload-status").dataset.phase = phase;
  updateUploadSteps(phase);
  syncUploadOrb(phase);
  $("#confirm-upload").disabled = busy;
  $("#close-upload").disabled = busy;
  $("#cancel-upload").disabled = busy;
  $("#file-input").disabled = busy;
  if (
    dialog.open && busy && !previousBusy &&
    (focusWillBeDisabled || !dialog.contains(document.activeElement))
  ) {
    dialog.querySelector(".dialog-description")?.focus({ preventScroll: true });
  } else if (dialog.open && !busy && previousBusy) {
    $("#confirm-upload").focus({ preventScroll: true });
  }
}

function setUploadError(message, phase = "error") {
  state.uploadError = message;
  $("#upload-error").textContent = message;
  $("#upload-error").hidden = !message;
  if (message) setUploadPhase(phase);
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

/* One breakpoint, two sides. The stylesheet turns the inspector into a
   drawer at `@media (max-width: 1179px)`; the script asks the browser the
   same question with the same query, so a scaled display or a fractional
   viewport can never end up drawn as a drawer while the semantics still say
   "panel". The numeric form stays available for the tests. */
const INSPECTOR_DRAWER_MAX_WIDTH = 1179;
const SIDEBAR_DRAWER_MAX_WIDTH = 900;
const INSPECTOR_DRAWER_QUERY = `(max-width: ${INSPECTOR_DRAWER_MAX_WIDTH}px)`;
const SIDEBAR_DRAWER_QUERY = `(max-width: ${SIDEBAR_DRAWER_MAX_WIDTH}px)`;

function viewportWidth() {
  const visual = window.visualViewport;
  if (visual && typeof visual.width === "number" && visual.width > 0) return visual.width;
  return window.innerWidth;
}

function overlayLayout(width) {
  if (typeof width !== "number") {
    return {
      inspector: window.matchMedia(INSPECTOR_DRAWER_QUERY).matches,
      sidebar: window.matchMedia(SIDEBAR_DRAWER_QUERY).matches,
    };
  }
  return {
    inspector: width <= INSPECTOR_DRAWER_MAX_WIDTH,
    sidebar: width <= SIDEBAR_DRAWER_MAX_WIDTH,
  };
}

function syncOverlayAccessibility() {
  const layout = overlayLayout();
  const inspectorOpen = !$("#inspector").hidden;
  let sidebarOpen = $("#app-shell").dataset.sidebar === "open";
  let sidebarDismissed = false;
  if (!layout.sidebar && sidebarOpen) {
    delete $("#app-shell").dataset.sidebar;
    $("#mobile-backdrop").hidden = true;
    $("#menu-button").setAttribute("aria-expanded", "false");
    sidebarOpen = false;
    sidebarDismissed = true;
  }
  const inspectorModal = inspectorOpen && layout.inspector;
  const sidebarModal = sidebarOpen && layout.sidebar && !inspectorModal;
  const inspector = $("#inspector");
  const sidebar = $("#sidebar");
  const main = $("#main-panel");
  const active = document.activeElement;
  if (inspectorModal) {
    inspector.setAttribute("role", "dialog");
    inspector.setAttribute("aria-modal", "true");
    inspector.setAttribute("aria-labelledby", "inspector-title");
    inspector.setAttribute("aria-describedby", "inspector-description");
    state.inspectorOverlaySeen = true;
  } else {
    inspector.removeAttribute("role");
    inspector.removeAttribute("aria-modal");
    inspector.removeAttribute("aria-labelledby");
    inspector.removeAttribute("aria-describedby");
  }
  if (sidebarModal) {
    sidebar.setAttribute("role", "dialog");
    sidebar.setAttribute("aria-modal", "true");
    sidebar.setAttribute("aria-labelledby", "conversations-title");
  } else {
    sidebar.removeAttribute("role");
    sidebar.removeAttribute("aria-modal");
    sidebar.removeAttribute("aria-labelledby");
  }
  sidebar.inert = (layout.sidebar && !sidebarOpen) || inspectorModal;
  main.inert = inspectorModal || sidebarModal;
  inspector.inert = false;
  $("#inspector-backdrop").hidden = !inspectorModal || sidebarModal;
  $("#mobile-backdrop").hidden = !sidebarModal || inspectorModal;
  if (active?.isConnected) {
    const activeInInert = active.closest("[inert]");
    if (activeInInert || (sidebarDismissed && sidebar.contains(active))) {
      if (inspectorModal) $("#close-inspector").focus();
      else if (sidebarModal) $("#new-chat").focus();
      else if (sidebarDismissed && sidebar.contains(active)) $("#menu-button").focus();
      else if (layout.sidebar) $("#menu-button").focus();
      else $("#inspector-toggle").focus();
    }
  }
  state.viewportWidth = viewportWidth();
}

function focusableElements(root) {
  return $$('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])', root)
    .filter((node) => !node.hidden && !node.inert && node.getClientRects().length > 0);
}

function trapFocus(event, container) {
  if (event.key !== "Tab") return;
  const focusable = focusableElements(container);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (event.shiftKey && (active === first || !container.contains(active))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || !container.contains(active))) {
    event.preventDefault();
    first.focus();
  }
}

function openInspector(evidence, opener = document.activeElement) {
  const wasHidden = $("#inspector").hidden;
  if (wasHidden) {
    state.inspectorOpener = opener;
    state.inspectorGeneration += 1;
  }
  state.selectedEvidence = evidence;
  state.inspectorError = "";
  $("#inspector").hidden = false;
  $("#app-shell").dataset.inspector = "open";
  $("#inspector-toggle").setAttribute("aria-expanded", "true");
  renderInspector();
  syncOverlayAccessibility();
  $("#close-inspector").focus();
}

function closeInspector(restoreFocus = true) {
  const wasOpen = !$("#inspector").hidden;
  state.selectedEvidence = null;
  state.inspectorGeneration += 1;
  state.inspectorError = "";
  $("#inspector").hidden = true;
  delete $("#app-shell").dataset.inspector;
  $("#inspector-toggle").setAttribute("aria-expanded", "false");
  syncOverlayAccessibility();
  if (wasOpen && restoreFocus) {
    if ($("#app-shell").dataset.sidebar === "open" && overlayLayout().sidebar) {
      $("#new-chat").focus();
      return;
    }
    const target = state.inspectorOpener?.isConnected && !state.inspectorOpener.closest("[inert]")
      ? state.inspectorOpener
      : $("#inspector-toggle");
    target.focus();
  }
}

function escapePriority() {
  if ($("#pdf-viewer")?.open) return "pdf";
  if ($("#upload-dialog")?.open) return "upload";
  if (!$("#inspector").hidden && overlayLayout().inspector) return "inspector";
  if ($("#app-shell").dataset.sidebar === "open") return "sidebar";
  return null;
}

function motionReduced() {
  return motionReducedState;
}

function motionSuppressed() {
  return motionReducedState || forcedColorsState;
}

function syncMotionPreference(reduced = motionMedia?.matches || false, forced = forcedColorsMedia?.matches || false) {
  motionReducedState = Boolean(reduced);
  forcedColorsState = Boolean(forced);
  document.documentElement.dataset.motion = motionReducedState ? "reduce" : "full";
  if (motionSuppressed()) {
    for (const [node, animation] of motionAnimations) {
      animation.cancel();
      node.style.opacity = "1";
      node.style.transform = "none";
    }
    motionAnimations.clear();
    for (const animation of metricAnimations.values()) animation.cancel?.();
    metricAnimations.clear();
    for (const [key, value] of Object.entries(state.metricValues)) {
      for (const node of $$(`[data-metric="${key}"]`)) setText(node, formatMetricValue(value));
    }
    stopPointerHalo();
    if (uploadOrbAnimation) {
      uploadOrbAnimation.cancel?.();
      uploadOrbAnimation = null;
    }
    syncUploadOrb(state.uploadPhase);
    return;
  }
  syncUploadOrb(state.uploadPhase);
}

function playMotion(node, keyframes, options = {}) {
  if (!node || motionSuppressed() || typeof node.animate !== "function") return null;
  const animation = node.animate(keyframes, {
    duration: options.duration || 180,
    easing: options.easing || "cubic-bezier(0.22, 1, 0.36, 1)",
    fill: options.fill || "both",
  });
  motionAnimations.set(node, animation);
  animation.onfinish = () => motionAnimations.delete(node);
  animation.oncancel = () => motionAnimations.delete(node);
  return animation;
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
  const evidence = state.selectedEvidence;
  const evidenceId = evidence?.id || evidence?.citation_id || "";
  const active = document.activeElement;
  const oldActions = container.querySelector(".inspector-actions")?.parentElement;
  const focusedAction = oldActions?.contains(active) ? active.dataset.action : "";
  const scrollTop = container.scrollTop;
  const sourceScrollTop = $("#source-panel")?.scrollTop || 0;
  const orderedSections = [];
  const section = (key, className) => {
    let node = [...container.children].find((child) => child.dataset.section === key);
    if (!node) {
      node = el("section", className);
      node.dataset.section = key;
    }
    orderedSections.push(node);
    return node;
  };

  if (!evidence) {
    state.inspectorEvidenceId = "";
    const empty = section("empty", "inspector-empty");
    empty.replaceChildren();
    empty.append(el("strong", "", "选择一条证据"), el("span", "", "点击证据卡片中的“检查”，查看引用校验、来源和原文上下文。"));
    reconcileChildren(container, orderedSections);
    return;
  }

  if (state.inspectorEvidenceId !== evidenceId) {
    state.inspectorEvidenceId = evidenceId;
    const previousSource = [...container.children].find((child) => child.dataset.section === "source-output");
    previousSource?.replaceChildren();
  }

  const verification = evidence.verification || {};
  const status = verification.status || "unknown";

  const errorSection = section("error", "inspector-section");
  errorSection.hidden = !state.inspectorError;
  if (state.inspectorError) {
    errorSection.setAttribute("role", "alert");
    setText(errorSection, state.inspectorError);
  } else {
    errorSection.removeAttribute("role");
    setText(errorSection, "");
  }

  const quoteSection = section("quote", "inspector-section");
  if (!quoteSection.children.length) {
    const heading = el("div", "inspector-section-heading");
    heading.append(el("h3", "", "原文证据"), statusBadge(status));
    quoteSection.append(heading, el("blockquote", "inspector-quote"));
  }
  const badge = quoteSection.querySelector(".status-badge");
  badge.dataset.status = status;
  setText(badge, status);
  setText(quoteSection.querySelector(".inspector-quote"), evidence.text || "");

  if (evidence.source_kind === "image" && evidence.bbox?.length === 4) {
    const pageSize = evidence.provenance?.page_sizes?.[String(evidence.page || 1)];
    if (pageSize?.length === 2) {
      const visual = section("image", "image-evidence");
      let image = visual.querySelector(".image-evidence-source");
      let highlight = visual.querySelector(".image-evidence-highlight");
      if (!image) {
        image = el("img", "image-evidence-source");
        image.alt = `${evidence.title || "图片"} 原文区域`;
        highlight = el("span", "image-evidence-highlight");
        visual.append(image, highlight);
      }
      const source = `/documents/${encodeURIComponent(evidence.doc_id)}/source`;
      if (image.getAttribute("src") !== source) image.src = source;
      image.alt = `${evidence.title || "图片"} 原文区域`;
      const [x0, y0, x1, y1] = evidence.bbox;
      highlight.style.left = `${x0 / pageSize[0] * 100}%`;
      highlight.style.top = `${y0 / pageSize[1] * 100}%`;
      highlight.style.width = `${(x1 - x0) / pageSize[0] * 100}%`;
      highlight.style.height = `${(y1 - y0) / pageSize[1] * 100}%`;
    }
  }

  const metaSection = section("meta", "inspector-section");
  if (!metaSection.children.length) metaSection.append(el("h3", "", "定位信息"), el("dl", "meta-grid"));
  const meta = metaSection.querySelector(".meta-grid");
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
  while (meta.children.length < rows.length * 2) meta.append(el("dt"), el("dd"));
  for (const [index, [key, value]] of rows.entries()) {
    const term = meta.children[index * 2];
    const description = meta.children[index * 2 + 1];
    setText(term, key);
    setText(description, value);
    description.className = key === "citation_id" ? "mono" : "";
  }

  const checksSection = section("checks", "inspector-section");
  if (!checksSection.children.length) checksSection.append(el("h3", "", "确定性检查"), el("ul", "check-list"));
  const checks = checksSection.querySelector(".check-list");
  const oldChecks = new Map([...checks.children].map((item) => [item.dataset.check, item]));
  const orderedChecks = [];
  for (const [key, value] of Object.entries(verification.checks || {})) {
    const item = oldChecks.get(key) || el("li", "check-item");
    item.dataset.check = key;
    item.dataset.result = checkResult(value);
    if (!item.children.length) {
      const mark = el("span", "check-icon");
      mark.setAttribute("aria-hidden", "true");
      item.append(mark, el("span", "check-label"));
    }
    setText(item.querySelector(".check-icon"), value === true ? "✓" : value === false ? "×" : "–");
    setText(item.querySelector(".check-label"), CHECK_LABELS[key] || key);
    orderedChecks.push(item);
  }
  reconcileChildren(checks, orderedChecks);
  if (verification.warnings?.length) {
    let warnings = checksSection.querySelector(".warning-list");
    if (!warnings) {
      warnings = el("ul", "warning-list");
      checksSection.append(warnings);
    }
    const oldWarnings = [...warnings.children];
    const orderedWarnings = verification.warnings.map((warning, index) => {
      const item = oldWarnings[index] || el("li");
      setText(item, warning);
      return item;
    });
    reconcileChildren(warnings, orderedWarnings);
  } else {
    checksSection.querySelector(".warning-list")?.remove();
  }

  const provenance = evidence.provenance || {};
  const sourceSection = section("source", "inspector-section");
  if (!sourceSection.children.length) sourceSection.append(el("h3", "", "来源信息"), el("dl", "meta-grid"));
  const sourceMeta = sourceSection.querySelector(".meta-grid");
  const sourceRows = [
    ["素材类型", evidence.source_kind === "image" ? "图片 / OCR" : "PDF"],
    ["后端", provenance.backend || evidence.doc_id],
    ["OCR 引擎", provenance.ocr?.engine || "—"],
    ["源文件", provenance.source || "—"],
    ["内容哈希", provenance.content_sha256 || "—"],
    ["索引时间", provenance.indexed_at ? new Date(provenance.indexed_at * 1000).toLocaleString("zh-CN") : "—"],
    ["页码映射", provenance.page_mapping ? JSON.stringify(provenance.page_mapping) : "—"],
  ];
  while (sourceMeta.children.length < sourceRows.length * 2) sourceMeta.append(el("dt"), el("dd", "mono"));
  for (const [index, [key, value]] of sourceRows.entries()) {
    setText(sourceMeta.children[index * 2], key);
    setText(sourceMeta.children[index * 2 + 1], value);
  }

  const actionsSection = section("actions", "inspector-section");
  const actions = el("div", "inspector-actions");
  const copy = el("button", "secondary-button copy-button", "复制引用");
  copy.type = "button";
  copy.dataset.action = "copy";
  copy.dataset.copyId = evidence.id || evidence.citation_id || "";
  copy.addEventListener("click", () => copyCitation(evidence));
  const verify = el("button", "secondary-button", "重新校验");
  verify.type = "button";
  verify.dataset.action = "verify";
  verify.addEventListener("click", () => verifyEvidence(evidence, verify));
  const read = el("button", "secondary-button", "读取原文");
  read.type = "button";
  read.dataset.action = "read";
  read.addEventListener("click", () => readEvidenceSource(evidence, read));
  actions.append(copy, verify, read);
  actionsSection.replaceChildren(actions);

  const sourcePanel = section("source-output", "source-panel");
  sourcePanel.id = "source-panel";
  sourcePanel.dataset.evidenceId = evidenceId;
  sourcePanel.scrollTop = sourceScrollTop;
  const manualCopy = [...container.children].find((child) => child.dataset.section === "manual-copy");
  if (manualCopy?.dataset.evidenceId === evidenceId) orderedSections.push(manualCopy);
  else manualCopy?.remove();
  reconcileChildren(container, orderedSections);
  container.scrollTop = scrollTop;
  if (focusedAction) {
    const replacement = actions.querySelector(`[data-action="${focusedAction}"]`);
    if (replacement) {
      replacement.focus({ preventScroll: true });
    } else {
      $("#close-inspector").focus({ preventScroll: true });
    }
  }
}

function citationText(evidence) {
  const imageLocation = evidence.source_kind === "image" && evidence.bbox?.length === 4
    ? `\n[bbox: ${evidence.bbox.map((value) => Math.round(value)).join(", ")}; OCR confidence: ${Number(evidence.confidence || 0).toFixed(4)}]`
    : "";
  return `${evidence.title || evidence.doc_id}${evidence.page > 0 ? ` (p.${evidence.page})` : ""} [${evidence.citation_id}]\n${evidence.text || ""}${imageLocation}`;
}

async function copyTextWithFallback(text) {
  try {
    if (!navigator.clipboard?.writeText) throw new Error("Clipboard API unavailable");
    await navigator.clipboard.writeText(text);
    return "clipboard";
  } catch {
    const previous = document.activeElement;
    const textarea = el("textarea", "copy-fallback");
    textarea.value = text;
    textarea.setAttribute("aria-label", "待复制引用");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    textarea.focus();
    textarea.select();
    let copied = false;
    try {
      copied = document.execCommand("copy") === true;
    } catch {
      copied = false;
    } finally {
      textarea.remove();
      if (previous?.isConnected) previous.focus();
    }
    if (!copied) throw new Error("复制失败，请使用可选中的文本手动复制。");
    return "fallback";
  }
}

async function copyCitation(evidence) {
  const text = citationText(evidence);
  const evidenceKey = evidence.id || evidence.citation_id || "";
  setCopyFeedback(evidenceKey, "pending");
  try {
    const method = await copyTextWithFallback(text);
    setCopyFeedback(evidenceKey, "success");
    const content = state.selectedEvidence?.id === evidence.id ? $("#inspector-content") : null;
    const card = $$(".evidence-card").find((node) => node.dataset.evidenceId === evidence.id);
    const host = content || card;
    host?.querySelector(".manual-copy")?.remove();
    showToast("引用已复制");
    announce(method === "clipboard" ? "引用已复制" : "浏览器剪贴板接口不可用，已用兼容方式复制");
    return true;
  } catch {
    setCopyFeedback(evidenceKey, "error");
    const content = state.selectedEvidence?.id === evidence.id ? $("#inspector-content") : null;
    const card = $$(".evidence-card").find((node) => node.dataset.evidenceId === evidence.id);
    const host = content || card;
    if (host) {
      host.querySelector(".manual-copy")?.remove();
      const manual = el(content ? "section" : "div", "manual-copy");
      if (content) {
        manual.dataset.section = "manual-copy";
        manual.dataset.evidenceId = evidence.id;
        manual.classList.add("inspector-section");
      }
      manual.append(el("p", "", "复制失败，请选中下方文本手动复制。"));
      const textarea = el("textarea");
      textarea.value = text;
      textarea.setAttribute("readonly", "");
      textarea.setAttribute("aria-label", "可手动复制的引用");
      textarea.rows = 6;
      manual.append(textarea);
      host.append(manual);
    }
    showToast("复制失败");
    announce("复制失败，请使用页面中可选中的文本手动复制");
  }
  return false;
}

async function verifyEvidence(evidence, button) {
  if (!button?.isConnected || button.disabled) return;
  const generation = state.inspectorGeneration;
  const evidenceId = evidence.id || evidence.citation_id;
  const hadFocus = document.activeElement === button;
  const actions = button.parentElement;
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
    if (!button.isConnected || generation !== state.inspectorGeneration) return;
    evidence.verification = {
      status: receipt.status,
      checks: receipt.checks,
      warnings: receipt.warnings,
    };
    for (const conversation of state.conversations) {
      for (const message of conversation.messages || []) {
        const target = message.evidence?.find((item) => item.id === evidenceId || item.citation_id === evidence.citation_id);
        if (target) target.verification = evidence.verification;
      }
    }
    saveConversations();
    renderMessages();
    renderInspector();
    announce(`校验结果：${receipt.status}`);
  } catch (error) {
    if (!button.isConnected || generation !== state.inspectorGeneration) return;
    state.inspectorError = error.message || "校验失败";
    renderInspector();
    announce(state.inspectorError);
  } finally {
    if (button.isConnected) {
      button.disabled = false;
      button.textContent = "重新校验";
    }
    const selected = state.selectedEvidence;
    if (hadFocus && generation === state.inspectorGeneration &&
        (selected?.id || selected?.citation_id) === evidenceId &&
        (document.activeElement === document.body || document.activeElement === button) &&
        actions?.isConnected && actions.querySelector('[data-action="verify"]') === button) {
      button.focus({ preventScroll: true });
    } else if (hadFocus && document.activeElement === document.body && generation === state.inspectorGeneration &&
               (selected?.id || selected?.citation_id) === evidenceId) {
      const replacement = $("#inspector-content").querySelector('[data-action="verify"]');
      if (replacement?.isConnected && !replacement.disabled) replacement.focus({ preventScroll: true });
    }
  }
}

async function readEvidenceSource(evidence, button) {
  if (!button?.isConnected || button.disabled) return;
  const generation = state.inspectorGeneration;
  const evidenceId = evidence.id || evidence.citation_id;
  const hadFocus = document.activeElement === button;
  const actions = button.parentElement;
  button.disabled = true;
  button.textContent = "读取中…";
  try {
    const payload = { doc_id: evidence.doc_id, max_chars: 8000 };
    if (evidence.page > 0) {
      payload.start_page = evidence.page;
      payload.end_page = evidence.page;
    }
    const result = await api("/read", { method: "POST", body: JSON.stringify(payload) });
    if (!button.isConnected || generation !== state.inspectorGeneration) return;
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
    announce("原文已读取");
  } catch (error) {
    if (!button.isConnected || generation !== state.inspectorGeneration) return;
    state.inspectorError = error.message || "读取失败";
    renderInspector();
    announce(state.inspectorError);
  } finally {
    if (button.isConnected) {
      button.disabled = false;
      button.textContent = "读取原文";
    }
    const selected = state.selectedEvidence;
    if (hadFocus && generation === state.inspectorGeneration &&
        (selected?.id || selected?.citation_id) === evidenceId &&
        (document.activeElement === document.body || document.activeElement === button) &&
        actions?.isConnected && actions.querySelector('[data-action="read"]') === button) {
      button.focus({ preventScroll: true });
    } else if (hadFocus && document.activeElement === document.body && generation === state.inspectorGeneration &&
               (selected?.id || selected?.citation_id) === evidenceId) {
      const replacement = $("#inspector-content").querySelector('[data-action="read"]');
      if (replacement?.isConnected && !replacement.disabled) replacement.focus({ preventScroll: true });
    }
  }
}

let pdfViewerPromise = null;

function openPdfLocator(evidence, invoker) {
  const evidenceCopy = JSON.parse(JSON.stringify(evidence));
  const viewerPromise = pdfViewerPromise || import("./pdf-viewer.js")
    .then(({ createPdfHighlightViewer }) => createPdfHighlightViewer($("#pdf-viewer")));
  if (!pdfViewerPromise) pdfViewerPromise = viewerPromise;
  viewerPromise.then((viewer) => {
    $("#pdf-viewer").pdfViewer = viewer;
    viewer.open(evidenceCopy, invoker);
  }).catch((error) => {
    pdfViewerPromise = null;
    openPdfLocatorFallback(evidenceCopy, invoker, error);
  });
}

function openPdfLocatorFallback(evidence, invoker, error) {
  const dialog = $("#pdf-viewer");
  if (dialog.cancelPdfFallback) dialog.removeEventListener("cancel", dialog.cancelPdfFallback);
  dialog.fallbackAbort?.abort();
  if (invoker) {
    dialog.dataset.fallbackInvoker = "";
    dialog.fallbackInvoker = invoker;
  }
  const page = Number.isInteger(evidence.page) && evidence.page > 0 ? evidence.page : null;
  const locator = evidence.locator;
  const sourceUrl = locator?.page_url;
  const safeSourceUrl = typeof sourceUrl === "string"
    && sourceUrl === `/documents/${encodeURIComponent(evidence.doc_id)}/source#page=${page}` ? sourceUrl : null;
  $("#pdf-viewer-title").textContent = evidence.title || evidence.doc_id || "PDF 原文定位";
  $("#pdf-viewer-subtitle").textContent = `${evidence.doc_id || "未知文档"} · PDF 证据`;
  $("#pdf-viewer-page-label").textContent = page ? `第 ${page} 页` : "页码未知";
  $("#pdf-viewer-page-count").textContent = "";
  $("#pdf-viewer-citation").textContent = evidence.citation_id || "未提供引用标识";
  $("#pdf-viewer-locator").textContent = locator?.locator_id || "未提供定位标识";
  $("#pdf-viewer-hash").textContent = locator?.content_sha256 || evidence.provenance?.content_sha256 || "未提供内容哈希";
  $("#pdf-viewer-quote").textContent = evidence.text || "没有可显示的证据原文。";
  $("#pdf-viewer-page-text").textContent = evidence.text
    || "PDF 渲染组件不可用，且没有可显示的证据原文；请使用证据卡片中的“检查”和“读取原文”。";
  $("#pdf-viewer-status").textContent = "PDF 渲染组件加载失败；当前显示文本回退。";
  $("#pdf-viewer-status").dataset.kind = "error";
  $("#pdf-viewer-placeholder").textContent = "PDF 渲染组件不可用；请阅读下方证据原文，或打开原文 PDF。";
  $("#pdf-viewer-error").replaceChildren(
    el("strong", "", "无法启动 PDF 原文定位"),
    el("span", "", `${error.message || "渲染组件加载失败"}。证据原文仍可阅读。`),
  );
  $("#pdf-viewer-error").hidden = false;
  $("#pdf-viewer-warning").hidden = true;
  $("#pdf-viewer-page").hidden = true;
  dialog.querySelector('[data-action="clear"]').disabled = true;
  const fallbackLink = $("#pdf-viewer-fallback-link");
  if (safeSourceUrl) {
    fallbackLink.href = safeSourceUrl;
    fallbackLink.textContent = `打开 PDF 第 ${page} 页`;
    fallbackLink.hidden = false;
  } else {
    fallbackLink.removeAttribute("href");
    fallbackLink.hidden = true;
  }
  if (!dialog.open) dialog.showModal();
  $("#pdf-viewer-heading").focus({ preventScroll: true });
  const closeFallback = () => dialog.close();
  const cancelFallback = (event) => {
    event.preventDefault();
    dialog.close();
  };
  dialog.cancelPdfFallback = cancelFallback;
  dialog.querySelector('[data-action="close"]').replaceWith(
    dialog.querySelector('[data-action="close"]').cloneNode(true),
  );
  dialog.querySelector('[data-action="retry"]').replaceWith(
    dialog.querySelector('[data-action="retry"]').cloneNode(true),
  );
  dialog.querySelector('[data-action="close"]').addEventListener("click", closeFallback);
  dialog.querySelector('[data-action="retry"]').addEventListener("click", () => {
    dialog.fallbackAbort?.abort();
    dialog.querySelector('[data-action="retry"]').disabled = true;
    $("#pdf-viewer-status").textContent = "正在重新加载 PDF 渲染组件…";
    import(`./pdf-viewer.js?retry=${Date.now()}`).then(async ({ createPdfHighlightViewer }) => {
      const target = dialog.fallbackInvoker;
      dialog.pdfViewer?.dispose();
      dialog.removeEventListener("cancel", cancelFallback);
      dialog.querySelector('[data-action="close"]').removeEventListener("click", closeFallback);
      dialog.close();
      pdfViewerPromise = Promise.resolve(createPdfHighlightViewer(dialog));
      const viewer = await pdfViewerPromise;
      dialog.pdfViewer = viewer;
      viewer.open(evidence, target);
    }).catch((retryError) => openPdfLocatorFallback(evidence, dialog.fallbackInvoker, retryError));
  });
  dialog.addEventListener("cancel", cancelFallback);
  dialog.addEventListener("close", () => {
    dialog.fallbackAbort?.abort();
    dialog.removeEventListener("cancel", cancelFallback);
    delete dialog.cancelPdfFallback;
    const target = dialog.fallbackInvoker;
    delete dialog.fallbackInvoker;
    delete dialog.dataset.fallbackInvoker;
    if (target?.isConnected) target.focus({ preventScroll: true });
  }, { once: true });
  if (page && evidence.doc_id) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    dialog.fallbackAbort = controller;
    fetch("/read", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ doc_id: evidence.doc_id, start_page: page, end_page: page, max_chars: 12000 }),
      signal: controller.signal,
    }).then((response) => (response.ok ? response.json() : null)).then((result) => {
      if (!result || !dialog.open || controller.signal.aborted) return;
      $("#pdf-viewer-page-text").textContent = result.text || "该页面没有可提取的文本；请查看证据原文或使用原文 PDF 打开。";
      $("#pdf-viewer-status").textContent = "PDF 渲染组件不可用；已显示索引页面文本回退。";
    }).catch(() => {
      if (dialog.open && !controller.signal.aborted) {
        $("#pdf-viewer-page-text").textContent = "页面文本暂时不可用；证据原文仍可阅读，也可打开原文 PDF。";
      }
    }).finally(() => {
      clearTimeout(timeout);
      if (dialog.fallbackAbort === controller) delete dialog.fallbackAbort;
    });
  }
}

function applyTheme() {
  document.documentElement.dataset.theme = state.theme;
  localStorage.setItem(THEME_KEY, state.theme);
  const themeColor = state.theme === "dark" ? "#0a0d14" : "#f2f5f9";
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", themeColor);
}

function toggleTheme() {
  state.theme = state.theme === "dark" ? "light" : "dark";
  applyTheme();
  playMotion($(".theme-glyph"), [
    { transform: "rotate(0deg) scale(1)" },
    { transform: "rotate(180deg) scale(1.12)" },
    { transform: "rotate(180deg) scale(1)" },
  ], { duration: 320, easing: "cubic-bezier(0.34, 1.56, 0.64, 1)" });
}

function syncSidebarAccessibility() {
  syncOverlayAccessibility();
}

function openSidebar() {
  if (!overlayLayout().sidebar) return;
  if (!$("#inspector").hidden && overlayLayout().inspector) {
    syncSidebarAccessibility();
    return;
  }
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
  if (wasOpen && restoreFocus && overlayLayout().sidebar) {
    if (!$("#inspector").hidden && overlayLayout().inspector) $("#close-inspector").focus();
    else $("#menu-button").focus();
  }
}

function bindEvents() {
  $("#new-chat").addEventListener("click", newChat);
  $("#clear-history").addEventListener("click", clearHistory);
  $("#theme-toggle").addEventListener("click", toggleTheme);
  $("#hero-upload")?.addEventListener("click", openUploadDialog);
  $("#hero-focus")?.addEventListener("click", () => $("#chat-input").focus());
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
  $("#inspector-backdrop").addEventListener("click", () => closeInspector());
  $("#inspector").addEventListener("keydown", (event) => {
    if ($("#inspector").getAttribute("aria-modal") === "true") trapFocus(event, $("#inspector"));
  });
  $("#sidebar").addEventListener("keydown", (event) => {
    if ($("#sidebar").getAttribute("aria-modal") === "true") trapFocus(event, $("#sidebar"));
  });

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
    uploadFile(file);
  });
  $("#upload-dialog").addEventListener("cancel", (event) => {
    if (!["idle", "success", "error"].includes(state.uploadPhase)) event.preventDefault();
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
      const priority = escapePriority();
      if (priority === "inspector") closeInspector();
      else if (priority === "sidebar") closeSidebar();
    }
  });

  window.addEventListener("resize", () => {
    syncOverlayAccessibility();
    syncTruncation($("#chat-title"));
    for (const button of $$(".conversation-button")) syncTruncation(button);
  });
  window.addEventListener("pointermove", trackPointer, { passive: true });
  window.addEventListener("blur", stopPointerHalo);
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
  motionMedia = window.matchMedia("(prefers-reduced-motion: reduce)");
  forcedColorsMedia = window.matchMedia("(forced-colors: active)");
  syncMotionPreference(motionMedia.matches);
  motionMedia.addEventListener?.("change", (event) => syncMotionPreference(event.matches));
  forcedColorsMedia.addEventListener?.("change", (event) => syncMotionPreference(motionMedia.matches, event.matches));
  if (!state.conversations.length) state.conversations.push(createConversation());
  if (!activeConversation()) state.activeConversationId = state.conversations[0].id;
  saveConversations();
  prepareHeroTitle();
  bindEvents();
  observeTruncation($("#conversation-list"));
  syncSidebarAccessibility();
  renderAll();
  resizeTextarea();
  await Promise.all([refreshHealth(), refreshDocuments()]);
  renderHeader();
  setInterval(refreshHealth, 30000);
}

init();
