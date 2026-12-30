"use strict";

import {
  GEOMETRY_RELATIVE_TOLERANCE,
  bboxToPercentStrings,
  geometryMatches,
  pdfSourcePath,
  validatePdfLocators,
} from "./pdf-highlight.js";

const PDFJS_URL = "/ui/pdf.mjs";
const PDFJS_WORKER_URL = "/ui/pdf.worker.mjs";
const SOURCE_TIMEOUT_MS = 30000;
const LOADER_TIMEOUT_MS = 15000;
const MAX_RENDER_PIXELS = 24000000;
const RESIZE_DEBOUNCE_MS = 120;
const HIGHLIGHT_COLORS = [
  { border: "#b45309", fill: "rgb(245 158 11 / 0.18)", marker: "#78350f" },
  { border: "#6d28d9", fill: "rgb(124 58 237 / 0.16)", marker: "#4c1d95" },
  { border: "#0369a1", fill: "rgb(14 165 233 / 0.17)", marker: "#0c4a6e" },
];

const MESSAGES = {
  locator_missing_or_invalid: "原文定位信息缺失或无效，无法定位高亮；仍可阅读证据原文和页面文本。",
  locator_list_invalid: "需要至少一条有效的原文定位信息。",
  locator_schema_unsupported: "定位信息版本不受支持，请更新 DocLens 后重新索引。",
  locator_coordinate_space_invalid: "定位信息坐标类型不受支持。",
  locator_id_invalid: "定位标识格式无效。",
  locator_document_id_invalid: "定位中的文档标识无效。",
  locator_content_hash_invalid: "定位中的内容哈希无效。",
  locator_page_invalid: "定位页码无效。",
  locator_page_out_of_range: "定位页码超出 PDF 页数。",
  page_count_invalid: "无法确认 PDF 页数。",
  locator_document_mismatch: "定位与所选证据的文档不一致。",
  locator_page_mismatch: "定位与所选证据的页码不一致。",
  locator_source_hash_mismatch: "定位与证据索引的内容哈希不一致，请重新搜索或索引。",
  evidence_citation_id_invalid: "证据引用标识无效。",
  locator_rotation_invalid: "定位中的页面旋转值无效。",
  locator_page_geometry_invalid: "定位中的页面尺寸无效。",
  locator_bbox_invalid: "定位中的原文区域无效。",
  locator_bbox_out_of_page: "定位中的原文区域超出页面。",
  locator_normalized_bbox_invalid: "定位的归一化区域值无效。",
  locator_normalized_bbox_mismatch: "定位的点坐标与归一化坐标不一致。",
  locator_page_url_invalid: "定位的原文链接无效。",
  locator_duplicate: "定位列表包含重复区域。",
  locator_page_group_mismatch: "多个定位区域必须属于同一页。",
};

function textNode(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function errorMessage(errors) {
  const codes = Array.isArray(errors) ? errors : [errors];
  return [...new Set(codes)].map((code) => MESSAGES[code] || `定位信息无效（${code}），请重新搜索或索引。`).join(" ");
}

function sha256(bytes) {
  if (!globalThis.crypto?.subtle) {
    throw Object.assign(new Error("当前浏览器无法核验源文件内容哈希，已停止渲染以避免显示错误版本。"), {
      code: "source_hash_unavailable",
    });
  }
  return globalThis.crypto.subtle.digest("SHA-256", bytes).then((digest) => Array.from(
    new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0"),
  ).join(""));
}

async function fetchSource(path, signal = new AbortController().signal) {
  const response = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    signal,
    headers: { Accept: "application/pdf" },
  });
  if (response.status === 404) {
    throw Object.assign(new Error("文档或源文件不可用。请确认文档仍在库中，或原始文件没有移动或删除。"), {
      code: "source_unavailable",
    });
  }
  let payload = null;
  if (!response.ok) {
    try { payload = await response.json(); } catch { payload = null; }
    if (response.status === 409 && payload?.reason === "source_changed_since_index") {
      throw Object.assign(new Error("源文件内容已改变，已停止显示旧证据所对应的页面。请重新索引该文档后再试。"), {
        code: "source_changed",
      });
    }
    throw Object.assign(new Error(payload?.error || `源文件读取失败（HTTP ${response.status}）。`), {
      code: response.status === 400 ? "source_unavailable" : "source_failed",
    });
  }
  const mediaType = response.headers.get("Content-Type") || "";
  if (mediaType.split(";", 1)[0].trim().toLowerCase() !== "application/pdf") {
    throw Object.assign(new Error("源文件没有返回 PDF 内容，已停止渲染。"), { code: "source_mime_invalid" });
  }
  const bytes = await response.arrayBuffer();
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  if (bytes.byteLength < 5) {
    throw Object.assign(new Error("PDF 源文件为空或已损坏。"), { code: "pdf_invalid" });
  }
  return bytes;
}

