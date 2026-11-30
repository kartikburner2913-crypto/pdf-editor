"""
Thread-safe, bounded-memory, disk-backed session store for PDF Studio & Editor.
Supports multi-session concurrency, LRU RAM byte eviction with transparent disk fallback,
and atomic metadata/PDF persistence for worker recovery.
"""

import json
import os
import re
import shutil
import sys
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from app.pdf_engine import PDFEngine

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
DATA_DIR = os.environ.get("SESSION_DATA_DIR") or os.path.join(BASE_DIR, "data", "sessions")
os.makedirs(DATA_DIR, exist_ok=True)

# Security & Capacity Constants
MAX_UPLOAD_SIZE = int(os.environ.get("MAX_UPLOAD_SIZE", str(100 * 1024 * 1024)))  # 100 MB per file
MAX_TOTAL_UPLOAD_SIZE = int(os.environ.get("MAX_TOTAL_UPLOAD_SIZE", str(150 * 1024 * 1024)))  # 150 MB multi-file
MAX_STORE_ITEMS = int(os.environ.get("MAX_STORE_ITEMS", "50"))
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "7200"))  # 2 hours idle TTL
MAX_CACHE_BYTES = int(os.environ.get("MAX_CACHE_BYTES", str(96 * 1024 * 1024)))  # 96 MB RAM cache budget

DOC_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

DOC_STORE: Dict[str, Dict[str, Any]] = {}
STORE_LOCK = threading.RLock()
_DOC_LOCKS: Dict[str, threading.RLock] = {}
_BYTE_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_CACHE_BYTES_TOTAL = 0


def _effective_max_cache_bytes() -> int:
    """Honor runtime monkeypatches on either app.main or app.session_store."""
    main_mod = sys.modules.get("app.main")
    if main_mod is not None and hasattr(main_mod, "MAX_CACHE_BYTES"):
        return int(getattr(main_mod, "MAX_CACHE_BYTES"))
    return MAX_CACHE_BYTES


def validate_doc_id(doc_id: str) -> str:
    """Validate document ID against strict alphanumeric regex to prevent path traversal."""
    if not doc_id or not DOC_ID_REGEX.match(doc_id) or ".." in doc_id:
        raise HTTPException(status_code=400, detail="Invalid or unsafe document ID format.")
    return doc_id


def sanitize_filename(filename: str) -> str:
    """Strip path separators, control characters, and newlines to prevent response splitting."""
    if not filename:
        return "document.pdf"
    clean = re.sub(r'[\r\n\x00-\x1f\\/:"*?<>|]+', "_", os.path.basename(filename)).strip()
    return clean if clean else "document.pdf"


def validate_upload_bytes(contents: bytes, max_bytes: int = MAX_UPLOAD_SIZE, label: str = "file") -> None:
    """Ensure uploaded non-PDF payload is non-empty and within the memory ceiling."""
    if len(contents) == 0:
        raise HTTPException(status_code=400, detail=f"The uploaded {label} is empty.")
    if len(contents) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)}MB.",
        )


def validate_pdf_binary(contents: bytes) -> None:
    """Validate binary size and standard PDF magic-bytes header."""
    validate_upload_bytes(contents, max_bytes=MAX_UPLOAD_SIZE, label="PDF file")
    if not (contents[:5].startswith(b"%PDF") or b"%PDF-" in contents[:1024]):
        raise HTTPException(status_code=400, detail="Invalid file: Missing standard %PDF- binary header.")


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
    budget = _effective_max_cache_bytes()
    with STORE_LOCK:
        if _CACHE_BYTES_TOTAL <= budget:
            return
        candidates = [k for k in _BYTE_CACHE.keys() if k != keep_doc_id]
        for old_id in candidates:
            if _CACHE_BYTES_TOTAL <= budget:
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
    """Write bytes atomically via temp file + os.replace, retrying transient Windows AV/indexer locks."""
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "wb") as f:
        f.write(content)
    for attempt in range(6):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError:
            if attempt == 5:
                try:
                    with open(path, "wb") as direct_f:
                        direct_f.write(content)
                    return
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
            time.sleep(0.015 * (attempt + 1))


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
    history: Optional[List[Dict[str, Any]]] = None,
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


def delete_doc_session(doc_id: str) -> None:
    """Immediately and permanently purge a document session from RAM and disk."""
    validate_doc_id(doc_id)
    with get_doc_lock(doc_id):
        with STORE_LOCK:
            _cache_drop_bytes(doc_id)
            DOC_STORE.pop(doc_id, None)
            _DOC_LOCKS.pop(doc_id, None)
        doc_dir = os.path.join(DATA_DIR, doc_id)
        if os.path.exists(doc_dir):
            shutil.rmtree(doc_dir, ignore_errors=True)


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


