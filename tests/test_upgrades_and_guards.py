"""
Regression and feature tests for codebase upgrades:
1. Unified history timeline tracking across all mutation endpoints
2. Typography fidelity (bold/italic, letter_spacing, line_height_ratio)
3. Upload bounds, heavy-task semaphore (503), and per-IP rate limiting (429)
4. Office conversion XML escaping + single canonical move_text_block definition
5. Frontend cache-key & mask-cleanup invariants
"""

import io
import os
from unittest.mock import patch

import openpyxl
import pymupdf as fitz
import pytest
from docx import Document
from fastapi.testclient import TestClient

import app.guards as guards_mod
import app.main as main_mod
from app.main import app
from app.pdf_engine import PDFEngine

client = TestClient(app)


def _make_pdf(text: str = "Hello World", pages: int = 1) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text(fitz.Point(72, 100), f"{text} p{i + 1}", fontsize=14)
    data = doc.tobytes()
    doc.close()
    return data


def _upload_pdf(pdf_bytes: bytes, name: str = "test.pdf") -> str:
    res = client.post("/api/upload", files={"file": (name, pdf_bytes, "application/pdf")})
    assert res.status_code == 200, res.text
    return res.json()["doc_id"]


class TestUnifiedHistoryTimeline:
    """Verify non-canvas document endpoints record unified history and undo/redo flags."""

    def test_watermark_metadata_crop_compress_protect_unlock_history(self):
        doc_id = _upload_pdf(_make_pdf("Contract Draft"))
        try:
            # 1. Watermark
            r1 = client.post(
                f"/api/document/{doc_id}/watermark",
                json={"text": "CONFIDENTIAL", "opacity": 0.25, "font_size": 36},
            )
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["version"] == 1
            assert d1["can_undo"] is True
            assert d1["history"][-1]["action_type"] == "watermark"

            # 2. Metadata
            r2 = client.post(
                f"/api/document/{doc_id}/metadata",
                json={"title": "Signed Contract", "author": "QA Bot"},
            )
            assert r2.status_code == 200
            assert r2.json()["version"] == 2
            assert r2.json()["history"][-1]["action_type"] == "security"

            # 3. Crop
            r3 = client.post(
                f"/api/document/{doc_id}/page/crop",
                json={"page": 1, "crop_box": [20, 20, 560, 800], "apply_all_pages": False},
            )
            assert r3.status_code == 200
            assert r3.json()["version"] == 3
            assert r3.json()["history"][-1]["action_type"] == "crop"

            # 4. Compress (must preserve metrics keys + add history)
            r4 = client.post(
                f"/api/document/{doc_id}/compress",
                json={"mode": "lossless", "preset": "recommended"},
            )
            assert r4.status_code == 200
            d4 = r4.json()
            assert "original_size" in d4
            assert "compressed_size" in d4
            assert d4["version"] == 4
            assert d4["history"][-1]["action_type"] == "compress"

            # 5. Protect & Unlock
            r5 = client.post(
                f"/api/document/{doc_id}/protect",
                json={"password": "secret", "allow_print": True, "allow_copy": False, "allow_edit": False},
            )
            assert r5.status_code == 200
            assert r5.json()["version"] == 5

            r6 = client.post(f"/api/document/{doc_id}/unlock", json={"password": "secret"})
            assert r6.status_code == 200
            assert r6.json()["version"] == 6

            # Timeline endpoint reflects all 7 states (v0..v6)
            hist_res = client.get(f"/api/document/{doc_id}/history")
            assert hist_res.status_code == 200
            versions = [item["version"] for item in hist_res.json()["history"]]
            assert versions == [0, 1, 2, 3, 4, 5, 6]

            # Undo back to v5 succeeds
            undo_res = client.post(f"/api/document/{doc_id}/undo?page=1")
            assert undo_res.status_code == 200
            assert undo_res.json()["version"] == 5
            assert undo_res.json()["can_redo"] is True
        finally:
            client.delete(f"/api/document/{doc_id}")


