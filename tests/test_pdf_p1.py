# -*- coding: utf-8 -*-
"""P1 PDF OCR, source locator, and ingestion-quality regressions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pymupdf
import pytest
from starlette.testclient import TestClient

from doclens.backends.base import BackendError
from doclens.backends.local import LocalBackend
from doclens.backends.local_image import LocalImageBackend
from doclens.backends.local_pdf import LocalPdfBackend
from doclens.citations import CitationVerifier
from doclens.cli import main
from doclens.locators import PDF_COORDINATE_SPACE, validate_pdf_locator
from doclens.models import Block, ParsedDocument
from doclens.pipeline import IngestPipeline, get_backend
from doclens.server import build_http_app, build_server
from doclens.store import Store


def _write_pdf(
    path: Path,
    pages: list[tuple[str, int, str | None]],
) -> Path:
    """Write synthetic text and scan-like vector pages without external data."""
    document = pymupdf.open()
    for text, rotation, mark in pages:
        page = document.new_page(width=600, height=400)
        page.insert_text((30, 50), text, fontsize=12)
        if mark:
            page.draw_rect(
                pymupdf.Rect(30, 240, 270, 370),
                color=None,
                fill=(0.1, 0.1, 0.1),
            )
        page.set_rotation(rotation)
    document.save(path)
    document.close()
    return path


def _pixel_boxes(image, rows):
    width, height = image["width"], image["height"]
    return [
        {
            **row,
            "bbox": [
                row["bbox"][0] * width,
                row["bbox"][1] * height,
                row["bbox"][2] * width,
                row["bbox"][3] * height,
            ],
        }
        for row in rows
    ]


@pytest.fixture()
def fake_ocr(monkeypatch):
    """Replace RapidOCR with deterministic, order-independent synthetic lines."""
    calls: list[tuple[int, int]] = []

    def run(image):
        calls.append((image["width"], image["height"]))
        return _pixel_boxes(
            image,
            [
                {"text": "BOTTOM SYNTHETIC SCAN", "bbox": [0.1, 0.65, 0.9, 0.75], "confidence": 0.91},
                {"text": "TOP SYNTHETIC SCAN", "bbox": [0.1, 0.1, 0.9, 0.2], "confidence": 0.88},
            ],
        )

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", staticmethod(run))
    monkeypatch.setattr(
        LocalPdfBackend,
        "_pixmap_to_bgr",
        staticmethod(lambda pixmap: {"width": pixmap.width, "height": pixmap.height}),
    )
    return calls


def test_blank_page_is_not_ocred_even_in_all_mode(tmp_path, fake_ocr) -> None:
    path = _write_pdf(tmp_path / "blank.pdf", [("", 0, None)])

    document = LocalPdfBackend(ocr="all").parse(str(path))
    report = document.meta["quality_report"]

    assert fake_ocr == []
    assert document.blocks == []
    assert report["blank_page_count"] == 1
    assert report["ocr_attempted_page_count"] == 0
    assert report["pages"][0]["source_method"] == "blank"
    assert report["parse_status"] == "complete"


def test_tiny_visible_mark_is_not_blank(tmp_path, fake_ocr) -> None:
    path = tmp_path / "tiny.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=400)
    page.draw_rect(pymupdf.Rect(10, 10, 13, 13), color=None, fill=(0, 0, 0))
    document.save(path)
    document.close()

    parsed = LocalPdfBackend(ocr="auto").parse(str(path))

    assert len(fake_ocr) == 1
    assert parsed.meta["quality_report"]["blank_page_count"] == 0
    assert parsed.meta["quality_report"]["pages"][0]["source_method"] == "ocr"


def test_native_text_and_bbox_are_preserved(tmp_path, fake_ocr) -> None:
    text = "Native text with enough useful characters to remain complete."
    path = _write_pdf(tmp_path / "native.pdf", [(text, 0, None)])

    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    block = parsed.blocks[0]

    assert fake_ocr == []
    assert block.text == text
    assert block.bbox is not None
    assert block.locator["provenance"] == "native_text"
    assert block.locator["coordinate_space"] == PDF_COORDINATE_SPACE
    assert parsed.meta["quality_report"]["native_page_count"] == 1
    assert parsed.meta["quality_report"]["parse_status"] == "complete"


def test_native_off_report_marks_ink_as_unmeasured(tmp_path, fake_ocr) -> None:
    path = _write_pdf(
        tmp_path / "native-off.pdf",
        [("NativeOffReport text with sufficient useful characters", 0, None)],
    )

    parsed = LocalPdfBackend(ocr="off").parse(str(path))

    page = parsed.meta["quality_report"]["pages"][0]
    assert page["source_method"] == "native"
    assert page["ocr_selected"] is False
    assert page["ocr_attempted"] is False
    assert page["visible_ink_fraction"] is None
    assert fake_ocr == []


def test_measured_blank_page_keeps_zero_ink_fraction(tmp_path, fake_ocr) -> None:
    path = _write_pdf(tmp_path / "measured-blank.pdf", [("", 0, None)])

    parsed = LocalPdfBackend(ocr="all").parse(str(path))

    page = parsed.meta["quality_report"]["pages"][0]
    assert page["is_blank"] is True
    assert page["visible_ink_fraction"] == 0.0
    assert isinstance(page["visible_ink_fraction"], float)
    assert fake_ocr == []


def test_all_mode_appends_ocr_without_replacing_native_text(tmp_path, fake_ocr) -> None:
    text = "Native text with enough useful characters to remain complete."
    path = _write_pdf(tmp_path / "native.pdf", [(text, 0, None)])

    parsed = LocalPdfBackend(ocr="all").parse(str(path))

    assert len(fake_ocr) == 1
    assert parsed.blocks[0].text == text
    assert [block.text for block in parsed.blocks[1:]] == [
        "TOP SYNTHETIC SCAN",
        "BOTTOM SYNTHETIC SCAN",
    ]
    assert parsed.meta["quality_report"]["pages"][0]["source_method"] == "native+ocr"


def test_scan_only_page_takes_ocr_path(tmp_path, fake_ocr) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])

    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert len(fake_ocr) == 1
    assert [block.text for block in parsed.blocks] == [
        "TOP SYNTHETIC SCAN",
        "BOTTOM SYNTHETIC SCAN",
    ]
    assert report["native_page_count"] == 0
    assert report["blank_page_count"] == 0
    assert report["ocr_page_count"] == 1
    assert report["ocr_line_count"] == 2
    assert report["ocr_duration_seconds"] >= 0
    assert report["parse_status"] == "complete"


def test_zero_threshold_still_ocrs_pages_without_useful_native_text(tmp_path, fake_ocr) -> None:
    path = _write_pdf(tmp_path / "scan-zero-threshold.pdf", [("", 0, "scan")])

    parsed = LocalPdfBackend(ocr="auto", ocr_min_useful_chars=0).parse(str(path))

    assert len(fake_ocr) == 1
    assert parsed.meta["quality_report"]["ocr_page_count"] == 1
    assert parsed.meta["quality_report"]["parse_status"] == "complete"


def test_short_native_caption_with_scanned_content_triggers_auto(tmp_path, fake_ocr) -> None:
    path = _write_pdf(tmp_path / "mixed.pdf", [("Fig 1", 0, "scan")])

    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert len(fake_ocr) == 1
    assert parsed.blocks[0].text == "Fig 1"
    assert report["pages"][0]["source_method"] == "native+ocr"
    assert report["native_page_count"] == 1
    assert report["ocr_page_count"] == 1


def test_ocr_unavailable_preserves_native_text_and_reports_partial(tmp_path, fake_ocr, monkeypatch) -> None:
    text = "Native text with enough useful characters to remain complete."
    path = _write_pdf(tmp_path / "unavailable.pdf", [(text, 0, None)])

    def unavailable(_self, _image):
        raise BackendError("RapidOCR unavailable", stage="import")

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", unavailable)
    parsed = LocalPdfBackend(ocr="all").parse(str(path))
    report = parsed.meta["quality_report"]

    assert [block.text for block in parsed.blocks] == [text]
    assert report["parse_status"] == "partial"
    assert report["ocr_failed_page_count"] == 1
    assert report["ocr_failures"][0]["stage"] == "ocr"
    assert "RapidOCR unavailable" in report["ocr_failures"][0]["reason"]


def test_scan_only_ocr_failure_does_not_silently_drop_page(tmp_path, fake_ocr, monkeypatch) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])

    def fail(_self, _image):
        raise RuntimeError("synthetic OCR failure")

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", fail)
    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert report["page_count"] == 1
    assert parsed.page_count == 1
    assert report["pages"][0]["page"] == 1
    assert report["pages"][0]["source_method"] == "ocr_failed"
    assert report["pages"][0]["ocr_failed"] is True
    assert report["ocr_failures"][0]["reason"] == "RuntimeError: synthetic OCR failure"
    assert report["parse_status"] == "partial"


def test_empty_ocr_output_is_reported_as_partial(tmp_path, fake_ocr, monkeypatch) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])
    monkeypatch.setattr(LocalImageBackend, "_run_ocr", lambda _self, _image: [])

    report = LocalPdfBackend(ocr="auto").parse(str(path)).meta["quality_report"]

    assert report["ocr_empty_page_count"] == 1
    assert report["pages"][0]["source_method"] == "ocr_empty"
    assert report["parse_status"] == "partial"
    assert "ocr_empty" in report["pages"][0]["warnings"]


def test_invalid_ocr_boxes_are_clipped_or_discarded_and_reported(tmp_path, fake_ocr, monkeypatch) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])

    def boxes(_self, _image):
        return _pixel_boxes(
            _image,
            [
                {"text": "CLIPPED EDGE", "bbox": [-0.1, 0.1, 0.5, 0.2], "confidence": 0.8},
                {"text": "OUTSIDE PAGE", "bbox": [1.1, 0.1, 1.2, 0.2], "confidence": 0.8},
                {"text": "NEGATIVE AREA", "bbox": [0.5, 0.5, 0.4, 0.6], "confidence": 0.8},
                {"text": "NOT FINITE", "bbox": [float("nan"), 0.1, 0.4, 0.2], "confidence": 0.8},
                {"text": "   ", "bbox": [0.1, 0.3, 0.5, 0.4], "confidence": 0.8},
            ],
        )

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", boxes)
    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert [block.text for block in parsed.blocks] == ["CLIPPED EDGE"]
    assert parsed.blocks[0].bbox == [0.0, 40.0, 300.0, 80.0]
    assert report["ocr_bbox_discarded_count"] == 3
    assert report["ocr_empty_text_discarded_count"] == 1
    assert report["parse_status"] == "partial"
    assert report["pages"][0]["bbox_valid"] is True


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_rotation_bbox_normalization_and_reading_order(tmp_path, fake_ocr, rotation) -> None:
    path = _write_pdf(
        tmp_path / "rotation.pdf",
        [("FIRST NATIVE ROTATION LINE", rotation, None)],
    )

    parsed = LocalPdfBackend(ocr="off").parse(str(path))
    block = parsed.blocks[0]
    locator = block.locator
    width, height = (400, 600) if rotation in {90, 270} else (600, 400)

    assert locator["rotation"] == rotation
    assert locator["page_width"] == width
    assert locator["page_height"] == height
    assert block.bbox == locator["bbox"]
    assert locator["normalized_bbox"] == pytest.approx(
        [value / (width if index % 2 == 0 else height) for index, value in enumerate(block.bbox)]
    )
    assert validate_pdf_locator(
        locator, page=1, doc_id=parsed.doc_id, content_sha256=parsed.meta["sha256"], page_count=1
    )[0] is True


def test_locator_ids_are_stable_and_tampering_is_detected(tmp_path) -> None:
    text = "Native text with enough useful characters to remain complete."
    parsed = LocalPdfBackend().parse(str(_write_pdf(tmp_path / "stable.pdf", [(text, 0, None)])))
    original = parsed.blocks[0].locator
    tampered = json.loads(json.dumps(original))
    tampered["normalized_bbox"][0] = 0.25

    assert LocalPdfBackend().parse(str(tmp_path / "stable.pdf")).blocks[0].locator == original
    assert validate_pdf_locator(original, page=1, doc_id=parsed.doc_id)[0] is True
    assert validate_pdf_locator(tampered, page=1, doc_id=parsed.doc_id)[0] is False


def test_ocr_provenance_ids_and_low_confidence_warnings(tmp_path, fake_ocr, monkeypatch) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])

    def low_confidence(_self, _image):
        return _pixel_boxes(
            _image,
            [
                {"text": "LOW CONFIDENCE LINE", "bbox": [0.1, 0.1, 0.9, 0.2], "confidence": 0.2},
                {"text": "INVALID CONFIDENCE", "bbox": [0.1, 0.3, 0.9, 0.4], "confidence": 4},
            ],
        )

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", low_confidence)
    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert [block.confidence for block in parsed.blocks] == [0.2, 1.0]
    assert parsed.blocks[0].locator["ocr_line_id"].endswith("_l0001")
    assert parsed.blocks[0].locator["ocr_group_id"].endswith("_p1")
    assert report["low_confidence_warnings"][0]["confidence"] == 0.2
    assert report["limitations"]["mathematical_symbol_accuracy"] == "unmeasured"
    assert report["limitations"]["handwriting_accuracy"] == "unmeasured"


def test_non_finite_ocr_confidence_is_not_promoted_to_high_confidence(
    tmp_path, fake_ocr, monkeypatch
) -> None:
    path = _write_pdf(tmp_path / "scan-confidence.pdf", [("", 0, "scan")])

    def invalid_confidence(_self, _image):
        return _pixel_boxes(
            _image,
            [
                {
                    "text": "NAN CONFIDENCE LINE",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": float("nan"),
                }
            ],
        )

    monkeypatch.setattr(LocalImageBackend, "_run_ocr", invalid_confidence)
    parsed = LocalPdfBackend(ocr="auto").parse(str(path))
    report = parsed.meta["quality_report"]

    assert parsed.blocks[0].confidence == 0.0
    assert report["low_confidence_warnings"][0]["confidence"] == 0.0


def test_quality_counts_and_incremental_ingestion(tmp_path, fake_ocr, store) -> None:
    native = _write_pdf(tmp_path / "native.pdf", [("Native useful document text", 0, None)])
    scan = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])
    pipeline = IngestPipeline(store, LocalBackend(ocr="auto"))

    first = pipeline.ingest_file(native)
    second = pipeline.ingest_file(native)
    scan_result = pipeline.ingest_file(scan)

    assert first["status"] == "indexed"
    assert second["status"] == "skipped"
    assert first["block_count"] == 1
    assert first["quality_report"]["native_page_count"] == 1
    assert scan_result["quality_report"]["ocr_page_count"] == 1
    assert pipeline.ingest_file(native)["status"] == "skipped"
    assert pipeline.ingest_file(native, ocr="off")["status"] == "indexed"
    assert pipeline.ingest_file(native, ocr="auto")["status"] == "indexed"
    assert pipeline.ingest_file(native, ocr_min_useful_chars=5)["status"] == "indexed"


def test_repeated_ingestion_skips_without_rerunning_ocr(tmp_path, fake_ocr, store) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])
    pipeline = IngestPipeline(store, LocalBackend(ocr="auto"))

    first = pipeline.ingest_file(path)
    calls_after_first = len(fake_ocr)
    second = pipeline.ingest_file(path)
    third = pipeline.ingest_file(path, ocr="auto", ocr_min_useful_chars=20)

    assert first["status"] == "indexed"
    assert second["status"] == third["status"] == "skipped"
    assert len(fake_ocr) == calls_after_first == 1
    assert second["quality_report"] == first["quality_report"]


def test_backend_defaults_survive_omitted_request_options(tmp_path, fake_ocr, store) -> None:
    path = _write_pdf(tmp_path / "scan.pdf", [("", 0, "scan")])
    pipeline = IngestPipeline(store, LocalBackend(ocr="auto", ocr_min_useful_chars=7))

    first = pipeline.ingest_file(path)
    second = pipeline.ingest_file(path)

    assert first["quality_report"]["parse_options"] == {
        "ocr": "auto",
        "ocr_min_useful_chars": 7,
    }
    assert second["status"] == "skipped"
    assert len(fake_ocr) == 1


def test_quality_report_is_bounded(tmp_path, fake_ocr) -> None:
    pages = [
        {
            "page": index,
            "lines": [],
            "page_width": 300.0,
            "page_height": 400.0,
            "rotation": 0,
            "native_text": "",
            "native_useful_chars": 0,
            "is_blank": True,
            "visible_ink_fraction": 0.0,
            "ocr_items": [],
            "ocr_bbox_discarded": 0,
            "ocr_empty_text_discarded": 0,
            "ocr_selected": False,
            "ocr_attempted": False,
            "ocr_failed": False,
            "ocr_error": None,
            "render_failed": False,
            "native_error": None,
            "ocr_duration_seconds": 0.0,
        }
        for index in range(1, 126)
    ]
    report = LocalPdfBackend._quality_report(
        doc_id="doc",
        digest="hash",
        pages=pages,
        blocks=[],
        markdown="",
        ocr_mode="all",
        min_useful_chars=20,
        ocr_duration=0,
        failures=[{"page": 1, "stage": "ocr", "reason": "failure"} for _ in range(105)],
        low_confidence=[],
        low_text=[{"page": 1, "code": "low_ocr_text"} for _ in range(105)],
        render_warnings=[{"page": 1, "code": "page_render_failed"} for _ in range(105)],
    )

    assert report["page_count"] == 125
    assert len(report["pages"]) == 100
    assert report["pages_omitted_count"] == 25
    assert len(report["failures"]) == len(report["ocr_failures"]) == 100
    assert len(report["low_text_warnings"]) == 100
    assert report["failures_truncated"] is True
    assert report["ocr_failures_truncated"] is True
    assert report["warnings_truncated"] is True


def test_legacy_quality_summary_does_not_invent_measurements(store, tmp_path) -> None:
    document = ParsedDocument(doc_id="legacy", title="legacy", markdown="legacy text", page_count=2)
    store.save(document)
    store._conn.execute("UPDATE documents SET meta_json = '{}' WHERE doc_id = 'legacy'")
    store._conn.commit()

    report = store.get_quality_report("legacy")

    assert report["report_status"] == "legacy_summary"
    assert report["native_page_count"] is None
    assert report["blank_page_count"] is None
    assert report["ocr_page_count"] is None
    assert report["ocr_duration_seconds"] is None
    assert store.get_quality_report("missing") is None


def test_sqlite_locator_column_migration(tmp_path) -> None:
    database = tmp_path / "old.db"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE documents (
            doc_id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT, backend TEXT NOT NULL,
            source_kind TEXT NOT NULL, page_count INTEGER NOT NULL, sha256 TEXT, size INTEGER,
            mtime REAL, markdown TEXT, meta_json TEXT, status TEXT, superseded_by TEXT,
            indexed_at REAL
        );
        CREATE TABLE blocks (
            block_id INTEGER PRIMARY KEY, doc_id TEXT, ordinal INTEGER, page INTEGER,
            char_start INTEGER, char_end INTEGER, heading_path TEXT, kind TEXT, text TEXT,
            bbox_json TEXT, confidence REAL, embedding_content_hash TEXT
        );
        """
    )
    connection.commit()
    connection.close()

    migrated = Store(database)
    try:
        columns = {row[1] for row in migrated._conn.execute("PRAGMA table_info(blocks)")}
        assert "locator_json" in columns
    finally:
        migrated.close()


