import concurrent.futures
import os
import pathlib
import pymupdf as fitz
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app, DOC_STORE, STATIC_DIR, _BYTE_CACHE, STORE_LOCK

client = TestClient(app)


def _make_pdf(label: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 80), label, fontsize=16)
    out = doc.tobytes()
    doc.close()
    return out


def test_frontend_download_avoids_location_navigation():
    """btnDownload must use fetch+Blob instead of window.location.href (which fires beforeunload)."""
    js_path = pathlib.Path(STATIC_DIR) / "js" / "app.js"
    src = js_path.read_text(encoding="utf-8")
    assert "window.location.href = `/api/document/${state.docId}/download`" not in src
    assert "fetch(`/api/document/${state.docId}/download`)" in src


def test_concurrent_multi_session_isolation():
    """Multiple concurrent user sessions upload, edit, and download without cross-talk or errors."""
    session_labels = [f"Concurrent-Session-{i}" for i in range(6)]

    def run_session(label: str):
        pdf_bytes = _make_pdf(label)
        up = client.post("/api/upload", files={"file": (f"{label}.pdf", pdf_bytes, "application/pdf")})
        assert up.status_code == 200, up.text
        doc_id = up.json()["doc_id"]

        edit = client.post(
            f"/api/document/{doc_id}/add-text",
            json={"annotations": [{"page": 1, "x": 50, "y": 140, "text": f"Edited-{label}", "font_size": 12}]}
        )
        assert edit.status_code == 200, edit.text
        assert edit.json()["version"] == 1

        dl = client.get(f"/api/document/{doc_id}/download")
        assert dl.status_code == 200, dl.text
        assert dl.content.startswith(b"%PDF")

        doc = fitz.open(stream=dl.content, filetype="pdf")
        text = doc[0].get_text()
        doc.close()
        assert label in text
        assert f"Edited-{label}" in text

        close_res = client.delete(f"/api/document/{doc_id}")
        assert close_res.status_code == 200
        return doc_id

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        doc_ids = list(pool.map(run_session, session_labels))

    assert len(set(doc_ids)) == len(session_labels)


def test_ram_cache_eviction_recovers_from_disk(monkeypatch):
    """Evicting PDF bytes from RAM under MAX_CACHE_BYTES must transparently reload from disk."""
    pdf_a = _make_pdf("Cache-Evict-A")
    pdf_b = _make_pdf("Cache-Evict-B")
    monkeypatch.setattr(main_mod, "MAX_CACHE_BYTES", max(len(pdf_a), len(pdf_b)))

    res_a = client.post("/api/upload", files={"file": ("a.pdf", pdf_a, "application/pdf")})
    res_b = client.post("/api/upload", files={"file": ("b.pdf", pdf_b, "application/pdf")})
    assert res_a.status_code == 200 and res_b.status_code == 200
    doc_a = res_a.json()["doc_id"]
    doc_b = res_b.json()["doc_id"]

    try:
        # Session A's cached bytes should have been evicted from RAM to respect MAX_CACHE_BYTES
        with STORE_LOCK:
            assert doc_a not in _BYTE_CACHE
            assert doc_b in _BYTE_CACHE

        # Downloading Session A still succeeds by reading v0.pdf from disk
        dl_a = client.get(f"/api/document/{doc_a}/download")
        assert dl_a.status_code == 200
        doc = fitz.open(stream=dl_a.content, filetype="pdf")
        assert "Cache-Evict-A" in doc[0].get_text()
        doc.close()
    finally:
        client.delete(f"/api/document/{doc_a}")
        client.delete(f"/api/document/{doc_b}")


def test_session_rehydrates_from_disk_after_memory_reset():
    """Clearing DOC_STORE simulates worker restart/multi-worker access; meta.json recovers the session."""
    pdf_bytes = _make_pdf("Restart-Recovery")
    up = client.post("/api/upload", files={"file": ("recovery.pdf", pdf_bytes, "application/pdf")})
    assert up.status_code == 200
    doc_id = up.json()["doc_id"]

    try:
        edit = client.post(
            f"/api/document/{doc_id}/add-text",
            json={"annotations": [{"page": 1, "x": 60, "y": 150, "text": "Persisted-Edit", "font_size": 12}]}
        )
        assert edit.status_code == 200
        assert edit.json()["version"] == 1

        # Simulate process/worker memory wipe while disk session directory remains
        with STORE_LOCK:
            DOC_STORE.pop(doc_id, None)
            _BYTE_CACHE.pop(doc_id, None)

        hist = client.get(f"/api/document/{doc_id}/history")
        assert hist.status_code == 200, hist.text
        assert hist.json()["current_version"] == 1
        assert len(hist.json()["history"]) == 2

        dl = client.get(f"/api/document/{doc_id}/download")
        assert dl.status_code == 200
        doc = fitz.open(stream=dl.content, filetype="pdf")
        text = doc[0].get_text()
        doc.close()
        assert "Persisted-Edit" in text

        undo = client.post(f"/api/document/{doc_id}/undo")
        assert undo.status_code == 200
        assert undo.json()["version"] == 0
    finally:
        client.delete(f"/api/document/{doc_id}")