function withTimeout(signal, loader, milliseconds = LOADER_TIMEOUT_MS) {
  if (signal.aborted) return Promise.reject(new DOMException("Aborted", "AbortError"));
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      if (error) reject(error);
      else resolve(value);
    };
    const onAbort = () => finish(new DOMException("Aborted", "AbortError"));
    const timer = setTimeout(() => finish(Object.assign(new Error("PDF 渲染组件加载超时。"), { code: "renderer_unavailable" })), milliseconds);
    signal.addEventListener("abort", onAbort, { once: true });
    Promise.resolve().then(loader).then(
      (module) => {
        if (!module?.GlobalWorkerOptions || typeof module.getDocument !== "function") {
          finish(Object.assign(new Error("PDF 渲染组件不可用：模块接口不完整。"), { code: "renderer_unavailable" }));
          return;
        }
        finish(null, module);
      },
      (error) => finish(Object.assign(new Error(`PDF 渲染组件不可用：${error.message || "加载失败"}。`), { code: "renderer_unavailable" })),
    );
  });
}

async function loadPdfDocument(bytes, signal, loadRenderer) {
  const pdfjs = await withTimeout(signal, loadRenderer || (() => import(PDFJS_URL)));
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  let loadingTask;
  let onAbort = null;
  try {
    pdfjs.GlobalWorkerOptions.workerSrc = PDFJS_WORKER_URL;
    loadingTask = pdfjs.getDocument({
      data: new Uint8Array(bytes),
      isEvalSupported: false,
      disableAutoFetch: true,
      disableStream: true,
    });
    loadingTask.onPassword = () => { loadingTask.destroy().catch(() => {}); };
    onAbort = () => {
      loadingTask.destroy().catch(() => {});
    };
    signal.addEventListener("abort", onAbort, { once: true });
    const document = await loadingTask.promise;
    if (signal.aborted) {
      await loadingTask.destroy();
      throw new DOMException("Aborted", "AbortError");
    }
    return { pdfjs, pdfDocument: document, destroy: () => loadingTask.destroy() };
  } catch (error) {
    if (error.name === "PasswordException") {
      throw Object.assign(new Error("该 PDF 受密码保护，无法显示页面预览。请使用原文 PDF 打开或移除密码后重新索引。"), {
        code: "pdf_password",
      });
    }
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    throw Object.assign(new Error(`PDF 渲染器无法读取该文件（${error.message || "格式错误"}）。请使用原文 PDF 打开。`), {
      code: error.name === "InvalidPDFException" ? "pdf_invalid" : "pdf_render_failed",
    });
  } finally {
    if (onAbort) signal.removeEventListener("abort", onAbort);
  }
}

export async function fetchPdfDocument({ path, expectedHash, signal = new AbortController().signal, loadRenderer } = {}) {
  const bytes = await fetchSource(path, signal);
  const actualHash = await sha256(bytes);
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  if (actualHash !== expectedHash) {
    throw Object.assign(new Error("源文件哈希与索引证据不一致，已停止渲染；请重新索引该文档。"), {
      code: "source_changed",
    });
  }
  return loadPdfDocument(bytes, signal, loadRenderer);
}

export function pageGeometry(page, locator) {
  const viewport = page.getViewport({ scale: 1 });
  const expected = { width: locator.page_width, height: locator.page_height };
  return {
    viewport,
    matches: geometryMatches(viewport, expected),
    rotationMatches: page.rotate === locator.rotation,
    expected,
    tolerance: GEOMETRY_RELATIVE_TOLERANCE,
  };
}

