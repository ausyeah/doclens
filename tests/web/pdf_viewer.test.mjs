import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import {
  PdfHighlightViewer,
  clearHighlights,
  fetchPdfDocument,
  pageGeometry,
  paintHighlights,
} from "../../src/doclens/web/pdf-viewer.js";
import { PDF_COORDINATE_SPACE } from "../../src/doclens/web/pdf-highlight.js";

const BYTES = new TextEncoder().encode("%PDF-1.4\nsynthetic test bytes\n%%EOF\n");
const HASH = createHash("sha256").update(BYTES).digest("hex");

class Element {
  constructor(tag = "div", id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.style = { setProperty() {} };
    this.style.display = "";
    this.style.visibility = "";
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this.hidden = false;
    this.disabled = false;
    this.tabIndex = -1;
    this.open = false;
    this.className = "";
    this.textContent = "";
    this.isConnected = true;
    this.rect = { width: 640, left: 0, right: 640, top: 0, bottom: 800 };
    this.classList = {
      contains: (value) => this.className.split(/\s+/).includes(value),
      add: (value) => { this.className = `${this.className} ${value}`.trim(); },
    };
  }

  append(...nodes) {
    for (const node of nodes) {
      node.parentElement = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parentElement = null;
    this.children = [];
    this.append(...nodes);
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "tabindex") this.tabIndex = Number(value);
  }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, listener) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(listener);
  }
  removeEventListener(name, listener) {
    this.listeners.set(name, (this.listeners.get(name) || []).filter((item) => item !== listener));
  }
  dispatchEvent(event) {
    if (event.target == null) event.target = this;
    for (let node = this; node; node = node.parentElement) {
      for (const listener of node.listeners.get(event.type) || []) listener(event);
      if (event.cancelBubble) break;
    }
    return true;
  }
  click() { this.dispatchEvent({ type: "click", target: this }); }
  focus() {
    this.focused = true;
    if (globalThis.document) globalThis.document.activeElement = this;
  }
  getBoundingClientRect() { return this.rect; }
  getClientRects() {
    for (let node = this; node; node = node.parentElement) {
      if (node.hidden || node.getAttribute("hidden") !== null || node.style.display === "none"
        || node.style.visibility === "hidden" || node.style.visibility === "collapse") return [];
    }
    return [this.rect];
  }
  getContext() { return { synthetic: true }; }
  get href() { return this.getAttribute("href"); }
  set href(value) { this.setAttribute("href", value); }
  set hidden(value) {
    if (value) this.setAttribute("hidden", "");
    else this.removeAttribute("hidden");
  }
  get hidden() { return this.getAttribute("hidden") !== null; }
  querySelector(selector) {
    const wanted = selector.startsWith(".") ? selector.slice(1) : selector.slice(1);
    const visit = (node) => {
      if (wanted.startsWith("#") && node.id === wanted.slice(1)) return node;
      if (node.classList.contains(wanted)) return node;
      for (const child of node.children) {
        const found = visit(child);
        if (found) return found;
      }
      return null;
    };
    return visit(this);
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
  matches(selector) {
    return String(selector).split(",").map((part) => part.trim()).some((part) => {
      if (part === ":disabled") return this.disabled;
      if (part.startsWith(".")) return this.classList.contains(part.slice(1));
      if (part.startsWith("#")) return this.id === part.slice(1);
      const match = part.match(/^([a-z][\w-]*)?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/i);
      if (!match) return false;
      const [, tag, attribute, value] = match;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (!attribute) return true;
      const actual = this.getAttribute(attribute);
      return value === undefined ? actual !== null : actual === value;
    });
  }
  closest(selector) {
    for (let node = this; node; node = node.parentElement) {
      if (node.matches(selector)) return node;
    }
    return null;
  }
  contains(node) {
    for (let current = node; current; current = current.parentElement) {
      if (current === this) return true;
    }
    return false;
  }
}

function makeLocator(patch = {}) {
  return {
    schema_version: 1,
    coordinate_space: PDF_COORDINATE_SPACE,
    locator_id: "loc_0123456789abcdef01234567",
    doc_id: "0123456789abcdef",
    content_sha256: HASH,
    page: 2,
    page_width: 600,
    page_height: 400,
    rotation: 0,
    provenance: "native_text",
    bbox: [30, 50, 300, 80],
    bbox_valid: true,
    normalized_bbox: [0.05, 0.125, 0.5, 0.2],
    ordinal: 0,
    page_url: "/documents/0123456789abcdef/source#page=2",
    ...patch,
  };
}

