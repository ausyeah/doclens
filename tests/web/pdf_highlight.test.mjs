import assert from "node:assert/strict";
import test from "node:test";

import {
  PDF_COORDINATE_SPACE,
  bboxToPercent,
  bboxToPercentStrings,
  geometryMatches,
  pdfSourcePath,
  validPdfPageUrl,
  validatePdfLocator,
  validatePdfLocators,
} from "../../src/doclens/web/pdf-highlight.js";

const HASH = "a".repeat(64);

function makeLocator(patch = {}) {
  return {
    schema_version: 1,
    coordinate_space: PDF_COORDINATE_SPACE,
    locator_id: "loc_0123456789abcdef01234567",
    doc_id: "0123456789abcdef",
    content_sha256: HASH,
    page: 1,
    page_width: 600,
    page_height: 400,
    rotation: 0,
    provenance: "native_text",
    bbox: [30, 50, 300, 80],
    bbox_valid: true,
    normalized_bbox: [0.05, 0.125, 0.5, 0.2],
    ordinal: 0,
    page_url: "/documents/0123456789abcdef/source#page=1",
    ...patch,
  };
}

function evidenceFor(locator, patch = {}) {
  return {
    doc_id: locator.doc_id,
    page: locator.page,
    citation_id: "cite_test",
    content_sha256: locator.content_sha256,
    text: "evidence quote",
    ...patch,
  };
}

for (const rotation of [0, 90, 180, 270]) {
  test(`visible-page coordinates are not rotated again at ${rotation} degrees`, () => {
    const width = rotation % 180 === 0 ? 600 : 400;
    const height = rotation % 180 === 0 ? 400 : 600;
    const locator = makeLocator({
      rotation,
      page_width: width,
      page_height: height,
      bbox: [30, 50, 180, 90],
      normalized_bbox: [30 / width, 50 / height, 180 / width, 90 / height],
    });
    assert.deepEqual(validatePdfLocator(locator, evidenceFor(locator), 3), []);
    const viewport = { width, height };
    assert.equal(geometryMatches(viewport, { width, height }), true);
    const converted = bboxToPercent(locator.normalized_bbox, width, height);
    for (const [key, value] of Object.entries({ left: 30, top: 50, width: 150, height: 40 })) {
      assert.ok(Math.abs(converted[key] - value) < 1e-9);
    }
  });
}

test("percentage conversion uses top-left coordinates at multiple sizes", () => {
  const box = [0.05, 0.125, 0.5, 0.2];
  const narrow = bboxToPercent(box, 320, 427);
  for (const [key, value] of Object.entries({ left: 16, top: 53.375, width: 144, height: 32.025 })) {
    assert.ok(Math.abs(narrow[key] - value) < 1e-9);
  }
  const wide = bboxToPercent(box, 1440, 1920);
  for (const [key, value] of Object.entries({ left: 72, top: 240, width: 648, height: 144 })) {
    assert.ok(Math.abs(wide[key] - value) < 1e-9);
  }
  assert.deepEqual(bboxToPercentStrings(box), {
    left: "5%",
    top: "12.5%",
    width: "45%",
    height: "7.5%",
  });
});

test("valid locator and multiple independent regions are accepted", () => {
  const first = makeLocator();
  const second = makeLocator({
    locator_id: "loc_fedcba9876543210fedcba98",
    bbox: [30, 120, 300, 160],
    normalized_bbox: [0.05, 0.3, 0.5, 0.4],
    ordinal: 1,
  });
  assert.deepEqual(validatePdfLocator(first, evidenceFor(first), 3), []);
  assert.deepEqual(validatePdfLocators(first, evidenceFor(first), 3).locators, [first]);
  assert.deepEqual(validatePdfLocators([first, second], evidenceFor(first), 3).locators, [first, second]);
});

test("duplicate locators are rejected without duplicating overlays", () => {
  const locator = makeLocator();
  const result = validatePdfLocators([locator, locator], evidenceFor(locator), 3);
  assert.equal(result.valid, false);
  assert.deepEqual(result.errors, ["locator_duplicate"]);
});

test("multiple regions must share document, source hash, and page", () => {
  const first = makeLocator();
  for (const [name, patch, error] of [
    ["document", { doc_id: "fedcba9876543210", page_url: "/documents/fedcba9876543210/source#page=1" }, "locator_document_mismatch"],
    ["source hash", { content_sha256: "b".repeat(64) }, "locator_source_hash_mismatch"],
    ["page", { page: 2, page_url: "/documents/0123456789abcdef/source#page=2" }, "locator_page_group_mismatch"],
  ]) {
    const second = makeLocator({
      locator_id: "loc_fedcba9876543210fedcba98",
      bbox: [30, 120, 300, 160],
      normalized_bbox: [0.05, 0.3, 0.5, 0.4],
      ...patch,
    });
    const result = validatePdfLocators([first, second], {}, 3);
    assert.equal(result.valid, false, name);
    assert.ok(result.errors.includes(error), name);
  }
});