def save_doc_bytes(doc_id: str, version: int, content: bytes) -> None:
    doc_dir = os.path.join(DATA_DIR, doc_id)
    os.makedirs(doc_dir, exist_ok=True)
    v_path = os.path.join(doc_dir, f"v{version}.pdf")
    _atomic_write_bytes(v_path, content)


def _sync_save_and_truncate(
    doc_id: str, version: int, content: bytes, truncate_from: int, truncate_to: int
) -> None:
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


def _infer_action_type(message: str) -> str:
    msg_l = (message or "").lower()
    mapping = [
        (("text", "markup", "highlight", "underline", "strike"), "text"),
        (("shape", "draw", "line", "rect"), "shape"),
        (("image",), "image"),
        (("rotat", "organiz", "page", "duplicat", "blank"), "rotate"),
        (("delet", "remov", "redact", "sanitiz"), "delete"),
        (("form", "flatten"), "form"),
        (("stamp",), "stamp"),
        (("watermark",), "watermark"),
        (("crop", "margin", "trim"), "crop"),
        (("compress", "optim"), "compress"),
        (("protect", "unlock", "metadata", "bookmark"), "security"),
    ]
    for keywords, action in mapping:
        if any(k in msg_l for k in keywords):
            return action
    return "edit"


def save_and_bundle(
    doc_id: str,
    new_pdf: bytes,
    page_num: int = 1,
    zoom: Optional[float] = None,
    message: str = "Success",
    extra: Optional[Dict[str, Any]] = None,
    include_info: bool = True,
    action_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Save a new revision, append to history timeline, and optionally build info & page_bundle."""
    eff_action = action_type or _infer_action_type(message)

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
                hist = doc_entry.setdefault(
                    "history",
                    [{
                        "version": 0,
                        "action_title": "Original Document Uploaded",
                        "action_type": "upload",
                        "page": 1,
                        "timestamp": doc_entry.get("updated_at", time.time()),
                    }],
                )
                doc_entry["history"] = [h for h in hist if h.get("version", 0) < next_v]
                doc_entry["history"].append({
                    "version": next_v,
                    "action_title": message or "Document Modified",
                    "action_type": eff_action,
                    "page": page_num if page_num and page_num > 0 else 1,
                    "timestamp": time.time(),
                })
                history_snapshot = list(doc_entry["history"])
                save_doc_meta(doc_id, doc_entry)

    res: Dict[str, Any] = {
        "status": "success",
        "message": message,
        "version": next_v,
        "can_undo": can_undo,
        "can_redo": can_redo,
        "history": history_snapshot,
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


def switch_doc_version(
    doc_id: str,
    target_version: int,
    page: Optional[int],
    zoom: float,
    message: str,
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
        "history": history_snapshot,
    }
    if page and page > 0:
        try:
            bundle = PDFEngine.get_page_bundle(current_bytes, page, zoom=zoom)
            bundle["version"] = target_version
            res["page_bundle"] = bundle
        except Exception:
            pass
    return res


def prune_store() -> None:
    """Prune expired sessions from memory and purge their physical directories from disk."""
    now = time.time()
    dirs_to_delete: List[str] = []

    with STORE_LOCK:
        expired_keys = [
            k for k, v in list(DOC_STORE.items())
            if (now - v.get("updated_at", 0)) > SESSION_TTL_SECONDS
        ]
        for k in expired_keys:
            _cache_drop_bytes(k)
            DOC_STORE.pop(k, None)
            _DOC_LOCKS.pop(k, None)
            dirs_to_delete.append(os.path.join(DATA_DIR, k))

        if len(DOC_STORE) > MAX_STORE_ITEMS:
            oldest_keys = sorted(
                list(DOC_STORE.keys()),
                key=lambda k: DOC_STORE[k].get("updated_at", 0),
            )
            for k in oldest_keys[: max(1, len(DOC_STORE) - MAX_STORE_ITEMS + 5)]:
                _cache_drop_bytes(k)
                DOC_STORE.pop(k, None)
                _DOC_LOCKS.pop(k, None)
                dirs_to_delete.append(os.path.join(DATA_DIR, k))

        active_keys = set(DOC_STORE.keys())

    for doc_dir in dirs_to_delete:
        shutil.rmtree(doc_dir, ignore_errors=True)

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


def _background_cleanup_daemon() -> None:
    """Periodic non-blocking background cleaner purging expired sessions from RAM and disk."""
    while True:
        try:
            time.sleep(600)
            prune_store()
        except Exception:
            pass


_cleaner_thread = threading.Thread(target=_background_cleanup_daemon, daemon=True)
_cleaner_thread.start()
