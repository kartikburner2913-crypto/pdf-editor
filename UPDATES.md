# PDF Studio — Feature & Upgrade Tracker

This document tracks implemented architecture upgrades, Tier 1–3 product milestones, and verification status.

---

## Tier 1 — High-Impact Core Features (Implemented)

| Status | Feature | Key Files & Endpoints |
| :--- | :--- | :--- |
| ✅ Done | **Interactive eSign Studio & Signature Vault** | [templates/index.html](templates/index.html) (`#esignStudioCard`), [static/js/app.js](static/js/app.js) (`setupEsignStudio`), [static/css/style.css](static/css/style.css) |
| ✅ Done | **Session Recovery & Refresh Protection** | `GET /api/document/{doc_id}/resume` in [app/main.py](app/main.py), `#sessionRecoveryBanner` in [templates/index.html](templates/index.html), `initSessionRecovery()` (`sessionStorage` + `IndexedDB`) in [static/js/app.js](static/js/app.js) |
| ✅ Done | **Multi-Zone Header, Footer & Bates Numbering** | `PDFEngine.apply_header_footer_bates` in [app/pdf_engine.py](app/pdf_engine.py), `POST /api/document/{doc_id}/header-footer` in [app/main.py](app/main.py), `setupHeaderFooterBates()` in [static/js/app.js](static/js/app.js) |

### Tier 1 Details
- **eSign Studio & Signature Vault**:
  - High-DPI HTML5 pointer `<canvas>` signature drawing with ink color dots (`#111827`, `#1e3a8a`, `#2563eb`, `#991b1b`), `Undo` stroke, and `Clear`.
  - **Type-to-Sign** mode with live preview across script, italic serif, formal serif, and monospace fonts rendered to transparent PNG.
  - Browser-local signature vault (`localStorage` key `pdf_studio_saved_signatures`, up to 6 entries) with 1-click placement onto the interactive canvas transform box.
- **Session Recovery & Refresh Protection**:
  - Preserves open document sessions across accidental browser refreshes without purging active server sessions on `beforeunload`, reconnecting via `GET /api/document/{doc_id}/resume`.
  - Saves an IndexedDB copy (up to 35 MB) so if the server restarts or expires a session (`404`), `#sessionRecoveryBanner` offers 1-click re-upload.
- **Headers, Footers & Bates Numbering**:
  - Supports 6 independent alignment zones (`header_left/center/right`, `footer_left/center/right`), template tokens (`{page}`, `{total}`, `{date}`, `{filename}`, `{bates}`), configurable Bates prefix/start/zero-pad digits, page range (`start_page`..`end_page`), and `skip_first_page`.

---

## Tier 2 — Workflows & Conversion Upgrades (Planned)

| Status | Feature | Notes |
| :--- | :--- | :--- |
| ⏳ Planned | **OCR Layer for Scanned PDFs** | Client-side `tesseract.js` + backend invisible searchable text layer (`render_mode=3`). |
| ⏳ Planned | **Batch Multi-PDF Processor** | Multi-file compress, watermark, protect, unlock, sanitize, page numbers -> ZIP download. |
| ⏳ Planned | **N-Up / Booklet Imposition** | 2-up/4-up handout layouts, saddle-stitch booklet ordering, uniform page-size normalization. |
| ⏳ Planned | **Markdown / HTML to PDF Generator** | Native PyMuPDF `fitz.Story` rendering without headless browser overhead. |

---

## Tier 3 — Power-User Polish & Review Tools (Planned)

| Status | Feature | Notes |
| :--- | :--- | :--- |
| ⏳ Planned | **Deep Contract Comparison Upgrade** | Multi-page changed-page index + word-level insertion/deletion highlights. |
| ⏳ Planned | **Command Palette (`Ctrl+K`) & Form Profiles** | Instant keyboard tab/action switcher + `localStorage` AcroForm auto-fill presets. |

---

## Foundation & Reliability Changelog

- **UI/UX Studio Overhaul (Option A)**:
  - **Split Icon-Rail Studio Sidebar**: Replaced the stacked scrollable `280px` nav grid with a full-height `78px` icon rail + full-height inspector pane (preserving off-canvas mobile drawer layout at `<=899px`).
  - **Always-On Theme & Command Palette (`Ctrl+K`)**: Moved `#btnThemeToggle` and `#btnCommandPalette` into persistent `.nav-global-actions` in [templates/index.html](templates/index.html) so they work on both Landing Page and Editor Workspace.
  - **Sleek Landing & Architectural Canvas**: Tightened above-the-fold hero/dropzone spacing, distinguished interactive quick-action pills from capability badges, added subtle dot-grid canvas surface with elevated paper sheet shadows, unified `--primary` / `--accent-color` tokens (`#2563eb`), and smoothed pane/modal transitions in [static/css/style.css](static/css/style.css).
- **Session Persistence & Guards**: Extracted [app/session_store.py](app/session_store.py) (LRU RAM cache + `meta.json`/`v{n}.pdf` disk store, `SESSION_DATA_DIR`) and [app/guards.py](app/guards.py) (combined upload limit, `BoundedSemaphore`, per-IP sliding-window limiter).
- **Typography & Office Conversion**: Extracted [app/engine/fonts.py](app/engine/fonts.py) and [app/engine/office_convert.py](app/engine/office_convert.py); added `_font_preserves_ascii_space`, `is_bold`/`is_italic`/`letter_spacing`/`line_height_ratio` fidelity, LibreOffice fallback helper, and XML escaping.
- **Unified History Timeline**: Consolidated mutation endpoints in [app/main.py](app/main.py) onto `save_and_bundle(...)` and synchronized client state via `syncMutationTimeline(data)`.