export function paintHighlights(container, locators) {
  const layer = container.querySelector(".pdf-highlight-layer");
  if (!layer) throw new TypeError("Missing PDF highlight layer");
  layer.replaceChildren();
  const result = validatePdfLocators(locators, {}, Number.MAX_SAFE_INTEGER);
  if (!result.valid) throw new TypeError(errorMessage(result.errors));
  return result.locators.map((locator, index) => {
    const marker = textNode("span", "pdf-highlight-marker", String(index + 1));
    marker.setAttribute("aria-hidden", "true");
    marker.style.setProperty("--pdf-marker-x", `${index % 3 * 20}px`);
    marker.style.setProperty("--pdf-marker-y", `${Math.floor(index / 3) % 3 * 20}px`);
    const box = textNode("span", "pdf-highlight-box");
    const style = bboxToPercentStrings(locator.normalized_bbox);
    for (const [key, value] of Object.entries(style)) box.style[key] = value;
    box.append(marker);
    const region = textNode("span", "pdf-highlight-region");
    region.dataset.locatorId = locator.locator_id;
    region.setAttribute("role", "img");
    region.setAttribute("aria-label", `高亮区域 ${index + 1}，第 ${locator.page} 页，原文块`);
    const color = HIGHLIGHT_COLORS[index % HIGHLIGHT_COLORS.length];
    region.style.setProperty("--pdf-highlight-border", color.border);
    region.style.setProperty("--pdf-highlight-fill", color.fill);
    region.style.setProperty("--pdf-highlight-marker", color.marker);
    region.append(box);
    layer.append(region);
    return { locatorId: locator.locator_id, page: locator.page, style, marker: index + 1 };
  });
}

export function clearHighlights(container) {
  container.querySelector(".pdf-highlight-layer")?.replaceChildren();
}

function restoreAttribute(node, name, value) {
  if (value === null || value === undefined) node.removeAttribute(name);
  else node.setAttribute(name, value);
}

function writeWindowMedia(windowValue, eventName, listener) {
  const media = typeof windowValue.matchMedia === "function"
    ? windowValue.matchMedia(`(resolution: ${windowValue.devicePixelRatio || 1}dppx)`) : null;
  if (!media) return null;
  if (typeof media.addEventListener === "function") media.addEventListener(eventName, listener);
  else if (typeof media.addListener === "function") media.addListener(listener);
  return { query: media, eventName, listener };
}

function removeWindowMedia(media) {
  if (!media) return;
  if (typeof media.query.removeEventListener === "function") media.query.removeEventListener(media.eventName, media.listener);
  else media.query.removeListener?.(media.listener);
}

function cancelRenderTask(task) {
  if (typeof task?.cancel !== "function") return;
  try {
    Promise.resolve(task.cancel()).catch(() => {});
  } catch {}
}

function visibleFocusableElements(dialog) {
  const candidates = dialog.querySelectorAll(
    'a[href], button, input, select, textarea, iframe, object, embed, summary, [contenteditable="true"], [tabindex]',
  );
  return Array.from(candidates).filter((element) => element.tabIndex >= 0 && !element.matches(":disabled")
    && !element.closest("[inert]") && element.getClientRects().length > 0
    && getComputedStyle(element).display !== "none"
    && !["hidden", "collapse"].includes(getComputedStyle(element).visibility));
}