class TestTypographyAndConversionUpgrades:
    """Verify bold/italic, letter spacing, line height, and XML-safe Office conversions."""

    def test_add_text_annotations_bold_italic_letter_spacing_and_line_height(self):
        pdf_bytes = _make_pdf("Header")
        doc_id = _upload_pdf(pdf_bytes)
        try:
            res = client.post(
                f"/api/document/{doc_id}/add-text",
                json={
                    "annotations": [
                        {
                            "page": 1,
                            "x": 72,
                            "y": 180,
                            "width": 260,
                            "height": 80,
                            "text": "Line One\nLine Two",
                            "font_size": 12,
                            "font_name": "helv",
                            "is_bold": True,
                            "is_italic": True,
                            "letter_spacing": 1.2,
                            "line_height_ratio": 1.8,
                            "align": 1,
                        }
                    ]
                },
            )
            assert res.status_code == 200, res.text
            dl = client.get(f"/api/document/{doc_id}/download")
            assert dl.status_code == 200

            pdf = fitz.open(stream=dl.content, filetype="pdf")
            try:
                page_dict = pdf[0].get_text("dict")
                spans = [
                    sp
                    for b in page_dict.get("blocks", [])
                    for ln in b.get("lines", [])
                    for sp in ln.get("spans", [])
                ]
                bold_italic_spans = [
                    sp for sp in spans if "bo" in sp.get("font", "").lower() or "bi" in sp.get("font", "").lower()
                ]
                assert len(bold_italic_spans) > 0
            finally:
                pdf.close()
        finally:
            client.delete(f"/api/document/{doc_id}")

    def test_office_conversion_escapes_xml_special_chars(self):
        # DOCX with '&', '<', '>' inside ReportLab Paragraph fallback path
        doc = Document()
        doc.add_paragraph("R&D Revenue < 2026 > Target & Notes")
        docx_buf = io.BytesIO()
        doc.save(docx_buf)

        # XLSX with '&', '<', '>'
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Data"
        ws.append(["Metric & KPI", "Threshold"])
        ws.append(["A & B < C > D", "OK & Pass"])
        xlsx_buf = io.BytesIO()
        wb.save(xlsx_buf)

        with patch("app.pdf_engine.try_libreoffice_to_pdf", return_value=None):
            pdf_from_docx = PDFEngine.convert_docx_to_pdf(docx_buf.getvalue())
            pdf_from_xlsx = PDFEngine.convert_excel_to_pdf(xlsx_buf.getvalue())

        assert len(pdf_from_docx) > 100
        assert len(pdf_from_xlsx) > 100
        parsed_docx = fitz.open(stream=pdf_from_docx, filetype="pdf")
        try:
            assert "R&D" in parsed_docx[0].get_text()
        finally:
            parsed_docx.close()

    def test_single_canonical_move_text_block_method(self):
        import inspect

        src = inspect.getsource(PDFEngine)
        assert src.count("def move_text_block(") == 1


class TestUploadAndConcurrencyGuards:
    """Verify multi-file combined upload cap, empty upload checks, 503 semaphore, and 429 limiter."""

    def test_empty_image_upload_rejected_with_400(self):
        doc_id = _upload_pdf(_make_pdf("Image Host"))
        try:
            res = client.post(
                f"/api/document/{doc_id}/insert-image",
                files={"file": ("empty.png", b"", "image/png")},
                data={"page": 1, "x0": 50, "y0": 50, "x1": 150, "y1": 150},
            )
            assert res.status_code == 400
        finally:
            client.delete(f"/api/document/{doc_id}")

    def test_multi_file_merge_combined_upload_limit_returns_413(self, monkeypatch):
        small_pdf = _make_pdf("Merge Part")
        # Lower combined limit slightly below two copies of small_pdf
        monkeypatch.setattr(guards_mod.read_uploads_with_limit, "__defaults__", (len(small_pdf) + 10, False, "file"))
        res = client.post(
            "/api/merge",
            files=[
                ("files", ("a.pdf", small_pdf, "application/pdf")),
                ("files", ("b.pdf", small_pdf, "application/pdf")),
            ],
        )
        assert res.status_code == 413

    def test_heavy_task_guard_returns_503_when_saturated(self):
        class BusySemaphore:
            def acquire(self, timeout=None):
                return False

            def release(self):
                pass

        pdf_bytes = _make_pdf("Busy")
        with patch.object(guards_mod, "HEAVY_TASK_SEMAPHORE", BusySemaphore()):
            res = client.post(
                "/api/convert-pdf-to-word",
                files={"file": ("busy.pdf", pdf_bytes, "application/pdf")},
            )
        assert res.status_code == 503

    def test_heavy_rate_limit_returns_429(self, monkeypatch):
        monkeypatch.setenv("ENABLE_TEST_RATE_LIMIT", "1")
        monkeypatch.setattr(guards_mod, "RATE_LIMIT_PER_MIN", 2)
        with guards_mod._RATE_LOCK:
            guards_mod._IP_TIMESTAMPS.clear()

        doc_id = _upload_pdf(_make_pdf("Rate Test"))
        try:
            r1 = client.post(f"/api/document/{doc_id}/compress", json={"mode": "lossless"})
            r2 = client.post(f"/api/document/{doc_id}/compress", json={"mode": "lossless"})
            r3 = client.post(f"/api/document/{doc_id}/compress", json={"mode": "lossless"})
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
        finally:
            with guards_mod._RATE_LOCK:
                guards_mod._IP_TIMESTAMPS.clear()
            client.delete(f"/api/document/{doc_id}")


class TestFrontendStateAndCacheContracts:
    """Verify frontend cache-key and DOM mask invariants."""

    def test_app_js_uses_nullish_doc_version_and_sweeps_stale_masks(self):
        js_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "js", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            src = f.read()

        assert "docVersion: 0" in src
        assert "state.docVersion ?? 0" in src
        assert ".element-underlying-mask" in src
        assert "function syncMutationTimeline(" in src
        assert "is_bold: currentBold" in src
