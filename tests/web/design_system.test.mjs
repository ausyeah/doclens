import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const CSS = readFileSync(new URL("../../src/doclens/web/styles.css", import.meta.url), "utf8");
const HTML = readFileSync(new URL("../../src/doclens/web/index.html", import.meta.url), "utf8");
const APP = readFileSync(new URL("../../src/doclens/web/app.js", import.meta.url), "utf8");

const DARK_START = CSS.indexOf(":root {");
const LIGHT_START = CSS.indexOf(':root[data-theme="light"]');
const BODY_START = CSS.indexOf("/* ---------- 01");

function variables(source) {
  return Object.fromEntries([...source.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map((match) => [match[1], match[2].trim()]));
}

const DARK = variables(CSS.slice(DARK_START, LIGHT_START));
const LIGHT = variables(CSS.slice(LIGHT_START, BODY_START));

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

function hueSaturationLightness(hex) {
  const value = hex.replace("#", "");
  const full = value.length === 3 ? value.split("").map((item) => item + item).join("") : value;
  const [red, green, blue] = [0, 2, 4].map((offset) => Number.parseInt(full.slice(offset, offset + 2), 16) / 255);
  const max = Math.max(red, green, blue);
  const min = Math.min(red, green, blue);
  const delta = max - min;
  const lightness = (max + min) / 2;
  if (!delta) return { hue: 0, saturation: 0, lightness };
  const saturation = delta / (1 - Math.abs(2 * lightness - 1));
  let hue;
  if (max === red) hue = 60 * (((green - blue) / delta) % 6);
  else if (max === green) hue = 60 * ((blue - red) / delta + 2);
  else hue = 60 * ((red - green) / delta + 4);
  if (hue < 0) hue += 360;
  return { hue, saturation, lightness };
}

const BRAND_TOKENS = [
  "--canvas", "--surface-0", "--surface-1", "--surface-2", "--surface-3", "--code",
  "--hairline-soft", "--hairline", "--hairline-strong",
  "--text", "--text-soft", "--muted", "--faint",
  "--accent", "--accent-strong", "--accent-ink", "--accent-wash", "--accent-line",
  "--ice", "--ice-wash", "--seal", "--seal-wash",
];

test("one token layer drives both themes and the light theme only overrides", () => {
  assert.ok(DARK_START >= 0 && LIGHT_START > DARK_START, "the token layer must open the stylesheet");
  assert.deepEqual(
    Object.keys(LIGHT).sort(),
    Object.keys(LIGHT).filter((name) => name in DARK).sort(),
    "the light theme may only override tokens that the dark theme already declares",
  );
  for (const name of ["--canvas", "--surface-0", "--surface-1", "--text", "--muted", "--faint", "--accent", "--accent-ink", "--seal"]) {
    assert.notEqual(DARK[name], LIGHT[name], `${name} must adapt to the theme`);
  }
  assert.equal(DARK["--paper"], "#ffffff", "the rendered PDF paper stays white");
  assert.ok(!("--paper" in LIGHT) || LIGHT["--paper"] === DARK["--paper"], "the paper token is theme independent");
});

test("spacing radius and elevation use bounded 4px based scales", () => {
  const spacing = Object.entries(DARK).filter(([name]) => name.startsWith("--space-")).map(([, value]) => Number.parseInt(value, 10));
  assert.deepEqual(spacing, [4, 8, 12, 16, 24, 32, 48]);
  assert.ok(spacing.every((value) => value % 4 === 0), "spacing stays on the 4px base");

  const radii = Object.entries(DARK).filter(([name]) => name.startsWith("--radius-"));
  assert.ok(radii.length >= 3 && radii.length <= 4, `radius scale must keep 3-4 steps, found ${radii.length}`);

  const shadows = Object.entries(DARK).filter(([name]) => name.startsWith("--shadow-"));
  assert.ok(shadows.length >= 2 && shadows.length <= 3, `elevation keeps at most 3 shadow steps, found ${shadows.length}`);
  assert.ok(DARK["--inset-hairline"], "hairline-first elevation needs an inset hairline token");
});

test("type scale motion tokens and layer order stay inside the budget", () => {
  const sizes = Object.entries(DARK).filter(([name]) => name.startsWith("--fs-"));
  assert.ok(sizes.length >= 6, "the type scale needs at least six steps");
  const fontSizes = sizes.map(([, value]) => Number.parseInt(value, 10));
  assert.ok(fontSizes.every((value, index) => index === 0 || value > fontSizes[index - 1]), "font sizes increase monotonically");

  const durations = Object.entries(DARK).filter(([name]) => name.startsWith("--duration-")).map(([, value]) => Number.parseInt(value, 10));
  assert.ok(durations.length >= 3);
  assert.ok(durations.every((value) => value <= 400), `motion must stay under 400ms, found ${Math.max(...durations)}`);
  for (const name of ["--ease-out", "--ease-in-out", "--ease-emphasis"]) {
    assert.match(DARK[name], /^cubic-bezier\(/, `${name} must be an explicit easing curve`);
  }

  const layers = ["--z-ground", "--z-shell", "--z-sticky", "--z-backdrop", "--z-drawer", "--z-toast"].map((name) => Number.parseInt(DARK[name], 10));
  assert.ok(layers.every((value, index) => index === 0 || value > layers[index - 1]), "layer tokens must stay ordered");
});

test("every text level meets WCAG AA on every surface in both themes", () => {
  const surfaces = ["--canvas", "--surface-0", "--surface-1", "--surface-2", "--surface-3"];
  for (const [name, tokens] of [["dark", DARK], ["light", LIGHT]]) {
    for (const foreground of ["--text", "--text-soft", "--muted", "--faint"]) {
      for (const surface of surfaces) {
        const ratio = contrast(tokens[foreground], tokens[surface]);
        assert.ok(ratio >= 4.5, `${name} ${foreground} on ${surface} = ${ratio.toFixed(2)}`);
      }
    }
    const primary = contrast(tokens["--accent-ink"], tokens["--accent"]);
    assert.ok(primary >= 4.5, `${name} primary action = ${primary.toFixed(2)}`);
    assert.ok(contrast(tokens["--accent"], tokens["--canvas"]) >= 3, `${name} focus indicator`);
    assert.ok(contrast(tokens["--accent-strong"], tokens["--canvas"]) >= 4.5, `${name} accent text`);
  }
});

test("the palette stays in the deep blue ice blue neutral family without violet noise", () => {
  for (const [name, tokens] of [["dark", DARK], ["light", LIGHT]]) {
    const families = new Set();
    for (const token of BRAND_TOKENS) {
      const value = tokens[token];
      if (!value || !value.startsWith("#")) continue;
      const { hue, saturation, lightness } = hueSaturationLightness(value);
      if (saturation < 0.25 || lightness < 0.3 || lightness > 0.95) continue;
      assert.ok(
        !(hue >= 275 && hue <= 345),
        `${name} ${token} = ${value} drifts into the violet band (hue ${hue.toFixed(0)})`,
      );
      families.add(Math.floor(hue / 45) * 45);
    }
    assert.ok(families.size <= 3, `${name} keeps at most three colour families, found ${families.size}`);
  }
});

function colourOffenders(source) {
  const lines = source.split(/\r?\n/);
  const bodyStart = lines.findIndex((line) => line.includes("/* ---------- 01"));
  const forcedStart = lines.findIndex((line) => line.includes("@media (forced-colors: active)"));
  let forcedEnd = -1;
  if (forcedStart >= 0) {
    let depth = 0;
    for (let index = forcedStart; index < lines.length; index += 1) {
      depth += (lines[index].match(/\{/g) || []).length - (lines[index].match(/\}/g) || []).length;
      if (index > forcedStart && depth <= 0) {
        forcedEnd = index;
        break;
      }
    }
    if (forcedEnd < 0) forcedEnd = lines.length - 1;
  }
  const offenders = [];
  for (let index = Math.max(bodyStart, 0); index < lines.length; index += 1) {
    if (forcedStart >= 0 && index >= forcedStart && index <= forcedEnd) continue;
    const line = lines[index];
    if (/mask-image/.test(line)) continue;
    const matches = line.match(/#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)/g);
    if (matches) offenders.push(`line ${index + 1}: ${matches.join(", ")}`);
  }
  return offenders;
}

test("no colour literal survives outside the token layer", () => {
  assert.deepEqual(colourOffenders(CSS), [], "colour literals must live in the token layer");
});

test("the colour audit reports the same offenders on a CRLF checkout", () => {
  assert.deepEqual(
    colourOffenders(CSS.replace(/\r?\n/g, "\r\n")),
    colourOffenders(CSS),
    "the audit must not depend on the checkout line endings",
  );
});

/* Source level contract only: it proves what the stylesheet declares, not
   what a browser paints. The rendered behaviour is checked in the Edge
   harness and reported with the screenshots. */
test("the stylesheet declares a bounded motion budget and few blur layers", () => {
  assert.doesNotMatch(CSS, /animation[^;}]*infinite/);
  const blurLayers = (CSS.match(/^\s*backdrop-filter:\s*blur\(/gm) || []).length;
  assert.ok(blurLayers <= 3, `backdrop-filter must stay limited to chrome layers, found ${blurLayers}`);
  assert.ok(
    /@media \(prefers-reduced-motion: reduce\)[\s\S]*\.pointer-halo \{ display: none; \}/.test(CSS),
    "reduced motion must switch the pointer halo off",
  );
  assert.ok(
    /\.pointer-halo \{[^}]*var\(--pointer-x[^}]*var\(--pointer-y/.test(CSS),
    "the pointer halo must be driven by CSS variables",
  );
  assert.ok(
    /@media \(forced-colors: active\)[\s\S]*\.pointer-halo \{ display: none !important; \}/.test(CSS),
    "forced colors must switch the pointer halo off",
  );
  assert.doesNotMatch(HTML, /https?:\/\/(?!127\.0\.0\.1)/, "no remote resource may be referenced");
  assert.doesNotMatch(HTML, /fonts\.googleapis|fonts\.gstatic/, "no external font may be loaded");
});

test("forced colors keep the primary action legible", () => {
  const start = CSS.indexOf("@media (forced-colors: active)");
  assert.ok(start >= 0, "the stylesheet must ship a forced colors block");
  const block = CSS.slice(start);
  const rules = block.match(/[^{}]+\{[^{}]*\}/g) || [];
  const offenders = rules.filter(
    (rule) => /color:\s*HighlightText/.test(rule) && !/forced-color-adjust:\s*none/.test(rule),
  );
  assert.deepEqual(
    offenders,
    [],
    "HighlightText text must opt out of the forced colour pipeline, otherwise Chromium paints it white on white",
  );
  assert.match(
    block,
    /\.primary-button, \.send-button, \.skip-link \{[^}]*forced-color-adjust: none;[^}]*background: Highlight !important;/,
    "the primary action keeps the system highlight pairing",
  );
});

test("the console shell declares its five layer structure in the markup", () => {
  for (const className of [
    "ambient-grid", "ambient-dots", "ambient-arc", "pointer-halo",
    "brand-mark", "hero-reticle", "reticle-ring", "reticle-core", "hero-marked",
    "hero-description", "send-label", "inspector", "file-drop",
  ]) {
    assert.ok(HTML.includes(className), `missing structural class ${className}`);
  }
  assert.match(APP, /el\("article", "evidence-card"\)/, "evidence cards keep their surface class");
  assert.match(CSS, /\.evidence-card \{/, "evidence cards are styled from the token layer");
  assert.doesNotMatch(HTML, /prism-scene|hero-gradient|empty-description|ambient-orb|hero-char/, "round one visual classes must be gone");
  assert.match(HTML, /class="hero-title" id="empty-title"/);
  assert.match(HTML, /class="send-button" id="send-button"[^>]*>\s*<span class="send-label">/);
});

test("the script keeps titles in full text and leaves truncation to the layout", () => {
  assert.doesNotMatch(APP, /conversation\.title\s*=\s*[^;]*\u2026/, "titles must not embed an ellipsis character");
  assert.doesNotMatch(APP, /\.slice\(0,\s*\d+\)\s*\+\s*\(.*\u2026/, "titles must not be pre-trimmed with an ellipsis");
  assert.match(APP, /function syncTruncation\(node\)/);
  assert.match(APP, /dataset\.truncated = "true"/);
  assert.match(APP, /state\.emptyEntrancePlayed/);
  assert.match(APP, /function trackPointer\(event\)/);
  assert.match(APP, /requestAnimationFrame\(applyPointerHalo\)/);
  assert.ok(
    (APP.match(/iterations:\s*Infinity/g) || []).length <= 1,
    "only the bounded upload indicator may keep a continuous animation",
  );
  assert.doesNotMatch(APP, /ambient-orb|prism-aura|hero-char/, "round one ambient markup must be gone");
});