export class PdfHighlightViewer {
  constructor({ dialog, controls, canvas, pageContainer, highlightLayer, pageText, onClose, windowValue = window }) {
    this.dialog = dialog;
    this.controls = controls;
    this.canvas = canvas;
    this.pageContainer = pageContainer;
    this.highlightLayer = highlightLayer;
    this.pageText = pageText;
    this.onClose = onClose;
    this.window = windowValue;
    this.session = 0;
    this.renderSequence = 0;
    this.controller = null;
    this.timeout = null;
    this.resizeTimer = null;
    this.dprWatch = null;
    this.pdfjs = null;
    this.pdfDocument = null;
    this.destroyDocument = null;
    this.pdfPage = null;
    this.renderTask = null;
    this.locators = [];
    this.evidence = {};
    this.cleared = false;
    this.highlightCount = 0;
    this.geometryMatches = false;
    this.pageCount = null;
    this.currentPage = null;
    this.invoker = null;
    this.originalTitle = document.title;
    this.originalAriaLabelledBy = dialog.getAttribute("aria-labelledby");
    this.originalAriaDescribedBy = dialog.getAttribute("aria-describedby");
    this.originalRole = dialog.getAttribute("role");
    this.originalAriaModal = dialog.getAttribute("aria-modal");

    this.controlListeners = [];
    this.bindControl(controls.close, "click", () => this.close());
    this.bindControl(controls.clear, "click", () => this.clear());
    this.bindControl(controls.retry, "click", () => {
      if (this.isOpen) this.open(this.evidence, this.invoker, true);
    });
    this.onDialogCancel = (event) => {
      event.preventDefault();
      this.close();
    };
    this.onDialogClose = () => {
      if (this.isOpen) return;
      this.cleanupSession();
      document.title = this.originalTitle;
      restoreAttribute(this.dialog, "aria-labelledby", this.originalAriaLabelledBy);
      restoreAttribute(this.dialog, "aria-describedby", this.originalAriaDescribedBy);
      restoreAttribute(this.dialog, "role", this.originalRole);
      restoreAttribute(this.dialog, "aria-modal", this.originalAriaModal);
      if (this.invoker?.isConnected) this.invoker.focus({ preventScroll: true });
      this.onClose?.();
    };
    this.onDialogClick = (event) => {
      if (event.target !== this.dialog) return;
      const rect = this.dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right
        || event.clientY < rect.top || event.clientY > rect.bottom) this.close();
    };
    this.onDialogKeydown = (event) => {
      if (!this.isOpen || event.key !== "Tab" || event.ctrlKey || event.altKey || event.metaKey) return;
      const focusable = visibleFocusableElements(this.dialog);
      if (!focusable.length) {
        event.preventDefault();
        this.controls.heading.focus({ preventScroll: true });
        return;
      }
      const active = this.dialog.ownerDocument?.activeElement || document.activeElement;
      const index = focusable.indexOf(active);
      let next;
      if (event.shiftKey) next = focusable[index <= 0 ? focusable.length - 1 : index - 1];
      else next = focusable[index < 0 || index === focusable.length - 1 ? 0 : index + 1];
      event.preventDefault();
      next.focus({ preventScroll: true });
    };
    this.dialog.addEventListener("cancel", this.onDialogCancel);
    this.dialog.addEventListener("close", this.onDialogClose);
    this.dialog.addEventListener("click", this.onDialogClick);
    this.dialog.addEventListener("keydown", this.onDialogKeydown);