def test_structured_file_open_failure_keeps_page_count_unknown(tmp_path, monkeypatch) -> None:
    path = tmp_path / "placeholder.pdf"
    path.write_bytes(b"WPS cloud placeholder")

    def invalid_argument(**_kwargs):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(pymupdf, "open", invalid_argument)
    with pytest.raises(BackendError) as raised:
        LocalPdfBackend(ocr="auto").parse(str(path))

    payload = raised.value.to_dict()
    assert payload["failure_stage"] == "file_open"
    assert payload["page_count"] is None
    assert payload["likely_cloud_placeholder"] is True
    assert "local copy" in payload["advice"]
    assert payload["recoverable"] is True


def test_malformed_pdf_open_failure_is_structured(tmp_path) -> None:
    path = tmp_path / "malformed.pdf"
    data = b"%PDF-1.7\nnot a usable PDF\n%%EOF\n"
    path.write_bytes(data)

    with pytest.raises(Exception) as open_error:
        pymupdf.open(stream=data, filetype="pdf")

    with pytest.raises(BackendError) as raised:
        LocalPdfBackend().parse(str(path))

    payload = raised.value.to_dict()
    assert payload["stage"] == "open"
    assert payload["failure_stage"] == "file_open"
    assert payload["page_count"] is None
    assert payload["cause_type"] == type(open_error.value).__name__
    assert str(open_error.value) in payload["reason"]
    assert payload["advice"]
    assert payload["recoverable"] is True


