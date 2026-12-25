"""Adapter nguồn Vnstock (VCI) — dùng lại script ``sync_stocks`` hiện có.

Capability thực tế: ``stock_list``, ``price_history``, ``valuation``.
Chạy trên **VPS chính** (vnstock + pandas nặng — không phù hợp VPS Collector 512MB).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.services.data_providers.base import (
    BaseDataProvider,
    ItemOutcome,
    ProgressCallback,
    CancelCheck,
)


class VnstockProvider(BaseDataProvider):
    code = "vnstock"
    capabilities = ("stock_list", "price_history", "valuation")

    def sync_symbol(
        self,
        db: Session,
        *,
        job_type: str,
        symbol: str,
        options: dict[str, Any] | None = None,
    ) -> ItemOutcome:
        symbol = str(symbol or "").strip().upper()
        try:
            if job_type == "price_history":
                from app.scripts.sync_stocks import sync_latest_price

                ok = bool(sync_latest_price(symbol))
                if ok:
                    return ItemOutcome(status="success", records_updated=1, source_code=self.code)
                return ItemOutcome(
                    status="failed",
                    message="Không lấy được giá phiên gần nhất từ Vnstock.",
                    source_code=self.code,
                )
            if job_type == "valuation":
                from app.scripts.sync_stocks import sync_financial_ratios

                ok = bool(sync_financial_ratios(symbol))
                if ok:
                    return ItemOutcome(status="success", records_updated=1, source_code=self.code)
                return ItemOutcome(
                    status="failed",
                    message="Không lấy được dữ liệu định giá từ Vnstock.",
                    source_code=self.code,
                )
        except Exception as exc:  # noqa: BLE001 — message an toàn cho Admin
            return ItemOutcome(
                status="failed",
                message=f"Nguồn Vnstock lỗi ({type(exc).__name__}).",
                error_detail=str(exc)[:500],
                source_code=self.code,
            )
        return ItemOutcome(
            status="failed",
            message=f"Vnstock không hỗ trợ đồng bộ theo mã cho {job_type}.",
            source_code=self.code,
        )

    def sync_dataset(
        self,
        db: Session,
        *,
        job_type: str,
        options: dict[str, Any] | None = None,
        progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
    ) -> ItemOutcome:
        if should_cancel is not None and should_cancel():
            return ItemOutcome(
                status="skipped",
                message="Đã yêu cầu dừng trước khi bắt đầu.",
                source_code=self.code,
            )
        if job_type != "stock_list":
            return ItemOutcome(
                status="failed",
                message=f"Vnstock không hỗ trợ dataset {job_type}.",
                source_code=self.code,
            )
        if progress is not None:
            progress(0, "Bắt đầu đồng bộ danh mục mã (Vnstock)…")
        try:
            from app.scripts.sync_stocks import sync_stocks

            result = sync_stocks()
        except Exception as exc:  # noqa: BLE001
            return ItemOutcome(
                status="failed",
                message=f"Nguồn Vnstock lỗi ({type(exc).__name__}).",
                error_detail=str(exc)[:500],
                source_code=self.code,
            )
        records = result if isinstance(result, int) else 0
        if progress is not None:
            progress(records, "Hoàn tất đồng bộ danh mục mã.")
        return ItemOutcome(status="success", records_updated=max(0, records), source_code=self.code)

    def test_connection(self, db: Session) -> tuple[bool, str | None]:
        try:
            from vnstock import Listing

            frame = Listing(source="VCI").symbols_by_exchange()
        except Exception as exc:  # noqa: BLE001
            return False, f"Lỗi gọi Vnstock ({type(exc).__name__})"
        if frame is None or getattr(frame, "empty", True):
            return False, "Vnstock không trả danh mục mã."
        return True, None


__all__ = ["VnstockProvider"]
