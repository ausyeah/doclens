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
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.value = "";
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

  set inert(value) {
    this._inert = Boolean(value);
    for (const child of this.children) child.inert = value;
  }

  get inert() {
    return this._inert === true;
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
  remove() { this.parentElement?.removeChild(this); }
  matches(selector) {
    return String(selector).split(",").map((part) => part.trim()).some((part) => {
      if (part.includes(":not([disabled])") && this.disabled) return false;
      if (part.includes(':not([tabindex="-1"])') && this.tabIndex === -1) return false;
      part = part.replace(/:not\([^)]*\)/g, "");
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
        const actual = attribute.startsWith("data-")
          ? this.dataset[attribute.slice(5).replace(/-([a-z])/g, (_match, letter) => letter.toUpperCase())]
          : this.getAttribute(attribute);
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
  animate(keyframes, options) {
    const animation = { keyframes, options, cancelled: false, cancel() { this.cancelled = true; } };
    this.animations ||= [];
    this.animations.push(animation);
    return animation;
  }

  get [Symbol.for("nodejs.util.inspect.custom")]() {
    return `Element(${this.tagName.toLowerCase()}${this.id ? `#${this.id}` : ""}${this.className ? `.${this.className.replace(/\s+/g, ".")}` : ""})`;
  }
}

function makeHarness({ conversations = [], width = 1440 } = {}) {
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
  make("header", "topbar", "", main);
  make("h1", "chat-title", "", main);
  make("p", "chat-subtitle", "", main);
  make("button", "inspector-toggle", "", main);
  make("section", "chat-scroll", "", main);
  make("div", "empty-state", "", elements.get("chat-scroll"));
  make("h2", "empty-title", "", elements.get("empty-state"));
  make("p", "empty-note", "", elements.get("empty-state"));
  make("div", "messages", "", elements.get("chat-scroll"));
  make("form", "composer", "", main);
  make("textarea", "chat-input", "", elements.get("composer"));
  make("button", "attach-button", "", elements.get("composer"));
  make("select", "doc-scope", "", elements.get("composer"));
  make("button", "send-button", "", elements.get("composer"));
  make("aside", "inspector", "", shell);
  elements.get("inspector").hidden = true;
  make("h2", "inspector-title", "", elements.get("inspector"));
  make("p", "inspector-description", "", elements.get("inspector"));
  make("button", "close-inspector", "", elements.get("inspector"));
  make("div", "inspector-content", "", elements.get("inspector"));
  make("dialog", "upload-dialog");
  make("form", "upload-form", "", elements.get("upload-dialog"));
  make("div", "upload-meta", "", elements.get("upload-form"));
  make("div", "upload-preview", "", elements.get("upload-form"));
  make("div", "upload-status", "", elements.get("upload-form"));
  make("div", "upload-error", "", elements.get("upload-form"));
  make("input", "file-input", "", elements.get("upload-form"));
  make("button", "close-upload", "", elements.get("upload-form"));
  make("button", "cancel-upload", "", elements.get("upload-form"));
  make("button", "confirm-upload", "", elements.get("upload-form"));
  make("label", "file-drop", "file-drop", elements.get("upload-form"));
  const suggestions = make("div", "suggestions", "suggestion-grid");
  for (const query of ["one", "two"]) make("button", "", "", suggestions).dataset.query = query;
  elements.get("empty-state").append(suggestions);
  make("div", "toast");
  make("div", "announcer");
  const document = new Element("document");
  document.documentElement = make("html", "document-element");
  document.body = make("body", "body");
  document.append(document.documentElement);
  document.documentElement.append(document.body);
  document.body.connect(true);
  document.body.append(shell, elements.get("upload-dialog"), elements.get("toast"), elements.get("announcer"));
  document.activeElement = null;
  document.selection = { anchorNode: null, focusNode: null, selectedText: "kept selection" };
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
  const media = { matches: false, addEventListener() {}, removeEventListener() {} };
  const forcedColorsMedia = { matches: false, addEventListener() {}, removeEventListener() {} };
  const window = new Element("window");
  window.innerWidth = width;
  window.innerHeight = 900;
  /* The script asks the browser the same width questions the stylesheet
     asks, so the mock answers them from the viewport under test. */
  window.matchMedia = (query) => {
    if (query.includes("forced-colors")) return forcedColorsMedia;
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    if (!max && !min) return media;
    const current = window.innerWidth;
    return {
      matches: (!max || current <= Number(max[1])) && (!min || current >= Number(min[1])),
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
    requestAnimationFrame: (callback) => { callback(); return 1; },
    cancelAnimationFrame() {},
    getComputedStyle: () => ({ display: "", visibility: "" }),
    crypto: globalThis.crypto,
  });
  const exports = `state, normalizeConversations, renderAll, renderMessages, updateMessage,
    renderInspector, openInspector, closeInspector, openSidebar, closeSidebar,
    syncSidebarAccessibility, syncOverlayAccessibility, overlayLayout, trapFocus,
    focusableElements, escapePriority, syncMotionPreference, playMotion,
    verifyEvidence, toggleTheme, bindEvents, copyCitation, citationText`;
  vm.runInContext(APP_SOURCE.replace(/\ninit\(\);\s*$/, `\nglobalThis.__app = { ${exports} };\n`), context);
  const app = context.__app;
  app.state.conversations = conversations;
  app.state.activeConversationId = conversations[0]?.id || null;
  return { app, context, document, window, elements, media, forcedColorsMedia };
}

function evidenceFixture() {
  return {
    id: "evidence_1",
    citation_id: "cite_1",
    doc_id: "doc_1",
    title: "Synthetic evidence",
    page: 1,
    text: "A stable quote",
    source_kind: "pdf",
    heading_path: ["Section"],
    char_start: 0,
    char_end: 15,
  };
}

function conversationFixture() {
  return {
    id: "chat_1",
    title: "Synthetic chat",
    messages: [{
      id: "msg_1",
      role: "assistant",
      content: "Original answer",
      createdAt: 1,
      toolSteps: [{ id: "step_1", name: "evidence_bundle", status: "completed", detail: "1 条证据", body: "{}" }],
      evidence: [evidenceFixture()],
    }],
  };
}

test("local message updates reuse nodes and preserve focus details selection and scroll", () => {
  const { app, document, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  const article = elements.get("messages").querySelector(".message");
  const details = article.querySelector("details");
  const card = article.querySelector(".evidence-card");
  const copy = card.querySelector(".mini-button");
  details.open = true;
  copy.focus();
  document.selection.anchorNode = card.querySelector("blockquote");
  document.selection.focusNode = document.selection.anchorNode;
  elements.get("chat-scroll").scrollTop = 37;
  app.updateMessage("msg_1", { content: "Updated answer" });
  assert.equal(elements.get("messages").querySelector(".message"), article);
  assert.equal(article.querySelector("details"), details);
  assert.equal(details.open, true);
  assert.equal(article.querySelector(".evidence-card"), card);
  assert.equal(document.activeElement, copy);
  assert.equal(document.getSelection(), document.selection);
  assert.equal(document.getSelection().anchorNode, card.querySelector("blockquote"));
  assert.equal(elements.get("chat-scroll").scrollTop, 37);
});

test("theme and background rerenders do not force the reader to the bottom", () => {
  const { app, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  elements.get("chat-scroll").scrollTop = 42;
  app.toggleTheme();
  app.renderAll();
  assert.equal(elements.get("chat-scroll").scrollTop, 42);
});

test("empty state title entrance plays at most once per session", () => {
  const { app, elements } = makeHarness({ conversations: [{ id: "chat_empty", title: "Synthetic empty chat", messages: [] }] });
  app.state.emptyEntrancePlayed = false;
  const emptyState = elements.get("empty-state");
  app.renderAll();
  assert.equal(emptyState.dataset.entrance, "play");
  assert.equal(app.state.emptyEntrancePlayed, true);
  emptyState.querySelector("h2").dispatchEvent({ type: "animationend" });
  assert.equal(emptyState.dataset.entrance, undefined);
  app.renderAll();
  assert.equal(emptyState.dataset.entrance, undefined);
});

test("inspector overlay is named described modal trapped and restores its opener", () => {
  const { app, document, elements } = makeHarness({ width: 1179 });
  const opener = elements.get("inspector-toggle");
  opener.focus();
  app.openInspector(evidenceFixture(), opener);
  const inspector = elements.get("inspector");
  assert.equal(inspector.hidden, false);
  assert.equal(inspector.getAttribute("role"), "dialog");
  assert.equal(inspector.getAttribute("aria-modal"), "true");
  assert.equal(inspector.getAttribute("aria-labelledby"), "inspector-title");
  assert.equal(inspector.getAttribute("aria-describedby"), "inspector-description");
  assert.equal(document.activeElement, elements.get("close-inspector"));
  assert.equal(elements.get("main-panel").inert, true);
  assert.equal(elements.get("sidebar").inert, true);
  assert.equal(elements.get("inspector-backdrop").hidden, false);
  const focusable = app.focusableElements(inspector);
  const last = focusable.at(-1);
  last.focus();
  const forward = { key: "Tab", shiftKey: false, preventDefault() { this.prevented = true; } };
  app.trapFocus(forward, inspector);
  assert.equal(forward.prevented, true);
  assert.equal(document.activeElement, focusable[0]);
  focusable[0].focus();
  const backward = { key: "Tab", shiftKey: true, preventDefault() { this.prevented = true; } };
  app.trapFocus(backward, inspector);
  assert.equal(backward.prevented, true);
  assert.equal(document.activeElement, last);
  app.closeInspector();
  assert.equal(document.activeElement, opener);
  assert.equal(elements.get("main-panel").inert, false);
  assert.equal(elements.get("inspector-backdrop").hidden, true);
});

test("inspector remains non-modal beside the reader at 1180px", () => {
  const { app, elements } = makeHarness({ width: 1180 });
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  const inspector = elements.get("inspector");
  assert.equal(inspector.getAttribute("role"), null);
  assert.equal(inspector.getAttribute("aria-modal"), null);
  assert.equal(elements.get("inspector-backdrop").hidden, true);
  assert.equal(elements.get("main-panel").inert, false);
  assert.equal(elements.get("sidebar").inert, false);
});

test("inspector reconciles an HTMLCollection-like live children collection", () => {
  const { app, elements } = makeHarness();
  const container = elements.get("inspector-content");
  const collectionValues = { children: [], childNodes: [] };
  const append = container.append;
  const insertBefore = container.insertBefore;
  const removeChild = container.removeChild;
  const mutableChildren = [];
  collectionValues.children = mutableChildren;
  let currentChildren = mutableChildren;
  const liveChildren = () => ({
    get length() { return currentChildren.length; },
    item(index) { return currentChildren[index] || null; },
    [Symbol.iterator]: function* () { yield* currentChildren; },
  });
  collectionValues.childNodes = liveChildren();
  container.children = mutableChildren;
  delete container.children;
  Object.defineProperty(container, "children", {
    configurable: true,
    get: liveChildren,
    set(value) {
      for (const child of mutableChildren) {
        if (!value.includes(child)) {
          child.parentElement = null;
          child.connect(false);
        }
      }
      mutableChildren.splice(0, mutableChildren.length, ...value);
    },
  });
  Object.defineProperty(container, "childNodes", { configurable: true, get: liveChildren });
  container.append = (...nodes) => {
    for (const node of nodes) {
      if (node.parentElement) node.parentElement.removeChild(node);
      node.parentElement = container;
      node.ownerDocument = container.ownerDocument;
      currentChildren.push(node);
      node.connect(true);
    }
  };
  container.insertBefore = (node, reference) => {
    if (!reference) return container.append(node);
    if (node.parentElement) node.parentElement.removeChild(node);
    const index = currentChildren.indexOf(reference);
    if (index < 0) return container.append(node);
    node.parentElement = container;
    node.ownerDocument = container.ownerDocument;
    currentChildren.splice(index, 0, node);
    node.connect(true);
    return node;
  };
  container.removeChild = (node) => {
    currentChildren.splice(currentChildren.indexOf(node), 1);
    node.parentElement = null;
    node.connect(false);
  };
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  assert.ok(container.querySelector(".inspector-section"));
  assert.ok(container.querySelector(".inspector-actions"));
  assert.ok(container.querySelector(".source-panel"));
  app.renderInspector();
  assert.ok(container.querySelector(".inspector-section"));
  assert.ok(container.querySelector(".inspector-actions"));
  assert.ok(container.querySelector(".source-panel"));
});

test("mobile sidebar traps focus and returns it to the menu button", () => {
  const { app, document, elements } = makeHarness({ width: 390 });
  app.openSidebar();
  const sidebar = elements.get("sidebar");
  assert.equal(sidebar.getAttribute("role"), "dialog");
  assert.equal(sidebar.getAttribute("aria-modal"), "true");
  assert.equal(elements.get("main-panel").inert, true);
  assert.equal(document.activeElement, elements.get("new-chat"));
  const focusable = app.focusableElements(sidebar);
  focusable[0].focus();
  app.trapFocus({ key: "Tab", shiftKey: true, preventDefault() { this.prevented = true; } }, sidebar);
  assert.equal(document.activeElement, focusable.at(-1));
  app.closeSidebar();
  assert.equal(document.activeElement, elements.get("menu-button"));
  assert.equal(elements.get("main-panel").inert, false);
  assert.equal(sidebar.inert, true);
  assert.equal(elements.get("mobile-backdrop").hidden, true);
});

test("escape priority is PDF native dialog then upload then inspector then sidebar", () => {
  const { app, document, elements } = makeHarness({ width: 390 });
  app.bindEvents();
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  app.openSidebar();
  const pdf = new Element("dialog", "pdf-viewer");
  document.body.append(pdf);
  elements.set("pdf-viewer", pdf);
  pdf.open = true;
  elements.get("upload-dialog").open = true;
  const escape = () => document.dispatchEvent({ type: "keydown", key: "Escape", preventDefault() {} });
  assert.equal(app.escapePriority(), "pdf");
  escape();
  assert.equal(elements.get("inspector").hidden, false);
  assert.equal(elements.get("app-shell").dataset.sidebar, undefined);
  pdf.open = false;
  assert.equal(app.escapePriority(), "upload");
  escape();
  assert.equal(elements.get("inspector").hidden, false);
  elements.get("upload-dialog").open = false;
  assert.equal(app.escapePriority(), "inspector");
  escape();
  assert.equal(elements.get("inspector").hidden, true);
  app.openSidebar();
  assert.equal(elements.get("app-shell").dataset.sidebar, "open");
  assert.equal(app.escapePriority(), "sidebar");
  escape();
  assert.equal(elements.get("app-shell").dataset.sidebar, undefined);
  assert.equal(app.escapePriority(), null);
});

test("cross-breakpoint reconciliation never leaves focus inside inert content", () => {
  const { app, document, elements, window } = makeHarness({ width: 390 });
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  app.openSidebar();
  assert.equal(document.activeElement, elements.get("close-inspector"));
  window.innerWidth = 901;
  app.syncOverlayAccessibility();
  assert.equal(elements.get("inspector").getAttribute("aria-modal"), "true");
  assert.equal(elements.get("inspector").inert, false);
  assert.equal(elements.get("main-panel").inert, true);
  assert.equal(elements.get("sidebar").inert, true);
  assert.equal(elements.get("app-shell").dataset.sidebar, undefined);
  assert.equal(elements.get("mobile-backdrop").hidden, true);
  assert.equal(document.activeElement, elements.get("close-inspector"));
  app.closeInspector(false);
  window.innerWidth = 390;
  app.openSidebar();
  elements.get("new-chat").focus();
  app.syncOverlayAccessibility();
  assert.equal(elements.get("main-panel").inert, true);
  assert.equal(elements.get("sidebar").inert, false);
  assert.equal(elements.get("mobile-backdrop").hidden, false);
  assert.equal(document.activeElement, elements.get("new-chat"));
  window.innerWidth = 901;
  app.syncOverlayAccessibility();
  assert.equal(elements.get("main-panel").inert, false);
  assert.equal(elements.get("mobile-backdrop").hidden, true);
  assert.equal(document.activeElement, elements.get("menu-button"));
});

test("manual copy text survives inspector reconciliation", async () => {
  const { app, context, document, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  context.navigator.clipboard.writeText = async () => { throw new Error("denied"); };
  document.execCommand = () => false;
  assert.equal(await app.copyCitation(evidenceFixture()), false);
  app.renderInspector();
  const manual = elements.get("inspector-content").querySelector(".manual-copy");
  assert.ok(manual);
  assert.equal(manual.querySelector("textarea").value, app.citationText(evidenceFixture()));
});

test("detached verify completion cannot mutate a replacement action button", async () => {
  const { app, context, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  const oldButton = elements.get("inspector-content").querySelectorAll("button")[1];
  let resolveRequest;
  context.api = () => new Promise((resolve) => { resolveRequest = resolve; });
  const verifying = app.verifyEvidence(app.state.selectedEvidence, oldButton);
  app.renderInspector();
  const replacement = elements.get("inspector-content").querySelectorAll("button")[1];
  assert.notEqual(replacement, oldButton);
  resolveRequest({ status: "verified", checks: { quote: true }, warnings: [] });
  await verifying;
  assert.equal(oldButton.isConnected, false);
  assert.equal(oldButton.disabled, true);
  assert.equal(oldButton.textContent, "校验中…");
  assert.equal(replacement.disabled, false);
  assert.equal(replacement.textContent, "重新校验");
});

test("verify completion restores focus lost when its action button becomes disabled", async () => {
  const { app, context, document, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  const oldButton = elements.get("inspector-content").querySelectorAll("button")[1];
  const evidence = app.state.selectedEvidence;
  let resolveRequest;
  context.api = () => new Promise((resolve) => { resolveRequest = resolve; });
  oldButton.focus();
  const verifying = app.verifyEvidence(evidence, oldButton);
  assert.equal(oldButton.disabled, true);
  assert.equal(await app.verifyEvidence(evidence, oldButton), undefined);
  document.activeElement = document.body;
  resolveRequest({ status: "verified", checks: { quote: true }, warnings: [] });
  await verifying;
  const replacement = elements.get("inspector-content").querySelectorAll("button")[1];
  assert.ok(replacement !== oldButton, "the verify action must have a replacement node");
  assert.equal(replacement.disabled, false);
  assert.equal(replacement.textContent, "重新校验");
  assert.ok(document.activeElement === replacement, `expected replacement focus, got ${document.activeElement?.tagName}#${document.activeElement?.id}`);
});

test("verify completion does not steal focus moved elsewhere while pending", async () => {
  const { app, context, document, elements } = makeHarness({ conversations: [conversationFixture()] });
  app.renderAll();
  app.openInspector(evidenceFixture(), elements.get("inspector-toggle"));
  const button = elements.get("inspector-content").querySelectorAll("button")[1];
  const evidence = app.state.selectedEvidence;
  let resolveRequest;
  context.api = () => new Promise((resolve) => { resolveRequest = resolve; });
  button.focus();
  const verifying = app.verifyEvidence(evidence, button);
  document.activeElement = document.body;
  const close = elements.get("close-inspector");
  close.focus();
  resolveRequest({ status: "verified", checks: { quote: true }, warnings: [] });
  await verifying;
  assert.ok(document.activeElement === close, "focus moved by the user must remain on the close control");
});

test("runtime reduced motion cancels WAAPI and immediately applies final state", () => {
  const { app, elements, media, context } = makeHarness();
  app.syncMotionPreference(false);
  const panel = elements.get("inspector");
  app.playMotion(panel, [
    { opacity: 0, transform: "translateX(12px)" },
    { opacity: 1, transform: "translateX(0)" },
  ], { duration: 180 });
  assert.equal(panel.animations.length, 1);
  media.matches = true;
  app.syncMotionPreference(true);
  assert.equal(panel.animations[0].cancelled, true);
  assert.equal(panel.style.opacity, "1");
  assert.equal(panel.style.transform, "none");
  assert.equal(context.document.documentElement.dataset.motion, "reduce");
  app.playMotion(panel, [{ opacity: 0 }, { opacity: 1 }], { duration: 180 });
  assert.equal(panel.animations.length, 1);
});

test("forced colors suppress WAAPI before and after runtime activation", () => {
  const { app, elements, context } = makeHarness();
  const panel = elements.get("inspector");
  app.syncMotionPreference(false, true);
  app.playMotion(panel, [
    { opacity: 0, transform: "translateX(12px)" },
    { opacity: 1, transform: "translateX(0)" },
  ], { duration: 180 });
  assert.equal(panel.animations, undefined);
  assert.equal(context.document.documentElement.dataset.motion, "full");
  app.syncMotionPreference(false, false);
  app.playMotion(panel, [
    { opacity: 0, transform: "translateX(12px)" },
    { opacity: 1, transform: "translateX(0)" },
  ], { duration: 180 });
  assert.equal(panel.animations.length, 1);
  app.syncMotionPreference(false, true);
  assert.equal(panel.animations[0].cancelled, true);
  assert.equal(panel.style.opacity, "1");
  assert.equal(panel.style.transform, "none");
  app.playMotion(panel, [{ opacity: 0 }, { opacity: 1 }], { duration: 180 });
  assert.equal(panel.animations.length, 1);
});
