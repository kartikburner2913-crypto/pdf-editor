"""
PDF Studio & Editor - FastAPI Web Application
Provides RESTful APIs and serves the front page interactive interface.
High-performance, secure, and private PDF processing.
"""

import os
import io
import time
import uuid
import urllib.parse
from typing import List, Dict, Any, Optional, Union
from fastapi import Depends, FastAPI, UploadFile, File, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from pydantic import BaseModel

from app.pdf_engine import PDFEngine
from app.session_store import (
    BASE_DIR,
    DATA_DIR,
    DOC_STORE,
    MAX_CACHE_BYTES,
    MAX_STORE_ITEMS,
    MAX_TOTAL_UPLOAD_SIZE,
    MAX_UPLOAD_SIZE,
    SESSION_TTL_SECONDS,
    STATIC_DIR,
    STORE_LOCK,
    TEMPLATES_DIR,
    _BYTE_CACHE,
    create_doc_session,
    delete_doc_session,
    get_doc,
    get_doc_bytes,
    get_doc_lock,
    load_doc_meta,
    prune_store,
    sanitize_filename,
    save_and_bundle,
    save_doc_bytes,
    save_doc_meta,
    save_new_version,
    switch_doc_version,
    validate_doc_id,
    validate_pdf_binary,
    validate_upload_bytes,
)
from app.guards import enforce_heavy_rate_limit, heavy_task_guard, read_uploads_with_limit

from fastapi.middleware.gzip import GZipMiddleware


def _guarded_sync(fn, *args, **kwargs):
    """Run a heavy synchronous operation under the concurrency semaphore."""
    with heavy_task_guard():
        return fn(*args, **kwargs)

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


class CachedStaticFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        return response


if os.path.exists(STATIC_DIR):
    app.mount("/static", CachedStaticFiles(directory=STATIC_DIR), name="static")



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
    letter_spacing: Optional[float] = 0.0
    line_height_ratio: Optional[float] = 1.35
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
    is_bold: Optional[bool] = False
    is_italic: Optional[bool] = False
    align: Optional[int] = 0
    letter_spacing: Optional[float] = 0.0
    line_height_ratio: Optional[float] = 1.35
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


class HeaderFooterRequest(BaseModel):
    header_left: str = ""
    header_center: str = ""
    header_right: str = ""
    footer_left: str = ""
    footer_center: str = ""
    footer_right: str = ""
    start_page: int = 1
    end_page: int = 0
    skip_first_page: bool = False
    bates_prefix: str = ""
    bates_suffix: str = ""
    bates_start: int = 1
    bates_digits: int = 6
    font_size: float = 10.0
    font_name: str = "helv"
    color: Optional[List[float]] = [0.2, 0.2, 0.2]
    margin_x: float = 36.0
    margin_y: float = 28.0
    opacity: float = 1.0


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
    delete_doc_session(doc_id)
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


@app.get("/api/document/{doc_id}/resume")
def resume_document_session(doc_id: str):
    """Restore full document metadata, revision state, and history timeline after a browser refresh."""
    doc = get_doc(doc_id)
    info = PDFEngine.get_document_info(doc["current_bytes"])
    current_v = doc.get("current_version", 0)
    max_v = doc.get("max_version", current_v)
    return {
        "status": "success",
        "doc_id": doc_id,
        "filename": doc["filename"],
        "info": info,
        "version": current_v,
        "max_version": max_v,
        "can_undo": current_v > 0,
        "can_redo": current_v < max_v,
        "history": doc.get("history", [{
            "version": 0,
            "action_title": "Original Document Uploaded",
            "action_type": "upload",
            "page": 1,
            "timestamp": doc.get("updated_at", time.time()),
        }]),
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Watermark applied successfully.",
            include_info=True,
            action_type="watermark",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Pages organized successfully.",
            include_info=True,
            action_type="rotate",
        )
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