function evidenceFor(locator, patch = {}) {
  return {
    doc_id: locator?.doc_id || "0123456789abcdef",
    page: locator?.page || 2,
    citation_id: "cite_synthetic",
    title: "Synthetic PDF",
    text: "Synthetic evidence quote",
    locator,
    ...patch,
  };
}

function makeHarness({ rotation = 0 } = {}) {
  const pageContainer = new Element("div", "pdf-viewer-page");
  pageContainer.hidden = true;
  const canvas = new Element("canvas", "pdf-viewer-canvas");
  const highlightLayer = new Element("div", "pdf-viewer-highlights");
  highlightLayer.className = "pdf-highlight-layer";
  pageContainer.append(canvas, highlightLayer);
  const stage = new Element("div", "pdf-viewer-stage");
  stage.rect = { width: 640, left: 0, right: 640, top: 0, bottom: 800 };
  stage.append(pageContainer);
  const controls = {
    close: new Element("button"),
    clear: new Element("button"),
    retry: new Element("button"),
    heading: new Element("h2"),
    title: new Element("h3"),
    subtitle: new Element("p"),
    quote: new Element("blockquote"),
    citation: new Element("dd"),
    locator: new Element("dd"),
    hash: new Element("dd"),
    status: new Element("p"),
    error: new Element("div"),
    warning: new Element("div"),
    pageText: new Element("pre"),
    placeholder: new Element("p"),
    pageLabel: new Element("strong"),
    pageCount: new Element("span"),
    pageCanvas: canvas,
    fallbackLink: new Element("a"),
  };
  const dialog = new Element("dialog", "pdf-viewer");
  controls.close.tabIndex = 0;
  controls.clear.tabIndex = 0;
  controls.retry.tabIndex = 0;
  controls.fallbackLink.tabIndex = 0;
  controls.fallbackLink.setAttribute("href", "/documents/0123456789abcdef/source#page=2");
  controls.pageText.tabIndex = 0;
  controls.pageText.setAttribute("tabindex", "0");
  controls.heading.tabIndex = -1;
  dialog.append(
    controls.heading,
    controls.close,
    controls.clear,
    controls.retry,
    controls.fallbackLink,
    controls.pageText,
  );
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => {
    dialog.open = false;
    dialog.dispatchEvent({ type: "close" });
  };
  const windowValue = new Element("window");
  windowValue.innerHeight = 900;
  windowValue.devicePixelRatio = 2;
  windowValue.addEventListener("resize", () => {});
  windowValue.removeEventListener = () => {};
  windowValue.matchMedia = () => null;
  const viewer = new PdfHighlightViewer({
    dialog, controls, canvas, pageContainer, highlightLayer, pageText: controls.pageText, windowValue,
  });
  return { viewer, dialog, controls, canvas, pageContainer, highlightLayer, windowValue };
}

function installDomEnvironment() {
  const originalDocument = globalThis.document;
  const originalGetComputedStyle = globalThis.getComputedStyle;
  globalThis.document = {
    title: "DocLens",
    activeElement: null,
    createElement: (tag) => new Element(tag),
  };
  globalThis.getComputedStyle = (element) => ({
    display: element.style.display || "",
    visibility: element.style.visibility || "",
    paddingLeft: "0",
    paddingRight: "0",
  });
  return () => {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    if (originalGetComputedStyle === undefined) delete globalThis.getComputedStyle;
    else globalThis.getComputedStyle = originalGetComputedStyle;
  };
}

function focusableElements(dialog) {
  return dialog.querySelectorAll(
    'a[href], button, input, select, textarea, iframe, object, embed, summary, [contenteditable="true"], [tabindex]',
  ).filter((element) => element.tabIndex >= 0 && !element.matches(":disabled")
    && !element.closest("[inert]") && element.getClientRects().length > 0
    && getComputedStyle(element).display !== "none"
    && !["hidden", "collapse"].includes(getComputedStyle(element).visibility));
}

