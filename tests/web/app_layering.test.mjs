import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const CSS = readFileSync(new URL("../../src/doclens/web/styles.css", import.meta.url), "utf8");
const APP = readFileSync(new URL("../../src/doclens/web/app.js", import.meta.url), "utf8");

/* Every rule whose selector list mentions the class, wherever it sits in the
   stylesheet. A contract that only holds for the first match is not a
   contract, so media queries are included as well. */
function rulesFor(source, className) {
  const matcher = new RegExp(`\\.${className}(?![\\w-])`);
  const rules = [];
  const pattern = /([^{}]+)\{([^{}]*)\}/g;
  let match;
  while ((match = pattern.exec(source))) {
    const selectors = match[1].split(",").map((part) => part.trim()).filter(Boolean);
    if (selectors.some((selector) => matcher.test(selector))) rules.push({ selectors, body: match[2] });
  }
  return rules;
}

function declarations(source, className) {
  return rulesFor(source, className).map((rule) => rule.body).join("\n");
}

/* Every @media block with its condition and its body, so a rule can be
   traced back to the query that owns it. */
function mediaBlocks(source) {
  const blocks = [];
  const pattern = /@media([^{]+)\{/g;
  let match;
  while ((match = pattern.exec(source))) {
    let depth = 1;
    let index = pattern.lastIndex;
    while (index < source.length && depth > 0) {
      if (source[index] === "{") depth += 1;
      else if (source[index] === "}") depth -= 1;
      index += 1;
    }
    blocks.push({ condition: match[1].trim(), body: source.slice(pattern.lastIndex, index - 1) });
    pattern.lastIndex = index;
  }
  return blocks;
}

/* Source level contract. It guarantees what the stylesheet declares, not
   what a particular browser paints; the runtime half of the evidence is the
   Edge assertion batch and the pixel sampling in the evidence folder. */
test("stylesheet contract: the shell and the main column declare no fill over the geometry layer", () => {
  for (const className of ["app-shell", "main-panel"]) {
    for (const rule of rulesFor(CSS, className)) {
      assert.doesNotMatch(
        rule.body,
        /background(?:-color)?:\s*(?:var\(--canvas\)|#[0-9a-fA-F]{3,8}\b|rgb\()/i,
        `.${className} paints an opaque canvas and would hide the structure layer`,
      );
    }
  }
});

test("stylesheet contract: the surfaces that have to hide the structure keep an opaque fill", () => {
  for (const className of ["sidebar", "inspector", "topbar", "composer-wrap"]) {
    assert.match(
      declarations(CSS, className),
      /background:\s*var\(--(?:canvas|surface-0)\)/,
      `.${className} must occlude the geometry layer so no line crosses its text`,
    );
  }
});

test("stylesheet contract: the geometry layer is the ground layer and takes its colour from tokens", () => {
  const ambient = rulesFor(CSS, "ambient")[0];
  assert.ok(ambient, "the geometry layer must be declared");
  assert.match(ambient.body, /position:\s*fixed/);
  assert.match(ambient.body, /z-index:\s*var\(--z-ground\)/);
  assert.match(ambient.body, /pointer-events:\s*none/);
  for (const [className, token] of [["ambient-grid", "--geo-line"], ["ambient-dots", "--geo-dot"], ["ambient-arc", "--geo-arc"]]) {
    assert.match(declarations(CSS, className), new RegExp(`var\\(${token}\\)`), `.${className} must read ${token}`);
  }
  assert.match(declarations(CSS, "pointer-halo"), /var\(--pointer-x/);
  assert.match(declarations(CSS, "pointer-halo"), /var\(--pointer-y/);
});

test("stylesheet contract: the header chips and actions are pinned to one line", () => {
  for (const className of ["metric-chip", "metric-label", "metric-value", "mode-badge", "secondary-button", "primary-button", "send-button", "inspector-toggle"]) {
    assert.match(declarations(CSS, className), /white-space:\s*nowrap/, `.${className} must not wrap inside the header`);
  }
  for (const className of ["metric-strip", "metric-chip", "topbar-actions", "mode-badge"]) {
    assert.match(declarations(CSS, className), /flex:\s*0 0 auto/, `.${className} must not be squeezed by the header`);
  }
  const title = declarations(CSS, "topbar-title");
  assert.match(title, /flex:\s*1 1 auto/, "the title absorbs the width the header cannot spare");
  assert.match(title, /min-inline-size:\s*0/, "the title is the only header item that may shrink");
});

test("stylesheet contract: nothing re-enables wrapping for the header chips and buttons", () => {
  for (const className of ["metric-chip", "metric-label", "metric-value", "mode-badge", "secondary-button", "primary-button", "send-button", "inspector-toggle"]) {
    const body = declarations(CSS, className);
    assert.doesNotMatch(
      body,
      /white-space:\s*(normal|pre-wrap|break-spaces)/i,
      `.${className} must stay on one line in every media query as well`,
    );
    assert.doesNotMatch(
      body,
      /flex:\s*1\s+1\s+auto|flex-shrink:\s*1/,
      `.${className} must never be the item that gives way`,
    );
  }
});

test("stylesheet contract: the geometry layer stays under the content stack", () => {
  const rootBlocks = [...CSS.matchAll(/:root[^{]*\{([^{}]*)\}/g)].map((match) => match[1]);
  assert.ok(rootBlocks.length >= 2, "the themes must be declared in root blocks");
  /* The layer scale is declared once and inherited by both themes; a theme
     may restate it, but it may never contradict it. */
  const grounds = rootBlocks.map((block) => /--z-ground:\s*(\d+)/.exec(block)?.[1]).filter(Boolean);
  const shells = rootBlocks.map((block) => /--z-shell:\s*(\d+)/.exec(block)?.[1]).filter(Boolean);
  assert.ok(grounds.length >= 1 && shells.length >= 1, "the layer tokens must be declared");
  assert.equal(new Set(grounds).size, 1, "the ground layer must be the same in every theme");
  assert.equal(new Set(shells).size, 1, "the shell layer must be the same in every theme");
  assert.ok(Number(grounds[0]) < Number(shells[0]), "the geometry layer must stay below the shell");
  assert.match(declarations(CSS, "app-shell"), /z-index:\s*var\(--z-shell\)/);
  assert.match(declarations(CSS, "ambient"), /z-index:\s*var\(--z-ground\)/);
});

test("the drawer breakpoint is one constant on both sides of the contract", () => {
  const blocks = mediaBlocks(CSS);
  const inspectorBlock = blocks.find((block) => /max-width/.test(block.condition) && /\.inspector\s*\{/.test(block.body));
  const sidebarBlock = blocks.find((block) => /max-width/.test(block.condition) && /\.sidebar\s*\{/.test(block.body));
  assert.ok(inspectorBlock && sidebarBlock, "both drawer breakpoints must be declared in the stylesheet");
  const cssInspector = /max-width:\s*([\d.]+)px/.exec(inspectorBlock.condition);
  const cssSidebar = /max-width:\s*([\d.]+)px/.exec(sidebarBlock.condition);
  assert.ok(cssInspector && cssSidebar);
  const jsInspector = Number(/INSPECTOR_DRAWER_MAX_WIDTH = ([\d.]+)/.exec(APP)[1]);
  const jsSidebar = Number(/SIDEBAR_DRAWER_MAX_WIDTH = ([\d.]+)/.exec(APP)[1]);
  assert.equal(jsInspector, Number(cssInspector[1]), "the inspector breakpoint must be the same number on both sides");
  assert.equal(jsSidebar, Number(cssSidebar[1]), "the sidebar breakpoint must be the same number on both sides");
  assert.doesNotMatch(CSS, /max-width:\s*1179\.5px/, "the stylesheet must not declare a second, looser drawer limit");
  assert.match(APP, /inspector:\s*width <= INSPECTOR_DRAWER_MAX_WIDTH/);
  assert.match(APP, /sidebar:\s*width <= SIDEBAR_DRAWER_MAX_WIDTH/);
  assert.match(
    APP,
    /window\.matchMedia\(INSPECTOR_DRAWER_QUERY\)\.matches/,
    "the runtime has to ask the browser the same question the stylesheet asks",
  );
  assert.match(APP, /window\.matchMedia\(SIDEBAR_DRAWER_QUERY\)\.matches/);
});

test("the header sheds its low priority badge on the measured width", () => {
  assert.match(declarations(CSS, "topbar"), /container-type:\s*inline-size/);
  assert.match(CSS, /@container\s+workspace-header\s*\(max-width:\s*\d+px\)\s*\{\s*\.mode-badge\s*\{\s*display:\s*none/);
});

test("the truncation fade is measured on an attached row", () => {
  const start = APP.indexOf("function renderConversations(");
  const end = APP.indexOf("function setText(");
  assert.ok(start >= 0 && end > start, "renderConversations must exist");
  const body = APP.slice(start, end);
  const insert = body.indexOf("list.insertBefore(");
  const measure = body.indexOf("syncTruncation(button)");
  assert.ok(insert >= 0 && measure >= 0, "the row has to be inserted and measured");
  assert.ok(insert < measure, "a detached row reports zero widths, so the fade would never appear");
  assert.match(APP, /new ResizeObserver\(/, "the fade has to follow the rail width");
});