@app.post("/api/merge", dependencies=[Depends(enforce_heavy_rate_limit)])
async def merge_pdfs(
    files: List[UploadFile] = File(...),
    rotations: Optional[str] = Form(None),
    output_filename: Optional[str] = Form("merged_document.pdf")
):
    """Merge multiple uploaded PDF files with optional per-document rotation."""
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Please upload at least 2 PDF files to merge.")

    for f in files:
        if not (f.filename or "").lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"File '{f.filename}' is not a PDF.")
    pdf_bytes_list = await read_uploads_with_limit(files, require_pdf=True)

    rotation_list = None
    if rotations:
        try:
            rotation_list = [int(r.strip()) for r in rotations.split(",") if r.strip()]
        except Exception:
            rotation_list = None

    try:
        merged_pdf = await run_in_threadpool(_guarded_sync, PDFEngine.merge_pdfs, pdf_bytes_list, rotations=rotation_list)
        safe_filename = output_filename if output_filename and output_filename.lower().endswith(".pdf") else "merged_document.pdf"
        return StreamingResponse(
            io.BytesIO(merged_pdf),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'}
        )
    except HTTPException:
        raise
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


@app.post("/api/document/{doc_id}/compress", dependencies=[Depends(enforce_heavy_rate_limit)])
def compress_pdf(doc_id: str, req: Optional[CompressPDFRequest] = None):
    """Compress and optimize PDF file streams and embedded raster images."""
    doc = get_doc(doc_id)
    if req is None:
        req = CompressPDFRequest()
    try:
        with heavy_task_guard():
            res = PDFEngine.compress_pdf_advanced(
                doc["current_bytes"],
                mode=req.mode,
                preset=req.preset,
                image_quality=req.image_quality,
                max_dpi=req.max_dpi,
                grayscale=req.grayscale or False,
                remove_metadata=req.remove_metadata or False
            )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error compressing PDF: {str(e)}")

    msg = f"Successfully compressed! Reduced from {res['original_size'] // 1024} KB to {res['compressed_size'] // 1024} KB ({res['savings_percent']}% reduction)."
    return save_and_bundle(
        doc_id,
        res["compressed_bytes"],
        page_num=0,
        message=msg,
        include_info=False,
        action_type="compress",
        extra={
            "original_size": res["original_size"],
            "new_size": res["compressed_size"],
            "compressed_size": res["compressed_size"],
            "savings_percent": res["savings_percent"],
            "bytes_saved": res["bytes_saved"],
            "mode": res["mode"],
            "preset": res["preset"],
            "images_optimized": res["images_optimized"],
            "page_count": res.get("page_count", 1),
        },
    )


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


@app.post("/api/compress-file", dependencies=[Depends(enforce_heavy_rate_limit)])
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
        _guarded_sync,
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


