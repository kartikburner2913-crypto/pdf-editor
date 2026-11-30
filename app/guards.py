"""
Concurrency guards, multi-file upload bounds, and lightweight per-IP rate limiting
for resource-intensive PDF endpoints.
"""

import os
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Deque, Dict, Iterator, List

from fastapi import HTTPException, UploadFile
from starlette.requests import Request

from app.session_store import MAX_TOTAL_UPLOAD_SIZE, MAX_UPLOAD_SIZE, validate_pdf_binary, validate_upload_bytes

MAX_HEAVY_CONCURRENCY = max(1, int(os.environ.get("MAX_HEAVY_CONCURRENCY", "4")))
RATE_LIMIT_PER_MIN = max(1, int(os.environ.get("RATE_LIMIT_PER_MIN", "60")))

HEAVY_TASK_SEMAPHORE = threading.BoundedSemaphore(MAX_HEAVY_CONCURRENCY)
_RATE_LOCK = threading.Lock()
_IP_TIMESTAMPS: Dict[str, Deque[float]] = defaultdict(deque)


@contextmanager
def heavy_task_guard(timeout: float = 30.0) -> Iterator[None]:
    """Bound concurrent CPU/RAM-heavy PDF conversions & compressions."""
    acquired = HEAVY_TASK_SEMAPHORE.acquire(timeout=timeout)
    if not acquired:
        raise HTTPException(status_code=503, detail="Server busy processing heavy PDF tasks. Please retry shortly.")
    try:
        yield
    finally:
        HEAVY_TASK_SEMAPHORE.release()


def enforce_heavy_rate_limit(request: Request) -> None:
    """Sliding-window per-IP rate limiter for heavy endpoints (skipped for TestClient unless enabled)."""
    client_host = request.client.host if request.client else "unknown"
    if client_host == "testclient" and os.environ.get("ENABLE_TEST_RATE_LIMIT") != "1":
        return

    now = time.monotonic()
    cutoff = now - 60.0
    with _RATE_LOCK:
        bucket = _IP_TIMESTAMPS[client_host]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_PER_MIN:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded for heavy PDF operations. Please wait a minute and retry.",
            )
        bucket.append(now)


async def read_uploads_with_limit(
    files: List[UploadFile],
    max_total_bytes: int = MAX_TOTAL_UPLOAD_SIZE,
    require_pdf: bool = False,
    label: str = "file",
) -> List[bytes]:
    """Read uploaded files while enforcing per-file and combined memory bounds."""
    payloads: List[bytes] = []
    running_total = 0
    for f in files:
        content = await f.read()
        if require_pdf:
            validate_pdf_binary(content)
        else:
            validate_upload_bytes(content, max_bytes=MAX_UPLOAD_SIZE, label=label)
        running_total += len(content)
        if running_total > max_total_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Combined upload size exceeds maximum allowed limit of {max_total_bytes // (1024 * 1024)}MB.",
            )
        payloads.append(content)
    return payloads
