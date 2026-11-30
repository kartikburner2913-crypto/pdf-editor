"""
Verification tests for Tier 1 features:
1. Session Recovery (`GET /api/document/{doc_id}/resume`)
2. Multi-Zone Header, Footer & Bates Numbering (`POST /api/document/{doc_id}/header-footer`)
3. Interactive eSign Studio, Recovery Banner, and Header/Footer HTML & JS wiring
"""

import os
import pymupdf as fitz
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _make_pdf(pages: int = 3) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text(fitz.Point(72, 140), f"Body Content Page {i + 1}", fontsize=13)
    out = doc.tobytes()
    doc.close()
    return out


def _upload_pdf(pdf_bytes: bytes, name: str = "contract.pdf") -> str:
    res = client.post("/api/upload", files={"file": (name, pdf_bytes, "application/pdf")})
    assert res.status_code == 200, res.text
    return res.json()["doc_id"]


class TestSessionRecoveryEndpoint:
    def test_resume_returns_latest_revision_and_timeline(self):
        doc_id = _upload_pdf(_make_pdf(2), "contract_alpha.pdf")
        try:
            # Make one mutation so we have version 1 + history
            wm = client.post(
                f"/api/document/{doc_id}/watermark",
                json={"text": "DRAFT", "opacity": 0.2, "font_size": 30},
            )
            assert wm.status_code == 200

            res = client.get(f"/api/document/{doc_id}/resume")
            assert res.status_code == 200, res.text
            data = res.json()
            assert data["status"] == "success"
            assert data["doc_id"] == doc_id
            assert data["filename"] == "contract_alpha.pdf"
            assert data["version"] == 1
            assert data["max_version"] == 1
            assert data["can_undo"] is True
            assert data["can_redo"] is False
            assert data["info"]["page_count"] == 2
            assert [h["version"] for h in data["history"]] == [0, 1]
        finally:
            client.delete(f"/api/document/{doc_id}")

    def test_resume_missing_doc_returns_404(self):
        res = client.get("/api/document/0000000000000000000000000000dead/resume")
        assert res.status_code == 404


class TestHeaderFooterAndBatesNumbering:
    def test_header_footer_bates_tokens_skip_first_and_undo(self):
        doc_id = _upload_pdf(_make_pdf(3), "exhibit_bundle.pdf")
        try:
            res = client.post(
                f"/api/document/{doc_id}/header-footer",
                json={
                    "header_left": "CONFIDENTIAL",
                    "header_right": "{filename}",
                    "footer_center": "Page {page} of {total}",
                    "footer_right": "{bates}",
                    "bates_prefix": "CASE-",
                    "bates_start": 10,
                    "bates_digits": 4,
                    "skip_first_page": True,
                    "font_size": 10,
                    "font_name": "helv",
                },
            )
            assert res.status_code == 200, res.text
            payload = res.json()
            assert payload["version"] == 1
            assert payload["can_undo"] is True

            dl = client.get(f"/api/document/{doc_id}/download")
            assert dl.status_code == 200
            pdf = fitz.open(stream=dl.content, filetype="pdf")
            try:
                p1_text = pdf[0].get_text()
                p2_text = pdf[1].get_text()
                p3_text = pdf[2].get_text()
            finally:
                pdf.close()

            # Page 1 skipped cleanly
            assert "CONFIDENTIAL" not in p1_text
            assert "CASE-" not in p1_text

            # Page 2 & 3 stamped with sequential Bates & dynamic tokens
            assert "CONFIDENTIAL" in p2_text
            assert "exhibit_bundle.pdf" in p2_text
            assert "Page 2 of 3" in p2_text
            assert "CASE-0010" in p2_text

            assert "Page 3 of 3" in p3_text
            assert "CASE-0011" in p3_text

            # Undo restores clean document
            undo = client.post(f"/api/document/{doc_id}/undo?page=1")
            assert undo.status_code == 200
            assert undo.json()["version"] == 0
        finally:
            client.delete(f"/api/document/{doc_id}")

    def test_header_footer_requires_at_least_one_zone(self):
        doc_id = _upload_pdf(_make_pdf(1), "empty_hf.pdf")
        try:
            res = client.post(
                f"/api/document/{doc_id}/header-footer",
                json={"header_left": "   ", "footer_center": ""},
            )
            assert res.status_code == 400
        finally:
            client.delete(f"/api/document/{doc_id}")


class TestTier1FrontendMarkupAndWiring:
    def test_html_contains_esign_recovery_and_header_footer_elements(self):
        base_dir = os.path.dirname(os.path.dirname(__file__))
        html_path = os.path.join(base_dir, "templates", "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            soup = BeautifulSoup(f.read(), "html.parser")

        for el_id in [
            "sessionRecoveryBanner",
            "btnResumeSession",
            "btnDismissRecovery",
            "esignStudioCard",
            "esignCanvas",
            "esignTypeInput",
            "esignVaultList",
            "btnEsignSaveVault",
            "btnEsignPlaceCanvas",
            "headerFooterBatesSection",
            "hfHeaderLeft",
            "hfFooterCenter",
            "hfBatesPrefix",
            "btnApplyHeaderFooter",
            "btnApplyPageNumbers",
        ]:
            assert soup.find(id=el_id) is not None, f"Missing element #{el_id} in templates/index.html"

    def test_js_wires_tier1_and_avoids_beforeunload_close_wipe(self):
        base_dir = os.path.dirname(os.path.dirname(__file__))
        js_path = os.path.join(base_dir, "static", "js", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            src = f.read()

        assert "function setupEsignStudio()" in src
        assert "function setupHeaderFooterBates()" in src
        assert "async function initSessionRecovery()" in src
        assert "/api/document/${state.docId}/header-footer" in src
        assert "/api/document/${savedMeta.docId}/resume" in src
        assert "navigator.sendBeacon(`/api/document/${state.docId}/close`)" not in src
