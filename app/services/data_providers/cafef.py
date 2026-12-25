"""Adapter nguồn CafeF — tái sử dụng các script đồng bộ đang hoạt động tốt.

- ``prices``: ``sync_prices_stocks.get_Company_Realtime_Price`` (PriceRealTimeHeader.ashx).
- ``company_profile``: ``sync_info_stocks.get_company_info`` (CompanyIntro.ashx).
- ``events``, ``financial_indicators``, ``financial_reports``, ``news``: gọi
  đúng hàm toàn bộ của script hiện có (``sync_stock_events``,
  ``sync_financial_metrics``, ``sync_news``) — không viết lại logic nguồn.

Nguyên tắc ghi DB: chỉ cập nhật giá trị hợp lệ, không bao giờ ghi đè dữ liệu
tốt bằng null/rỗng; giá được chuẩn hoá về **VNĐ** (``stocks.current_price``
theo Financial Data Dictionary) và kiểm tra biên hợp lệ.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.data_providers.base import (
    BaseDataProvider,
    ItemOutcome,
    ProgressCallback,
    CancelCheck,
)
from app.services.data_sync_common import parse_dt, utcnow

#: Mã dùng kiểm tra kết nối khi DB chưa có mã nào.
CAFEF_PROBE_SYMBOL = "VNM"
#: Giá VNĐ hợp lệ (chặn dữ liệu rác nghìn-VNĐ bị nhân nhầm / giá âm).
MIN_PRICE_VND = 100.0
MAX_PRICE_VND = 10_000_000.0
#: Cửa sổ coi là "giá đã mới" khi bật ``only_new`` (giây).
FRESH_WINDOW_SECONDS = 1800
CAFEF_LOGO_BASE_URL = "https://cafefnew.mediacdn.vn/LOGO/"


def _finite_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _parse_cafef_time(value: Any) -> datetime | None:
    """``/Date(1792577625000)/`` (CafeF) → UTC naive; ``None`` nếu không đọc được."""
    if not value:
        return None
    raw = str(value)
    if "/Date(" in raw:
        digits = raw.split("/Date(", 1)[1].split(")", 1)[0].lstrip("-")[:13]
        if not digits.isdigit():
            return None
        return datetime.fromtimestamp(int(digits) / 1000, tz=timezone.utc).replace(
            tzinfo=None
        )
    return parse_dt(raw)


class CafefProvider(BaseDataProvider):
    code = "cafef"
    capabilities = (
        "prices",
        "company_profile",
        "events",
        "financial_indicators",
        "financial_reports",
        "news",
    )

    # ----------------------------------------------------------- per symbol
    def sync_symbol(
        self,
        db: Session,
        *,
        job_type: str,
        symbol: str,
        options: dict[str, Any] | None = None,
    ) -> ItemOutcome:
        options = options or {}
        symbol = str(symbol or "").strip().upper()
        if job_type == "prices":
            return self._sync_price(db, symbol, options)
        if job_type == "company_profile":
            return self._sync_profile(db, symbol, options)
        return ItemOutcome(
            status="failed",
            message=f"CafeF không hỗ trợ đồng bộ theo mã cho {job_type}.",
            source_code=self.code,
        )

    def _sync_price(self, db: Session, symbol: str, options: dict[str, Any]) -> ItemOutcome:
        from app.scripts.sync_prices_stocks import get_Company_Realtime_Price

        info = get_Company_Realtime_Price(symbol)
        if not info:
            return ItemOutcome(
                status="failed",
                message="Nguồn không trả dữ liệu giá.",
                source_code=self.code,
            )
        current_raw = _finite_number(info.get("Gia"))
        reference_raw = _finite_number(info.get("GiaThamChieu"))
        if current_raw is None or current_raw <= 0:
            # Không có giá khớp (mã ngừng giao dịch/chưa khớp) ⇒ không ghi đè.
            return ItemOutcome(
                status="skipped",
                message="Nguồn chưa có giá khớp — giữ nguyên dữ liệu hiện có.",
                source_code=self.code,
            )
        current_vnd = current_raw * 1000
        reference_vnd = reference_raw * 1000 if reference_raw and reference_raw > 0 else None
        if not (MIN_PRICE_VND <= current_vnd <= MAX_PRICE_VND):
            return ItemOutcome(
                status="skipped",
                message="Giá nguồn bất thường — không cập nhật.",
                source_code=self.code,
            )
        change_percent = None
        if reference_vnd and reference_vnd > 0:
            change_percent = round((current_vnd - reference_vnd) / reference_vnd * 100, 4)

        stock = db.execute(
            text(
                "SELECT id, current_price, reference_price, price_updated_at, "
                "price_source_at FROM stocks WHERE UPPER(symbol) = :symbol"
            ),
            {"symbol": symbol},
        ).mappings().first()
        if stock is None:
            return ItemOutcome(
                status="skipped",
                message="Mã chưa có trong bảng stocks.",
                source_code=self.code,
            )

        now = utcnow()
        # ADMIN05C: kiểm tra timestamp NGUỒN trước khi cập nhật — không ghi đè
        # giá mới bằng dữ liệu cũ (nguồn trả ThoiGian chậm hơn bản đã lưu).
        source_at = _parse_cafef_time(info.get("ThoiGian")) or now
        stored_source = parse_dt(stock.get("price_source_at"))
        if stored_source is not None and source_at < stored_source:
            return ItemOutcome(
                status="skipped",
                message="Dữ liệu nguồn cũ hơn bản đã lưu — không ghi đè.",
                source_code=self.code,
            )

        only_new = bool(options.get("only_new", True)) and not bool(options.get("force_resync"))
        previous_price = _finite_number(stock.get("current_price"))
        if only_new and previous_price is not None and abs(previous_price - current_vnd) < 0.01:
            previous_updated = parse_dt(stock.get("price_updated_at"))
            fresh_by_source = stored_source is not None and source_at <= stored_source
            fresh_by_clock = (
                previous_updated is not None
                and (now - previous_updated).total_seconds() < FRESH_WINDOW_SECONDS
            )
            if fresh_by_source or fresh_by_clock:
                return ItemOutcome(
                    status="skipped",
                    message="Giá đã mới — bỏ qua.",
                    source_code=self.code,
                )

        result = db.execute(
            text(
                "UPDATE stocks SET current_price = :current, "
                "reference_price = COALESCE(:reference, reference_price), "
                "change_percent = COALESCE(:change, change_percent), "
                "price_source_at = :source_at, price_fetched_at = :now, "
                "price_updated_at = :now, updated_at = :now "
                "WHERE id = :id AND (price_source_at IS NULL OR price_source_at <= :source_at)"
            ),
            {
                "current": current_vnd,
                "reference": reference_vnd,
                "change": change_percent,
                "source_at": source_at,
                "now": now,
                "id": int(stock["id"]),
            },
        )
        db.commit()
        updated = int(result.rowcount or 0)
        if updated == 0:
            fresh = db.execute(
                text("SELECT price_source_at FROM stocks WHERE id = :id"),
                {"id": int(stock["id"])},
            ).mappings().first()
            fresh_source = parse_dt(fresh.get("price_source_at")) if fresh else None
            if fresh_source is not None and source_at < fresh_source:
                return ItemOutcome(
                    status="skipped",
                    message="Dữ liệu nguồn cũ hơn bản đã lưu — không ghi đè.",
                    source_code=self.code,
                )
        return ItemOutcome(
            status="success",
            records_updated=updated,
            message=None if updated else "Không có thay đổi.",
            source_code=self.code,
        )

    def _sync_profile(self, db: Session, symbol: str, options: dict[str, Any]) -> ItemOutcome:
        from app.scripts.sync_info_stocks import get_company_info

        info = get_company_info(symbol)
        if not info:
            return ItemOutcome(
                status="failed",
                message="Nguồn không trả thông tin doanh nghiệp.",
                source_code=self.code,
            )
        website = str(info.get("web") or "").strip() or None
        intro = str(info.get("intro") or "").strip() or None
        logo_raw = str(info.get("logo") or "").strip()
        logo_url = f"{CAFEF_LOGO_BASE_URL}{logo_raw.lstrip('/')}" if logo_raw else None
        if not any((website, intro, logo_url)):
            # Không có trường nào ⇒ không ghi đè dữ liệu đang tốt bằng rỗng.
            return ItemOutcome(
                status="skipped",
                message="Nguồn không có dữ liệu hồ sơ — giữ nguyên dữ liệu hiện có.",
                source_code=self.code,
            )
        result = db.execute(
            text(
                "UPDATE stocks SET "
                "website = COALESCE(NULLIF(:website, ''), website), "
                "description = COALESCE(NULLIF(:description, ''), description), "
                "url_logo = COALESCE(NULLIF(:logo, ''), url_logo), "
                "updated_at = :now WHERE UPPER(symbol) = :symbol"
            ),
            {
                "website": website or "",
                "description": intro or "",
                "logo": logo_url or "",
                "now": utcnow(),
                "symbol": symbol,
            },
        )
        db.commit()
        updated = int(result.rowcount or 0)
        if updated == 0:
            return ItemOutcome(
                status="skipped",
                message="Mã chưa có trong bảng stocks.",
                source_code=self.code,
            )
        return ItemOutcome(status="success", records_updated=updated, source_code=self.code)

    # -------------------------------------------------------------- dataset
    def sync_dataset(
        self,
        db: Session,
        *,
        job_type: str,
        options: dict[str, Any] | None = None,
        progress: ProgressCallback | None = None,
        should_cancel: CancelCheck | None = None,
    ) -> ItemOutcome:
        options = options or {}
        if should_cancel is not None and should_cancel():
            return ItemOutcome(
                status="skipped",
                message="Đã yêu cầu dừng trước khi bắt đầu.",
                source_code=self.code,
            )
        if progress is not None:
            progress(0, "Bắt đầu gọi nguồn CafeF…")
        try:
            result = self._run_dataset(job_type, options)
        except Exception as exc:  # noqa: BLE001 — message an toàn cho Admin
            # ADMIN05C: hủy/timeout/mất lease phải nổi lên engine, không nuốt thành lỗi nguồn.
            from app.services import sync_control

            if isinstance(exc, sync_control.JobAbort):
                raise
            return ItemOutcome(
                status="failed",
                message=f"Nguồn CafeF lỗi ({type(exc).__name__}).",
                error_detail=str(exc)[:500],
                source_code=self.code,
            )
        # Kiểm tra lại sau khi chạy (hủy/timeout có thể phát sinh trong lúc chạy).
        if should_cancel is not None:
            should_cancel()
        records = self._extract_records(result)
        if progress is not None:
            progress(records, "Hoàn tất gọi nguồn CafeF.")
        return ItemOutcome(status="success", records_updated=records, source_code=self.code)

    def _run_dataset(self, job_type: str, options: dict[str, Any]) -> Any:
        """Gọi đúng hàm toàn bộ của script hiện có (không viết lại logic)."""
        if job_type == "events":
            from app.scripts.sync_stock_events import sync_stock_events

            return sync_stock_events()
        if job_type == "financial_indicators":
            from app.scripts.sync_financial_metrics import sync_financial_metrics

            return sync_financial_metrics()
        if job_type == "financial_reports":
            from app.scripts.sync_financial_metrics import sync_financial_report_summary

            return sync_financial_report_summary()
        if job_type == "news":
            from app.scripts.sync_news import sync_news

            pages = int(options.get("pages") or 1)
            page_size = int(options.get("page_size") or 10)
            return sync_news(pages=pages, page_size=page_size)
        raise ValueError(f"Không hỗ trợ dataset {job_type}")

    @staticmethod
    def _extract_records(result: Any) -> int:
        if isinstance(result, int):
            return max(0, result)
        if isinstance(result, dict):
            keys = (
                "records_affected", "records", "processed", "inserted_or_updated",
                "total_records", "success_symbols", "total_events",
            )
            for key in keys:
                try:
                    value = int(result.get(key) or 0)
                except (TypeError, ValueError):
                    value = 0
                if value:
                    return value
        return 0

    # --------------------------------------------------------------- health
    def test_connection(self, db: Session) -> tuple[bool, str | None]:
        from app.scripts.sync_prices_stocks import get_Company_Realtime_Price

        probe = CAFEF_PROBE_SYMBOL
        try:
            row = db.execute(
                text(
                    "SELECT symbol FROM stocks WHERE symbol IS NOT NULL "
                    "AND TRIM(symbol) <> '' ORDER BY id LIMIT 1"
                )
            ).first()
            if row and row[0]:
                probe = str(row[0]).strip().upper()
        except Exception:  # noqa: BLE001 — DB lỗi không chặn kiểm tra nguồn
            probe = CAFEF_PROBE_SYMBOL
        try:
            info = get_Company_Realtime_Price(probe)
        except Exception as exc:  # noqa: BLE001
            return False, f"Lỗi gọi nguồn CafeF ({type(exc).__name__})"
        if info is None:
            return False, f"CafeF không trả dữ liệu cho mã thử {probe}."
        return True, None


__all__ = ["CAFEF_PROBE_SYMBOL", "CafefProvider"]