    if (typeof ResizeObserver !== "undefined") {
      this.resizeObserver = new ResizeObserver(() => this.scheduleRender());
      this.resizeObserver.observe(this.pageContainer);
    }
    this.window.addEventListener("resize", this.onWindowResize);
  }

  bindControl(control, eventName, listener) {
    control.addEventListener(eventName, listener);
    this.controlListeners.push({ control, eventName, listener });
  }

  get isOpen() {
    return this.dialog.open;
  }

  onWindowResize = () => this.scheduleRender();

  onDprChange = () => {
    this.stopDprWatch();
    this.watchDpr();
    this.scheduleRender();
  };

  dispose() {
    this.session += 1;
    this.renderSequence += 1;
    this.abortCurrentLoad();
    this.stopDprWatch();
    this.resizeObserver?.disconnect();
    this.window.removeEventListener("resize", this.onWindowResize);
    for (const { control, eventName, listener } of this.controlListeners) {
      control.removeEventListener(eventName, listener);
    }
    this.controlListeners = [];
    this.dialog.removeEventListener("cancel", this.onDialogCancel);
    this.dialog.removeEventListener("close", this.onDialogClose);
    this.dialog.removeEventListener("click", this.onDialogClick);
    this.dialog.removeEventListener("keydown", this.onDialogKeydown);
  }

  setStatus(message, kind = "status") {
    this.controls.status.textContent = message;
    this.controls.status.dataset.kind = kind;
  }

  setError(message) {
    this.controls.error.replaceChildren(
      textNode("strong", "", "无法完成原文定位"),
      textNode("span", "", message),
    );
    this.controls.error.hidden = false;
    this.controls.retry.disabled = false;
    this.setStatus(message, "error");
  }

  clearError() {
    this.controls.error.hidden = true;
    this.controls.error.replaceChildren();
  }

  open(evidence, invoker, retry = false) {
    evidence = evidence || {};
    if (!this.invoker || this.invoker !== invoker) this.invoker = invoker || document.activeElement;
    this.evidence = evidence;
    this.session += 1;
    const session = this.session;
    this.abortCurrentLoad();
    const previousDocument = this.pdfDocument;
    const previousDestroy = this.destroyDocument;
    this.pdfDocument = null;
    this.destroyDocument = null;
    this.pdfPage = null;
    if (previousDocument) previousDestroy?.().catch(() => {});
    this.controller = new AbortController();
    this.cleared = false;
    this.locators = [];
    this.highlightCount = 0;
    this.geometryMatches = false;
    this.pageCount = null;
    this.currentPage = null;
    this.clearError();
    this.clearControlsState();
    this.canvas.hidden = true;
    this.canvas.width = 1;
    this.canvas.height = 1;
    this.pageContainer.hidden = true;
    this.highlightLayer.replaceChildren();
    this.renderIdentity(evidence);
    this.renderFallbackText(evidence);
    this.controls.fallbackLink.removeAttribute("href");
    this.controls.fallbackLink.hidden = true;
    const preflight = validatePdfLocators(evidence.locator, evidence, Number.MAX_SAFE_INTEGER);
    if (preflight.valid) {
      const first = preflight.locators[0];
      this.controls.fallbackLink.href = first.page_url;
      this.controls.fallbackLink.textContent = `打开 PDF 第 ${first.page} 页`;
      this.controls.fallbackLink.hidden = false;
      this.controls.pageLabel.textContent = `第 ${first.page} 页`;
    } else {
      this.controls.pageLabel.textContent = Number.isInteger(evidence.page) && evidence.page > 0
        ? `第 ${evidence.page} 页` : "页码未知";
    }
    this.controls.quote.textContent = evidence.text || "没有可显示的证据原文。";
    this.controls.citation.textContent = evidence.citation_id || "未提供引用标识";
    this.controls.locator.textContent = evidence.locator?.locator_id || "未提供定位标识";
    this.controls.hash.textContent = evidence.locator?.content_sha256 || evidence.provenance?.content_sha256 || "未提供内容哈希";
    this.setStatus(retry ? "正在重新获取并校验源文件…" : "正在获取并校验源文件…");
    this.controls.retry.disabled = true;
    this.controls.clear.disabled = true;
    this.controls.clear.setAttribute("aria-pressed", "false");
    this.controls.placeholder.textContent = "正在加载 PDF 页面。加载期间可阅读证据原文和页面文本。";
    this.controls.placeholder.hidden = false;
    this.updateCanvasName();
    this.watchDpr();
    this.resizeObserver?.observe(this.pageContainer);
    this.window.addEventListener("resize", this.onWindowResize);

    if (!this.isOpen) {
      if (!this.dialog.showModal) {
        this.dialog.setAttribute("open", "");
        this.dialog.setAttribute("role", "dialog");
        this.dialog.setAttribute("aria-modal", "true");
      } else {
        this.dialog.showModal();
      }
    }
    this.controls.heading.focus({ preventScroll: true });
    if (!preflight.valid) {
      this.showLocatorError(preflight.errors);
      return;
    }
    this.load(session, preflight.locators, retry);
  }

  renderIdentity(evidence) {
    this.controls.title.textContent = evidence.title || evidence.doc_id || "PDF 原文定位";
    this.controls.subtitle.textContent = `${evidence.doc_id || "未知文档"} · ${evidence.source_kind === "image" ? "图片" : "PDF"} 证据`;
    this.dialog.setAttribute("aria-describedby", "pdf-viewer-quote pdf-viewer-block-note");
  }

  renderFallbackText(evidence) {
    const session = this.session;
    const controller = this.controller;
    this.controls.pageText.textContent = "正在读取源 PDF 页面文本；当前仍可阅读证据原文。";
    const docId = evidence.doc_id;
    const page = evidence.page;
    if (!docId || !Number.isInteger(page) || page < 1) {
      this.controls.pageText.textContent = "无法确认文档或页码，不能读取页面文本；请使用上方证据原文。";
      return;
    }
    fetch("/read", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ doc_id: docId, start_page: page, end_page: page, max_chars: 12000 }),
      signal: controller.signal,
    }).then((response) => (response.ok ? response.json() : null)).then((result) => {
      if (!result || session !== this.session || !this.isOpen || controller.signal.aborted) return;
      this.controls.pageText.textContent = result.text || "该页面没有可提取的文本；请查看证据原文或使用原文 PDF 打开。";
    }).catch(() => {
      if (session === this.session && this.isOpen && !controller.signal.aborted) {
        this.controls.pageText.textContent = "页面文本暂时不可用；证据原文仍可阅读，也可打开原文 PDF。";
      }
    });
  }

  async load(session, preflightLocators, retry = false) {
    const controller = this.controller;
    this.timeout = setTimeout(() => controller.abort("timeout"), SOURCE_TIMEOUT_MS);
    try {
      const first = preflightLocators[0];
      const path = pdfSourcePath(first.page_url, first.doc_id, first.page);
      const result = await (this.fetchDocument || fetchPdfDocument)({
        path,
        expectedHash: first.content_sha256,
        signal: controller.signal,
        loadRenderer: retry ? () => import(`${PDFJS_URL}?retry=${Date.now()}`) : undefined,
      });
      if (session !== this.session) {
        await result.destroy?.();
        return;
      }
      if (this.timeout) clearTimeout(this.timeout);
      this.timeout = null;
      this.pdfjs = result.pdfjs;
      this.pdfDocument = result.pdfDocument;
      this.destroyDocument = result.destroy;
      this.pageCount = this.pdfDocument.numPages;
      const validation = validatePdfLocators(this.evidence.locator, this.evidence, this.pageCount);
      if (!validation.valid) {
        this.showLocatorError(validation.errors);
        return;
      }
      this.locators = validation.locators;
      if (this.locators.some((locator) => locator.page !== this.locators[0].page)) {
        this.showLocatorError(["locator_page_group_mismatch"]);
        return;
      }
      const current = this.locators[0];
      this.currentPage = current.page;
      this.pdfPage = await this.pdfDocument.getPage(current.page);
      if (session !== this.session) return;
      this.controls.retry.disabled = false;
      this.controls.clear.setAttribute("aria-pressed", "false");
      this.controls.pageCount.textContent = `共 ${this.pageCount} 页`;
      this.setStatus(`已打开第 ${this.currentPage} 页，共 ${this.pageCount} 页。`);
      await this.render(session);
    } catch (error) {
      if (session !== this.session) return;
      if (error.name === "AbortError") {
        if (controller.signal.aborted) {
          this.showRenderFailure("读取 PDF 源文件超时，已停止加载。请重试或使用原文文本回退。");
        }
        return;
      }
      this.showRenderFailure(error.message || "PDF 页面加载失败，请重试或使用原文文本回退。");
    } finally {
      clearTimeout(this.timeout);
      if (session === this.session) this.timeout = null;
    }
  }

  showLocatorError(errors) {
    this.locators = [];
    this.pageContainer.hidden = true;
    this.controls.clear.disabled = true;
    this.controls.placeholder.textContent = "原文定位不可用，未显示 PDF 页面；请阅读下方证据原文与页面文本。";
    this.controls.placeholder.hidden = false;
    this.setError(errorMessage(errors));
  }

  showRenderFailure(message) {
    this.pageContainer.hidden = true;
    this.canvas.hidden = true;
    this.controls.placeholder.textContent = "PDF 页面预览不可用；请阅读下方证据原文与页面文本，或打开原文 PDF。";
    this.controls.placeholder.hidden = false;
    this.controls.clear.disabled = true;
    this.setError(message);
  }

  async render(session = this.session) {
    const page = this.pdfPage;
    if (!page || !this.pdfjs || session !== this.session) return;
    const sequence = ++this.renderSequence;
    const previousTask = this.renderTask;
    this.renderTask = null;
    cancelRenderTask(previousTask);
    this.clearError();
    try {
      const geometry = pageGeometry(page, this.locators[0]);
      this.geometryMatches = geometry.matches && geometry.rotationMatches;
      if (!this.geometryMatches) {
        this.controls.clear.disabled = true;
        this.highlightLayer.replaceChildren();
        this.highlightCount = 0;
        this.controls.warning.replaceChildren(
          textNode("strong", "", "页面几何与索引不一致，已隐藏高亮"),
          textNode("span", "", `PDF.js 可见页面 ${geometry.viewport.width.toFixed(2)} × ${geometry.viewport.height.toFixed(2)} pt、旋转 ${page.rotate}°，索引记录 ${geometry.expected.width} × ${geometry.expected.height} pt、旋转 ${this.locators[0].rotation}°；页面文本仍可阅读。`),
        );
        this.controls.warning.hidden = false;
      } else {
        this.controls.warning.hidden = true;
        this.controls.warning.replaceChildren();
      }
      const width = this.availableWidth();
      if (!width) return;
      const scale = this.fitScale(geometry.viewport, width);
      const viewport = page.getViewport({ scale });
      const dpr = this.window.devicePixelRatio || 1;
      const pixels = viewport.width * viewport.height * dpr * dpr;
      const outputScale = pixels > MAX_RENDER_PIXELS
        ? Math.max(1, dpr * Math.sqrt(MAX_RENDER_PIXELS / pixels)) : dpr;
      const canvas = this.canvas;
      const context = canvas.getContext("2d", { alpha: false });
      canvas.style.width = `${viewport.width}px`;
      canvas.style.height = `${viewport.height}px`;
      canvas.width = Math.max(1, Math.floor(viewport.width * outputScale));
      canvas.height = Math.max(1, Math.floor(viewport.height * outputScale));
      this.pageContainer.style.width = `${viewport.width}px`;
      this.pageContainer.style.height = `${viewport.height}px`;
      this.pageContainer.hidden = false;
      canvas.hidden = false;
      this.controls.placeholder.hidden = true;
      const renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: outputScale !== 1 ? [outputScale, 0, 0, outputScale, 0, 0] : null,
        background: "#ffffff",
      });
      this.renderTask = renderTask;
      this.setStatus(`正在渲染第 ${this.currentPage} 页…`);
      try {
        await renderTask.promise;
      } finally {
        if (this.renderTask === renderTask) this.renderTask = null;
      }
      if (sequence !== this.renderSequence || session !== this.session) return;
      this.paintCurrentPage();
      this.updateCanvasName();
      if (!this.geometryMatches) {
        this.setStatus(`第 ${this.currentPage} 页已显示；几何信息不一致，未绘制高亮。`);
      } else if (!this.cleared && this.currentLocators.length) {
        this.setStatus(`第 ${this.currentPage} 页已显示 ${this.currentLocators.length} 个原文区域；高亮为所在块，不是逐字边界。`);
      } else {
        this.setStatus(`第 ${this.currentPage} 页已显示，未绘制高亮。`);
      }
    } catch (error) {
      if (sequence !== this.renderSequence || session !== this.session || error.name === "RenderingCancelledException") return;
      this.showRenderFailure(`PDF 页面渲染失败（${error.message || "未知错误"}）。请重试或使用原文文本回退。`);
    }
  }

  fitScale(viewport, width) {
    const availableHeight = Math.max(240, this.window.innerHeight - 400);
    return Math.min(width / viewport.width, availableHeight / viewport.height, 2);
  }

  availableWidth() {
    const parent = this.pageContainer.parentElement;
    const rect = parent.getBoundingClientRect();
    const styles = getComputedStyle(parent);
    return Math.max(0, rect.width - parseFloat(styles.paddingLeft || 0) - parseFloat(styles.paddingRight || 0));
  }

  get currentLocators() {
    return this.locators.filter((locator) => locator.page === this.currentPage);
  }

  paintCurrentPage() {
    if (this.cleared || !this.geometryMatches) return;
    const visible = this.currentLocators;
    this.highlightLayer.replaceChildren();
    if (!visible.length) return;
    const boxes = paintHighlights(this.pageContainer, visible);
    this.highlightCount = boxes.length;
    this.controls.clear.setAttribute("aria-pressed", "true");
    this.controls.clear.disabled = false;
  }

  updateCanvasName() {
    const page = this.currentPage || this.evidence.page;
    this.controls.pageCanvas.setAttribute("aria-label", `${this.evidence.title || "PDF"} ${page ? `第 ${page} 页 ` : ""}PDF 预览；高亮区域 ${this.highlightCount} 个。高亮对应原文块，不是逐字边界。`);
  }

  scheduleRender() {
    if (!this.isOpen || !this.pdfPage || this.pageContainer.hidden) return;
    clearTimeout(this.resizeTimer);
    this.resizeTimer = setTimeout(() => {
      this.resizeTimer = null;
      if (this.isOpen && this.pdfPage) this.render(this.session);
    }, RESIZE_DEBOUNCE_MS);
  }

  watchDpr() {
    this.stopDprWatch();
    this.dprWatch = writeWindowMedia(this.window, "change", this.onDprChange);
  }

  stopDprWatch() {
    removeWindowMedia(this.dprWatch);
    this.dprWatch = null;
  }

  clear() {
    this.cleared = true;
    clearHighlights(this.pageContainer);
    this.highlightCount = 0;
    this.updateCanvasName();
    this.controls.clear.setAttribute("aria-pressed", "false");
    this.controls.clear.disabled = true;
    this.setStatus(`已清除第 ${this.currentPage || this.evidence.page || "当前"} 页的高亮，页面和文本保持不变。`);
  }

  clearControlsState() {
    this.controls.placeholder.hidden = false;
    this.controls.warning.hidden = true;
    this.controls.warning.replaceChildren();
    this.controls.pageCount.textContent = "";
    this.controls.clear.setAttribute("aria-pressed", "false");
    this.controls.clear.disabled = true;
    this.controls.pageText.textContent = "正在读取源 PDF 页面文本…";
  }

  abortCurrentLoad() {
    this.controller?.abort();
    this.controller = null;
    const renderTask = this.renderTask;
    this.renderTask = null;
    cancelRenderTask(renderTask);
    if (this.timeout) clearTimeout(this.timeout);
    this.timeout = null;
    clearTimeout(this.resizeTimer);
    this.resizeTimer = null;
  }

  cleanupSession() {
    this.session += 1;
    this.renderSequence += 1;
    this.abortCurrentLoad();
    this.stopDprWatch();
    this.resizeObserver?.disconnect();
    this.window.removeEventListener("resize", this.onWindowResize);
    const pdfDocument = this.pdfDocument;
    const destroyDocument = this.destroyDocument;
    this.pdfDocument = null;
    this.destroyDocument = null;
    this.pdfPage = null;
    this.pdfjs = null;
    this.locators = [];
    this.highlightLayer.replaceChildren();
    if (pdfDocument) destroyDocument?.().catch(() => {});
  }

  close() {
    if (!this.isOpen) return;
    this.session += 1;
    this.renderSequence += 1;
    this.abortCurrentLoad();
    if (typeof this.dialog.close === "function") this.dialog.close();
    else {
      this.dialog.removeAttribute("open");
      this.dialog.dispatchEvent(new Event("close"));
    }
  }
}

