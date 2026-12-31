"use strict";

export const LOCATOR_SCHEMA_VERSION = 1;
export const PDF_COORDINATE_SPACE = "pdf_visible_page_normalized_top_left";
export const PDF_ROTATIONS = new Set([0, 90, 180, 270]);
export const GEOMETRY_RELATIVE_TOLERANCE = 0.005;

const SHA256 = /^[0-9a-f]{64}$/;
const LOCATOR_ID = /^loc_[0-9a-f]{24}$/;

function finiteNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function validBox(box) {
  return Array.isArray(box) && box.length === 4 && box.every(finiteNumber)
    && box[0] >= 0 && box[1] >= 0 && box[0] < box[2] && box[1] < box[3];
}

function validDocumentId(docId) {
  return typeof docId === "string" && /^[A-Za-z0-9_-]+$/.test(docId);
}

function validLocatorId(locatorId) {
  return typeof locatorId === "string" && LOCATOR_ID.test(locatorId);
}

export function validPdfPageUrl(pageUrl, docId, page) {
  if (typeof pageUrl !== "string" || !validDocumentId(docId)) return null;
  const prefix = `/documents/${docId}/source#page=`;
  if (!pageUrl.startsWith(prefix)) return null;
  const suffix = pageUrl.slice(prefix.length);
  if (!/^[1-9][0-9]*$/.test(suffix) || Number(suffix) !== page) return null;
  return `${prefix}${page}`;
}

export function pdfSourcePath(pageUrl, docId, page) {
  return validPdfPageUrl(pageUrl, docId, page) ? `/documents/${encodeURIComponent(docId)}/source` : null;
}

export function validatePdfLocators(payload, evidence = {}, pageCount = null) {
  const errors = [];
  const locators = Array.isArray(payload) ? payload : [payload];
  if ((!Array.isArray(payload) && (!payload || typeof payload !== "object")) || locators.length === 0) {
    errors.push("locator_list_invalid");
  }

  const seen = new Set();
  const valid = [];
  for (const locator of locators) {
    const itemErrors = validateLocator(locator, evidence, pageCount);
    if (itemErrors.length) {
      errors.push(...itemErrors);
      continue;
    }
    if (seen.has(locator.locator_id)) {
      errors.push("locator_duplicate");
      continue;
    }
    if (valid.length) {
      const first = valid[0];
      if (locator.doc_id !== first.doc_id) errors.push("locator_document_mismatch");
      if (locator.content_sha256 !== first.content_sha256) errors.push("locator_source_hash_mismatch");
      if (locator.page !== first.page) errors.push("locator_page_group_mismatch");
    }
    seen.add(locator.locator_id);
    valid.push(locator);
  }
  return { valid: errors.length === 0, locators: valid, errors: [...new Set(errors)] };
}

export function validatePdfLocator(locator, evidence = {}, pageCount = null) {
  return validateLocator(locator, evidence, pageCount);
}