function pressTab(dialog, { shiftKey = false, ctrlKey = false, altKey = false, metaKey = false } = {}) {
  const active = globalThis.document.activeElement;
  const event = {
    type: "keydown",
    key: "Tab",
    shiftKey,
    ctrlKey,
    altKey,
    metaKey,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  };
  Object.defineProperty(event, "target", { value: active });
  if (dialog.contains(active)) active.dispatchEvent(event);
  const plainTab = !ctrlKey && !altKey && !metaKey;
  if (!event.defaultPrevented && plainTab) {
    const elements = focusableElements(dialog);
    const index = elements.indexOf(active);
    let next = null;
    if (shiftKey) next = elements[index <= 0 ? elements.length - 1 : index - 1];
    else next = elements[index < 0 || index === elements.length - 1 ? 0 : index + 1];
    if (next) next.focus();
    else globalThis.document.activeElement = null;
  }
  return event;
}

function makeFocusHarness() {
  const restore = installDomEnvironment();
  const harness = makeHarness();
  harness.dialog.showModal();
  harness.controls.heading.focus();
  return { ...harness, restore };
}

function mockPdf(pagePatch = {}, documentPatch = {}) {
  const renders = [];
  const pages = [];
  let destroyCount = 0;
  const page = {
    rotate: 0,
    getViewport: ({ scale }) => ({ width: 600 * scale, height: 400 * scale }),
    render: (args) => {
      let finish;
      let fail;
      const task = {
        promise: new Promise((resolve, reject) => { finish = resolve; fail = reject; }),
        cancel: () => {
          const error = new Error("cancelled");
          error.name = "RenderingCancelledException";
          fail(error);
        },
      };
      renders.push({ args, finish, fail });
      return task;
    },
    ...pagePatch,
  };
  const pdfDocument = {
    numPages: 3,
    getPage: async (pageNumber) => { pages.push(pageNumber); return page; },
    get destroyCount() { return destroyCount; },
    ...documentPatch,
  };
  const loadingTask = {
    promise: Promise.resolve(pdfDocument),
    destroy: async () => { destroyCount += 1; },
  };
  const pdfjs = {
    GlobalWorkerOptions: {},
    getDocument: () => loadingTask,
  };
  return { pdfjs, pdfDocument, loadingTask, page, renders, pages };
}

test("overlay uses visible top-left percentages and offsets numbered markers", () => {
  const originalDocument = globalThis.document;
  globalThis.document = { createElement: (tag) => new Element(tag) };
  try {
    const container = new Element("div");
    const layer = new Element("div");
    layer.className = "pdf-highlight-layer";
    container.append(layer);
    const first = makeLocator();
    const second = makeLocator({
      locator_id: "loc_fedcba9876543210fedcba98",
      bbox: [60, 120, 240, 240],
      normalized_bbox: [0.1, 0.3, 0.4, 0.6],
    });
    const boxes = paintHighlights(container, [first, second]);
    assert.equal(boxes.length, 2);
    assert.equal(layer.children.length, 2);
    const firstBox = layer.children[0].querySelector(".pdf-highlight-box");
    const secondBox = layer.children[1].querySelector(".pdf-highlight-box");
    assert.equal(firstBox.style.left, "5%");
    assert.equal(firstBox.style.top, "12.5%");
    assert.equal(firstBox.style.width, "45%");
    assert.equal(firstBox.style.height, "7.5%");
    assert.equal(layer.children[0].querySelector(".pdf-highlight-marker").textContent, "1");
    assert.equal(layer.children[1].querySelector(".pdf-highlight-marker").textContent, "2");
    assert.equal(secondBox.style.left, "10%");
    assert.equal(secondBox.style.top, "30%");
    assert.equal(secondBox.style.width, "30%");
    assert.equal(secondBox.style.height, "30%");
    clearHighlights(container);
    assert.equal(layer.children.length, 0);
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
  }
});

test("page geometry refuses double rotation and mismatched aspect ratios", () => {
  const rotated = { width: 400, height: 600 };
  assert.equal(pageGeometry({
    rotate: 90,
    getViewport: () => rotated,
  }, makeLocator({ rotation: 90, page_width: 400, page_height: 600 })).matches, true);
  assert.equal(pageGeometry({
    rotate: 0,
    getViewport: () => ({ width: 600, height: 400 }),
  }, makeLocator({ rotation: 90, page_width: 400, page_height: 600 })).matches, false);
});