@app.post("/api/compress-direct-download", dependencies=[Depends(enforce_heavy_rate_limit)])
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
            _guarded_sync,
            PDFEngine.compress_pdf_advanced,
            contents,
            mode=mode,
            preset=preset,
            image_quality=image_quality,
            max_dpi=max_dpi,
            grayscale=bool(grayscale),
            remove_metadata=bool(remove_metadata)
        )
    except HTTPException:
        raise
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
        return save_and_bundle(
            doc_id,
            protected,
            page_num=0,
            message="Password protection applied successfully.",
            include_info=False,
            action_type="security",
        )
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
        return save_and_bundle(
            doc_id,
            unlocked,
            page_num=0,
            message="Password protection removed successfully.",
            include_info=True,
            action_type="security",
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error unlocking PDF: {str(e)}")


@app.post("/api/document/{doc_id}/undo")
def undo_last_change(doc_id: str, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Undo the last edit operation (non-destructive, preserves redo history)."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        if doc["current_version"] <= 0:
            raise HTTPException(status_code=400, detail="No previous state to undo.")
        return switch_doc_version(doc_id, doc["current_version"] - 1, page, zoom, "Undone successfully.")


@app.post("/api/document/{doc_id}/redo")
def redo_change(doc_id: str, page: Optional[int] = Query(1), zoom: float = Query(1.5)):
    """Redo a previously undone operation."""
    with get_doc_lock(doc_id):
        doc = get_doc(doc_id)
        max_v = doc.get("max_version", doc["current_version"])
        if doc["current_version"] >= max_v:
            raise HTTPException(status_code=400, detail="Nothing to redo.")
        return switch_doc_version(doc_id, doc["current_version"] + 1, page, zoom, "Redone successfully.")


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
        return switch_doc_version(doc_id, target_version, page, zoom, f"Jumped to revision v{target_version}.")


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
        return switch_doc_version(doc_id, 0, page, zoom, "Reverted to original document.")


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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Form fields updated successfully.",
            include_info=False,
            action_type="form",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="All form fields cleared.",
            include_info=False,
            action_type="form",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Form data imported successfully.",
            include_info=False,
            action_type="form",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error importing form data: {str(e)}")


@app.post("/api/document/{doc_id}/forms/flatten")
@app.post("/api/document/{doc_id}/flatten-forms")
def flatten_forms(doc_id: str):
    """Bake all form fields and annotations into static vectors."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.flatten_forms(doc["current_bytes"])
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Document flattened successfully.",
            include_info=False,
            action_type="form",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Bookmarks updated successfully.",
            include_info=False,
            action_type="security",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"{len(items)} area(s) redacted permanently.",
            include_info=False,
            action_type="delete",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying redactions: {str(e)}")


@app.post("/api/document/{doc_id}/sanitize")
def sanitize_pdf(doc_id: str, req: SanitizeRequest):
    """Strip metadata, attachments, hidden links, scripts, and revisions."""
    doc = get_doc(doc_id)
    try:
        new_pdf, report = PDFEngine.sanitize_document(doc["current_bytes"], req.model_dump())
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Document sanitized successfully.",
            extra={"report": report},
            include_info=False,
            action_type="delete",
        )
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
        validate_upload_bytes(img_bytes, label="Image")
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
        validate_upload_bytes(new_img_bytes, label="Image")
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Metadata updated successfully.",
            include_info=False,
            action_type="security",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"Blank page inserted at page {req.at_page}.",
            include_info=True,
            action_type="rotate",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error inserting page: {str(e)}")


@app.post("/api/document/{doc_id}/page/duplicate")
def duplicate_page(doc_id: str, req: DuplicatePageRequest):
    """Duplicate a page in place."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.duplicate_page(doc["current_bytes"], page_num=req.page)
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"Page {req.page} duplicated.",
            include_info=True,
            action_type="rotate",
        )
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
        target_str = "all pages" if req.apply_all_pages else f"page {req.page}"
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"Cropped {target_str}.",
            include_info=True,
            action_type="crop",
        )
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
        scope_str = "entire document" if req.page == 0 else f"page {req.page}"
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"Margins trimmed for {scope_str}.",
            include_info=True,
            action_type="crop",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message=f"{len(req.items)} sensitive items permanently redacted.",
            include_info=True,
            action_type="delete",
        )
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=req.page,
            message=f"{req.type.capitalize()} markup added.",
            include_info=True,
            action_type="text",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error adding text markup: {str(e)}")


