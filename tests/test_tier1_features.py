"""
Verification tests for Tier 1 features:
1. Session Recovery (`GET /api/document/{doc_id}/resume`)
2. Multi-Zone Header, Footer & Bates Numbering (`POST /api/document/{doc_id}/header-footer`)
3. Interactive eSign Studio, Recovery Banner, and Header/Footer HTML & JS wiring
"""

import os
import subprocess
import sys
import time
import urllib.request

import pymupdf as fitz
import pytest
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

    def test_static_assets_use_revalidation_cache_control_and_v2110_buster(self):
        html_res = client.get("/")
        assert html_res.status_code == 200
        assert "/static/css/style.css?v=2.11.0" in html_res.text
        assert "/static/js/app.js?v=2.11.0" in html_res.text

        js_res = client.get("/static/js/app.js?v=2.11.0")
        assert js_res.status_code == 200
        assert "max-age=0" in js_res.headers.get("cache-control", "")


class TestTier1EndToEndChromium:
    def test_real_browser_esign_header_footer_and_session_recovery(self, tmp_path):
        playwright_sync = pytest.importorskip("playwright.sync_api")
        pdf_file = tmp_path / "e2e_contract.pdf"
        pdf_file.write_bytes(_make_pdf(2))

        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "18766"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            ready = False
            for _ in range(40):
                try:
                    urllib.request.urlopen("http://127.0.0.1:18766/", timeout=1)
                    ready = True
                    break
                except Exception:
                    time.sleep(0.25)
            assert ready, "Uvicorn test server failed to become ready"

            errors = []
            bad_http = []
            with playwright_sync.sync_playwright() as p:
                try:
                    browser = p.chromium.launch()
                except Exception as exc:
                    pytest.skip(f"Chromium binary unavailable: {exc}")

                page = browser.new_page(viewport={"width": 1366, "height": 850})
                page.on("pageerror", lambda e: errors.append(f"PAGEERROR: {e}"))
                page.on("console", lambda m: errors.append(f"CONSOLE.{m.type}: {m.text}") if m.type == "error" else None)
                page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 and "/resume" not in r.url else None)

                # 1. Landing Page global controls & Dark Mode
                page.goto("http://127.0.0.1:18766/", wait_until="networkidle")
                assert page.is_visible("#btnThemeToggle")
                assert page.is_visible("#btnCommandPalette")
                page.click("#btnThemeToggle")
                assert page.get_attribute("html", "data-theme") == "dark"
                page.click("#btnThemeToggle")
                assert page.get_attribute("html", "data-theme") == "light"

                # 2. Upload PDF -> single-row navbar + split sidebar rail
                page.set_input_files("#pdfFileInput", str(pdf_file))
                page.wait_for_selector("#workspaceSection", state="visible", timeout=10000)
                page.wait_for_function("() => document.getElementById('pdfPageImage')?.src?.startsWith('data:')", timeout=10000)

                nav_box = page.locator(".navbar").bounding_box()
                cmd_box = page.locator("#btnCommandPalette").bounding_box()
                assert nav_box["height"] <= 60
                assert cmd_box["y"] + cmd_box["height"] <= nav_box["y"] + nav_box["height"] + 2

                # 3. eSign Draw + Undo + Save to Vault + Place Signature + Preview Re-Place
                page.click('.tab-btn[data-tab="tab-image"]')
                cbox = page.locator("#esignCanvas").bounding_box()
                page.mouse.move(cbox["x"] + 25, cbox["y"] + 45)
                page.mouse.down()
                page.mouse.move(cbox["x"] + 130, cbox["y"] + 75, steps=5)
                page.mouse.up()

                page.click("#btnEsignSaveVault")
                page.wait_for_timeout(150)
                assert page.text_content("#esignVaultCount") == "1"

                page.click("#btnEsignPlaceCanvas")
                page.wait_for_selector("#interactiveOverlay .live-transform-box.mode-image", timeout=5000)

                # Commit via floating toolbar Apply button
                page.locator("#interactiveOverlay .tb-apply, #interactiveOverlay .live-transform-box.mode-image .transform-floating-toolbar button.text-success, #interactiveOverlay .live-transform-box.mode-image .transform-floating-toolbar button").last
                apply_btn = page.locator('#interactiveOverlay .live-transform-box.mode-image .transform-floating-toolbar button[title*="Place"], #interactiveOverlay .live-transform-box.mode-image .transform-floating-toolbar button[title*="Save"], #interactiveOverlay .live-transform-box.mode-image .tb-apply').first
                apply_btn.click()
                page.wait_for_function("() => state.docVersion === 1 && state.pageImages.length === 1", timeout=8000)

                # Type mode + vault placement trigger
                page.click("#btnEsignModeType")
                page.fill("#esignTypeInput", "Jane Hancock")
                page.click("#btnEsignPlaceCanvas")
                page.wait_for_selector("#interactiveOverlay .live-transform-box.mode-image", timeout=5000)
                # Ensure "Place on Document" preview button also works without file input error
                page.click("#btnPlaceImageOnCanvas")
                page.wait_for_selector("#interactiveOverlay .live-transform-box.mode-image", timeout=5000)
                page.keyboard.press("Escape")
                page.wait_for_timeout(100)

                # Ensure 1-click Vault signature thumbnail also opens placement box
                page.locator("#esignVaultList img").first.click()
                page.wait_for_selector("#interactiveOverlay .live-transform-box.mode-image", timeout=5000)
                page.keyboard.press("Escape")

                # 4. Header, Footer & Bates Numbering
                page.click('.tab-btn[data-tab="tab-page-numbers"]')
                page.fill("#hfHeaderLeft", "CONFIDENTIAL")
                page.fill("#hfFooterCenter", "Page {page} of {total}")
                page.fill("#hfFooterRight", "{bates}")
                page.fill("#hfBatesPrefix", "EX-")
                page.click("#btnApplyHeaderFooter")
                page.wait_for_function("() => state.docVersion === 2", timeout=8000)
                assert page.is_disabled("#btnUndo") is False

                # 5. Refresh Session Recovery via /resume
                doc_id_before = page.evaluate("state.docId")
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#workspaceSection", state="visible", timeout=10000)
                page.wait_for_function("() => state.docVersion === 2", timeout=8000)
                assert page.evaluate("state.docId") == doc_id_before
                assert page.text_content("#activeFilename") == "e2e_contract.pdf"

                assert errors == [], f"Console/Page errors detected during workspace operations: {errors}"
                assert bad_http == [], f"Unexpected HTTP errors detected: {bad_http}"

                # 6. IndexedDB reconnect banner when server session expires (404)
                page_errors = []
                page.on("pageerror", lambda e: page_errors.append(f"PAGEERROR: {e}"))
                page.evaluate("async () => { await fetch(`/api/document/${state.docId}/close`, { method: 'POST' }); }")
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#sessionRecoveryBanner", state="visible", timeout=8000)
                assert "e2e_contract.pdf" in page.text_content("#recoveryBannerTitle")

                # Click 1-click Resume -> re-uploads from IndexedDB and opens workspace
                page.click("#btnResumeSession")
                page.wait_for_selector("#workspaceSection", state="visible", timeout=10000)
                assert page.text_content("#activeFilename") == "e2e_contract.pdf"
                assert page_errors == [], f"Page errors during IndexedDB recovery: {page_errors}"

                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=5)
