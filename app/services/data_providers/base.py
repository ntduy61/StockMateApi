"""Giao diện chung cho Data Provider Adapter (ADMIN05B.6).

Mỗi nhà cung cấp dữ liệu cài đặt ``BaseDataProvider`` và chỉ khai báo các
capability **thực sự hỗ trợ**. Adapter chịu trách nhiệm:

1. Gọi nguồn qua endpoint **cố định trong code** (không nhận URL từ Admin).
2. Chuẩn hoá dữ liệu (mã in hoa, sàn HOSE/HNX/UPCOM, giá VNĐ ở ``stocks``,
   ngày giao dịch ``YYYY-MM-DD``, kỳ báo cáo ``fiscal_year/fiscal_quarter``).
3. Ghi DB **idempotent** và **không ghi đè dữ liệu hợp lệ bằng null/lỗi**
   (dùng COALESCE / bỏ qua giá trị rỗng, chống ghi đè giá cũ).
4. Trả ``ItemOutcome`` (success / skipped / failed) cho engine.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

ProgressCallback = Callable[[int, str | None], None]
CancelCheck = Callable[[], bool]


@dataclass
class ItemOutcome:
    """Kết quả xử lý một đơn vị (một mã hoặc cả dataset)."""

    status: str = "success"  # success | skipped | failed
    records_updated: int = 0
    message: str | None = None
    error_detail: str | None = None
    source_code: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in ("success", "skipped")


class ProviderError(RuntimeError):
    """Lỗi nghiệp vụ của provider (message an toàn để hiển thị cho Admin)."""


class BaseDataProvider(ABC):
    """Adapter nền — subclass khai báo ``code`` + ``capabilities``."""

    code: str = ""
    #: job_type mà adapter thực sự hỗ trợ (khớp ``data_sync_catalog.JOB_TYPES``).
    capabilities: tuple[str, ...] = ()

    def supports(self, job_type: str) -> bool:
        return job_type in self.capabilities

    # ----------------------------------------------------------- Symbol level
    def sync_symbol(
        self,
        db: Session,
        *,
        job_type: str,
        symbol: str,
        options: dict[str, Any] | None = None,
    ) -> ItemOutcome:
        """Đồng bộ 1 mã. Mặc định: không hỗ trợ (job chọn sai granularity)."""
        return ItemOutcome(
            status="failed",
            message=f"Nguồn {self.code} không hỗ trợ đồng bộ theo mã cho {job_type}.",
            source_code=self.code,
        )

    # ---------------------------------------------------------- Dataset level
    def sync_dataset(
        self,
        db: Session,
        *,
        job_type: str,
        options: dict[str, Any] | None = None,
        progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
    ) -> ItemOutcome:
        """Đồng bộ cả tập dữ liệu (theo script hiện có)."""
        return ItemOutcome(
            status="failed",
            message=f"Nguồn {self.code} không hỗ trợ đồng bộ tập dữ liệu {job_type}.",
            source_code=self.code,
        )

    # ------------------------------------------------------------ Health check
    def test_connection(self, db: Session) -> tuple[bool, str | None]:
        """Kiểm tra kết nối nhẹ. Trả ``(ok, thông_báo_lỗi)``."""
        return False, "Nguồn chưa hỗ trợ kiểm tra kết nối."


__all__ = ["BaseDataProvider", "ItemOutcome", "ProviderError"]
