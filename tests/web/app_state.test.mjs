import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const APP_SOURCE = readFileSync(new URL("../../src/doclens/web/app.js", import.meta.url), "utf8");

class Element {
  constructor(tag = "div", id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.ownerDocument = null;
    this.attributes = new Map();
    this.dataset = {};
    this.style = { setProperty() {} };
    this.listeners = new Map();
    this.hidden = false;
    this.disabled = false;
    this.inert = false;
    this.open = false;
    this.className = "";
    this.textContent = "";
    this._textContent = "";
    this.isConnected = false;
    this.value = "";
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.tabIndex = ["BUTTON", "A", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"].includes(this.tagName) ? 0 : -1;
    this.classList = {
      contains: (value) => this.className.split(/\s+/).includes(value),
      add: (value) => { this.className = `${this.className} ${value}`.trim(); },
      remove: (value) => { this.className = this.className.split(/\s+/).filter((item) => item !== value).join(" "); },
    };
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name === "tabindex") this.tabIndex = Number(value);
    if (name === "hidden") this.hidden = true;
    if (name === "inert") this.inert = true;
    if (name === "open") this.open = true;
  }

  get textContent() {
    return this._textContent + this.children.map((child) => child.textContent || "").join("");
  }
  set textContent(value) {
    for (const child of this.children) this.removeChild(child);
    this._textContent = String(value ?? "");
  }

