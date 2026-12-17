"""Phân phối PDF an toàn cho VPS nhỏ (Phase 02B — Task 10).

- **Spool xuống đĩa có giới hạn** trước khi trả header ⇒ nếu file vượt
  ``PDF_PROXY_MAX_BYTES`` (kể cả khi thiếu Content-Length) trả **413 sạch**,
  không gửi nửa chừng.
- **Giới hạn thời gian tải tổng thể** ⇒ 504 nếu vượt.
- **Giới hạn số kết nối đồng thời** bằng ``threading.BoundedSemaphore``.
- **Luôn xóa file tạm**: khi lỗi, khi stream xong, hoặc khi client hủy.
- Không nạp toàn bộ PDF vào RAM (đọc/ghi theo chunk 64 KB).
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Iterator

from app.core.config import get_settings
from app.core.pdf_proxy import CHUNK_SIZE, PdfProxyError, PdfStream


class PdfConcurrencyLimiter:
    """Giới hạn số tải PDF đồng thời (thread-safe, không chặn vô hạn)."""

    def __init__(self, capacity: int) -> None:
        self._capacity = max(int(capacity), 1)
        self._sem = threading.BoundedSemaphore(self._capacity)

    def try_acquire(self) -> bool:
        return self._sem.acquire(blocking=False)

    def release(self) -> None:
        try:
            self._sem.release()
        except ValueError:  # pragma: no cover - phòng hờ release thừa
            pass

    @property
    def capacity(self) -> int:
        return self._capacity


_limiter: PdfConcurrencyLimiter | None = None
_limiter_lock = threading.Lock()


def get_pdf_limiter() -> PdfConcurrencyLimiter:
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = PdfConcurrencyLimiter(
                    get_settings().PDF_PROXY_MAX_CONCURRENT
                )
    return _limiter


def reset_pdf_limiter() -> None:
    """Xoá singleton (dùng cho test)."""
    global _limiter
    with _limiter_lock:
        _limiter = None


def spool_stream(
    stream: PdfStream,
    *,
    max_bytes: int,
    total_timeout: float,
    chunk_size: int = CHUNK_SIZE,
) -> tuple[str, int]:
    """Ghi PDF xuống file tạm có giới hạn; trả về ``(path, size)``.

    Raise ``PdfProxyError`` (413 khi quá lớn, 504 khi quá thời gian). Luôn dọn
    file tạm nếu lỗi.
    """
    fd, path = tempfile.mkstemp(prefix="stockmate_pdf_", suffix=".pdf")
    started = time.monotonic()
    total = 0

    try:
        with os.fdopen(fd, "wb") as handle:
            for chunk in stream.iter_chunks():
                total += len(chunk)
                if total > max_bytes:
                    raise PdfProxyError(
                        413, "Tài liệu vượt quá giới hạn kích thước cho phép"
                    )
                if total_timeout > 0 and (time.monotonic() - started) > total_timeout:
                    raise PdfProxyError(
                        504, "Tài liệu tải quá thời gian cho phép"
                    )
                handle.write(chunk)
        return path, total
    except Exception:
        _safe_remove(path)
        raise


def iter_temp_file(path: str, chunk_size: int = CHUNK_SIZE) -> Iterator[bytes]:
    """Đọc file tạm theo chunk; luôn xóa file khi kết thúc/hủy/lỗi."""
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    finally:
        _safe_remove(path)


def _safe_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:  # pragma: no cover
        pass


__all__ = [
    "PdfConcurrencyLimiter",
    "get_pdf_limiter",
    "iter_temp_file",
    "reset_pdf_limiter",
    "spool_stream",
]