function validateLocator(locator, evidence, pageCount) {
  if (!locator || typeof locator !== "object" || Array.isArray(locator)) return ["locator_missing_or_invalid"];
  const errors = [];
  if (locator.schema_version !== LOCATOR_SCHEMA_VERSION) errors.push("locator_schema_unsupported");
  if (locator.coordinate_space !== PDF_COORDINATE_SPACE) errors.push("locator_coordinate_space_invalid");
  if (!validLocatorId(locator.locator_id)) errors.push("locator_id_invalid");
  if (!validDocumentId(locator.doc_id)) errors.push("locator_document_id_invalid");
  if (typeof locator.content_sha256 !== "string" || !SHA256.test(locator.content_sha256)) {
    errors.push("locator_content_hash_invalid");
  }
  if (!Number.isSafeInteger(locator.page) || locator.page < 1) errors.push("locator_page_invalid");
  if (!Number.isSafeInteger(pageCount) || pageCount < 1) errors.push("page_count_invalid");
  if (Number.isSafeInteger(pageCount) && Number.isSafeInteger(locator.page) && locator.page > pageCount) {
    errors.push("locator_page_out_of_range");
  }

  if (evidence.doc_id !== undefined && locator.doc_id !== evidence.doc_id) errors.push("locator_document_mismatch");
  if (evidence.page !== undefined && locator.page !== evidence.page) errors.push("locator_page_mismatch");
  if (evidence.citation_id !== undefined && typeof evidence.citation_id !== "string") errors.push("evidence_citation_id_invalid");
  const evidenceHash = evidence.content_sha256 ?? evidence.provenance?.content_sha256;
  if (evidenceHash !== undefined && evidenceHash !== null && evidenceHash !== locator.content_sha256) {
    errors.push("locator_source_hash_mismatch");
  }

  if (!PDF_ROTATIONS.has(locator.rotation)) errors.push("locator_rotation_invalid");
  const width = locator.page_width;
  const height = locator.page_height;
  if (!finiteNumber(width) || !finiteNumber(height) || width <= 0 || height <= 0) {
    errors.push("locator_page_geometry_invalid");
  }
  if (locator.bbox_valid !== true) errors.push("locator_bbox_invalid");
  if (!validBox(locator.bbox)) {
    errors.push("locator_bbox_invalid");
  } else if (finiteNumber(width) && finiteNumber(height)
    && (locator.bbox[2] > width * (1 + 1e-6) || locator.bbox[3] > height * (1 + 1e-6))) {
    errors.push("locator_bbox_out_of_page");
  }
  const normalized = locator.normalized_bbox;
  if (!validBox(normalized) || normalized[0] > 1 || normalized[1] > 1 || normalized[2] > 1 || normalized[3] > 1) {
    errors.push("locator_normalized_bbox_invalid");
  }

  if (!errors.some((error) => error.startsWith("locator_page_geometry") || error === "locator_bbox_invalid"
    || error === "locator_bbox_out_of_page" || error === "locator_normalized_bbox_invalid")) {
    for (let index = 0; index < 4; index += 1) {
      const expected = index % 2 === 0 ? locator.bbox[index] / width : locator.bbox[index] / height;
      if (Math.abs(normalized[index] - expected) > 0.000001) {
        errors.push("locator_normalized_bbox_mismatch");
        break;
      }
    }
  }
  if (!validPdfPageUrl(locator.page_url, locator.doc_id, locator.page)) errors.push("locator_page_url_invalid");
  return [...new Set(errors)];
}

export function bboxToPercent(normalizedBox, width, height) {
  if (!validBox(normalizedBox) || !finiteNumber(width) || !finiteNumber(height) || width <= 0 || height <= 0) {
    throw new TypeError("Invalid normalized bbox or CSS page size");
  }
  return {
    left: normalizedBox[0] * width,
    top: normalizedBox[1] * height,
    width: (normalizedBox[2] - normalizedBox[0]) * width,
    height: (normalizedBox[3] - normalizedBox[1]) * height,
  };
}

export function bboxToPercentStrings(normalizedBox) {
  if (!validBox(normalizedBox)) throw new TypeError("Invalid normalized bbox");
  const percent = (value) => `${Number((value * 100).toFixed(8))}%`;
  return {
    left: percent(normalizedBox[0]),
    top: percent(normalizedBox[1]),
    width: percent(normalizedBox[2] - normalizedBox[0]),
    height: percent(normalizedBox[3] - normalizedBox[1]),
  };
}

export function geometryMatches(actual, expected) {
  if (!finiteNumber(actual?.width) || !finiteNumber(actual?.height)
    || !finiteNumber(expected?.width) || !finiteNumber(expected?.height)
    || actual.width <= 0 || actual.height <= 0 || expected.width <= 0 || expected.height <= 0) return false;
  const widthRatio = actual.width / expected.width;
  const heightRatio = actual.height / expected.height;
  return Number.isFinite(widthRatio) && Number.isFinite(heightRatio)
    && Math.abs(widthRatio - 1) <= GEOMETRY_RELATIVE_TOLERANCE
    && Math.abs(heightRatio - 1) <= GEOMETRY_RELATIVE_TOLERANCE;
}