  connect(connected) {
    this.isConnected = connected;
    for (const child of this.children) child.connect(connected);
  }

  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) {
    this.attributes.delete(name);
    if (name === "hidden") this.hidden = false;
    if (name === "inert") this.inert = false;
    if (name === "open") this.open = false;
  }

  append(...nodes) {
    for (const node of nodes) {
      if (node.parentElement) node.parentElement.removeChild(node);
      node.parentElement = this;
      node.ownerDocument = this.ownerDocument;
      this.children.push(node);
      node.connect(true);
    }
  }

  insertBefore(node, reference) {
    if (!reference) return this.append(node);
    if (node.parentElement) node.parentElement.removeChild(node);
    const index = this.children.indexOf(reference);
    if (index < 0) return this.append(node);
    node.parentElement = this;
    node.ownerDocument = this.ownerDocument;
    this.children.splice(index, 0, node);
    node.connect(true);
    return node;
  }

  removeChild(node) {
    this.children = this.children.filter((item) => item !== node);
    node.parentElement = null;
    node.connect(false);
  }

  replaceChildren(...nodes) {
    for (const child of this.children) this.removeChild(child);
    this.children = [];
    this.append(...nodes);
  }

  addEventListener(name, listener) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(listener);
  }

  removeEventListener(name, listener) {
    this.listeners.set(name, (this.listeners.get(name) || []).filter((item) => item !== listener));
  }

  dispatchEvent(event) {
    event.target ||= this;
    event.currentTarget = this;
    event.defaultPrevented ||= false;
    event.preventDefault ||= () => { event.defaultPrevented = true; };
    for (let node = this; node; node = node.parentElement) {
      for (const listener of node.listeners.get(event.type) || []) listener(event);
      if (event.cancelBubble) break;
    }
    return !event.defaultPrevented;
  }

  click() { this.dispatchEvent({ type: "click" }); }
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
  select() { this.selected = true; }
  remove() {
    this.parentElement?.removeChild(this);
  }

  matches(selector) {
    return String(selector).split(",").map((part) => part.trim()).some((part) => {
      if (part.startsWith(":not([disabled])")) return !this.disabled && this.matches(part.slice(":not([disabled])".length));
      if (part === ":disabled") return this.disabled;
      if (part === "[hidden]") return this.hidden;
      if (part === "[inert]") return this.inert;
      const match = part.match(/^([a-z][\w-]*)?(?:#([\w-]+))?(?:\.([\w-]+))?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/i);
      if (!match) return false;
      const [, tag, id, className, attribute, value] = match;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (id && this.id !== id) return false;
      if (className && !this.classList.contains(className)) return false;
      if (attribute) {
        const actual = this.getAttribute(attribute);
        if (value === undefined ? actual === null : actual !== value) return false;
      }
      return true;
    });
  }

  closest(selector) {
    for (let node = this; node; node = node.parentElement) if (node.matches(selector)) return node;
    return null;
  }

  contains(node) {
    for (let current = node; current; current = current.parentElement) if (current === this) return true;
    return false;
  }

  querySelectorAll(selector) {
    const result = [];
    const visit = (node) => {
      for (const child of node.children) {
        if (child.matches(selector)) result.push(child);
        visit(child);
      }
    };
    visit(this);
    return result;
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  getClientRects() { return this.hidden || this.inert ? [] : [{}]; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent({ type: "close" }); }
  reset() {}
  requestSubmit() { this.dispatchEvent({ type: "submit" }); }

  get [Symbol.for("nodejs.util.inspect.custom")]() {
    return `Element(${this.tagName.toLowerCase()}${this.id ? `#${this.id}` : ""}${this.className ? `.${this.className.replace(/\s+/g, ".")}` : ""})`;
  }
}

function makeHarness({ conversations = [] } = {}) {
  const elements = new Map();
  const make = (tag, id = "", className = "", parent = null) => {
    const node = new Element(tag, id);
    node.className = className;
    elements.set(id, node);
    if (parent) parent.append(node);
    return node;
  };
  const shell = make("div", "app-shell");
  const sidebar = make("aside", "sidebar", "", shell);
  const main = make("main", "main-panel", "", shell);
  make("div", "mobile-backdrop", "", shell);
  make("div", "inspector-backdrop", "", shell);
  make("button", "menu-button", "", main);
  make("button", "new-chat", "", sidebar);
  make("button", "theme-toggle", "", sidebar);
  make("button", "clear-history", "", sidebar);
  make("button", "upload-button", "", sidebar);
  make("ul", "conversation-list", "", sidebar);
  make("div", "document-list", "", sidebar);
  make("span", "connection-dot", "", sidebar);
  make("span", "connection-text", "", sidebar);
  make("div", "topbar", "", main);
  make("h1", "chat-title", "", main);
  make("p", "chat-subtitle", "", main);
  make("button", "inspector-toggle", "", main);
  make("section", "chat-scroll", "", main);
  make("div", "empty-state", "", elements.get("chat-scroll"));
  make("h2", "empty-title", "", elements.get("empty-state"));
  make("div", "empty-note", "", elements.get("empty-state"));
  make("div", "messages", "", elements.get("chat-scroll"));
  make("form", "composer", "", main);
  make("textarea", "chat-input", "", elements.get("composer"));
  make("button", "attach-button", "", elements.get("composer"));
  make("select", "doc-scope", "", elements.get("composer"));
  make("button", "send-button", "", elements.get("composer"));
  make("aside", "inspector", "", shell);
  make("h2", "inspector-title", "", elements.get("inspector"));
  make("p", "inspector-description", "", elements.get("inspector"));
  make("button", "close-inspector", "", elements.get("inspector"));
  make("div", "inspector-content", "", elements.get("inspector"));
  make("dialog", "upload-dialog");
  make("form", "upload-form", "", elements.get("upload-dialog"));
  make("div", "upload-meta", "", elements.get("upload-form"));
  make("div", "upload-preview", "", elements.get("upload-form"));
  make("p", "upload-description", "", elements.get("upload-form")).className = "dialog-description";
  make("div", "upload-status", "", elements.get("upload-form"));
  make("div", "upload-error", "", elements.get("upload-form"));
  make("input", "file-input", "", elements.get("upload-form"));
  make("button", "close-upload", "", elements.get("upload-form"));
  make("button", "cancel-upload", "", elements.get("upload-form"));
  make("button", "confirm-upload", "", elements.get("upload-form"));
  make("dialog", "pdf-viewer");
  make("div", "toast");
  make("div", "announcer");
  const suggestions = make("div", "suggestions", "suggestion-grid");
  for (const query of ["one", "two"]) make("button", "", "", suggestions).dataset.query = query;
  const drop = make("label", "file-drop", "file-drop");
  const document = new Element("document");
  document.documentElement = make("html", "document-element");
  document.body = make("body", "body");
  document.append(document.documentElement);
  document.documentElement.append(document.body);
  document.body.connect(true);
  document.body.append(shell, elements.get("upload-dialog"), elements.get("pdf-viewer"), elements.get("toast"), elements.get("announcer"));
  document.activeElement = null;
  document.selection = { anchorNode: null, focusNode: null };
  document.getSelection = () => document.selection;
  document.createElement = (tag) => {
    const node = new Element(tag);
    node.ownerDocument = document;
    return node;
  };
  document.createElementNS = (_namespace, tag) => document.createElement(tag);
  document.createTextNode = (text) => ({ textContent: String(text), parentElement: null });
  const assignDocument = (node) => {
    node.ownerDocument = document;
    for (const child of node.children) assignDocument(child);
  };
  assignDocument(document.body);
  document.querySelector = (selector) => document.body.querySelector(selector);
  document.querySelectorAll = (selector) => document.body.querySelectorAll(selector);
  document.execCommand = () => false;
  const storage = new Map([
    ["doclens.conversations.v1", JSON.stringify(conversations)],
  ]);
  const localStorage = {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
  };
  const frames = [];
  const window = new Element("window");
  window.innerWidth = 1440;
  window.innerHeight = 900;
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    if (!max && !min) return { matches: false, addEventListener() {}, removeEventListener() {} };
    return {
      matches: (!max || window.innerWidth <= Number(max[1])) && (!min || window.innerWidth >= Number(min[1])),
      addEventListener() {},
      removeEventListener() {},
    };
  };
  window.confirm = () => true;
  const context = vm.createContext({
    document,
    window,
    localStorage,
    navigator: { clipboard: { writeText: async () => undefined } },
    Headers,
    FormData,
    AbortController,
    Response,
    URL,
    Option: class Option extends Element {
      constructor(text, value) { super("option"); this.text = text; this.value = value; this.textContent = text; }
    },
    DataTransfer: class { items = { add() {} }; files = []; },
    performance,
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    requestAnimationFrame: (callback) => { frames.push(callback); return frames.length; },
    cancelAnimationFrame() {},
    getComputedStyle: () => ({ display: "", visibility: "" }),
    crypto: globalThis.crypto,
  });
  vm.runInContext(APP_SOURCE.replace(/\ninit\(\);\s*$/, "\nglobalThis.__app = { state, normalizeConversations, reduceDocumentRefresh, documentLibraryView, canStartSearch, shouldAutoScroll, citationText, copyTextWithFallback, copyCitation, refreshDocuments, sendMessage, showToast, announce, uploadFile, setUploadPhase, overlayLayout, trapFocus, focusableElements, syncMotionPreference, playMotion };\n"), context);
  const app = context.__app;
  app.state.conversations = conversations;
  app.state.activeConversationId = conversations[0]?.id || null;
  return { app, context, document, window, elements, frames, storage };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

test("legacy conversations receive stable IDs without changing their stored shape", () => {
  const { app } = makeHarness();
  const input = [{
    title: "old",
    messages: [{
      role: "assistant",
      toolSteps: [{ name: "evidence_bundle", status: "completed" }],
      evidence: [{ citation_id: "cite_old", text: "quote" }],
    }],
  }];
  const normalized = app.normalizeConversations(input);
  assert.match(normalized[0].id, /^chat_/);
  assert.match(normalized[0].messages[0].id, /^msg_/);
  assert.match(normalized[0].messages[0].toolSteps[0].id, /^step_/);
  assert.match(normalized[0].messages[0].evidence[0].id, /^evidence_/);
  assert.equal(normalized[0].messages[0].evidence[0].citation_id, "cite_old");
  assert.deepEqual(app.normalizeConversations(normalized), normalized);
});

test("document state distinguishes idle loading empty ready stale error and unavailable", () => {
  const { app } = makeHarness();
  assert.equal(app.documentLibraryView({ status: "idle", documents: [] }).status, "idle");
  assert.equal(app.documentLibraryView({ status: "loading", documents: [] }).status, "loading");
  assert.equal(app.documentLibraryView({ status: "ready", documents: [] }).status, "empty");
  assert.equal(app.documentLibraryView({ status: "ready", documents: [{ doc_id: "d" }] }).status, "ready");
  const stale = app.documentLibraryView({ status: "error", documents: [{ doc_id: "d" }], error: { status: 503 } });
  assert.equal(stale.status, "stale");
  assert.match(stale.message, /上次数据/);
  assert.equal(stale.showRetry, true);
  const unavailable = app.documentLibraryView({ status: "error", documents: [], error: { status: 503 } });
  assert.equal(unavailable.status, "unavailable");
  assert.doesNotMatch(unavailable.message, /还没有|为空/);
});

test("first document loading is visible and 503 is an inline retryable error", async () => {
  const { app, context, elements } = makeHarness();
  context.renderScope = () => {};
  context.renderHeader = () => {};
  const pending = deferred();
  context.api = () => pending.promise;
  const refresh = app.refreshDocuments();
  assert.equal(elements.get("document-list").getAttribute("aria-busy"), "true");
  assert.match(elements.get("document-list").textContent, /正在读取文档库/);
  pending.reject(Object.assign(new Error("service unavailable"), { status: 503 }));
  await refresh;
  assert.equal(app.state.documentStatus, "error");
  assert.equal(elements.get("document-list").getAttribute("aria-busy"), "false");
  assert.match(elements.get("document-list").textContent, /无法读取文档库/);
  assert.match(elements.get("document-list").textContent, /重试/);
  assert.doesNotMatch(elements.get("document-list").textContent, /还没有索引文档/);
});

test("failed background refresh keeps the previous list and marks it stale", async () => {
  const { app, context, elements } = makeHarness();
  context.renderScope = () => {};
  context.renderHeader = () => {};
  app.state.documents = [{ doc_id: "d1", title: "Keep me" }];
  app.state.documentStatus = "ready";
  context.api = async () => { throw Object.assign(new Error("offline"), { status: 503 }); };
  await app.refreshDocuments();
  assert.equal(app.state.documents[0].doc_id, "d1");
  assert.equal(app.state.documentStatus, "error");
  assert.match(elements.get("document-list").textContent, /Keep me/);
  assert.match(elements.get("document-list").textContent, /显示上次数据/);
});

test("only the latest document request can write state", async () => {
  const { app, context } = makeHarness();
  context.renderScope = () => {};
  context.renderDocuments = () => {};
  context.renderHeader = () => {};
  const first = deferred();
  const second = deferred();
  const requests = [first, second];
  context.api = () => requests.shift().promise;
  const oldRefresh = app.refreshDocuments();
  const newRefresh = app.refreshDocuments();
  second.resolve({ documents: [{ doc_id: "new" }] });
  await newRefresh;
  first.resolve({ documents: [{ doc_id: "old" }] });
  await oldRefresh;
  assert.deepEqual(app.state.documents.map((doc) => doc.doc_id), ["new"]);
});


test("search pending keeps the focused composer connected read-only and restores editing", async () => {
  const { app, context, elements, document } = makeHarness({ conversations: [{ id: "chat_1", title: "新检索", messages: [] }] });
  const pending = deferred();
  context.api = () => pending.promise;
  context.resizeTextarea = () => {};
  const input = elements.get("chat-input");
  input.focus();
  const sending = app.sendMessage("query");
  await Promise.resolve();
  assert.equal(document.activeElement, input);
  assert.equal(input.readOnly, true);
  assert.equal(elements.get("send-button").disabled, true);
  pending.resolve({ evidence: [], summary: {} });
  await sending;
  assert.equal(document.activeElement, input);
  assert.equal(input.readOnly, false);
  assert.equal(elements.get("send-button").disabled, false);
});test("search pending exposes aria-busy and rejects duplicate submission", async () => {
  const { app, context, elements } = makeHarness({ conversations: [{ id: "chat_1", title: "新检索", messages: [] }] });
  const pending = deferred();
  let calls = 0;
  context.api = () => { calls += 1; return pending.promise; };
  context.resizeTextarea = () => {};
  const first = app.sendMessage("query");
  await Promise.resolve();
  assert.equal(calls, 1);
  assert.equal(elements.get("composer").getAttribute("aria-busy"), "true");
  assert.equal(elements.get("send-button").disabled, true);
  assert.match(elements.get("send-button").textContent, /检索中/);
  await app.sendMessage("query");
  assert.equal(calls, 1);
  pending.resolve({ evidence: [], summary: {} });
  await first;
  assert.equal(elements.get("composer").getAttribute("aria-busy"), "false");
  assert.equal(elements.get("send-button").disabled, false);
});

test("search completion never steals focus from the reader", async () => {
  const { app, context, elements, document } = makeHarness({ conversations: [{ id: "chat_1", title: "新检索", messages: [] }] });
  const pending = deferred();
  context.api = () => pending.promise;
  context.resizeTextarea = () => {};
  const reader = document.createElement("button");
  document.body.append(reader);
  reader.focus();
  const sending = app.sendMessage("query");
  await Promise.resolve();
  reader.focus();
  pending.resolve({ evidence: [], summary: {} });
  await sending;
  assert.equal(document.activeElement, reader);
});

test("an old search updates its original conversation but not the active view", async () => {
  const { app, context } = makeHarness({ conversations: [
    { id: "chat_1", title: "one", messages: [] },
    { id: "chat_2", title: "two", messages: [] },
  ] });
  const pending = deferred();
  context.api = () => pending.promise;
  context.resizeTextarea = () => {};
  const sending = app.sendMessage("old query");
  await Promise.resolve();
  app.state.activeConversationId = "chat_2";
  app.state.searchSequence += 1;
  app.state.sending = false;
  pending.resolve({ evidence: [{ citation_id: "cite_old", text: "old" }], summary: {} });
  await sending;
  assert.equal(app.state.conversations[0].messages.at(-1).evidence[0].citation_id, "cite_old");
  assert.equal(app.state.conversations[1].messages.length, 0);
  assert.equal(context.document.querySelectorAll("#messages .message").length, 0);
});

test("copy reports success only for a true clipboard or execCommand result", async () => {
  const { app, context, document } = makeHarness();
  assert.equal(await app.copyTextWithFallback("quote"), "clipboard");
  context.navigator.clipboard.writeText = async () => { throw new Error("denied"); };
  document.execCommand = () => true;
  assert.equal(await app.copyTextWithFallback("quote"), "fallback");
  document.execCommand = () => false;
  await assert.rejects(app.copyTextWithFallback("quote"), /复制失败/);
});

test("failed copy leaves selectable manual text in the content area", async () => {
  const { app, context, document, elements } = makeHarness();
  context.navigator.clipboard.writeText = async () => { throw new Error("denied"); };
  document.execCommand = () => false;
  const evidence = { id: "evidence_1", citation_id: "cite_1", doc_id: "d", title: "Doc", page: 1, text: "quote" };
  const card = new Element("article");
  card.className = "evidence-card";
  card.dataset.evidenceId = evidence.id;
  document.body.append(card);
  elements.get("messages").append(card);
  assert.equal(await app.copyCitation(evidence), false);
  const manual = card.querySelector(".manual-copy");
  assert.ok(manual);
  assert.match(manual.textContent, /手动复制/);
  assert.equal(manual.querySelector("textarea").value, app.citationText(evidence));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.match(elements.get("announcer").textContent, /复制失败/);
});

test("successful copy retry removes the previous manual-copy fallback", async () => {
  const { app, context, document, elements } = makeHarness();
  const evidence = { id: "evidence_1", citation_id: "cite_1", doc_id: "d", title: "Doc", page: 1, text: "quote" };
  const card = new Element("article");
  card.className = "evidence-card";
  card.dataset.evidenceId = evidence.id;
  document.body.append(card);
  elements.get("messages").append(card);
  context.navigator.clipboard.writeText = async () => { throw new Error("denied"); };
  document.execCommand = () => false;
  assert.equal(await app.copyCitation(evidence), false);
  assert.ok(card.querySelector(".manual-copy"));
  context.navigator.clipboard.writeText = async () => undefined;
  assert.equal(await app.copyCitation(evidence), true);
  assert.equal(Boolean(card.querySelector(".manual-copy")), false);
  assert.match(elements.get("toast").textContent, /引用已复制/);
});

test("toast deduplicates visual feedback and never doubles the announcer", () => {
  const { app, elements, frames } = makeHarness();
  app.showToast("same");
  app.showToast("same");
  assert.equal(elements.get("toast").textContent, "same");
  assert.equal(elements.get("toast").dataset.visible, "true");
  assert.equal(elements.get("announcer").textContent, "");
  assert.equal(frames.length, 0);
});

test("upload keeps the dialog open through persistent phases and blocks resubmission", async () => {
  const { app, context, elements } = makeHarness();
  const upload = deferred();
  const polling = deferred();
  context.api = (path) => path === "/upload" ? upload.promise : polling.promise;
  context.pollJob = () => polling.promise;
  context.refreshDocuments = async () => {};
  context.refreshHealth = async () => {};
  const file = { name: "synthetic.pdf", size: 1024 };
  const running = app.uploadFile(file);
  assert.equal(elements.get("upload-dialog").open, true);
  assert.equal(elements.get("confirm-upload").disabled, true);
  assert.match(elements.get("upload-status").textContent, /上传中/);
  await app.uploadFile(file);
  upload.resolve({ job_id: "job_1" });
  await Promise.resolve();
  await Promise.resolve();
  assert.match(elements.get("upload-status").textContent, /索引中/);
  polling.resolve({ status: "completed", result: { status: "indexed", doc_id: "d1", title: "Synthetic" } });
  await running;
  assert.equal(elements.get("upload-dialog").open, true);
  assert.match(elements.get("upload-status").textContent, /已索引/);
  assert.equal(elements.get("confirm-upload").disabled, false);
});

test("upload failure stays inline and can be retried without a false success", async () => {
  const { app, context, elements } = makeHarness();
  context.api = async () => { throw new Error("synthetic upload failure"); };
  await app.uploadFile({ name: "synthetic.pdf", size: 1024 });
  assert.equal(elements.get("upload-dialog").open, true);
  assert.match(elements.get("upload-error").textContent, /synthetic upload failure/);
  assert.equal(elements.get("upload-error").hidden, false);
  assert.doesNotMatch(elements.get("upload-status").textContent, /已索引/);
  context.api = async () => ({ job_id: "job_retry" });
  context.pollJob = async () => ({ status: "completed", result: { status: "indexed", doc_id: "d1" } });
  context.refreshDocuments = async () => {};
  context.refreshHealth = async () => {};
  await app.uploadFile({ name: "synthetic.pdf", size: 1024 });
  assert.equal(app.state.uploadPhase, "success");
  assert.equal(elements.get("upload-error").hidden, true);
  assert.equal(elements.get("upload-status").textContent, "已索引");
});

test("upload busy phases keep focus in the dialog and terminal phases restore submit", async () => {
  for (const outcome of ["error", "success"]) {
    const { app, context, elements, document } = makeHarness();
    const upload = deferred();
    context.api = (path) => {
      if (path !== "/upload") return Promise.resolve({ status: "completed", result: { status: "indexed", doc_id: "d1" } });
      return upload.promise;
    };
    context.pollJob = async () => ({ status: "completed", result: { status: "indexed", doc_id: "d1" } });
    context.refreshDocuments = async () => {};
    context.refreshHealth = async () => {};
    const dialog = elements.get("upload-dialog");
    dialog.showModal();
    elements.get("file-input").focus();
    const running = app.uploadFile({ name: "synthetic.pdf", size: 1024 });
    assert.ok(dialog.contains(document.activeElement), `${outcome}: busy focus stays in the dialog`);
  assert.equal(document.activeElement?.id, "upload-description");
    if (outcome === "error") upload.reject(new Error("synthetic upload failure"));
    else upload.resolve({ job_id: "job_1" });
    await running;
    assert.equal(document.activeElement?.id, "confirm-upload");
    assert.equal(elements.get("confirm-upload").disabled, false);
  }
});

test("overlay layout and autoscroll rules select only intentional transitions", () => {
  const { app } = makeHarness();
  assert.equal(app.overlayLayout(1180).inspector, false);
  assert.equal(app.overlayLayout(1180).sidebar, false);
  assert.equal(app.overlayLayout(1179).inspector, true);
  assert.equal(app.overlayLayout(1179).sidebar, false);
  assert.equal(app.overlayLayout(900).inspector, true);
  assert.equal(app.overlayLayout(900).sidebar, true);
  assert.equal(app.overlayLayout(899).inspector, true);
  assert.equal(app.overlayLayout(899).sidebar, true);
  assert.equal(app.shouldAutoScroll({ reason: "background" }), false);
  assert.equal(app.shouldAutoScroll({ reason: "user" }), true);
  assert.equal(app.shouldAutoScroll({ reason: "result", previousEvidenceCount: 0, nextEvidenceCount: 2 }), true);
  assert.equal(app.shouldAutoScroll({ reason: "result", previousEvidenceCount: 2, nextEvidenceCount: 3 }), false);
});