test("binary source fetch maps 404 and 409 without rendering bytes", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response("missing", { status: 404 });
    await assert.rejects(fetchPdfDocument({ path: "/documents/x/source", expectedHash: HASH }), { code: "source_unavailable" });
    globalThis.fetch = async () => new Response(JSON.stringify({ reason: "source_changed_since_index" }), { status: 409 });
    await assert.rejects(fetchPdfDocument({ path: "/documents/x/source", expectedHash: HASH }), { code: "source_changed" });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("binary source fetch rejects wrong MIME and mismatched hashes before loading", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response("not a PDF", { headers: { "Content-Type": "text/html" } });
    await assert.rejects(fetchPdfDocument({
      path: "/documents/x/source",
      expectedHash: "b".repeat(64),
    }), { code: "source_mime_invalid" });
    globalThis.fetch = async () => new Response(BYTES, { headers: { "Content-Type": "application/pdf" } });
    await assert.rejects(fetchPdfDocument({ path: "/documents/x/source", expectedHash: "b".repeat(64) }), { code: "source_changed" });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("document loader refuses renderer modules without the required API", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(BYTES, { headers: { "Content-Type": "application/pdf" } });
  try {
    await assert.rejects(fetchPdfDocument({
      path: "/documents/0123456789abcdef/source",
      expectedHash: HASH,
      loadRenderer: async () => ({ version: "synthetic-incomplete" }),
    }), {
      code: "renderer_unavailable",
      message: /模块接口不完整/,
    });

    const mock = mockPdf();
    const loaded = await fetchPdfDocument({
      path: "/documents/0123456789abcdef/source",
      expectedHash: HASH,
      loadRenderer: async () => mock.pdfjs,
    });
    assert.equal(loaded.pdfDocument, mock.pdfDocument);
    assert.equal(mock.pdfjs.GlobalWorkerOptions.workerSrc, "/ui/pdf.worker.mjs");
    await loaded.destroy();
    assert.equal(mock.pdfDocument.destroyCount, 1);

    await assert.rejects(fetchPdfDocument({
      path: "/documents/0123456789abcdef/source",
      expectedHash: HASH,
      loadRenderer: async () => { throw new Error("missing module"); },
    }), {
      code: "renderer_unavailable",
      message: /missing module/,
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("viewer opens the selected page, paints once, clears, and restores focus", async () => {
  const originalDocument = globalThis.document;
  const originalFetch = globalThis.fetch;
  const mock = mockPdf();
  globalThis.document = {
    title: "DocLens",
    activeElement: null,
    createElement: (tag) => new Element(tag),
  };
  globalThis.fetch = async (path) => {
    if (path === "/read") return Response.json({ text: "Synthetic page text" });
    return new Response(BYTES, { headers: { "Content-Type": "application/pdf" } });
  };
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    viewer.fetchDocument = async () => ({ ...mock, destroy: mock.loadingTask.destroy });
    viewer.render = async () => {
      viewer.geometryMatches = true;
      viewer.paintCurrentPage();
      viewer.highlightCount = viewer.currentLocators.length;
      viewer.updateCanvasName();
    };
    const invoker = new Element("button");
    invoker.focus = () => { invoker.focused = true; };
    viewer.open(evidenceFor(makeLocator()), invoker);
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.deepEqual(mock.pages, [2]);
    assert.equal(harness.dialog.open, true);
    assert.equal(harness.highlightLayer.children.length, 1);
    assert.equal(harness.controls.clear.getAttribute("aria-pressed"), "true");
    assert.match(harness.controls.pageCanvas.getAttribute("aria-label"), /1 个/);
    harness.controls.clear.click();
    assert.equal(harness.highlightLayer.children.length, 0);
    assert.match(harness.controls.status.textContent, /已清除/);
    viewer.close();
    assert.equal(invoker.focused, true);
    assert.equal(harness.highlightLayer.children.length, 0);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(mock.pdfDocument.destroyCount, 1);
  } finally {
    globalThis.document = originalDocument;
    globalThis.fetch = originalFetch;
  }
});

test("missing locator and invalid page show readable fallback with retry enabled", async () => {
  const originalDocument = globalThis.document;
  const originalFetch = globalThis.fetch;
  let readCount = 0;
  globalThis.document = {
    title: "DocLens",
    activeElement: null,
    createElement: (tag) => new Element(tag),
  };
  globalThis.fetch = async () => {
    readCount += 1;
    return Response.json({ text: "Page text fallback" });
  };
  try {
    for (const locator of [null, makeLocator({ page: 4 })]) {
      const harness = makeHarness();
      const evidence = evidenceFor(locator);
      if (locator) evidence.page = 4;
      harness.viewer.open(evidence, new Element("button"));
      await new Promise((resolve) => setTimeout(resolve, 10));
      assert.equal(harness.controls.error.hidden, false);
      assert.equal(harness.controls.retry.disabled, false);
      assert.equal(harness.controls.quote.textContent, evidence.text);
      assert.equal(harness.controls.pageText.textContent, "Page text fallback");
      assert.equal(harness.controls.fallbackLink.hidden, true);
      assert.match(harness.controls.placeholder.textContent, /未显示 PDF 页面/);
      harness.viewer.close();
    }
    assert.equal(readCount, 2);
  } finally {
    globalThis.document = originalDocument;
    globalThis.fetch = originalFetch;
  }
});

test("retry resets stale warnings, errors, page counts, and highlights", async () => {
  const originalDocument = globalThis.document;
  const originalFetch = globalThis.fetch;
  globalThis.document = {
    title: "DocLens",
    activeElement: null,
    createElement: (tag) => new Element(tag),
  };
  globalThis.fetch = async (path) => path === "/read"
    ? Response.json({ text: "Page text fallback" })
    : new Response(BYTES, { headers: { "Content-Type": "application/pdf" } });
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    const mock = mockPdf();
    viewer.fetchDocument = async () => ({ ...mock, destroy: mock.loadingTask.destroy });
    viewer.open(evidenceFor(makeLocator()), new Element("button"));
    await new Promise((resolve) => setTimeout(resolve, 10));
    const retry = viewer.open.bind(viewer);
    const loadError = Object.assign(new Error("Temporary render failure"), { code: "renderer_unavailable" });
    viewer.showRenderFailure(loadError.message);
    harness.controls.warning.hidden = false;
    harness.controls.warning.append(new Element("span", "", "stale geometry warning"));
    harness.controls.pageCount.textContent = "共 3 页";
    harness.controls.placeholder.textContent = "stale placeholder";
    harness.controls.retry.click();
    assert.equal(harness.controls.warning.hidden, true);
    assert.equal(harness.controls.warning.children.length, 0);
    assert.equal(harness.controls.pageCount.textContent, "");
    assert.equal(harness.controls.placeholder.textContent, "正在加载 PDF 页面。加载期间可阅读证据原文和页面文本。");
    assert.equal(harness.controls.error.hidden, true);
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.equal(harness.controls.pageCount.textContent, "共 3 页");
    assert.equal(mock.pages.length, 2);
    assert.equal(typeof retry, "function");
    viewer.close();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(mock.pdfDocument.destroyCount, 2);
  } finally {
    globalThis.document = originalDocument;
    globalThis.fetch = originalFetch;
  }
});

test("geometry mismatch keeps the page visible but suppresses highlights", async () => {
  const originalDocument = globalThis.document;
  const originalGetComputedStyle = globalThis.getComputedStyle;
  const mock = mockPdf({ getViewport: () => ({ width: 800, height: 400 }) });
  globalThis.document = {
    title: "DocLens",
    activeElement: null,
    createElement: (tag) => new Element(tag),
  };
  globalThis.getComputedStyle = () => ({ paddingLeft: "0", paddingRight: "0" });
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    viewer.pdfjs = mock.pdfjs;
    viewer.pdfDocument = mock.pdfDocument;
    viewer.destroyDocument = mock.loadingTask.destroy;
    viewer.pdfPage = mock.page;
    viewer.locators = [makeLocator()];
    viewer.currentPage = 2;
    viewer.evidence = evidenceFor(makeLocator());
    viewer.dialog.showModal();
    const renderPromise = viewer.render();
    mock.renders[0].finish();
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(harness.pageContainer.hidden, false);
    assert.equal(harness.controls.warning.hidden, false);
    assert.equal(harness.highlightLayer.children.length, 0);
    assert.match(harness.controls.status.textContent, /未绘制高亮/);
    viewer.close();
  } finally {
    globalThis.document = originalDocument;
    globalThis.getComputedStyle = originalGetComputedStyle;
  }
});

test("dispose removes control and dialog listeners without closing another session", () => {
  const originalDocument = globalThis.document;
  globalThis.document = { title: "DocLens", activeElement: null, createElement: (tag) => new Element(tag) };
  try {
    const harness = makeHarness();
    harness.viewer.dispose();
    harness.dialog.showModal();
    assert.equal(harness.dialog.open, true);
    harness.controls.close.click();
    assert.equal(harness.dialog.open, true);
    assert.equal(harness.dialog.listeners.get("close").length, 0);
    assert.equal(harness.dialog.listeners.get("cancel").length, 0);
    assert.equal(harness.controls.close.listeners.get("click").length, 0);
  } finally {
    globalThis.document = originalDocument;
  }
});

test("dialog traps forward and reverse Tab focus and wraps at both boundaries", () => {
  const harness = makeFocusHarness();
  try {
    const { dialog, controls } = harness;
    const expected = [controls.close, controls.clear, controls.retry, controls.fallbackLink, controls.pageText];
    assert.equal(document.activeElement, controls.heading);
    assert.equal(globalThis.document.activeElement, controls.heading);
    for (let cycle = 0; cycle < 2; cycle += 1) {
      for (const control of expected) {
        const event = pressTab(dialog);
        assert.equal(document.activeElement, control,
          `forward cycle ${cycle}: focusable=${focusableElements(dialog).map((element) => element.tagName).join(",")}`);
        assert.equal(event.defaultPrevented, true);
      }
      pressTab(dialog);
      assert.equal(document.activeElement, controls.close);
      for (const control of [...expected].reverse()) {
        const event = pressTab(dialog, { shiftKey: true });
        assert.equal(event.defaultPrevented, true);
        assert.equal(document.activeElement, control);
      }
      const event = pressTab(dialog, { shiftKey: true });
      assert.equal(event.defaultPrevented, true);
      assert.equal(document.activeElement, controls.pageText);
    }
    controls.heading.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.close);
    controls.heading.focus();
    pressTab(dialog, { shiftKey: true });
    assert.equal(document.activeElement, controls.pageText);
    assert.equal(dialog.open, true);
  } finally {
    harness.viewer.dispose();
    harness.restore();
  }
});

test("dialog focus trap accepts iterable NodeList collections without array helpers", () => {
  const harness = makeFocusHarness();
  try {
    const { dialog, controls } = harness;
    const querySelectorAll = dialog.querySelectorAll.bind(dialog);
    dialog.querySelectorAll = (selector) => {
      const elements = querySelectorAll(selector);
      const collection = { length: elements.length };
      for (let index = 0; index < elements.length; index += 1) collection[index] = elements[index];
      collection[Symbol.iterator] = function* () { yield* elements; };
      return collection;
    };
    const expected = [controls.close, controls.clear, controls.retry, controls.fallbackLink, controls.pageText];
    for (const control of expected) {
      const event = pressTab(dialog);
      assert.equal(event.defaultPrevented, true);
      assert.equal(document.activeElement, control);
    }
    const wrap = pressTab(dialog);
    assert.equal(wrap.defaultPrevented, true);
    assert.equal(document.activeElement, controls.close);
    for (const control of [...expected].reverse()) {
      const event = pressTab(dialog, { shiftKey: true });
      assert.equal(event.defaultPrevented, true);
      assert.equal(document.activeElement, control);
    }
    const reverseWrap = pressTab(dialog, { shiftKey: true });
    assert.equal(reverseWrap.defaultPrevented, true);
    assert.equal(document.activeElement, controls.pageText);
  } finally {
    harness.viewer.dispose();
    harness.restore();
  }
});

test("dialog focus trap excludes hidden, disabled, negative-tabindex, and inert controls dynamically", () => {
  const harness = makeFocusHarness();
  try {
    const { dialog, controls } = harness;
    const hidden = new Element("button");
    hidden.tabIndex = 0;
    const disabled = new Element("button");
    disabled.tabIndex = 0;
    disabled.disabled = true;
    const negative = new Element("button");
    negative.tabIndex = -1;
    const inertChild = new Element("button");
    inertChild.tabIndex = 0;
    const inert = new Element("div");
    inert.setAttribute("inert", "");
    inert.append(inertChild);
    const collapsed = new Element("button");
    collapsed.tabIndex = 0;
    collapsed.style.visibility = "hidden";
    const removed = new Element("button");
    removed.tabIndex = 0;
    dialog.append(hidden, disabled, negative, inert, collapsed, removed);
    controls.clear.disabled = true;
    controls.fallbackLink.hidden = true;
    hidden.hidden = true;
    const expected = [controls.close, controls.retry, controls.pageText, removed];
    for (const control of expected) {
      pressTab(dialog);
      assert.equal(document.activeElement, control);
    }
    pressTab(dialog);
    assert.equal(document.activeElement, controls.close);
    controls.clear.disabled = false;
    controls.fallbackLink.hidden = false;
    hidden.hidden = false;
    controls.close.focus();
    pressTab(dialog, { shiftKey: true });
    assert.equal(document.activeElement, removed);
    controls.clear.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.retry);
    controls.retry.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.fallbackLink);
    controls.fallbackLink.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.pageText);
    controls.pageText.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, hidden);
    hidden.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, removed);
    removed.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.close);
    removed.getClientRects = () => [];
    hidden.focus();
    pressTab(dialog);
    assert.equal(document.activeElement, controls.close);
  } finally {
    harness.viewer.dispose();
    harness.restore();
  }
});

