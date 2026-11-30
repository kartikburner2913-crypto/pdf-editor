"""
Office document (DOCX/XLSX/PPTX) to PDF conversion helper with optional LibreOffice headless backend.
"""

import os
import shutil
import subprocess
import tempfile
from typing import Optional


def try_libreoffice_to_pdf(raw_bytes: bytes, suffix: str, timeout_seconds: int = 60) -> Optional[bytes]:
    """
    Attempt high-fidelity conversion using LibreOffice (`soffice --headless`) when installed.
    Returns PDF bytes on success, or None if LibreOffice is unavailable or fails.
    """
    soffice_path = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice_path:
        return None

    clean_suffix = suffix if suffix.startswith(".") else f".{suffix}"
    tmp_in_path = None
    out_dir = tempfile.mkdtemp(prefix="lo_pdf_")
    try:
        tmp_in_path = os.path.join(out_dir, f"input{clean_suffix}")
        with open(tmp_in_path, "wb") as f:
            f.write(raw_bytes)
        proc = subprocess.run(
            [soffice_path, "--headless", "--convert-to", "pdf", "--outdir", out_dir, tmp_in_path],
            capture_output=True,
            timeout=timeout_seconds,
        )
        pdf_path = os.path.join(out_dir, "input.pdf")
        if proc.returncode == 0 and os.path.exists(pdf_path):
            with open(pdf_path, "rb") as f:
                return f.read()
        return None
    except Exception:
        return None
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