def test_malformed_pdf_upload_returns_structured_file_open_error(tmp_path) -> None:
    data = b"%PDF-1.7\nnot a usable PDF\n%%EOF\n"
    with pytest.raises(Exception) as open_error:
        pymupdf.open(stream=data, filetype="pdf")
    upload_root = tmp_path / "uploads"
    app = build_http_app(
        tmp_path / "index.db",
        allowed_roots=[tmp_path],
        upload_dir=upload_root,
    )

    with TestClient(app) as client:
        response = client.post(
            "/upload",
            files={"file": ("malformed.pdf", data, "application/pdf")},
        )

    payload = response.json()
    assert response.status_code == 400
    assert payload["stage"] == "open"
    assert payload["failure_stage"] == "file_open"
    assert payload["page_count"] is None
    assert payload["cause_type"] == type(open_error.value).__name__
    assert str(open_error.value) in payload["reason"]
    assert payload["advice"]
    assert payload["recoverable"] is True
    assert list(upload_root.glob("*")) == []


def test_directory_ingestion_preserves_structured_failures(tmp_path, fake_ocr, store, monkeypatch) -> None:
    (tmp_path / "corpus").mkdir()
    good = _write_pdf(tmp_path / "corpus" / "good.pdf", [("Native useful document text", 0, None)])
    bad = good.parent / "offline.pdf"
    bad.write_bytes(b"cloud placeholder")
    original_open = pymupdf.open

    def selective_open(*args, **kwargs):
        if b"cloud placeholder" in kwargs.get("stream", b""):
            raise OSError(22, "Invalid argument")
        return original_open(*args, **kwargs)

    monkeypatch.setattr(pymupdf, "open", selective_open)
    results = IngestPipeline(store, LocalBackend(ocr="auto")).ingest_dir(good.parent)

    assert len(results) == 2
    failure = next(result for result in results if result["title"] == "offline")
    assert failure["failure_stage"] == "file_open"
    assert failure["page_count"] is None
    assert failure["likely_cloud_placeholder"] is True