test("dialog focus trap leaves modified and non-Tab keys alone and keeps focus when no controls remain", () => {
  const harness = makeFocusHarness();
  try {
    const { dialog, controls } = harness;
    controls.close.focus();
    for (const modifiers of [{ ctrlKey: true }, { altKey: true }, { metaKey: true }]) {
      const event = pressTab(dialog, modifiers);
      assert.equal(event.defaultPrevented, false);
      assert.equal(document.activeElement, controls.close);
    }
    const enter = {
      type: "keydown",
      key: "Enter",
      target: controls.close,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
    };
    controls.close.dispatchEvent(enter);
    assert.equal(enter.defaultPrevented, false);
    for (const control of [controls.close, controls.clear, controls.retry, controls.fallbackLink, controls.pageText]) {
      control.hidden = true;
    }
    const event = pressTab(dialog, { shiftKey: true });
    assert.equal(event.defaultPrevented, true);
    assert.equal(document.activeElement, controls.heading);
  } finally {
    harness.viewer.dispose();
    harness.restore();
  }
});

test("dialog Escape close restores opener focus and dispose removes the dialog key handler", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => Response.json({ text: "Page text fallback" });
  const harness = makeFocusHarness();
  try {
    const invoker = new Element("button");
    invoker.focus();
    harness.viewer.open(evidenceFor(null), invoker);
    assert.equal(document.activeElement, harness.controls.heading);
    const event = {
      type: "cancel",
      target: harness.dialog,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
    };
    harness.dialog.dispatchEvent(event);
    assert.equal(event.defaultPrevented, true);
    assert.equal(harness.dialog.open, false);
    assert.equal(document.activeElement, invoker);
    await new Promise((resolve) => setImmediate(resolve));
    harness.dialog.showModal();
    harness.controls.close.focus();
    assert.equal((harness.dialog.listeners.get("keydown") || []).length, 1);
    harness.viewer.dispose();
    assert.equal(harness.dialog.listeners.get("keydown").length, 0);
    const tab = pressTab(harness.dialog);
    assert.equal(tab.defaultPrevented, false);
  } finally {
    harness.viewer.dispose();
    harness.restore();
    globalThis.fetch = originalFetch;
  }
});