# --- FEATURE 4: DOCUMENT COMPARISON ---
@app.post("/api/document/{doc_id}/compare", dependencies=[Depends(enforce_heavy_rate_limit)])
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
        validate_pdf_binary(doc_b_bytes)
        return await run_in_threadpool(
            _guarded_sync,
            PDFEngine.compare_documents,
            doc["current_bytes"],
            doc_b_bytes,
            page_a=page_a,
            page_b=page_b,
            zoom=zoom
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error comparing documents: {str(e)}")


@app.post("/api/compare", dependencies=[Depends(enforce_heavy_rate_limit)])
async def compare_two_documents(
    file_a: UploadFile = File(...),
    file_b: UploadFile = File(...),
    page_a: int = Form(1),
    page_b: int = Form(1),
    zoom: float = Form(1.5)
):
    """Compare two uploaded PDF files."""
    try:
        bytes_a, bytes_b = await read_uploads_with_limit([file_a, file_b], require_pdf=True)
        return await run_in_threadpool(
            _guarded_sync,
            PDFEngine.compare_documents,
            bytes_a,
            bytes_b,
            page_a=page_a,
            page_b=page_b,
            zoom=zoom
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error comparing documents: {str(e)}")


# --- FEATURE 5: FORMAT CONVERSIONS ---
@app.post("/api/convert-images-to-pdf", dependencies=[Depends(enforce_heavy_rate_limit)])
async def convert_images_to_pdf(files: List[UploadFile] = File(...)):
    """Convert uploaded images into a clean single PDF."""
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least one image.")
    try:
        payloads = await read_uploads_with_limit(files, require_pdf=False, label="Image")
        images_data = [(f.filename, content) for f, content in zip(files, payloads)]

        pdf_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_images_to_pdf, images_data)
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="converted_images.pdf"'}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting images to PDF: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-images", dependencies=[Depends(enforce_heavy_rate_limit)])
def convert_pdf_to_images(
    doc_id: str,
    dpi: int = Query(150, ge=72, le=300),
    format: str = Query("png")
):
    """Convert all pages into high-resolution images bundled in a ZIP."""
    doc = get_doc(doc_id)
    try:
        with heavy_task_guard():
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
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to images: {str(e)}")


# --- COMPREHENSIVE CONVERSION ENDPOINTS (SmallPDF Parity) ---

@app.get("/api/document/{doc_id}/convert-to-word", dependencies=[Depends(enforce_heavy_rate_limit)])
def convert_document_to_word(doc_id: str):
    """Convert open PDF document into formatted Word (.docx) file."""
    doc = get_doc(doc_id)
    try:
        with heavy_task_guard():
            docx_bytes = PDFEngine.convert_pdf_to_docx(doc["current_bytes"])
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.docx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(docx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except HTTPException:
        raise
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


@app.get("/api/document/{doc_id}/convert-to-excel", dependencies=[Depends(enforce_heavy_rate_limit)])
def convert_document_to_excel(doc_id: str, mode: str = Query("multi_sheet")):
    """Convert open PDF document into multi-sheet Microsoft Excel (.xlsx) workbook."""
    doc = get_doc(doc_id)
    try:
        with heavy_task_guard():
            excel_bytes = PDFEngine.convert_pdf_to_excel(doc["current_bytes"], mode=mode)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.xlsx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Excel: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-pptx", dependencies=[Depends(enforce_heavy_rate_limit)])
def convert_document_to_pptx(doc_id: str, mode: str = Query("structured")):
    """Convert open PDF document into Microsoft PowerPoint (.pptx) presentation."""
    doc = get_doc(doc_id)
    try:
        with heavy_task_guard():
            pptx_bytes = PDFEngine.convert_pdf_to_pptx(doc["current_bytes"], mode=mode)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}.pptx")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(pptx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PowerPoint: {str(e)}")


