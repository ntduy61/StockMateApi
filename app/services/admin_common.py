"""Tiện ích dùng chung cho các service quản trị (ADMIN03).

Tách khỏi ``admin_users`` để các module quản trị mới (cổ phiếu, dữ liệu thị
trường, báo cáo tài chính, chất lượng dữ liệu) dùng lại cùng một chuẩn lỗi,
phân trang và đặc biệt là **ràng buộc audit bắt buộc cùng transaction**
(ADMIN03 / TASK 00).
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy.orm import Session

from app.services.admin_audit import AUDIT_FAILURE_MESSAGE, AuditLogError

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


class AdminActionError(Exception):
    """Lỗi nghiệp vụ quản trị — ``status_code`` dùng cho HTTP response."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@contextmanager
def audited_transaction(db: Session) -> Iterator[None]:
    """Bọc khối "ghi audit bắt buộc + commit" (ADMIN03 / TASK 00).

    - Nếu ``record_admin_audit`` ném ``AuditLogError`` (audit bắt buộc thất bại)
      ⇒ ``db.rollback()`` toàn bộ thay đổi nghiệp vụ trong cùng transaction và
      trả lỗi 503 ⇒ thao tác **không thành công**, dữ liệu giữ nguyên.
    """
    try:
        yield
    except AuditLogError:
        db.rollback()
        logger.error("Hủy thao tác quản trị vì không ghi được nhật ký bắt buộc.")
        raise AdminActionError(503, AUDIT_FAILURE_MESSAGE) from None


def clamp_page(page: int, page_size: int) -> tuple[int, int]:
    """Chuẩn hoá số trang / cỡ trang (1 ≤ page, 1 ≤ page_size ≤ MAX_PAGE_SIZE)."""
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(MAX_PAGE_SIZE, int(page_size or DEFAULT_PAGE_SIZE)))
    return safe_page, safe_size


def total_pages(total: int, page_size: int) -> int:
    if total <= 0:
        return 0
    return (total + page_size - 1) // page_size


def escape_like(value: str) -> str:
    """Escape ký tự đại diện của LIKE (``%``, ``_``, ``\\``)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


__all__ = [
    "AdminActionError",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "audited_transaction",
    "clamp_page",
    "escape_like",
    "total_pages",
]