test("superseding a render tolerates an undefined cancel return and paints only the latest task", async () => {
  const restore = installDomEnvironment();
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    const mock = mockPdf();
    viewer.pdfjs = mock.pdfjs;
    viewer.pdfDocument = mock.pdfDocument;
    viewer.destroyDocument = mock.loadingTask.destroy;
    viewer.pdfPage = mock.page;
    viewer.locators = [makeLocator(), makeLocator({
      locator_id: "loc_fedcba9876543210fedcba98",
      bbox: [60, 120, 240, 240],
      normalized_bbox: [0.1, 0.3, 0.4, 0.6],
    })];
    viewer.currentPage = 2;
    viewer.evidence = evidenceFor(viewer.locators[0]);
    viewer.dialog.showModal();
    const first = viewer.render();
    const second = viewer.render();
    mock.renders[1].finish();
    await Promise.all([first, second]);
    assert.equal(mock.renders.length, 2);
    assert.equal(viewer.renderSequence, 2);
    assert.equal(viewer.renderTask, null);
    assert.equal(harness.highlightLayer.children.length, 2);
    assert.equal(viewer.highlightCount, 2);
    assert.equal(harness.controls.error.hidden, true);
    assert.match(harness.controls.status.textContent, /已显示 2 个原文区域/);
    viewer.close();
  } finally {
    restore();
  }
});