test("empty or non-object locator collections are rejected", () => {
  for (const payload of [[], null, undefined, true, "locator", 1]) {
    const result = validatePdfLocators(payload, evidenceFor(makeLocator()), 3);
    assert.equal(result.valid, false);
    assert.equal(result.locators.length, 0);
  }
});

for (const [name, patch] of [
  ["schema", { schema_version: 2 }],
  ["coordinate space", { coordinate_space: "pdf_user_space_top_left" }],
  ["document", { doc_id: "fedcba9876543210" }],
  ["page", { page: 2 }],
  ["hash", { content_sha256: "b".repeat(64) }],
  ["page URL", { page_url: "/documents/0123456789abcdef/source#page=2" }],
  ["page URL host", { page_url: "https://example.test/documents/0123456789abcdef/source#page=1" }],
  ["page URL traversal", { page_url: "/documents/0123456789abcdef/source/../source#page=1" }],
  ["missing locator ID", { locator_id: null }],
  ["malformed locator ID", { locator_id: "loc_wrong" }],
  ["missing hash", { content_sha256: null }],
  ["non-lowercase hash", { content_sha256: "A".repeat(64) }],
  ["missing geometry", { page_width: null }],
  ["boolean geometry", { page_height: true }],
  ["zero geometry", { page_width: 0 }],
  ["negative geometry", { page_height: -1 }],
  ["infinite geometry", { page_width: Infinity }],
  ["NaN geometry", { page_height: NaN }],
  ["invalid rotation", { rotation: 45 }],
  ["boolean rotation", { rotation: true }],
  ["missing bbox", { bbox: null }],
  ["short bbox", { bbox: [0, 0, 10] }],
  ["boolean bbox value", { bbox: [false, 0, 10, 10] }],
  ["nonfinite bbox value", { bbox: [0, 0, Infinity, 10] }],
  ["reversed bbox", { bbox: [10, 0, 0, 10] }],
  ["degenerate bbox", { bbox: [0, 0, 0, 10] }],
  ["bbox out of page", { bbox: [0, 0, 601, 10] }],
  ["bbox validity flag", { bbox_valid: false }],
  ["missing normalized bbox", { normalized_bbox: null }],
  ["out-of-range normalized bbox", { normalized_bbox: [0, 0, 1.1, 0.2] }],
  ["negative normalized bbox", { normalized_bbox: [-0.1, 0, 0.5, 0.2] }],
  ["reversed normalized bbox", { normalized_bbox: [0.5, 0, 0, 0.2] }],
  ["degenerate normalized bbox", { normalized_bbox: [0, 0, 0, 0.2] }],
  ["boolean normalized bbox", { normalized_bbox: [0, false, 0.5, 0.2] }],
  ["nonfinite normalized bbox", { normalized_bbox: [0, 0, 0.5, NaN] }],
  ["inconsistent normalized bbox", { normalized_bbox: [0.06, 0.125, 0.5, 0.2] }],
]) {
  test(`rejects invalid ${name}`, () => {
    const locator = makeLocator(patch);
    assert.ok(validatePdfLocator(locator, evidenceFor(makeLocator()), 3).length > 0);
  });
}

test("rejects invalid pages and page counts", () => {
  for (const page of [0, -1, 1.5, true, null, undefined, "1"]) {
    assert.ok(validatePdfLocator(makeLocator({ page }), {}, 3).includes("locator_page_invalid"));
  }
  assert.ok(validatePdfLocator(makeLocator(), {}, 0).includes("locator_page_out_of_range"));
  assert.ok(validatePdfLocator(makeLocator(), {}, null).includes("page_count_invalid"));
});

test("matches evidence provenance hash when top-level hash is absent", () => {
  const locator = makeLocator();
  assert.ok(validatePdfLocator(locator, {
    doc_id: locator.doc_id,
    page: locator.page,
    provenance: { content_sha256: "b".repeat(64) },
  }, 3).includes("locator_source_hash_mismatch"));
});

test("source path helpers require the exact root-relative document and page", () => {
  const locator = makeLocator({ page: 3, page_url: "/documents/0123456789abcdef/source#page=3" });
  assert.equal(validPdfPageUrl(locator.page_url, locator.doc_id, 3), locator.page_url);
  assert.equal(pdfSourcePath(locator.page_url, locator.doc_id, 3), "/documents/0123456789abcdef/source");
  assert.equal(validPdfPageUrl(locator.page_url, locator.doc_id, 2), null);
  assert.equal(pdfSourcePath("https://example.test/source", locator.doc_id, 3), null);
});

test("geometry tolerance refuses misleading mismatches", () => {
  assert.equal(geometryMatches({ width: 600, height: 400 }, { width: 600, height: 400 }), true);
  assert.equal(geometryMatches({ width: 602, height: 401 }, { width: 600, height: 400 }), true);
  assert.equal(geometryMatches({ width: 800, height: 400 }, { width: 600, height: 400 }), false);
  assert.equal(geometryMatches({ width: 400, height: 800 }, { width: 800, height: 400 }), false);
  assert.equal(geometryMatches({ width: 0, height: 400 }, { width: 600, height: 400 }), false);
});
