"""
PDF Studio & Editor - FastAPI Web Application
Provides RESTful APIs and serves the front page interactive interface.
High-performance, secure, and private PDF processing.
"""

import os
import io
import re
import json
import time
import uuid
import shutil
import threading
import urllib.parse
from collections import OrderedDict
from typing import List, Dict, Any, Optional, Union
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from pydantic import BaseModel

from app.pdf_engine import PDFEngine

from fastapi.middleware.gzip import GZipMiddleware

app = FastAPI(
    title="PDF Studio & Editor",
    description="High-performance, private, and secure PDF editor powered by PyMuPDF and FastAPI.",
    version="2.0.0"
)

# Enable automatic Gzip compression for all JSON and static payloads > 1KB
app.add_middleware(GZipMiddleware, minimum_size=1000)

# OWASP Recommended Security Response Headers Middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "frame-ancestors 'self';"
    )
    return response

# Security Constants & Validators
MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100 MB max payload ceiling
DOC_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

def validate_doc_id(doc_id: str) -> str:
    """Validate document ID against strict alphanumeric regex to prevent path traversal."""
    if not doc_id or not DOC_ID_REGEX.match(doc_id) or ".." in doc_id:
        raise HTTPException(status_code=400, detail="Invalid or unsafe document ID format.")
    return doc_id

def sanitize_filename(filename: str) -> str:
    """Strip path separators, control characters, and newlines to prevent response splitting."""
    if not filename:
        return "document.pdf"
    clean = re.sub(r'[\r\n\x00-\x1f\\/:"*?<>|]+', '_', os.path.basename(filename)).strip()
    return clean if clean else "document.pdf"

def validate_pdf_binary(contents: bytes) -> None:
    """Validate binary size and standard PDF magic-bytes header."""
    if len(contents) == 0:
        raise HTTPException(status_code=400, detail="The uploaded PDF file is empty.")
    if len(contents) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_SIZE // (1024 * 1024)}MB.")
    # Check for %PDF magic header in initial byte range
    if not (contents[:5].startswith(b"%PDF") or b"%PDF-" in contents[:1024]):
        raise HTTPException(status_code=400, detail="Invalid file: Missing standard %PDF- binary header.")

# Resolve paths
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
DATA_DIR = os.path.join(BASE_DIR, "data", "sessions")

os.makedirs(DATA_DIR, exist_ok=True)

class CachedStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        return response

if os.path.exists(STATIC_DIR):
    app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")

# Session store: doc_id -> { "filename": str, "current_version": int, "max_version": int, "updated_at": float }
DOC_STORE: Dict[str, Dict[str, Any]] = {}
MAX_STORE_ITEMS = int(os.environ.get("MAX_STORE_ITEMS", "50"))
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "7200"))  # 2 hours idle TTL
MAX_CACHE_BYTES = int(os.environ.get("MAX_CACHE_BYTES", str(96 * 1024 * 1024)))  # 96 MB RAM byte cache budget

STORE_LOCK = threading.RLock()
_DOC_LOCKS: Dict[str, threading.RLock] = {}
_BYTE_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_CACHE_BYTES_TOTAL = 0


def get_doc_lock(doc_id: str) -> threading.RLock:
    """Return a per-document reentrant lock so different sessions never block each other."""
    with STORE_LOCK:
        lock = _DOC_LOCKS.get(doc_id)
        if lock is None:
            lock = threading.RLock()
            _DOC_LOCKS[doc_id] = lock
        return lock


def _evict_cache_if_needed(keep_doc_id: Optional[str] = None) -> None:
    """Evict least-recently-used PDF bytes from RAM while keeping disk sessions intact."""
    global _CACHE_BYTES_TOTAL
    with STORE_LOCK:
        if _CACHE_BYTES_TOTAL <= MAX_CACHE_BYTES:
            return
        candidates = [k for k in _BYTE_CACHE.keys() if k != keep_doc_id]
        for old_id in candidates:
            if _CACHE_BYTES_TOTAL <= MAX_CACHE_BYTES:
                break
            removed = _BYTE_CACHE.pop(old_id, None)
            if removed is not None:
                _CACHE_BYTES_TOTAL = max(0, _CACHE_BYTES_TOTAL - len(removed))
            old_doc = DOC_STORE.get(old_id)
            if old_doc is not None:
                old_doc.pop("current_bytes", None)


def _cache_put_bytes(doc_id: str, pdf_bytes: bytes) -> None:
    """Store current PDF bytes in the bounded LRU cache."""
    global _CACHE_BYTES_TOTAL
    with STORE_LOCK:
        prev = _BYTE_CACHE.pop(doc_id, None)
        if prev is not None:
            _CACHE_BYTES_TOTAL = max(0, _CACHE_BYTES_TOTAL - len(prev))
        _BYTE_CACHE[doc_id] = pdf_bytes
        _CACHE_BYTES_TOTAL += len(pdf_bytes)
        _evict_cache_if_needed(keep_doc_id=doc_id)
        doc = DOC_STORE.get(doc_id)
        if doc is not None:
            doc["current_bytes"] = pdf_bytes


def _cache_get_bytes(doc_id: str) -> Optional[bytes]:
    """Retrieve cached PDF bytes and mark session as most-recently-used."""
    with STORE_LOCK:
        data = _BYTE_CACHE.get(doc_id)
        if data is not None:
            _BYTE_CACHE.move_to_end(doc_id)
        return data


def _cache_drop_bytes(doc_id: str) -> None:
    """Remove a session's PDF bytes from the RAM cache."""
    global _CACHE_BYTES_TOTAL
    with STORE_LOCK:
        removed = _BYTE_CACHE.pop(doc_id, None)
        if removed is not None:
            _CACHE_BYTES_TOTAL = max(0, _CACHE_BYTES_TOTAL - len(removed))
        doc = DOC_STORE.get(doc_id)
        if doc is not None:
            doc.pop("current_bytes", None)


def _atomic_write_bytes(path: str, content: bytes) -> None:
    """Write bytes atomically via temp file + os.replace to prevent partial reads."""
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "wb") as f:
        f.write(content)
    os.replace(tmp_path, path)


def _meta_path(doc_id: str) -> str:
    return os.path.join(DATA_DIR, doc_id, "meta.json")


def save_doc_meta(doc_id: str, doc: Dict[str, Any]) -> None:
    """Persist session metadata to disk so workers/restarts can recover active sessions."""
    doc_dir = os.path.join(DATA_DIR, doc_id)
    os.makedirs(doc_dir, exist_ok=True)
    meta_path = _meta_path(doc_id)
    payload = {
        "filename": doc.get("filename", "document.pdf"),
        "current_version": int(doc.get("current_version", 0)),
        "max_version": int(doc.get("max_version", 0)),
        "updated_at": float(doc.get("updated_at", time.time())),
        "last_zoom": doc.get("last_zoom"),
        "history": doc.get("history", []),
    }
    _atomic_write_bytes(meta_path, json.dumps(payload).encode("utf-8"))
    try:
        doc["_meta_mtime"] = os.path.getmtime(meta_path)
    except OSError:
        pass


