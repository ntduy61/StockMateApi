"""Lịch sử chỉ số thị trường (Phase 04 / Task 05).

Endpoint tối thiểu phục vụ biểu đồ chỉ số trên Home/Market:

- Nguồn: file JSON lịch sử giá của CafeF (cùng nguồn với StockPrice history).
- Chỉ hỗ trợ những chỉ số **thực sự có dữ liệu nguồn**:
  ``VNINDEX`` (VN-INDEX) và ``VN30``; HNX/HNX30/UPCOM không có file lịch sử
  ⇒ trả 400 kèm danh sách hỗ trợ thay vì bịa dữ liệu.
- Đơn vị: **điểm chỉ số** (``unit = "index_point"``), KHÔNG nhân 1000.
- Dữ liệu được làm sạch: bỏ ngày không hợp lệ (< 2000-01-01 — nguồn có dòng
  rác 1932), bỏ điểm <= 0, sắp xếp tăng dần.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, Iterable

import requests
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(tags=["Market"])
logger = logging.getLogger(__name__)

CAFEF_INDEX_HISTORY_URL = (
    "https://cafefnew.mediacdn.vn/Images/Uploaded/DuLieuDownload/Liveboard/"
    "{symbol}_PriceHistory.json"
)

#: Chỉ số được hỗ trợ → mã file nguồn CafeF.
INDEX_SOURCES: dict[str, dict[str, str]] = {
    "VNINDEX": {"cafef_symbol": "VNINDEX", "label": "VN-INDEX"},
    "VN30": {"cafef_symbol": "VN30INDEX", "label": "VN30"},
}

#: Khung thời gian hợp lệ → số ngày lịch.
INDEX_RANGE_DAYS: dict[str, int] = {
    "1W": 7,
    "1M": 31,
    "3M": 92,
    "1Y": 366,
}

MIN_VALID_DATE = date(2000, 1, 1)


def supported_index_symbols() -> list[str]:
    """Danh sách mã chỉ số có dữ liệu lịch sử thật."""
    return sorted(INDEX_SOURCES)


def clean_index_history(
    rows: Iterable[Any],
    days: int | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Chuẩn hoá dữ liệu thô CafeF thành điểm chỉ số sạch, tăng dần theo ngày.

    Phase 05 / Task 02: kiểm tra thêm
    - số hữu hạn (loại NaN/Infinity);
    - OHLC hợp lệ (high >= max(open, close, low), low <= min(open, close, high));
    - volume/total_value hữu hạn và >= 0;
    - ngày trùng lặp (giữ bản ghi mới nhất trong danh sách nguồn);
    - ngày tương lai (loại).
    """
    today = today or date.today()
    from_date = today - timedelta(days=days) if days is not None else None

    by_date: dict[date, dict[str, Any]] = {}

    for item in rows:
        if not isinstance(item, dict):
            continue

        trade_date_raw = item.get("TradeDate")
        if not trade_date_raw:
            continue

        try:
            trade_date = datetime.fromisoformat(str(trade_date_raw)).date()
        except (TypeError, ValueError):
            continue

        if trade_date < MIN_VALID_DATE or trade_date > today:
            continue
        if from_date is not None and trade_date < from_date:
            continue

        def _number(key: str) -> float | None:
            try:
                value = float(item.get(key) or 0)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(value):
                return None
            return value

        open_price = _number("OpenPrice")
        high_price = _number("HighPrice")
        low_price = _number("LowPrice")
        close_price = _number("ClosePrice")
        volume = _number("Volume")
        total_value = _number("TotalValue")

        if None in (open_price, high_price, low_price, close_price):
            continue
        if min(open_price, high_price, low_price, close_price) <= 0:
            continue
        if high_price < max(open_price, close_price, low_price):
            continue
        if low_price > min(open_price, close_price, high_price):
            continue
        if volume is None or volume < 0:
            continue
        if total_value is None or total_value < 0:
            continue

        by_date[trade_date] = {
            "trade_date": trade_date.isoformat(),
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
            "volume": volume,
            "total_value": total_value,
        }

    return [by_date[key] for key in sorted(by_date)]


@router.get("/api/market/index-history")
def get_index_history(
    symbol: str = Query("VNINDEX", description="VNINDEX hoặc VN30"),
    range_: str = Query("1M", alias="range", description="1W | 1M | 3M | 1Y"),
):
    normalized_symbol = symbol.strip().upper()
    normalized_range = range_.strip().upper()

    source = INDEX_SOURCES.get(normalized_symbol)
    if source is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Chưa có dữ liệu lịch sử cho chỉ số này. "
                f"Hỗ trợ: {', '.join(supported_index_symbols())}."
            ),
        )

    if normalized_range not in INDEX_RANGE_DAYS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Khung thời gian không hợp lệ. "
                f"Hỗ trợ: {', '.join(INDEX_RANGE_DAYS)}."
            ),
        )

    url = CAFEF_INDEX_HISTORY_URL.format(symbol=source["cafef_symbol"])

    try:
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        response.raise_for_status()
        rows = response.json()
    except requests.RequestException as exc:
        # Không trả raw exception cho client (Phase 05 / Task 02).
        logger.warning("index-history upstream error: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Không thể lấy dữ liệu lịch sử chỉ số từ nguồn. Vui lòng thử lại sau.",
        )
    except ValueError:
        logger.warning("index-history invalid JSON payload")
        raise HTTPException(
            status_code=502,
            detail="Dữ liệu lịch sử chỉ số không hợp lệ.",
        )

    if not isinstance(rows, list):
        raise HTTPException(
            status_code=502,
            detail="Định dạng dữ liệu lịch sử chỉ số không hợp lệ",
        )

    points = clean_index_history(
        rows,
        days=INDEX_RANGE_DAYS[normalized_range],
        today=date.today(),
    )

    return {
        "symbol": normalized_symbol,
        "label": source["label"],
        "range": normalized_range,
        "unit": "index_point",
        "source": "cafef",
        "source_updated_at": points[-1]["trade_date"] if points else None,
        "total": len(points),
        "data": points,
    }