test("close cancellation handles undefined, promises, thenables, rejections, and synchronous throws", async () => {
  const restore = installDomEnvironment();
  try {
    for (const mode of ["undefined", "promise", "thenable", "rejected", "throws", "missing"]) {
      const harness = makeHarness();
      const viewer = harness.viewer;
      let calls = 0;
      const cancel = () => {
        calls += 1;
        if (mode === "promise") return Promise.resolve();
        if (mode === "thenable") return { then: (resolve) => resolve() };
        if (mode === "rejected") return Promise.reject(new Error("cancel rejection"));
        if (mode === "throws") throw new Error("cancel throw");
      };
      viewer.renderTask = mode === "missing" ? {} : { cancel };
      harness.dialog.showModal();
      viewer.close();
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(viewer.renderTask, null);
      assert.equal(calls, mode === "missing" ? 0 : 1);
      assert.equal(harness.dialog.open, false);
    }
  } finally {
    restore();
  }
});

test("render supersession cancellation failures do not surface as a render failure", async () => {
  const restore = installDomEnvironment();
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    const mock = mockPdf();
    viewer.pdfjs = mock.pdfjs;
    viewer.pdfDocument = mock.pdfDocument;
    viewer.destroyDocument = mock.loadingTask.destroy;
    viewer.pdfPage = mock.page;
    viewer.locators = [makeLocator()];
    viewer.currentPage = 2;
    viewer.evidence = evidenceFor(viewer.locators[0]);
    viewer.dialog.showModal();
    const first = viewer.render();
    const originalCancel = viewer.renderTask.cancel;
    viewer.renderTask.cancel = () => {
      originalCancel();
      return Promise.reject(new Error("cancel-only rejection"));
    };
    const second = viewer.render();
    mock.renders[1].finish();
    await Promise.all([first, second]);
    assert.equal(harness.controls.error.hidden, true);
    assert.equal(harness.highlightLayer.children.length, 1);
    assert.match(harness.controls.status.textContent, /已显示 1 个原文区域/);
    viewer.close();
  } finally {
    restore();
  }
});