def load_doc_meta(doc_id: str) -> Optional[Dict[str, Any]]:
    """Load and validate persisted session metadata from disk if available."""
    meta_path = _meta_path(doc_id)
    if not os.path.exists(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        updated_at = float(payload.get("updated_at", 0))
        if (time.time() - updated_at) > SESSION_TTL_SECONDS:
            return None
        current_v = int(payload.get("current_version", 0))
        v_path = os.path.join(DATA_DIR, doc_id, f"v{current_v}.pdf")
        if not os.path.exists(v_path):
            return None
        payload["_meta_mtime"] = os.path.getmtime(meta_path)
        return payload
    except Exception:
        return None


def create_doc_session(
    doc_id: str,
    filename: str,
    pdf_bytes: bytes,
    history: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    """Initialize a new isolated document session on disk and in the bounded cache."""
    prune_store()
    now = time.time()
    entry: Dict[str, Any] = {
        "filename": filename,
        "current_version": 0,
        "max_version": 0,
        "updated_at": now,
    }
    if history is not None:
        entry["history"] = history

    with get_doc_lock(doc_id):
        os.makedirs(os.path.join(DATA_DIR, doc_id), exist_ok=True)
        save_doc_bytes(doc_id, 0, pdf_bytes)
        save_doc_meta(doc_id, entry)
        with STORE_LOCK:
            DOC_STORE[doc_id] = entry
            _cache_put_bytes(doc_id, pdf_bytes)
    return entry


def _background_cleanup_daemon():
    """Periodic non-blocking background cleaner purging expired sessions from RAM and disk."""
    while True:
        try:
            time.sleep(600)  # run every 10 minutes
            prune_store()
        except Exception:
            pass

_cleaner_thread = threading.Thread(target=_background_cleanup_daemon, daemon=True)
_cleaner_thread.start()


def get_doc_bytes(doc_id: str, version: int = None) -> bytes:
    validate_doc_id(doc_id)
    with STORE_LOCK:
        doc = DOC_STORE.get(doc_id)
        if not doc:
            doc = load_doc_meta(doc_id)
            if doc is not None:
                DOC_STORE[doc_id] = doc
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        current_v = doc["current_version"]
        v = current_v if version is None else version
        if v == current_v:
            cached = _cache_get_bytes(doc_id) or doc.get("current_bytes")
            if cached:
                return cached
    v_path = os.path.join(DATA_DIR, doc_id, f"v{v}.pdf")
    if os.path.exists(v_path):
        with open(v_path, "rb") as f:
            return f.read()
    raise HTTPException(status_code=404, detail=f"Version {v} not found on disk")


def save_doc_bytes(doc_id: str, version: int, content: bytes):
    doc_dir = os.path.join(DATA_DIR, doc_id)
    os.makedirs(doc_dir, exist_ok=True)
    v_path = os.path.join(doc_dir, f"v{version}.pdf")
    _atomic_write_bytes(v_path, content)


def _sync_save_and_truncate(doc_id: str, version: int, content: bytes, truncate_from: int, truncate_to: int):
    for v in range(truncate_from, truncate_to + 1):
        try:
            p = os.path.join(DATA_DIR, doc_id, f"v{v}.pdf")
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    save_doc_bytes(doc_id, version, content)


def save_new_version(doc_id: str, new_pdf: bytes, sync_disk: bool = True) -> int:
    with get_doc_lock(doc_id):
        with STORE_LOCK:
            doc = DOC_STORE.get(doc_id)
            if doc is None:
                doc = load_doc_meta(doc_id)
                if doc is None:
                    raise HTTPException(status_code=404, detail="Document not found or expired. Please re-upload.")
                DOC_STORE[doc_id] = doc
            next_v = doc["current_version"] + 1
            max_v = doc.get("max_version", doc["current_version"])
            doc["current_version"] = next_v
            doc["max_version"] = next_v
            doc["updated_at"] = time.time()

        _sync_save_and_truncate(doc_id, next_v, new_pdf, next_v, max_v)
        save_doc_meta(doc_id, doc)
        with STORE_LOCK:
            _cache_put_bytes(doc_id, new_pdf)
        return next_v

def save_and_bundle(
    doc_id: str,
    new_pdf: bytes,
    page_num: int = 1,
    zoom: Optional[float] = None,
    message: str = "Success",
    extra: Optional[Dict[str, Any]] = None,
    include_info: bool = True,
    action_type: Optional[str] = None
) -> Dict[str, Any]:
    # Infer action_type if not explicitly provided
    if not action_type:
        msg_l = (message or "").lower()
        if "text" in msg_l:
            action_type = "text"
        elif "shape" in msg_l or "draw" in msg_l or "line" in msg_l or "rect" in msg_l:
            action_type = "shape"
        elif "image" in msg_l:
            action_type = "image"
        elif "rotat" in msg_l:
            action_type = "rotate"
        elif "delet" in msg_l or "remov" in msg_l:
            action_type = "delete"
        elif "form" in msg_l:
            action_type = "form"
        elif "stamp" in msg_l:
            action_type = "stamp"
        elif "watermark" in msg_l:
            action_type = "watermark"
        elif "crop" in msg_l:
            action_type = "crop"
        else:
            action_type = "edit"

    with get_doc_lock(doc_id):
        next_v = save_new_version(doc_id, new_pdf)
        with STORE_LOCK:
            doc_entry = DOC_STORE.get(doc_id)
            can_undo = (doc_entry["current_version"] > 0) if doc_entry else True
            can_redo = (doc_entry["current_version"] < doc_entry["max_version"]) if doc_entry else False

            eff_zoom = 1.5
            if zoom is not None and zoom > 0:
                eff_zoom = float(zoom)
                if doc_entry:
                    doc_entry["last_zoom"] = eff_zoom
            elif doc_entry and doc_entry.get("last_zoom"):
                eff_zoom = float(doc_entry["last_zoom"])

            history_snapshot: List[Dict[str, Any]] = []
            if doc_entry:
                hist = doc_entry.setdefault("history", [{
                    "version": 0,
                    "action_title": "Original Document Uploaded",
                    "action_type": "upload",
                    "page": 1,
                    "timestamp": doc_entry.get("updated_at", time.time())
                }])
                # Truncate any branching redo history
                doc_entry["history"] = [h for h in hist if h.get("version", 0) < next_v]
                doc_entry["history"].append({
                    "version": next_v,
                    "action_title": message or "Document Modified",
                    "action_type": action_type,
                    "page": page_num if page_num and page_num > 0 else 1,
                    "timestamp": time.time()
                })
                history_snapshot = list(doc_entry["history"])
                save_doc_meta(doc_id, doc_entry)

    res: Dict[str, Any] = {
        "status": "success",
        "message": message,
        "version": next_v,
        "can_undo": can_undo,
        "can_redo": can_redo,
        "history": history_snapshot
    }
    if include_info:
        try:
            res["info"] = PDFEngine.get_document_info(new_pdf)
        except Exception:
            pass

    if page_num and page_num > 0:
        try:
            bundle = PDFEngine.get_page_bundle(new_pdf, page_num, zoom=eff_zoom)
            bundle["version"] = next_v
            res["page_bundle"] = bundle
        except Exception:
            pass

    if extra:
        res.update(extra)
    return res


def prune_store():
    """Prune expired sessions from memory and purge their physical directories from disk."""
    now = time.time()
    dirs_to_delete: List[str] = []

    with STORE_LOCK:
        # 1. Clean expired sessions based on TTL
        expired_keys = [
            k for k, v in list(DOC_STORE.items())
            if (now - v.get("updated_at", 0)) > SESSION_TTL_SECONDS
        ]
        for k in expired_keys:
            _cache_drop_bytes(k)
            DOC_STORE.pop(k, None)
            _DOC_LOCKS.pop(k, None)
            dirs_to_delete.append(os.path.join(DATA_DIR, k))

        # 2. Enforce capacity limit
        if len(DOC_STORE) > MAX_STORE_ITEMS:
            oldest_keys = sorted(
                list(DOC_STORE.keys()),
                key=lambda k: DOC_STORE[k].get("updated_at", 0)
            )
            for k in oldest_keys[:max(1, len(DOC_STORE) - MAX_STORE_ITEMS + 5)]:
                _cache_drop_bytes(k)
                DOC_STORE.pop(k, None)
                _DOC_LOCKS.pop(k, None)
                dirs_to_delete.append(os.path.join(DATA_DIR, k))

        active_keys = set(DOC_STORE.keys())

    for doc_dir in dirs_to_delete:
        shutil.rmtree(doc_dir, ignore_errors=True)

    # 3. Clean orphaned disk directories older than TTL
    try:
        if os.path.exists(DATA_DIR):
            for entry in os.scandir(DATA_DIR):
                if entry.is_dir() and entry.name not in active_keys:
                    stat = entry.stat()
                    if (now - stat.st_mtime) > SESSION_TTL_SECONDS:
                        shutil.rmtree(entry.path, ignore_errors=True)
    except Exception:
        pass


def get_doc(doc_id: str) -> Dict[str, Any]:
    validate_doc_id(doc_id)
    with get_doc_lock(doc_id):
        meta_path = _meta_path(doc_id)
        disk_mtime = 0.0
        if os.path.exists(meta_path):
            try:
                disk_mtime = os.path.getmtime(meta_path)
            except OSError:
                disk_mtime = 0.0

        with STORE_LOCK:
            doc = DOC_STORE.get(doc_id)
            if doc is None or (disk_mtime > 0.0 and disk_mtime > doc.get("_meta_mtime", 0.0)):
                loaded = load_doc_meta(doc_id)
                if loaded is not None:
                    DOC_STORE[doc_id] = loaded
                    doc = loaded
                    _cache_drop_bytes(doc_id)
            if not doc:
                raise HTTPException(status_code=404, detail="Document not found or expired. Please re-upload.")
            doc["updated_at"] = time.time()
            pdf_bytes = _cache_get_bytes(doc_id) or doc.get("current_bytes")

        if not pdf_bytes:
            pdf_bytes = get_doc_bytes(doc_id)
            with STORE_LOCK:
                _cache_put_bytes(doc_id, pdf_bytes)

        snapshot = dict(doc)
        snapshot["current_bytes"] = pdf_bytes
        return snapshot



# Pydantic schemas
class TextEditItem(BaseModel):
    page: int = 0  # 0 for all pages, or 1-indexed page
    search_text: Optional[str] = ""
    new_text: str
    bbox: Optional[List[float]] = None  # [x0, y0, x1, y1]
    new_bbox: Optional[List[float]] = None  # optional relocated [x0, y0, x1, y1]
    font_size: Optional[float] = None
    font_name: Optional[str] = "helv"
    is_bold: Optional[bool] = False
    is_italic: Optional[bool] = False
    align: Optional[int] = 0
    text_color: Optional[List[float]] = [0.0, 0.0, 0.0]
    bg_color: Optional[List[float]] = [1.0, 1.0, 1.0]
    lines: Optional[List[Dict[str, Any]]] = None


class DeleteImageRequest(BaseModel):
    page: int = 1
    bbox: List[float]


class EditTextRequest(BaseModel):
    edits: List[TextEditItem]


class AddTextAnnotationItem(BaseModel):
    page: int = 1
    x: float
    y: float
    text: str
    html_content: Optional[str] = None
    font_size: float = 12.0
    font_name: str = "helv"
    color: List[float] = [0.0, 0.0, 0.0]
    bg_color: Optional[List[float]] = None
    width: Optional[float] = None
    height: Optional[float] = None


class AddTextRequest(BaseModel):
    annotations: List[AddTextAnnotationItem]


class AddShapeAnnotationItem(BaseModel):
    page: int = 1
    type: str = "rect"  # rect, circle, line, highlight
    bbox: Optional[List[float]] = None  # [x0, y0, x1, y1] for rect/circle/highlight
    points: Optional[List[List[float]]] = None  # [[x0, y0], [x1, y1]] for line
    color: Optional[List[float]] = [0.0, 0.0, 0.0]
    fill_color: Optional[List[float]] = None
    width: float = 1.0


class AddShapeRequest(BaseModel):
    shapes: List[AddShapeAnnotationItem]


class WatermarkRequest(BaseModel):
    text: str
    opacity: float = 0.3
    font_size: float = 48.0
    color: List[float] = [0.75, 0.75, 0.75]
    rotation_angle: float = 45.0
    page_numbers: Optional[List[int]] = None


class OrganizeRequest(BaseModel):
    page_order: List[int]
    rotations: Optional[Dict[str, int]] = None  # page_number as string -> angle


class SplitRequest(BaseModel):
    page_ranges: str  # e.g., "1-3, 5"
    output_filename: Optional[str] = None


class ProtectRequest(BaseModel):
    password: str
    allow_print: bool = True
    allow_copy: bool = True
    allow_edit: bool = False


class UnlockRequest(BaseModel):
    password: str = ""


class FormFillRequest(BaseModel):
    values: Dict[str, Any]


class AddFormFieldRequest(BaseModel):
    page: int = 1
    type: str = "text"  # text, textarea, checkbox, radio, combobox/choice, listbox, signature, date
    name: str
    bbox: List[float]
    default_value: Optional[str] = ""
    options: Optional[List[str]] = None
    choices: Optional[List[str]] = None
    font_size: Optional[float] = 11.0
    is_required: bool = False
    is_read_only: bool = False
    border_color: Optional[List[float]] = None
    fill_color: Optional[List[float]] = None


class UpdateFormFieldRequest(BaseModel):
    page: int = 1
    field_name: str
    new_name: Optional[str] = None
    new_value: Optional[Any] = None
    new_bbox: Optional[List[float]] = None
    new_choices: Optional[List[str]] = None
    font_size: Optional[float] = None
    is_required: Optional[bool] = None
    is_read_only: Optional[bool] = None


class DeleteFormFieldRequest(BaseModel):
    page: int = 1
    field_name: str


class MoveFormFieldRequest(BaseModel):
    page: int = 1
    name: str
    bbox: List[float]


class ImportFormDataRequest(BaseModel):
    data: Dict[str, Any]


class BookmarkItem(BaseModel):
    level: int = 1
    title: str
    page: int = 1


class BookmarksRequest(BaseModel):
    bookmarks: List[BookmarkItem]


class RedactionItem(BaseModel):
    page: int = 1
    bbox: List[float]
    fill_color: Optional[List[float]] = [0.0, 0.0, 0.0]
    text: Optional[str] = ""
    text_color: Optional[List[float]] = [1.0, 1.0, 1.0]
    font_size: Optional[float] = 9.0


class RedactRequest(BaseModel):
    redactions: List[RedactionItem]


class SanitizeRequest(BaseModel):
    remove_metadata: bool = True
    remove_attachments: bool = True
    remove_bookmarks: bool = False
    remove_links: bool = True
    remove_annotations: bool = False


class LayerOrderRequest(BaseModel):
    page: int = 1
    element_type: str = "image"  # "image", "text", "annotation", "shape", "form"
    action: str = "bring_to_front"  # "bring_to_front", "send_to_back", "bring_forward", "send_backward"
    element_id: Optional[Union[int, str]] = None
    bbox: Optional[List[float]] = None
    text: Optional[str] = None
    font_size: Optional[float] = None
    font_name: Optional[str] = None
    color: Optional[List[float]] = None


class InkDrawingItem(BaseModel):
    page: int = 1
    paths: List[List[List[float]]]  # list of strokes [[x, y], [x, y]...]
    color: Optional[List[float]] = [0.0, 0.0, 0.0]
    width: float = 2.0


class InkRequest(BaseModel):
    drawings: List[InkDrawingItem]


class StampRequest(BaseModel):
    page: int = 1
    bbox: List[float]
    text: str
    color: Optional[List[float]] = None


class StickyNoteRequest(BaseModel):
    page: int = 1
    point: List[float]
    content: str
    author: Optional[str] = "User"


class MetadataRequest(BaseModel):
    title: Optional[str] = ""
    author: Optional[str] = ""
    subject: Optional[str] = ""
    keywords: Optional[str] = ""
    creator: Optional[str] = ""
    producer: Optional[str] = ""


class CompressPDFRequest(BaseModel):
    mode: Optional[str] = "lossy"  # "lossless" or "lossy"
    preset: Optional[str] = "recommended"  # "extreme", "recommended", "high", "custom"
    image_quality: Optional[int] = 75
    max_dpi: Optional[int] = 150
    grayscale: Optional[bool] = False
    remove_metadata: Optional[bool] = False


class InsertBlankPageRequest(BaseModel):
    at_page: int = 1
    width: float = 595.0
    height: float = 842.0


class DuplicatePageRequest(BaseModel):
    page: int = 1


class CropPageRequest(BaseModel):
    page: int = 1
    crop_box: List[float]
    apply_all_pages: bool = False


class TrimMarginsRequest(BaseModel):
    page: int = 0
    padding: float = 18.0


class TableExportRequest(BaseModel):
    tables: List[Dict[str, Any]]


class ScanPIIRequest(BaseModel):
    page: int = 0
    types: Optional[List[str]] = None
    custom_keys: Optional[List[str]] = None
    key_value_mode: Optional[str] = "value_only"
    custom_keywords: Optional[List[str]] = None
    match_whole_word: Optional[bool] = True
    case_sensitive: Optional[bool] = False
    custom_pattern: Optional[str] = None


class AutoRedactPIIRequest(BaseModel):
    items: List[Dict[str, Any]]
    fill_color: Optional[List[float]] = [0.0, 0.0, 0.0]
    text_color: Optional[List[float]] = [1.0, 1.0, 1.0]
    label: Optional[str] = "[REDACTED]"
    sanitize_metadata: Optional[bool] = True


class TextMarkupRequest(BaseModel):
    page: int = 1
    type: str = "highlight"  # highlight, underline, strikeout, squiggly
    bboxes: Optional[List[List[float]]] = None
    search_text: Optional[str] = None
    color: Optional[List[float]] = None


class PageNumberRequest(BaseModel):
    position: str = "bottom-center"
    format_str: str = "Page {n} of {total}"
    start_page: int = 1
    font_size: float = 10.0
    font_name: str = "helv"
    color: Optional[List[float]] = [0.2, 0.2, 0.2]
    margin: float = 36.0


class MoveTextBlockRequest(BaseModel):
    page: int = 1
    old_bbox: List[float]
    new_bbox: List[float]
    text: str
    font_size: Optional[float] = None
    font_name: Optional[str] = "helv"
    color: Optional[List[float]] = None
    bg_color: Optional[List[float]] = None


class MoveAnnotationRequest(BaseModel):
    page: int = 1
    index: int
    bbox: List[float]


class DeleteAnnotationRequest(BaseModel):
    page: int = 1
    index: int


class BatchDeleteRequest(BaseModel):
    page: int = 1
    text_edits: Optional[List[Dict[str, Any]]] = None
    annot_indices: Optional[List[int]] = None


class UpdateAnnotationRequest(BaseModel):
    page: int = 1
    index: int
    bbox: List[float]
    type: Optional[str] = "rect"
    color: Optional[List[float]] = None
    fill_color: Optional[List[float]] = None
    width: Optional[float] = 2.0


class DeleteImageRequest(BaseModel):
    page: int = 1
    bbox: Optional[List[float]] = None
    xref: Optional[int] = None


class MoveImageRequest(BaseModel):
    page: int = 1
    old_bbox: List[float]
    new_bbox: List[float]
    xref: Optional[int] = None
    opacity: Optional[float] = 1.0
    rotation: Optional[int] = 0
    flip_h: Optional[bool] = False
    flip_v: Optional[bool] = False



# Routes
@app.get("/", response_class=HTMLResponse)
def serve_home():
    """Serve the single-page application."""
    index_path = os.path.join(TEMPLATES_DIR, "index.html")
    if not os.path.exists(index_path):
        return HTMLResponse("<h3>index.html not found.</h3>", status_code=404)
    with open(index_path, "r", encoding="utf-8") as f:
        return HTMLResponse(
            content=f.read(),
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )


def _process_upload(contents: bytes, filename: str, password: Optional[str]) -> Dict[str, Any]:
    """Process uploaded PDF bytes and initialize session in threadpool."""
    validate_pdf_binary(contents)
    is_enc = PDFEngine.is_pdf_encrypted(contents)
    requires_pw = is_enc
    if is_enc and password:
        try:
            contents = PDFEngine.unlock_pdf(contents, password)
            is_enc = False
            requires_pw = False
        except ValueError:
            requires_pw = True

    try:
        info = PDFEngine.get_document_info(contents, password=password if is_enc else None)
    except Exception as e:
        if requires_pw:
            info = {"page_count": 0, "is_encrypted": True, "pages": [], "metadata": {}}
        else:
            raise HTTPException(status_code=400, detail=f"Invalid or corrupted PDF: {str(e)}")

    doc_id = uuid.uuid4().hex
    safe_name = sanitize_filename(filename)
    history = [{
        "version": 0,
        "action_title": "Original Document Uploaded",
        "action_type": "upload",
        "page": 1,
        "timestamp": time.time()
    }]
    create_doc_session(doc_id, safe_name, contents, history=history)

    return {
        "doc_id": doc_id,
        "filename": safe_name,
        "is_encrypted": is_enc,
        "requires_password": requires_pw,
        "info": info,
        "history": history
    }


@app.post("/api/upload")
async def upload_pdf(file: UploadFile = File(...), password: Optional[str] = Form(None)):
    """Upload a PDF file and initialize session state, supporting encrypted PDFs."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    contents = await file.read()
    return await run_in_threadpool(_process_upload, contents, filename, password)


@app.delete("/api/document/{doc_id}")
@app.post("/api/document/{doc_id}/close")
def close_document_session(doc_id: str):
    """Immediately and permanently purge document session from RAM and disk."""
    validate_doc_id(doc_id)
    with get_doc_lock(doc_id):
        with STORE_LOCK:
            _cache_drop_bytes(doc_id)
            DOC_STORE.pop(doc_id, None)
            _DOC_LOCKS.pop(doc_id, None)
        doc_dir = os.path.join(DATA_DIR, doc_id)
        if os.path.exists(doc_dir):
            shutil.rmtree(doc_dir, ignore_errors=True)
    return {"status": "success", "message": "Document session purged from server."}


@app.get("/api/document/{doc_id}/info")
def get_document_info(doc_id: str):
    """Get metadata and page layout information for current document."""
    doc = get_doc(doc_id)
    info = PDFEngine.get_document_info(doc["current_bytes"])
    return {
        "doc_id": doc_id,
        "filename": doc["filename"],
        "info": info,
        "history_count": doc["current_version"] + 1
    }


@app.get("/api/document/{doc_id}/page/{page_number}/bundle")
def get_page_bundle(doc_id: str, page_number: int, zoom: float = Query(1.5, ge=0.1, le=5.0)):
    """
    High-speed unified page bundle endpoint.
    Returns rendered image, text blocks, annotations, and images in a single network round-trip.
    """
    doc = get_doc(doc_id)
    try:
        doc_entry = DOC_STORE.get(doc_id)
        if doc_entry:
            doc_entry["last_zoom"] = zoom
        bundle = PDFEngine.get_page_bundle(doc["current_bytes"], page_number, zoom=zoom)
        bundle["version"] = doc.get("current_version", 1)
        return bundle
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading page bundle: {str(e)}")


@app.get("/api/document/{doc_id}/page/{page_number}/image")
def get_page_image(
    doc_id: str,
    page_number: int,
    zoom: float = Query(1.5, ge=0.05, le=5.0),
    format: Optional[str] = Query(None)
):
    """Render a page to image bytes (high-efficiency JPEG for thumbnails or PNG for full resolution)."""
    doc = get_doc(doc_id)
    try:
        use_jpeg = (format in ("jpeg", "jpg")) or (format is None and zoom <= 0.5)
        img_format = "jpeg" if use_jpeg else (format or "png")
        img_bytes = PDFEngine.render_page_image(doc["current_bytes"], page_number, zoom=zoom, format=img_format)
        media_type = "image/jpeg" if use_jpeg else "image/png"
        return Response(
            content=img_bytes,
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
                "Vary": "Accept-Encoding"
            }
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error rendering page: {str(e)}")


@app.get("/api/document/{doc_id}/page/{page_number}/text-blocks")
def get_page_text_blocks(doc_id: str, page_number: int):
    """Retrieve all text blocks on a page for visual editing."""
    doc = get_doc(doc_id)
    try:
        blocks = PDFEngine.get_page_text_blocks(doc["current_bytes"], page_number)
        return {"page": page_number, "blocks": blocks}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error extracting text blocks: {str(e)}")


@app.post("/api/document/{doc_id}/edit-text")
def edit_text(doc_id: str, req: EditTextRequest, zoom: Optional[float] = Query(None)):
    """
    Search & replace or edit text blocks in-place.
    Supports redaction + re-inserting new text.
    """
    doc = get_doc(doc_id)
    try:
        edits_data = [item.model_dump() for item in req.edits]
        new_pdf = PDFEngine.edit_text(doc["current_bytes"], edits_data)
        target_page = req.edits[0].page if req.edits and req.edits[0].page > 0 else 1
        return save_and_bundle(doc_id, new_pdf, page_num=target_page, zoom=zoom, message="Text edited successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error editing text: {str(e)}")


@app.post("/api/document/{doc_id}/add-text")
def add_text(doc_id: str, req: AddTextRequest, zoom: Optional[float] = Query(None)):
    """Add new text annotations at specific coordinates."""
    doc = get_doc(doc_id)
    try:
        annotations_data = [item.model_dump() for item in req.annotations]
        new_pdf = PDFEngine.add_text_annotations(doc["current_bytes"], annotations_data)
        target_page = req.annotations[0].page if req.annotations else 1
        return save_and_bundle(doc_id, new_pdf, page_num=target_page, zoom=zoom, message="Text added successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding text: {str(e)}")


@app.post("/api/document/{doc_id}/move-text")
@app.post("/api/document/{doc_id}/move-text-block")
def move_text_block(doc_id: str, req: MoveTextBlockRequest, zoom: Optional[float] = Query(None)):
    """Move a text block on the PDF by redacting old location and inserting at new location."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.move_text_block(
            doc["current_bytes"],
            page_num=req.page,
            old_bbox=req.old_bbox,
            new_bbox=req.new_bbox,
            text=req.text,
            font_size=req.font_size,
            font_name=req.font_name or "helv",
            color=req.color,
            bg_color=req.bg_color
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, zoom=zoom, message="Text block moved successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error moving text block: {str(e)}")


@app.get("/api/document/{doc_id}/page/{page_number}/annotations")
def get_page_annotations(doc_id: str, page_number: int):
    """Retrieve all annotations on a page."""
    doc = get_doc(doc_id)
    try:
        annots = PDFEngine.get_annotations(doc["current_bytes"], page_number)
        return {"page": page_number, "annotations": annots}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading annotations: {str(e)}")


@app.post("/api/document/{doc_id}/annotations/move")
@app.post("/api/document/{doc_id}/move-annotation")
def move_annotation(doc_id: str, req: MoveAnnotationRequest):
    """Move an annotation to a new bounding box."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.move_annotation(
            doc["current_bytes"],
            page_num=req.page,
            annot_index=req.index,
            new_bbox=req.bbox
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Annotation moved successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error moving annotation: {str(e)}")


@app.post("/api/document/{doc_id}/annotations/delete")
def delete_annotation(doc_id: str, req: DeleteAnnotationRequest):
    """Delete an annotation from the page."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.delete_annotation(
            doc["current_bytes"],
            page_num=req.page,
            annot_index=req.index
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Annotation deleted successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error deleting annotation: {str(e)}")


@app.post("/api/document/{doc_id}/annotations/update")
def update_annotation(doc_id: str, req: UpdateAnnotationRequest):
    """Update an existing shape annotation's geometry, colors, and type."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.update_annotation(
            doc["current_bytes"],
            page_num=req.page,
            annot_index=req.index,
            bbox=req.bbox,
            shape_type=req.type,
            color=req.color,
            fill_color=req.fill_color,
            width=req.width
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Shape updated successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating shape: {str(e)}")


@app.post("/api/document/{doc_id}/add-shape")
def add_shape(doc_id: str, req: AddShapeRequest):
    """Add shapes or highlight annotations."""
    doc = get_doc(doc_id)
    try:
        shapes_data = [item.model_dump() for item in req.shapes]
        new_pdf = PDFEngine.add_shape_annotations(doc["current_bytes"], shapes_data)
        target_page = req.shapes[0].page if req.shapes else 1
        return save_and_bundle(doc_id, new_pdf, page_num=target_page, message="Shapes added successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding shape: {str(e)}")


@app.post("/api/document/{doc_id}/watermark")
def add_watermark(doc_id: str, req: WatermarkRequest):
    """Add watermark to PDF."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_watermark(
            doc["current_bytes"],
            text=req.text,
            opacity=req.opacity,
            font_size=req.font_size,
            color=req.color,
            rotation_angle=req.rotation_angle,
            page_numbers=req.page_numbers
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": "Watermark applied successfully.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying watermark: {str(e)}")


@app.post("/api/document/{doc_id}/organize")
def organize_pages(doc_id: str, req: OrganizeRequest):
    """Reorder, delete, and rotate pages."""
    if not req.page_order:
        raise HTTPException(status_code=400, detail="Page order list cannot be empty.")
    doc = get_doc(doc_id)
    try:
        rotations_int = {int(k): v for k, v in (req.rotations or {}).items()}
        new_pdf = PDFEngine.organize_pages(
            doc["current_bytes"],
            page_order=req.page_order,
            rotations=rotations_int
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": "Pages organized successfully.", "info": info}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error organizing pages: {str(e)}")


@app.post("/api/document/{doc_id}/split")
def split_pdf(doc_id: str, req: SplitRequest):
    """Extract specified page range into a new document."""
    if not req.page_ranges or not req.page_ranges.strip():
        raise HTTPException(status_code=400, detail="Page ranges string cannot be empty.")
    doc = get_doc(doc_id)
    try:
        extracted_pdf = PDFEngine.split_and_extract(doc["current_bytes"], req.page_ranges)
        if req.output_filename and req.output_filename.strip():
            clean_out = req.output_filename.strip()
            out_name = clean_out if clean_out.lower().endswith(".pdf") else f"{clean_out}.pdf"
        else:
            out_name = f"extracted_{doc['filename']}"
        return StreamingResponse(
            io.BytesIO(extracted_pdf),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"'}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error splitting PDF: {str(e)}")


@app.post("/api/document/{doc_id}/extract-zip")
def extract_pages_to_zip(doc_id: str, req: SplitRequest):
    """Extract specified page range into individual PDF files inside a ZIP archive."""
    if not req.page_ranges or not req.page_ranges.strip():
        raise HTTPException(status_code=400, detail="Page ranges string cannot be empty.")
    doc = get_doc(doc_id)
    try:
        zip_bytes = PDFEngine.extract_pages_to_zip(doc["current_bytes"], req.page_ranges, prefix="page")
        base_name = os.path.splitext(doc["filename"])[0]
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="extracted_pages_{base_name}.zip"'}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error extracting pages to ZIP: {str(e)}")


@app.get("/api/document/{doc_id}/burst")
def burst_pdf(doc_id: str):
    """Split all pages into individual files and download as ZIP."""
    doc = get_doc(doc_id)
    try:
        zip_bytes = PDFEngine.burst_to_zip(doc["current_bytes"], prefix="page")
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="burst_{doc["filename"]}.zip"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error bursting PDF: {str(e)}")


@app.post("/api/pdf-inspect")
async def inspect_pdf_file(file: UploadFile = File(...)):
    """Inspect an uploaded PDF file and return its page count, dimensions, and thumbnail preview."""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail=f"File '{file.filename}' is not a PDF.")
    content = await file.read()
    validate_pdf_binary(content)
    try:
        info = await run_in_threadpool(PDFEngine.inspect_pdf, content)
        info["filename"] = file.filename
        info["size"] = len(content)
        return info
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to inspect PDF: {str(e)}")