@app.get("/api/document/{doc_id}/convert-to-pdfa", dependencies=[Depends(enforce_heavy_rate_limit)])
def convert_document_to_pdfa(doc_id: str, level: str = Query("2b")):
    """Convert open PDF into an archival PDF/A-compliant document."""
    doc = get_doc(doc_id)
    try:
        with heavy_task_guard():
            pdfa_bytes = PDFEngine.convert_pdf_to_pdfa(doc["current_bytes"], conformance=level)
        base_name = os.path.splitext(doc["filename"])[0]
        out_name = sanitize_filename(f"{base_name}_pdfa.pdf")
        encoded_name = urllib.parse.quote(out_name)
        return StreamingResponse(
            io.BytesIO(pdfa_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{out_name}"; filename*=UTF-8\'\'{encoded_name}'}
        )
    except HTTPException:
        raise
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


@app.post("/api/convert-pdf-to-word", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_pdf_to_word(file: UploadFile = File(...)):
    """Upload a PDF file and directly convert & download as Word (.docx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        docx_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_pdf_to_docx, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            docx_bytes,
            f"{base_name}.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Word: {str(e)}")


@app.post("/api/convert-pdf-to-excel", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_pdf_to_excel(file: UploadFile = File(...), mode: str = Query("multi_sheet")):
    """Upload a PDF file and directly convert & download as Excel (.xlsx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        excel_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_pdf_to_excel, contents, mode=mode)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            excel_bytes,
            f"{base_name}.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to Excel: {str(e)}")


@app.post("/api/convert-pdf-to-pptx", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_pdf_to_pptx(file: UploadFile = File(...), mode: str = Query("structured")):
    """Upload a PDF file and directly convert & download as PowerPoint (.pptx)."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        pptx_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_pdf_to_pptx, contents, mode=mode)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(
            pptx_bytes,
            f"{base_name}.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PowerPoint: {str(e)}")


@app.post("/api/convert-pdf-to-pdfa", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_pdf_to_pdfa(file: UploadFile = File(...), level: str = Form("2b")):
    """Upload a PDF file and directly convert & download as archival PDF/A."""
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported.")
    contents = await file.read()
    validate_pdf_binary(contents)
    try:
        pdfa_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_pdf_to_pdfa, contents, conformance=level)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdfa_bytes, f"{base_name}_pdfa.pdf", "application/pdf")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting PDF to PDF/A: {str(e)}")


@app.post("/api/convert-docx-to-pdf", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_docx_to_pdf(file: UploadFile = File(...)):
    """Convert Word (.docx) document into a high-quality PDF."""
    filename = file.filename or "document.docx"
    if not filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="Only .docx Word documents are supported.")
    contents = await file.read()
    validate_upload_bytes(contents, label="Word document")
    try:
        pdf_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_docx_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting Word to PDF: {str(e)}")


@app.post("/api/convert-excel-to-pdf", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_excel_to_pdf(file: UploadFile = File(...)):
    """Convert Excel (.xlsx/.xls) spreadsheet into a formatted PDF."""
    filename = file.filename or "spreadsheet.xlsx"
    if not (filename.lower().endswith(".xlsx") or filename.lower().endswith(".xls")):
        raise HTTPException(status_code=400, detail="Only .xlsx or .xls Excel files are supported.")
    contents = await file.read()
    validate_upload_bytes(contents, label="Excel spreadsheet")
    try:
        pdf_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_excel_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error converting Excel to PDF: {str(e)}")


@app.post("/api/convert-pptx-to-pdf", dependencies=[Depends(enforce_heavy_rate_limit)])
async def direct_convert_pptx_to_pdf(file: UploadFile = File(...)):
    """Convert PowerPoint (.pptx) presentation into a landscape PDF."""
    filename = file.filename or "presentation.pptx"
    if not filename.lower().endswith(".pptx"):
        raise HTTPException(status_code=400, detail="Only .pptx PowerPoint presentations are supported.")
    contents = await file.read()
    validate_upload_bytes(contents, label="PowerPoint presentation")
    try:
        pdf_bytes = await run_in_threadpool(_guarded_sync, PDFEngine.convert_pptx_to_pdf, contents)
        base_name = os.path.splitext(filename)[0]
        return _attachment_response(pdf_bytes, f"{base_name}.pdf", "application/pdf")
    except HTTPException:
        raise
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
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Page numbers applied successfully.",
            include_info=True,
            action_type="text",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying page numbers: {str(e)}")


@app.post("/api/document/{doc_id}/header-footer")
def apply_header_footer_bates(doc_id: str, req: HeaderFooterRequest):
    """Apply multi-zone headers, footers, dynamic tokens, and Bates numbering across pages."""
    doc = get_doc(doc_id)
    try:
        new_pdf = PDFEngine.apply_header_footer_bates(
            doc["current_bytes"],
            header_left=req.header_left,
            header_center=req.header_center,
            header_right=req.header_right,
            footer_left=req.footer_left,
            footer_center=req.footer_center,
            footer_right=req.footer_right,
            start_page=req.start_page,
            end_page=req.end_page,
            skip_first_page=req.skip_first_page,
            bates_prefix=req.bates_prefix,
            bates_suffix=req.bates_suffix,
            bates_start=req.bates_start,
            bates_digits=req.bates_digits,
            font_size=req.font_size,
            font_name=req.font_name,
            color=req.color,
            margin_x=req.margin_x,
            margin_y=req.margin_y,
            filename=doc["filename"],
            opacity=req.opacity,
        )
        return save_and_bundle(
            doc_id,
            new_pdf,
            page_num=0,
            message="Headers, footers & Bates numbering applied.",
            include_info=True,
            action_type="text",
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error applying headers/footers: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    port_env = os.environ.get("PORT", "8000")
    try:
        port = int(port_env)
    except (ValueError, TypeError):
        port = 8000
    uvicorn.run("app.main:app", host="0.0.0.0", port=port)