export function createPdfHighlightViewer(root, { onClose } = {}) {
  const controls = {
    close: root.querySelector('[data-action="close"]'),
    clear: root.querySelector('[data-action="clear"]'),
    retry: root.querySelector('[data-action="retry"]'),
    title: root.querySelector("#pdf-viewer-title"),
    heading: root.querySelector("#pdf-viewer-heading"),
    subtitle: root.querySelector("#pdf-viewer-subtitle"),
    quote: root.querySelector("#pdf-viewer-quote"),
    citation: root.querySelector("#pdf-viewer-citation"),
    locator: root.querySelector("#pdf-viewer-locator"),
    hash: root.querySelector("#pdf-viewer-hash"),
    status: root.querySelector("#pdf-viewer-status"),
    error: root.querySelector("#pdf-viewer-error"),
    warning: root.querySelector("#pdf-viewer-warning"),
    pageText: root.querySelector("#pdf-viewer-page-text"),
    placeholder: root.querySelector("#pdf-viewer-placeholder"),
    pageLabel: root.querySelector("#pdf-viewer-page-label"),
    pageCount: root.querySelector("#pdf-viewer-page-count"),
    pageCanvas: root.querySelector("#pdf-viewer-canvas"),
    fallbackLink: root.querySelector("#pdf-viewer-fallback-link"),
  };
  const viewer = new PdfHighlightViewer({
    dialog: root,
    controls,
    canvas: controls.pageCanvas,
    pageContainer: root.querySelector("#pdf-viewer-page"),
    highlightLayer: root.querySelector("#pdf-viewer-highlights"),
    pageText: controls.pageText,
    onClose,
  });
  return viewer;
}