test("genuine render failures still show error UI and readable fallback after cancellation support", async () => {
  const restore = installDomEnvironment();
  try {
    const harness = makeHarness();
    const viewer = harness.viewer;
    const mock = mockPdf();
    viewer.pdfjs = mock.pdfjs;
    viewer.pdfDocument = mock.pdfDocument;
    viewer.destroyDocument = mock.loadingTask.destroy;
    viewer.pdfPage = mock.page;
    viewer.locators = [makeLocator()];
    viewer.currentPage = 2;
    viewer.evidence = evidenceFor(viewer.locators[0]);
    harness.controls.pageText.textContent = viewer.evidence.text;
    viewer.dialog.showModal();
    const rendering = viewer.render();
    mock.renders[0].fail(Object.assign(new Error("synthetic render failure"), { name: "Error" }));
    await rendering;
    assert.equal(harness.controls.error.hidden, false);
    assert.equal(harness.controls.retry.disabled, false);
    assert.equal(harness.controls.placeholder.hidden, false);
    assert.equal(harness.pageContainer.hidden, true);
    assert.equal(harness.controls.pageText.textContent, viewer.evidence.text);
    const errorText = harness.controls.error.children.map((child) => child.textContent).join(" ");
    assert.match(errorText, /synthetic render failure/);
    viewer.close();
  } finally {
    restore();
  }
});