@app.post("/api/merge")
async def merge_pdfs(
    files: List[UploadFile] = File(...),
    rotations: Optional[str] = Form(None),
    output_filename: Optional[str] = Form("merged_document.pdf")
):
    """Merge multiple uploaded PDF files with optional per-document rotation."""
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Please upload at least 2 PDF files to merge.")
    
    pdf_bytes_list = []
    for f in files:
        if not (f.filename or "").lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"File '{f.filename}' is not a PDF.")
        content = await f.read()
        validate_pdf_binary(content)
        pdf_bytes_list.append(content)

    rotation_list = None
    if rotations:
        try:
            rotation_list = [int(r.strip()) for r in rotations.split(",") if r.strip()]
        except Exception:
            rotation_list = None

    try:
        merged_pdf = await run_in_threadpool(PDFEngine.merge_pdfs, pdf_bytes_list, rotations=rotation_list)
        safe_filename = output_filename if output_filename and output_filename.lower().endswith(".pdf") else "merged_document.pdf"
        return StreamingResponse(
            io.BytesIO(merged_pdf),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error merging PDFs: {str(e)}")


@app.get("/api/document/{doc_id}/extract-text")
def extract_text(doc_id: str, as_file: bool = False):
    """Extract all text from document."""
    doc = get_doc(doc_id)
    try:
        text_content = PDFEngine.extract_text(doc["current_bytes"])
        if as_file:
            return StreamingResponse(
                io.BytesIO(text_content.encode("utf-8")),
                media_type="text/plain; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="text_{doc["filename"]}.txt"'}
            )
        return {"text": text_content}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error extracting text: {str(e)}")


@app.get("/api/document/{doc_id}/extract-images")
def extract_images(doc_id: str):
    """Extract all embedded images as a ZIP archive."""
    doc = get_doc(doc_id)
    try:
        zip_bytes = PDFEngine.extract_images(doc["current_bytes"])
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="images_{doc["filename"]}.zip"'}
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error extracting images: {str(e)}")


@app.post("/api/document/{doc_id}/compress")
def compress_pdf(doc_id: str, req: Optional[CompressPDFRequest] = None):
    """Compress and optimize PDF file streams and embedded raster images."""
    doc = get_doc(doc_id)
    if req is None:
        req = CompressPDFRequest()
    try:
        res = PDFEngine.compress_pdf_advanced(
            doc["current_bytes"],
            mode=req.mode,
            preset=req.preset,
            image_quality=req.image_quality,
            max_dpi=req.max_dpi,
            grayscale=req.grayscale or False,
            remove_metadata=req.remove_metadata or False
        )
        save_new_version(doc_id, res["compressed_bytes"])
        return {
            "status": "success",
            "message": f"Successfully compressed! Reduced from {res['original_size'] // 1024} KB to {res['compressed_size'] // 1024} KB ({res['savings_percent']}% reduction).",
            "original_size": res["original_size"],
            "new_size": res["compressed_size"],
            "compressed_size": res["compressed_size"],
            "savings_percent": res["savings_percent"],
            "bytes_saved": res["bytes_saved"],
            "mode": res["mode"],
            "preset": res["preset"],
            "images_optimized": res["images_optimized"],
            "page_count": res.get("page_count", 1)
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error compressing PDF: {str(e)}")


def _process_compress_file(
    contents: bytes,
    filename: str,
    mode: str,
    preset: str,
    image_quality: Optional[int],
    max_dpi: Optional[int],
    grayscale: bool,
    remove_metadata: bool,
) -> Dict[str, Any]:
    validate_pdf_binary(contents)
    try:
        res = PDFEngine.compress_pdf_advanced(
            contents,
            mode=mode,
            preset=preset,
            image_quality=image_quality,
            max_dpi=max_dpi,
            grayscale=grayscale,
            remove_metadata=remove_metadata
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Compression failed: {str(e)}")

    doc_id = uuid.uuid4().hex
    safe_name = sanitize_filename(filename)
    create_doc_session(doc_id, safe_name, res["compressed_bytes"])

    return {
        "status": "success",
        "doc_id": doc_id,
        "filename": safe_name,
        "original_size": res["original_size"],
        "compressed_size": res["compressed_size"],
        "new_size": res["compressed_size"],
        "savings_percent": res["savings_percent"],
        "bytes_saved": res["bytes_saved"],
        "mode": res["mode"],
        "preset": res["preset"],
        "images_optimized": res["images_optimized"],
        "page_count": res.get("page_count", 1),
        "download_url": f"/api/document/{doc_id}/download"
    }


@app.post("/api/compress-file")
async def compress_uploaded_file(
    file: UploadFile = File(...),
    mode: str = Form("lossy"),
    preset: str = Form("recommended"),
    image_quality: Optional[int] = Form(75),
    max_dpi: Optional[int] = Form(150),
    grayscale: Optional[bool] = Form(False),
    remove_metadata: Optional[bool] = Form(False)
):
    """Upload any PDF, compress it with selected mode/quality, and return metrics + doc_id."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    contents = await file.read()
    return await run_in_threadpool(
        _process_compress_file,
        contents,
        filename,
        mode,
        preset,
        image_quality,
        max_dpi,
        bool(grayscale),
        bool(remove_metadata),
    )


@app.post("/api/compress-direct-download")
async def compress_direct_download(
    file: UploadFile = File(...),
    mode: str = Form("lossy"),
    preset: str = Form("recommended"),
    image_quality: Optional[int] = Form(75),
    max_dpi: Optional[int] = Form(150),
    grayscale: Optional[bool] = Form(False),
    remove_metadata: Optional[bool] = Form(False)
):
    """Compress an uploaded PDF and return the optimized PDF directly as a download."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")

    contents = await file.read()
    validate_pdf_binary(contents)

    try:
        res = await run_in_threadpool(
            PDFEngine.compress_pdf_advanced,
            contents,
            mode=mode,
            preset=preset,
            image_quality=image_quality,
            max_dpi=max_dpi,
            grayscale=bool(grayscale),
            remove_metadata=bool(remove_metadata)
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Compression failed: {str(e)}")

    out_name = sanitize_filename(filename)
    if not out_name.lower().endswith(".pdf"):
        out_name += ".pdf"
    if not out_name.startswith("compressed_"):
        out_name = f"compressed_{out_name}"
    encoded_out_name = urllib.parse.quote(out_name)

    return StreamingResponse(
        io.BytesIO(res["compressed_bytes"]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_out_name}',
            "X-Original-Size": str(res["original_size"]),
            "X-Compressed-Size": str(res["compressed_size"]),
            "X-Savings-Percent": str(res["savings_percent"]),
            "X-Bytes-Saved": str(res["bytes_saved"]),
            "X-Images-Optimized": str(res["images_optimized"])
        }
    )


@app.post("/api/document/{doc_id}/protect")
def protect_pdf(doc_id: str, req: ProtectRequest):
    """Set password encryption on current PDF."""
    doc = get_doc(doc_id)
    try:
        protected = PDFEngine.protect_pdf(
            doc["current_bytes"],
            user_password=req.password,
            allow_print=req.allow_print,
            allow_copy=req.allow_copy,
            allow_edit=req.allow_edit
        )
        save_new_version(doc_id, protected)
        return {"status": "success", "message": "Password protection applied successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error protecting PDF: {str(e)}")


@app.post("/api/document/{doc_id}/unlock")
def unlock_pdf(doc_id: str, req: UnlockRequest):
    """Remove password encryption from current PDF."""
    doc = get_doc(doc_id)
    try:
        unlocked = PDFEngine.unlock_pdf(
            doc["current_bytes"],
            password=req.password
        )
        save_new_version(doc_id, unlocked)
        info = PDFEngine.get_document_info(unlocked)
        return {
            "status": "success",
            "message": "Password protection removed successfully.",
            "info": info
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error unlocking PDF: {str(e)}")


def _switch_doc_version(
    doc_id: str,
    target_version: int,
    page: Optional[int],
    zoom: float,
    message: str
) -> Dict[str, Any]:
    """Thread-safe shared helper for undo, redo, jump-to-version, and revert."""
    with get_doc_lock(doc_id):
        get_doc(doc_id)
        current_bytes = get_doc_bytes(doc_id, target_version)
        with STORE_LOCK:
            doc_entry = DOC_STORE[doc_id]
            max_v = doc_entry.get("max_version", doc_entry["current_version"])
            doc_entry["current_version"] = target_version
            doc_entry["updated_at"] = time.time()
            _cache_put_bytes(doc_id, current_bytes)
            save_doc_meta(doc_id, doc_entry)
            history_snapshot = list(doc_entry.get("history", []))

    info = PDFEngine.get_document_info(current_bytes)
    res: Dict[str, Any] = {
        "status": "success",
        "message": message,
        "info": info,
        "version": target_version,
        "can_undo": target_version > 0,
        "can_redo": target_version < max_v,
        "history": history_snapshot
    }
    if page and page > 0:
        try:
            bundle = PDFEngine.get_page_bundle(current_bytes, page, zoom=zoom)
            bundle["version"] = target_version
            res["page_bundle"] = bundle
        except Exception:
            pass
    return res


@app.post("/api/document/{doc_id}/undo")
def undo_last_change(doc_id: str, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Undo the last edit operation (non-destructive, preserves redo history)."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        if doc["current_version"] <= 0:
            raise HTTPException(status_code=400, detail="No previous state to undo.")
        return _switch_doc_version(doc_id, doc["current_version"] - 1, page, zoom, "Undone successfully.")


@app.post("/api/document/{doc_id}/redo")
def redo_change(doc_id: str, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Redo a previously undone operation."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        max_v = doc.get("max_version", doc["current_version"])
        if doc["current_version"] >= max_v:
            raise HTTPException(status_code=400, detail="Nothing to redo.")
        return _switch_doc_version(doc_id, doc["current_version"] + 1, page, zoom, "Redone successfully.")


@app.get("/api/document/{doc_id}/history")
def get_document_history(doc_id: str):
    """Retrieve full chronological mutation timeline for the document session."""
    doc = get_doc(doc_id)
    return {
        "status": "success",
        "current_version": doc["current_version"],
        "max_version": doc.get("max_version", doc["current_version"]),
        "history": doc.get("history", [{
            "version": 0,
            "action_title": "Original Document Uploaded",
            "action_type": "upload",
            "page": 1,
            "timestamp": doc.get("updated_at", time.time())
        }])
    }


@app.post("/api/document/{doc_id}/jump-to-version/{target_version}")
def jump_to_version(doc_id: str, target_version: int, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Jump directly to any past or future revision in the document timeline."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        max_v = doc.get("max_version", doc["current_version"])
        if not (0 <= target_version <= max_v):
            raise HTTPException(status_code=400, detail=f"Target version {target_version} out of bounds (0..{max_v}).")
        return _switch_doc_version(doc_id, target_version, page, zoom, f"Jumped to revision v{target_version}.")


@app.post("/api/document/{doc_id}/batch-delete")
def batch_delete_elements(doc_id: str, req: BatchDeleteRequest):
    """Atomically delete multiple selected text blocks and annotations in a single transaction."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.batch_delete_elements(
            doc["current_bytes"],
            page_num=req.page,
            text_edits=req.text_edits,
            annot_indices=req.annot_indices
        )
        count = len(req.text_edits or []) + len(req.annot_indices or [])
        return save_and_bundle(
            doc_id, new_pdf, page_num=req.page,
            message=f"Deleted {count} item{'s' if count != 1 else ''} in batch.",
            action_type="delete"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error performing batch delete: {str(e)}")


@app.post("/api/document/{doc_id}/revert")
def revert_to_original(doc_id: str, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Revert to the original uploaded document."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        if doc["current_version"] == 0:
            raise HTTPException(status_code=400, detail="Already at original state.")
        return _switch_doc_version(doc_id, 0, page, zoom, "Reverted to original document.")


@app.get("/api/document/{doc_id}/search")
def search_text(doc_id: str, q: str = Query(..., min_length=1), page: int = Query(0)):
    """Search for text in the document and return matching locations."""
    doc = get_doc(doc_id)
    try:
        results = PDFEngine.search_text(doc["current_bytes"], q, page_num=page)
        return {"query": q, "results": results, "total": len(results)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Search error: {str(e)}")


@app.get("/api/document/{doc_id}/download")
def download_pdf(doc_id: str):
    """Download the current edited PDF."""
    doc = get_doc(doc_id)
    raw_filename = doc["filename"]
    if not raw_filename.lower().endswith(".pdf"):
        raw_filename += ".pdf"
    if not raw_filename.startswith("edited_"):
        raw_filename = f"edited_{raw_filename}"
    safe_filename = sanitize_filename(raw_filename)
    encoded_filename = urllib.parse.quote(safe_filename)
        
    return StreamingResponse(
        io.BytesIO(doc["current_bytes"]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"; filename*=UTF-8\'\'{encoded_filename}'
        }
    )


# --- ACROFORMS & FORM FILLING ---
@app.get("/api/document/{doc_id}/forms")
def get_form_fields(doc_id: str):
    """Retrieve all interactive AcroForm fields."""
    doc = get_doc(doc_id)
    try:
        fields = PDFEngine.get_form_fields(doc["current_bytes"])
        return {"fields": fields}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading form fields: {str(e)}")


@app.post("/api/document/{doc_id}/forms/fill")
@app.post("/api/document/{doc_id}/fill-forms")
def fill_form_fields(doc_id: str, req: FormFillRequest):
    """Fill form fields in place."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.fill_form_fields(doc["current_bytes"], req.values)
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Form fields updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating form fields: {str(e)}")


@app.post("/api/document/{doc_id}/forms/add-field")
@app.post("/api/document/{doc_id}/add-form-field")
def add_form_field(doc_id: str, req: AddFormFieldRequest):
    """Add a new form widget to the PDF."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_form_widget(
            doc["current_bytes"],
            page_num=req.page,
            field_type=req.type,
            field_name=req.name,
            bbox=req.bbox,
            default_value=req.default_value,
            options=req.options or req.choices,
            font_size=req.font_size,
            is_required=req.is_required,
            is_read_only=req.is_read_only,
            border_color=req.border_color,
            fill_color=req.fill_color
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Form field '{req.name}' added successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding form field: {str(e)}")


@app.post("/api/document/{doc_id}/forms/update-field")
def update_form_field(doc_id: str, req: UpdateFormFieldRequest):
    """Update properties of an existing AcroForm widget."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.update_form_field(
            doc["current_bytes"],
            page_num=req.page,
            field_name=req.field_name,
            new_name=req.new_name,
            new_value=req.new_value,
            new_bbox=req.new_bbox,
            new_choices=req.new_choices,
            font_size=req.font_size,
            is_required=req.is_required,
            is_read_only=req.is_read_only
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Form field '{req.field_name}' updated successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating form field: {str(e)}")


@app.post("/api/document/{doc_id}/forms/delete-field")
def delete_form_field(doc_id: str, req: DeleteFormFieldRequest):
    """Delete an AcroForm widget from the page."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.delete_form_field(
            doc["current_bytes"],
            page_num=req.page,
            field_name=req.field_name
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Form field '{req.field_name}' deleted.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error deleting form field: {str(e)}")


@app.post("/api/document/{doc_id}/forms/move-field")
@app.post("/api/document/{doc_id}/move-form-field")
def move_form_field(doc_id: str, req: MoveFormFieldRequest):
    """Move / resize an existing AcroForm widget on a page."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.move_form_field(
            doc["current_bytes"],
            page_num=req.page,
            field_name=req.name,
            new_bbox=req.bbox
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Form field '{req.name}' moved successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error moving form field: {str(e)}")


@app.post("/api/document/{doc_id}/forms/clear")
def clear_form_fields(doc_id: str):
    """Clear all form field values in document."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.clear_form_fields(doc["current_bytes"])
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "All form fields cleared."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error clearing form fields: {str(e)}")


@app.get("/api/document/{doc_id}/forms/export-json")
def export_form_json(doc_id: str):
    """Export all form field data as JSON."""
    doc = get_doc(doc_id)
    try:
        data = PDFEngine.export_form_data(doc["current_bytes"])
        return JSONResponse(content=data)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error exporting form data: {str(e)}")


@app.post("/api/document/{doc_id}/forms/import-json")
def import_form_json(doc_id: str, req: ImportFormDataRequest):
    """Import form field data from JSON dictionary."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.import_form_data(doc["current_bytes"], req.data)
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Form data imported successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error importing form data: {str(e)}")


@app.post("/api/document/{doc_id}/forms/flatten")
@app.post("/api/document/{doc_id}/flatten-forms")
def flatten_forms(doc_id: str):
    """Bake all form fields and annotations into static vectors."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.flatten_forms(doc["current_bytes"])
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Document flattened successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error flattening document: {str(e)}")


# --- BOOKMARKS / TOC TREE ---
@app.get("/api/document/{doc_id}/bookmarks")
def get_bookmarks(doc_id: str):
    """Retrieve document bookmarks/outline tree."""
    doc = get_doc(doc_id)
    try:
        bookmarks = PDFEngine.get_bookmarks(doc["current_bytes"])
        return {"bookmarks": bookmarks}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading bookmarks: {str(e)}")


@app.post("/api/document/{doc_id}/bookmarks")
def set_bookmarks(doc_id: str, req: BookmarksRequest):
    """Save updated bookmarks hierarchy."""
    doc = get_doc(doc_id)
    try:
        items = [b.model_dump() for b in req.bookmarks]
        new_pdf = PDFEngine.set_bookmarks(doc["current_bytes"], items)
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Bookmarks updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error saving bookmarks: {str(e)}")


# --- TRUE REDACTION & SANITIZATION ---
@app.post("/api/document/{doc_id}/redact")
def apply_redaction(doc_id: str, req: RedactRequest):
    """Apply true permanent redaction deleting underlying characters and pixels."""
    doc = get_doc(doc_id)
    try:
        items = [r.model_dump() for r in req.redactions]
        new_pdf = PDFEngine.apply_redactions_with_labels(doc["current_bytes"], items)
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": f"{len(items)} area(s) redacted permanently."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying redactions: {str(e)}")


@app.post("/api/document/{doc_id}/sanitize")
def sanitize_pdf(doc_id: str, req: SanitizeRequest):
    """Strip metadata, attachments, hidden links, scripts, and revisions."""
    doc = get_doc(doc_id)
    try:
        new_pdf, report = PDFEngine.sanitize_document(doc["current_bytes"], req.model_dump())
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Document sanitized successfully.", "report": report}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error sanitizing document: {str(e)}")


# --- IMAGE / SIGNATURE PLACEMENT ---
def _insert_image_sync(
    doc_id: str,
    img_bytes: bytes,
    page: int,
    bbox: List[float],
    opacity: float,
    rotation: int,
    flip_h: bool,
    flip_v: bool,
) -> Dict[str, Any]:
    doc = get_doc(doc_id)
    new_pdf = PDFEngine.insert_image_to_page(
        doc["current_bytes"],
        img_bytes,
        page,
        bbox,
        opacity=opacity,
        rotation=rotation,
        flip_h=flip_h,
        flip_v=flip_v,
    )
    return save_and_bundle(doc_id, new_pdf, page_num=page, message="Image placed successfully.")


@app.post("/api/document/{doc_id}/insert-image")
async def insert_image(
    doc_id: str,
    file: UploadFile = File(...),
    page: int = Form(1),
    x0: float = Form(...),
    y0: float = Form(...),
    x1: float = Form(...),
    y1: float = Form(...),
    opacity: float = Form(1.0),
    rotation: int = Form(0),
    flip_h: bool = Form(False),
    flip_v: bool = Form(False)
):
    """Insert uploaded image or signature stamp onto a page."""
    try:
        img_bytes = await file.read()
        return await run_in_threadpool(
            _insert_image_sync,
            doc_id,
            img_bytes,
            page,
            [x0, y0, x1, y1],
            opacity,
            rotation,
            flip_h,
            flip_v,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error placing image: {str(e)}")


@app.get("/api/document/{doc_id}/page/{page_number}/images")
def get_page_images(doc_id: str, page_number: int):
    """Retrieve all images on a page with their bounding boxes and preview URLs."""
    doc = get_doc(doc_id)
    try:
        images = PDFEngine.get_page_images_info(doc["current_bytes"], page_number)
        for img in images:
            img["image_url"] = f"/api/document/{doc_id}/image/{img['xref']}"
        return {"page": page_number, "images": images}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error extracting images: {str(e)}")


@app.get("/api/document/{doc_id}/image/{xref}")
def get_extracted_image(doc_id: str, xref: int):
    """Retrieve raw extracted image bytes by xref for crisp live preview."""
    import fitz
    doc = get_doc(doc_id)
    try:
        pdf_doc = fitz.open(stream=doc["current_bytes"], filetype="pdf")
        try:
            img_bytes, media_type = PDFEngine.extract_image_bytes(pdf_doc, xref, normalize_alpha=True)
            return Response(content=img_bytes, media_type=media_type)
        finally:
            pdf_doc.close()
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Image with xref {xref} not found: {str(e)}")


@app.post("/api/document/{doc_id}/delete-image")
def delete_image(doc_id: str, req: DeleteImageRequest):
    """Delete an image on a page by bounding box or xref non-destructively."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.delete_image_by_bbox(doc["current_bytes"], req.page, req.bbox or [], xref=req.xref)
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Image removed.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error removing image: {str(e)}")


@app.post("/api/document/{doc_id}/move-image")
def move_image(doc_id: str, req: MoveImageRequest):
    """Move and/or resize an existing image on a page."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.move_image_on_page(
            doc["current_bytes"],
            page_num=req.page,
            old_bbox=req.old_bbox,
            new_bbox=req.new_bbox,
            xref=req.xref,
            opacity=req.opacity if req.opacity is not None else 1.0,
            rotation=req.rotation or 0,
            flip_h=bool(req.flip_h),
            flip_v=bool(req.flip_v)
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Image updated successfully.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error moving image: {str(e)}")


def _replace_image_sync(
    doc_id: str,
    new_img_bytes: bytes,
    page: int,
    old_bbox: List[float],
    xref: Optional[int],
    opacity: float,
    rotation: int,
    flip_h: bool,
    flip_v: bool,
) -> Dict[str, Any]:
    doc = get_doc(doc_id)
    new_pdf = PDFEngine.move_image_on_page(
        doc["current_bytes"],
        page_num=page,
        old_bbox=old_bbox,
        new_bbox=old_bbox,
        xref=xref,
        opacity=opacity,
        rotation=rotation,
        flip_h=flip_h,
        flip_v=flip_v,
        new_image_bytes=new_img_bytes,
    )
    return save_and_bundle(doc_id, new_pdf, page_num=page, message="Image replaced successfully.")


@app.post("/api/document/{doc_id}/replace-image")
async def replace_image(
    doc_id: str,
    file: UploadFile = File(...),
    page: int = Form(1),
    x0: float = Form(...),
    y0: float = Form(...),
    x1: float = Form(...),
    y1: float = Form(...),
    xref: Optional[int] = Form(None),
    opacity: float = Form(1.0),
    rotation: int = Form(0),
    flip_h: bool = Form(False),
    flip_v: bool = Form(False)
):
    """Replace an existing image xref with a new uploaded image in-place."""
    try:
        new_img_bytes = await file.read()
        return await run_in_threadpool(
            _replace_image_sync,
            doc_id,
            new_img_bytes,
            page,
            [x0, y0, x1, y1],
            xref,
            opacity,
            rotation,
            flip_h,
            flip_v,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error replacing image: {str(e)}")


@app.post("/api/document/{doc_id}/layer-order")
def reorder_layer(doc_id: str, req: LayerOrderRequest):
    """Reorder visual depth / z-index stacking of an element (image, text, shape, annotation)."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.reorder_page_layer(
            pdf_bytes=doc["current_bytes"],
            page_num=req.page,
            element_type=req.element_type,
            action=req.action,
            element_id=req.element_id,
            bbox=req.bbox,
            text=req.text,
            font_size=req.font_size,
            font_name=req.font_name,
            color=req.color
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Layer updated ({req.action.replace('_', ' ')}).")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating layer order: {str(e)}")


# --- FREEHAND INK & ANNOTATIONS ---
@app.post("/api/document/{doc_id}/add-ink")
@app.post("/api/document/{doc_id}/ink")
def add_ink(doc_id: str, req: InkRequest):
    """Add freehand pen/pencil strokes."""
    doc = get_doc(doc_id)
    try:
        items = [item.model_dump() for item in req.drawings]
        new_pdf = PDFEngine.add_ink_annotations(doc["current_bytes"], items)
        target_page = req.drawings[0].page if req.drawings else 1
        return save_and_bundle(doc_id, new_pdf, page_num=target_page, message="Drawing saved successfully.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error saving drawings: {str(e)}")


@app.post("/api/document/{doc_id}/add-stamp")
def add_stamp(doc_id: str, req: StampRequest):
    """Add vector badge stamp."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_stamp_annotation(
            doc["current_bytes"],
            page_num=req.page,
            bbox=req.bbox,
            stamp_text=req.text,
            color=req.color
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message=f"Stamp '{req.text}' added.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding stamp: {str(e)}")


@app.post("/api/document/{doc_id}/add-note")
@app.post("/api/document/{doc_id}/add-sticky-note")
def add_sticky_note(doc_id: str, req: StickyNoteRequest):
    """Add sticky note annotation."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_sticky_note(
            doc["current_bytes"],
            page_num=req.page,
            point=req.point,
            content=req.content,
            author=req.author or "User"
        )
        return save_and_bundle(doc_id, new_pdf, page_num=req.page, message="Sticky note added.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding note: {str(e)}")


# --- METADATA & SECURITY INSPECTOR ---
@app.get("/api/document/{doc_id}/metadata")
def get_metadata(doc_id: str):
    """Get full document metadata."""
    doc = get_doc(doc_id)
    info = PDFEngine.get_document_info(doc["current_bytes"])
    return {"metadata": info.get("metadata", {})}


@app.post("/api/document/{doc_id}/metadata")
def update_metadata(doc_id: str, req: MetadataRequest):
    """Update document metadata properties."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.update_metadata(doc["current_bytes"], req.model_dump())
        save_new_version(doc_id, new_pdf)
        return {"status": "success", "message": "Metadata updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating metadata: {str(e)}")


@app.get("/api/document/{doc_id}/security-inspect")
def security_inspect(doc_id: str):
    """Inspect encryption, permissions, PDF version, JavaScript, and PDF/A conformance."""
    doc = get_doc(doc_id)
    try:
        audit = PDFEngine.get_security_and_compliance_info(doc["current_bytes"])
        return audit
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error performing security audit: {str(e)}")


# --- ADVANCED PAGE TOOLS ---
@app.post("/api/document/{doc_id}/page/insert-blank")
def insert_blank_page(doc_id: str, req: InsertBlankPageRequest):
    """Insert a blank page at target position."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.insert_blank_page(
            doc["current_bytes"],
            at_page=req.at_page,
            width=req.width,
            height=req.height
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": f"Blank page inserted at page {req.at_page}.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error inserting page: {str(e)}")


@app.post("/api/document/{doc_id}/page/duplicate")
def duplicate_page(doc_id: str, req: DuplicatePageRequest):
    """Duplicate a page in place."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.duplicate_page(doc["current_bytes"], page_num=req.page)
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": f"Page {req.page} duplicated.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error duplicating page: {str(e)}")


@app.post("/api/document/{doc_id}/page/crop")
def crop_page(doc_id: str, req: CropPageRequest):
    """Crop a page margins (single or all pages)."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.crop_page(
            doc["current_bytes"],
            page_num=req.page,
            crop_box=req.crop_box,
            apply_all_pages=req.apply_all_pages
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        target_str = "all pages" if req.apply_all_pages else f"page {req.page}"
        return {"status": "success", "message": f"Cropped {target_str}.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error cropping page: {str(e)}")


@app.get("/api/document/{doc_id}/page/{page_num}/content-bounds")
def get_page_content_bounds(doc_id: str, page_num: int, padding: float = Query(18.0)):
    """Get detected content bounding box for auto-framing crop boxes."""
    doc = get_doc(doc_id)
    try:
        bounds = PDFEngine.get_content_bounds(doc["current_bytes"], page_num=page_num, padding=padding)
        return bounds
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error detecting content bounds: {str(e)}")


@app.post("/api/document/{doc_id}/trim-margins")
def trim_margins(doc_id: str, req: TrimMarginsRequest):
    """Auto-detect content boundaries and trim whitespace margins."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.trim_margins(
            doc["current_bytes"],
            page_num=req.page,
            padding_pt=req.padding
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        scope_str = "entire document" if req.page == 0 else f"page {req.page}"
        return {"status": "success", "message": f"Margins trimmed for {scope_str}.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error trimming margins: {str(e)}")


# --- FEATURE 1: TABLE EXTRACTION & EXPORT ---
@app.get("/api/document/{doc_id}/page/{page_number}/tables")
def get_page_tables(doc_id: str, page_number: int):
    """Detect and extract tabular structures on a page."""
    doc = get_doc(doc_id)
    try:
        tables = PDFEngine.detect_tables(doc["current_bytes"], page_number)
        return {"page": page_number, "tables": tables, "count": len(tables)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error detecting tables: {str(e)}")


@app.post("/api/document/{doc_id}/export-table-csv")
def export_table_csv(doc_id: str, req: TableExportRequest):
    """Export extracted table rows as a CSV file."""
    doc = get_doc(doc_id)
    try:
        all_csv = ""
        for t in req.tables:
            rows = t.get("rows", [])
            all_csv += PDFEngine.export_table_to_csv(rows) + "\n\n"
        return StreamingResponse(
            io.BytesIO(all_csv.encode("utf-8")),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="tables_{doc["filename"]}.csv"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error exporting table CSV: {str(e)}")


@app.post("/api/document/{doc_id}/export-table-excel")
def export_table_excel(doc_id: str, req: TableExportRequest):
    """Export extracted tables as a multi-sheet Excel spreadsheet (.xlsx)."""
    doc = get_doc(doc_id)
    try:
        excel_bytes = PDFEngine.export_table_to_excel(req.tables)
        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="tables_{doc["filename"]}.xlsx"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error exporting table Excel: {str(e)}")


# --- FEATURE 2: PII SCANNING & AUTO-REDACTION ---
@app.post("/api/document/{doc_id}/scan-pii")
def scan_for_pii(doc_id: str, req: ScanPIIRequest):
    """Scan document for PII, custom key-value pairs, keywords, and regex patterns."""
    doc = get_doc(doc_id)
    try:
        matches = PDFEngine.scan_for_pii(
            doc["current_bytes"],
            page_num=req.page,
            types=req.types,
            custom_keys=req.custom_keys,
            key_value_mode=req.key_value_mode,
            custom_keywords=req.custom_keywords,
            match_whole_word=bool(req.match_whole_word),
            case_sensitive=bool(req.case_sensitive),
            custom_pattern=req.custom_pattern
        )
        return {"matches": matches, "total": len(matches)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error scanning PII: {str(e)}")


@app.post("/api/document/{doc_id}/auto-redact-pii")
def auto_redact_pii(doc_id: str, req: AutoRedactPIIRequest):
    """Apply permanent vector redactions to matched PII items and sanitize metadata."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.auto_redact_pii(
            doc["current_bytes"],
            items=req.items,
            fill_color=req.fill_color,
            text_color=req.text_color,
            label=req.label,
            sanitize_metadata=bool(req.sanitize_metadata)
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": f"{len(req.items)} sensitive items permanently redacted.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error auto-redacting PII: {str(e)}")


# --- FEATURE 3: TEXT MARKUP SUITE ---
@app.post("/api/document/{doc_id}/add-markup")
def add_text_markup(doc_id: str, req: TextMarkupRequest):
    """Add text markup annotations (highlight, underline, strikeout, squiggly)."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_text_markup(
            doc["current_bytes"],
            page_num=req.page,
            markup_type=req.type,
            bboxes=req.bboxes,
            search_text=req.search_text,
            color=req.color
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": f"{req.type.capitalize()} markup added.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding text markup: {str(e)}")


# --- FEATURE 4: DOCUMENT COMPARISON ---
@app.post("/api/document/{doc_id}/compare")
async def compare_with_uploaded(
    doc_id: str,
    file: UploadFile = File(...),
    page_a: int = Form(1),
    page_b: int = Form(1),
    zoom: float = Form(1.5)
):
    """Compare current document page against an uploaded second PDF."""
    doc = await run_in_threadpool(get_doc, doc_id)
    try:
        doc_b_bytes = await file.read()
        return await run_in_threadpool(
            PDFEngine.compare_documents,
            doc["current_bytes"],
            doc_b_bytes,
            page_a=page_a,
            page_b=page_b,
            zoom=zoom
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error comparing documents: {str(e)}")


@app.post("/api/compare")
async def compare_two_documents(
    file_a: UploadFile = File(...),
    file_b: UploadFile = File(...),
    page_a: int = Form(1),
    page_b: int = Form(1),
    zoom: float = Form(1.5)
):
    """Compare two uploaded PDF files."""
    try:
        bytes_a = await file_a.read()
        bytes_b = await file_b.read()
        return await run_in_threadpool(
            PDFEngine.compare_documents,
            bytes_a,
            bytes_b,
            page_a=page_a,
            page_b=page_b,
            zoom=zoom
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error comparing documents: {str(e)}")


# --- FEATURE 5: FORMAT CONVERSIONS ---
@app.post("/api/convert-images-to-pdf")
async def convert_images_to_pdf(files: List[UploadFile] = File(...)):
    """Convert uploaded images into a clean single PDF."""
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one image.")
    try:
        images_data = []
        for f in files:
            content = await f.read()
            images_data.append((f.filename, content))

        pdf_bytes = await run_in_threadpool(PDFEngine.convert_images_to_pdf, images_data)
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="converted_images.pdf"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting images to PDF: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-images")
def convert_pdf_to_images(
    doc_id: str,
    dpi: int = Query(150, ge=72, le=300),
    format: str = Query("png")
):
    """Convert all pages into high-resolution images bundled in a ZIP."""
    doc = get_doc(doc_id)
    try:
        zip_bytes = PDFEngine.convert_pdf_to_images_zip(
            doc["current_bytes"],
            dpi=dpi,
            image_format=format
        )
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="images_{doc["filename"]}.zip"'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to images: {str(e)}")


# --- COMPREHENSIVE CONVERSION ENDPOINTS (SmallPDF Parity) ---

@app.get("/api/document/{doc_id}/convert-to-word")
def convert_document_to_word(doc_id: str):
    """Convert open PDF document into formatted Word (.docx) file."""
    doc = get_doc(doc_id)
    try:
        docx_bytes = PDFEngine.convert_pdf_to_docx(doc["current_bytes"])
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.docx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(docx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Word: {str(e)}")


@app.get("/api/document/{doc_id}/conversion-feasibility")
def get_conversion_feasibility(doc_id: str, target: str = Query("pptx")):
    """Assess conversion feasibility and generate structural inference for active document."""
    doc = get_doc(doc_id)
    try:
        feasibility = PDFEngine.assess_conversion_feasibility(doc["current_bytes"], target_format=target)
        return feasibility
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Feasibility assessment failed: {str(e)}")


@app.post("/api/check-conversion-feasibility")
async def check_uploaded_conversion_feasibility(file: UploadFile = File(...), target: str = Form("pptx")):
    """Assess conversion feasibility and generate structural inference for uploaded PDF file."""
    if not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        return await run_in_threadpool(PDFEngine.assess_conversion_feasibility, contents, target_format=target)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Feasibility assessment failed: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-excel")
def convert_document_to_excel(doc_id: str, mode: str = Query("multi_sheet")):
    """Convert open PDF document into multi-sheet Microsoft Excel (.xlsx) workbook."""
    doc = get_doc(doc_id)
    try:
        excel_bytes = PDFEngine.convert_pdf_to_excel(doc["current_bytes"], mode=mode)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.xlsx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Excel: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-pptx")
def convert_document_to_pptx(doc_id: str, mode: str = Query("structured")):
    """Convert open PDF document into Microsoft PowerPoint (.pptx) presentation."""
    doc = get_doc(doc_id)
    try:
        pptx_bytes = PDFEngine.convert_pdf_to_pptx(doc["current_bytes"], mode=mode)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.pptx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(pptx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PowerPoint: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-pdfa")
def convert_document_to_pdfa(doc_id: str, level: str = Query("2b")):
    """Convert open PDF into an archival PDF/A-compliant document."""
    doc = get_doc(doc_id)
    try:
        pdfa_bytes = PDFEngine.convert_pdf_to_pdfa(doc["current_bytes"], conformance=level)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}_pdfa.pdf")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(pdfa_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PDF/A: {str(e)}")


def _attachment_response(payload: bytes, out_name: str, media_type: str) -> StreamingResponse:
    """Build a StreamingResponse with RFC 5987 UTF-8 attachment headers."""
    safe_name = sanitize_filename(out_name)
    encoded_name = urllib.parse.quote(safe_name)
    return StreamingResponse(
        io.BytesIO(payload),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"; filename*=UTF-8\'\'{encoded_name}'}
    )


@app.post("/api/convert-pdf-to-word")
async def direct_convert_pdf_to_word(file: UploadFile = File(...)):
    """Upload a PDF file and directly convert & download as Word (.docx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        docx_bytes = await run_in_threadpool(PDFEngine.convert_pdf_to_docx, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            docx_bytes,
            f"{base_name}.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Word: {str(e)}")


@app.post("/api/convert-pdf-to-excel")
async def direct_convert_pdf_to_excel(file: UploadFile = File(...), mode: str = Query("multi_sheet")):
    """Upload a PDF file and directly convert & download as Excel (.xlsx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        excel_bytes = await run_in_threadpool(PDFEngine.convert_pdf_to_excel, contents, mode=mode)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            excel_bytes,
            f"{base_name}.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Excel: {str(e)}")


@app.post("/api/convert-pdf-to-pptx")
async def direct_convert_pdf_to_pptx(file: UploadFile = File(...), mode: str = Query("structured")):
    """Upload a PDF file and directly convert & download as PowerPoint (.pptx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        pptx_bytes = await run_in_threadpool(PDFEngine.convert_pdf_to_pptx, contents, mode=mode)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            pptx_bytes,
            f"{base_name}.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PowerPoint: {str(e)}")


@app.post("/api/convert-pdf-to-pdfa")
async def direct_convert_pdf_to_pdfa(file: UploadFile = File(...), level: str = Form("2b")):
    """Upload a PDF file and directly convert & download as archival PDF/A."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        pdfa_bytes = await run_in_threadpool(PDFEngine.convert_pdf_to_pdfa, contents, conformance=level)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdfa_bytes, f"{base_name}_pdfa.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PDF/A: {str(e)}")


@app.post("/api/convert-docx-to-pdf")
async def direct_convert_docx_to_pdf(file: UploadFile = File(...)):
    """Convert Word (.docx) document into a high-quality PDF."""
    filename = file.filename or "document.docx"
    if not filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Only .docx Word documents are supported.")
    contents = await file.read()
    if len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        pdf_bytes = await run_in_threadpool(PDFEngine.convert_docx_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting Word to PDF: {str(e)}")


@app.post("/api/convert-excel-to-pdf")
async def direct_convert_excel_to_pdf(file: UploadFile = File(...)):
    """Convert Excel (.xlsx/.xls) spreadsheet into a formatted PDF."""
    filename = file.filename or "spreadsheet.xlsx"
    if not (filename.lower().endswith(".xlsx") or filename.lower().endswith(".xls")):
        raise HTTPException(status_code=400, detail="Only .xlsx or .xls Excel files are supported.")
    contents = await file.read()
    if len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        pdf_bytes = await run_in_threadpool(PDFEngine.convert_excel_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting Excel to PDF: {str(e)}")


@app.post("/api/convert-pptx-to-pdf")
async def direct_convert_pptx_to_pdf(file: UploadFile = File(...)):
    """Convert PowerPoint (.pptx) presentation into a landscape PDF."""
    filename = file.filename or "presentation.pptx"
    if not filename.lower().endswith(".pptx"):
        raise HTTPException(status_code=400, detail="Only .pptx PowerPoint presentations are supported.")
    contents = await file.read()
    if len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        pdf_bytes = await run_in_threadpool(PDFEngine.convert_pptx_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PowerPoint to PDF: {str(e)}")


@app.post("/api/unlock-pdf")
async def direct_unlock_pdf(file: UploadFile = File(...), password: str = Form("")):
    """Upload an encrypted PDF and directly download decrypted/unlocked PDF."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        unlocked_bytes = await run_in_threadpool(PDFEngine.unlock_pdf, contents, password)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(unlocked_bytes, f"{base_name}_unlocked.pdf", "application/pdf")
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error unlocking PDF: {str(e)}")


@app.post("/api/document/{doc_id}/page-numbers")
def add_page_numbers(doc_id: str, req: PageNumberRequest):
    """Add dynamic page numbering across PDF."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.add_page_numbers(
            doc["current_bytes"],
            position=req.position,
            format_str=req.format_str,
            start_page=req.start_page,
            font_size=req.font_size,
            font_name=req.font_name,
            color=req.color,
            margin=req.margin
        )
        save_new_version(doc_id, new_pdf)
        info = PDFEngine.get_document_info(new_pdf)
        return {"status": "success", "message": "Page numbers applied successfully.", "info": info}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying page numbers: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    port_env = os.environ.get("PORT", "8000")
    try:
        port = int(port_env)
    except (ValueError, TypeError):
        port = 8000
    uvicorn.run("app.main:app", host="0.0.0.0", port=port)

