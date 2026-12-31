import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const CSS = readFileSync(new URL("../../src/doclens/web/styles.css", import.meta.url), "utf8");
const HTML = readFileSync(new URL("../../src/doclens/web/index.html", import.meta.url), "utf8");

function block(source, selector) {
  const start = source.indexOf(`${selector} {`);
  assert.notEqual(start, -1, `missing selector ${selector}`);
  return source.slice(start, source.indexOf("}", start) + 1);
}

function channel(value) {
  const normalized = value / 255;
  return normalized <= 0.04045 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4;
}

function luminance(hex) {
  const value = hex.replace("#", "");
  const full = value.length === 3 ? value.split("").map((item) => item + item).join("") : value;
  return [0, 2, 4].reduce((sum, offset) => sum + channel(Number.parseInt(full.slice(offset, offset + 2), 16)) * [0.2126, 0.7152, 0.0722][offset / 2], 0);
}

function contrast(foreground, background) {
  const values = [luminance(foreground), luminance(background)].sort((left, right) => right - left);
  return (values[0] + 0.05) / (values[1] + 0.05);
}

function variables(source) {
  return Object.fromEntries([...source.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map((match) => [match[1], match[2].trim()]));
}

test("motion tokens stay bounded and no infinite pulse remains", () => {
  const tokens = variables(CSS.slice(0, CSS.indexOf(":root[data-theme")));
  assert.equal(tokens["--duration-fast"], "120ms");
  assert.ok(Number.parseFloat(tokens["--duration-base"]) >= 120 && Number.parseFloat(tokens["--duration-base"]) <= 280);
  assert.match(tokens["--ease-out"], /^cubic-bezier\(/);
  assert.doesNotMatch(CSS, /animation[^;}]*infinite|@keyframes\s+pulse/);
  assert.match(CSS, /\[data-motion="reduce"\]/);
  assert.match(block(CSS, '[data-motion="reduce"] *'), /transition:\s*none\s*!important/);
  assert.match(block(CSS, '[data-motion="reduce"] *'), /animation:\s*none\s*!important/);
  assert.match(CSS, /\.empty-state\[data-entrance="play"\] h2 \{[^}]*animation:\s*empty-title-in/);
});

test("file drop keeps hover color changes immediate", () => {
  assert.doesNotMatch(block(CSS, ".file-drop"), /transition[^;}]*(?:background|border-color)/);
});

test("overlay and narrow touch breakpoints match the 1179 and 900 contracts", () => {
  assert.match(CSS, /@media\s*\(max-width:\s*1179px\)/);
  assert.doesNotMatch(CSS, /max-width:\s*1180px/);
  assert.match(CSS, /@media\s*\(max-width:\s*900px\)/);
  const narrow = CSS.slice(CSS.indexOf("@media (max-width: 900px)"));
  assert.match(narrow, /min-block-size:\s*44px/);
  assert.match(narrow, /min-inline-size:\s*44px/);
  assert.match(CSS, /@media\s*\(forced-colors:\s*active\)/);
});

test("narrow row actions do not overlap and new chat reaches 44 pixels", () => {
  const narrow = CSS.slice(CSS.indexOf("@media (max-width: 900px)"), CSS.indexOf("@media (max-width: 620px)"));
  const actionSizes = narrow.match(/\.new-chat,[\s\S]*?\{([^}]+)\}/);
  assert.ok(actionSizes, "missing narrow action sizing rule");
  assert.match(actionSizes[1], /min-inline-size:\s*44px/);
  assert.match(actionSizes[1], /min-block-size:\s*44px/);
  assert.match(narrow, /\.conversation-item, \.document-item\s*\{[^}]*display:\s*grid/);
  assert.match(narrow, /\.conversation-button, \.document-button\s*\{[^}]*padding-inline-end:\s*10px/);
  assert.match(narrow, /\.conversation-delete, \.document-delete\s*\{[^}]*position:\s*static/);
});

test("glass is support-gated and stays off the workspace header", () => {
  assert.match(CSS, /@supports\s*\(\(backdrop-filter:\s*blur\(/);
  assert.match(block(CSS, ".topbar"), /background:\s*var\(--canvas\)/);
  assert.doesNotMatch(block(CSS, ".pdf-viewer"), /backdrop-filter/);
  assert.doesNotMatch(block(CSS, ".evidence-card"), /backdrop-filter/);
  assert.doesNotMatch(block(CSS, ".evidence-quote"), /backdrop-filter/);
  assert.doesNotMatch(CSS, /backdrop-filter[^;]*(?:url\(|displacement|refraction)/i);
  const supportStart = CSS.indexOf("@supports ((backdrop-filter:");
  const supportBlock = CSS.slice(supportStart, CSS.indexOf("\n}", supportStart) + 2);
  const selectors = [...supportBlock.matchAll(/(?:^|\n)\s*([^@{}\n]+)\s*\{/g)].map((match) => match[1].trim());
  assert.ok(selectors.length >= 2);
  assert.ok(
    selectors.every((selector) => [".sidebar-footer", ".toast"].includes(selector)),
    "only the small chrome surfaces may be frosted",
  );
  assert.doesNotMatch(supportBlock, /\.topbar/, "the header stays opaque so no structure crosses the title");
});

test("text and primary action contrast pass in both themes", () => {
  const themes = {
    dark: { canvas: "#0b0b0d", surface: "#111113", raised: "#171719", text: "#f4f4f5", soft: "#c7c7ce", muted: "#9a9aa3", faint: "#82828b", accent: "#9b8cff", onAccent: "#17122b" },
    light: { canvas: "#f7f7f8", surface: "#ffffff", raised: "#fafafa", text: "#202024", soft: "#45454d", muted: "#5f5f68", faint: "#66666f", accent: "#6552d9", onAccent: "#ffffff" },
  };
  for (const [name, colors] of Object.entries(themes)) {
    for (const foreground of ["text", "soft", "muted", "faint"]) {
      for (const background of ["canvas", "surface", "raised"]) {
        const ratio = contrast(colors[foreground], colors[background]);
        assert.ok(ratio >= 4.5, `${name} ${foreground}/${background} = ${ratio.toFixed(2)}`);
      }
    }
    assert.ok(contrast(colors.onAccent, colors.accent) >= 4.5, `${name} primary action`);
    assert.ok(contrast(colors.accent, colors.canvas) >= 3, `${name} focus indicator`);
  }
});

test("HTML exposes overlay names status roles and a visual-only toast", () => {
  assert.match(HTML, /id="inspector-backdrop"/);
  assert.match(HTML, /id="inspector-title"/);
  assert.match(HTML, /id="inspector-description"/);
  assert.match(HTML, /id="upload-status"[^>]*role="status"/);
  assert.match(HTML, /id="upload-error"[^>]*role="alert"/);
  assert.match(HTML, /id="toast"[^>]*aria-hidden="true"/);
  assert.doesNotMatch(HTML, /id="toast"[^>]*aria-live/);
  assert.match(HTML, /id="announcer"[^>]*aria-live="polite"/);
  assert.match(HTML, /id="composer"[^>]*aria-busy="false"/);
  assert.match(HTML, /id="document-list"[^>]*aria-busy="false"/);
});