def test_legacy_parser_wrapper_remains_compatible(tmp_path, fake_ocr, store) -> None:
    text = "Native text with enough useful characters to remain complete."
    path = _write_pdf(tmp_path / "native.pdf", [(text, 0, None)])

    class LegacyBackend:
        name = "local"

        def parse(self, source, *, title=None):
            return LocalPdfBackend().parse(source, title=title)

    pipeline = IngestPipeline(store, LegacyBackend())
    first = pipeline.ingest_file(path, ocr="all")
    second = pipeline.ingest_file(path, ocr="all")

    assert first["quality_report"]["parse_options"]["ocr"] == "off"
    assert second["status"] == "skipped"


def test_cli_invalid_ocr_option_is_structured(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        main(
            ["--db", str(tmp_path / "index.db"), "index", str(tmp_path / "input.pdf"), "--ocr", "invalid", "--json"]
        )
    assert raised.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_locator_round_trip_through_store_cli_rest_and_evidence(tmp_path, fake_ocr, store, capsys) -> None:
    text = "LocatorRoundTripEvidence native useful sentence"
    path = _write_pdf(tmp_path / "roundtrip.pdf", [(text, 0, None)])
    parsed = LocalPdfBackend().parse(str(path))
    store.save(parsed, source=str(path), fingerprint=Store.fingerprint(path))
    doc_id = parsed.doc_id
    expected = parsed.blocks[0].locator

    assert store.get_blocks(doc_id)[0].locator == expected
    assert store.search("LocatorRoundTripEvidence")[0]["locator"] == expected
    assert store.locate(doc_id, "LocatorRoundTripEvidence")[0]["locator"] == expected

    assert main(["--db", str(store.path), "locate", doc_id, "LocatorRoundTripEvidence", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["locator"] == expected

    app = build_http_app(store.path, allowed_roots=[tmp_path])
    with TestClient(app) as client:
        response = client.post("/search", json={"query": "LocatorRoundTripEvidence"})
        assert response.json()["results"][0]["locator"] == expected
        source = client.get(f"/documents/{doc_id}/source#page=1")
        assert source.status_code == 200
        quality = client.get(f"/documents/{doc_id}/quality")
        assert quality.json()["doc_id"] == doc_id

    bundle = CitationVerifier(store).evidence_bundle("LocatorRoundTripEvidence", doc_ids=[doc_id])
    receipt = CitationVerifier(store).verify(doc_id, text)
    assert bundle["evidence"][0]["locator"] == expected
    assert receipt["locator"] == expected
    assert receipt["checks"]["locator_valid"] is True


def test_source_endpoint_rejects_changed_bytes_and_citation_reports_change(
    tmp_path, store
) -> None:
    text = "SourceIntegrity original native sentence"
    path = _write_pdf(tmp_path / "integrity.pdf", [(text, 0, None)])
    result = IngestPipeline(store).ingest_file(path, ocr="off")
    doc_id = result["doc_id"]
    indexed_sha256 = store.get_document(doc_id)["sha256"]
    indexed_locator = store.get_blocks(doc_id)[0].locator
    indexed_quality = store.get_quality_report(doc_id)
    assert indexed_locator["content_sha256"] == indexed_sha256
    assert indexed_quality["content_sha256"] == indexed_sha256

    app = build_http_app(store.path, allowed_roots=[tmp_path])
    with TestClient(app) as client:
        unchanged = client.get(f"/documents/{doc_id}/source")
        assert unchanged.status_code == 200
        assert hashlib.sha256(unchanged.content).hexdigest() == indexed_sha256
        assert unchanged.headers["content-type"] == "application/pdf"
        assert unchanged.headers["x-content-type-options"] == "nosniff"

        _write_pdf(path, [("SourceIntegrity replacement native sentence", 0, None)])
        changed_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        assert changed_sha256 != indexed_sha256
        changed = client.get(f"/documents/{doc_id}/source")
        assert changed.status_code == 409
        assert changed.json()["reason"] == "source_changed_since_index"
        assert changed.json()["doc_id"] == doc_id
        assert changed.json()["indexed_sha256"] == indexed_sha256
        assert changed.json()["source_sha256"] == changed_sha256
        assert "replacement" not in changed.text
        assert store.get_blocks(doc_id)[0].locator == indexed_locator
        assert store.get_quality_report(doc_id) == indexed_quality

    citation = CitationVerifier(store).verify(doc_id, text)
    assert citation["status"] == "unverifiable"
    assert "source_changed_since_index" in citation["warnings"]

    path.unlink()
    missing_app = build_http_app(store.path, allowed_roots=[tmp_path])
    with TestClient(missing_app) as client:
        quality = client.get(f"/documents/{doc_id}/quality")
        assert quality.status_code == 200
        assert quality.json() == indexed_quality
        assert quality.json()["content_sha256"] == indexed_sha256
        missing = client.get(f"/documents/{doc_id}/source")
        assert missing.status_code == 404
        assert missing.json() == {"error": "源文件不可用"}
        assert not missing.content.startswith(b"%PDF-")
        assert "SourceIntegrity replacement native sentence" not in missing.text

    missing_citation = CitationVerifier(store).verify(doc_id, text)
    assert missing_citation["status"] == "warning"
    assert "source_unavailable" in missing_citation["warnings"]
    assert "source_changed_since_index" not in missing_citation["warnings"]
    assert missing_citation["checks"]["page_text_match"] is None
    assert missing_citation["checks"]["page_text_coverage"] is None
    assert missing_citation["locator"] == indexed_locator
    assert missing_citation["checks"]["locator_valid"] is True
    assert missing_citation["provenance"]["content_sha256"] == indexed_sha256
    assert store.get_document(doc_id)["status"] == "active"
    assert store.get_blocks(doc_id)[0].locator == indexed_locator
    assert store.get_quality_report(doc_id) == indexed_quality
    assert store.search(text)[0]["locator"] == indexed_locator


async def test_locator_round_trip_through_mcp(tmp_path, fake_ocr) -> None:
    from fastmcp import Client

    text = "McpLocatorRoundTrip native useful sentence"
    path = _write_pdf(tmp_path / "mcp.pdf", [(text, 0, None)])
    server = build_server(tmp_path / "index.db")
    try:
        async with Client(server) as client:
            indexed = await client.call_tool(
                "index_document", {"path": str(path), "ocr": "off"}
            )
            doc_id = indexed.data["doc_id"]
            expected = (await client.call_tool("list_documents", {})).data
            hits = (await client.call_tool("search", {"query": "McpLocatorRoundTrip"})).data
            located = (await client.call_tool("locate", {"doc_id": doc_id, "snippet": "McpLocatorRoundTrip"})).data
            verified = (await client.call_tool("verify_citation", {"doc_id": doc_id, "quote": text})).data
            evidence = (await client.call_tool("evidence_bundle", {"query": "McpLocatorRoundTrip"})).data
            quality = (await client.call_tool("document_quality", {"doc_id": doc_id})).data
            missing = (await client.call_tool("document_quality", {"doc_id": "missing"})).data
        assert expected[0]["doc_id"] == doc_id
        assert hits[0]["locator"]["provenance"] == "native_text"
        assert located[0]["locator"] == hits[0]["locator"]
        assert verified["locator"] == hits[0]["locator"]
        assert evidence["evidence"][0]["locator"] == hits[0]["locator"]
        assert quality["doc_id"] == doc_id
        assert missing["status"] == "not_found"
    finally:
        store = getattr(server, "doclens_store", None)
        if store is not None:
            store.close()


def test_cli_quality_rejects_inactive_documents(tmp_path, fake_ocr, store, capsys) -> None:
    text = "Native useful quality report text"
    parsed = LocalPdfBackend().parse(str(_write_pdf(tmp_path / "quality.pdf", [(text, 0, None)])))
    store.save(parsed)
    store._conn.execute("UPDATE documents SET status = 'superseded' WHERE doc_id = ?", (parsed.doc_id,))
    store._conn.commit()

    assert main(["--db", str(store.path), "quality", parsed.doc_id, "--json"]) == 1
    assert "失效" in capsys.readouterr().err
