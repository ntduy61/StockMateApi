"""Dữ liệu thị trường — ADMIN03 / TASK 02 (offline SQLite in-memory).

Kiểm tra: chỉ đọc (không ghi database), lọc khoảng ngày + giới hạn khoảng tối đa,
biểu đồ/volume, thống kê số bản ghi, phát hiện trùng/thiếu/bất thường, hiển thị
ngày giao dịch gần nhất, phân trang backend.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, Stock, StockPrice, User
from app.services.admin_market import _downsample, max_range_days
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _admin_headers(factory, username: str = "adm_market") -> dict[str, str]:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        if user is None:
            user = User(
                username=username,
                email=f"{username}@example.com",
                password_hash=password_hash.hash(PWD),
                full_name=username,
                role="admin",
                is_active=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
        session, _raw = create_session(
            db, user, device_name="Test Device", user_agent="pytest", ip_address="127.0.0.1"
        )
        return {"Authorization": f"Bearer {create_access_token(user, session_id=int(session.id))}"}
    finally:
        db.close()


def _insert_stock(factory, symbol: str, *, name: str | None = None, exchange: str = "HOSE") -> int:
    db = factory()
    try:
        stock = Stock(
            symbol=symbol,
            name=name or f"Công ty {symbol}",
            exchange=exchange,
            industry="Công nghệ",
            status="active",
        )
        db.add(stock)
        db.commit()
        db.refresh(stock)
        return int(stock.id)
    finally:
        db.close()


def _insert_price(
    factory,
    stock_id: int,
    trading_date: date,
    *,
    open_price: float | None = 25.0,
    high: float | None = 26.0,
    low: float | None = 24.5,
    close: float = 25.5,
    volume: int = 1000,
) -> None:
    db = factory()
    try:
        db.add(
            StockPrice(
                stock_id=stock_id,
                trading_date=trading_date,
                open_price=open_price,
                high_price=high,
                low_price=low,
                close_price=close,
                adjusted_close=close,
                volume=volume,
                value_traded=close * volume * 1000,
            )
        )
        db.commit()
    finally:
        db.close()


def _price_rows(factory) -> list[tuple]:
    db = factory()
    try:
        return [
            (row.trading_date, row.close_price, row.volume)
            for row in db.scalars(select(StockPrice).order_by(StockPrice.id)).all()
        ]
    finally:
        db.close()


def _audit_count(factory) -> int:
    db = factory()
    try:
        return int(db.scalar(select(func.count(AdminAuditLog.id))) or 0)
    finally:
        db.close()


# ------------------------------------------------------------------ tổng quan
def test_market_overview_counts_and_latest_trading_date(api_client):
    client, factory = api_client
    headers = _admin_headers(factory)
    mwg_id = _insert_stock(factory, "MWG")
    fpt_id = _insert_stock(factory, "FPT")
    _insert_stock(factory, "ACB")
    today = _utcnow().date()

    _insert_price(factory, mwg_id, today - timedelta(days=1), close=25.5, volume=1200)
    _insert_price(
        factory,
        mwg_id,
        today,
        open_price=None,
        high=None,
        low=None,
        close=26.0,
        volume=0,
    )
    # Bản ghi bất thường: high < low
    _insert_price(factory, fpt_id, today, open_price=30.0, high=29.0, low=31.0, close=30.5)

    response = client.get("/api/admin/market-data/overview", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["total_records"] == 3
    assert body["stocks_with_prices"] == 2
    assert body["stocks_total"] == 3
    assert body["stocks_without_prices"] == 1
    assert body["earliest_trading_date"] == (today - timedelta(days=1)).isoformat()
    assert body["latest_trading_date"] == today.isoformat()
    assert body["missing_ohlc_rows"] == 1
    assert body["zero_volume_rows"] == 1
    assert body["invalid_rows"] == 1
    assert body["duplicate_price_groups"] == 0
    assert body["latest_data_age_days"] == 0
    assert body["stale"] is False


def test_market_symbols_selector_search(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_market_sym")
    _insert_stock(factory, "MWG", name="Thế Giới Di Động")
    _insert_stock(factory, "FPT", name="Công ty CP FPT")

    all_symbols = client.get("/api/admin/market-data/symbols", headers=headers).json()
    assert [item["symbol"] for item in all_symbols["items"]] == ["FPT", "MWG"]
    assert set(all_symbols["items"][0]) == {"id", "symbol", "name", "exchange", "status"}

    filtered = client.get("/api/admin/market-data/symbols?search=mwg", headers=headers).json()
    assert [item["symbol"] for item in filtered["items"]] == ["MWG"]

    limited = client.get("/api/admin/market-data/symbols?limit=1", headers=headers).json()
    assert len(limited["items"]) == 1


# ---------------------------------------------------------------- lịch sử giá
def test_market_history_returns_paginated_ohlcv_chart_and_stats(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_market_hist")
    mwg_id = _insert_stock(factory, "MWG")
    today = _utcnow().date()
    days = [today - timedelta(days=offset) for offset in range(9, -1, -1)]
    closes = [20.0, 20.5, 21.0, 20.8, 21.2, 27.5, 28.0, 27.5, 28.2, 28.4]  # +30% ở phiên 6
    for index, day in enumerate(days):
        _insert_price(
            factory,
            mwg_id,
            day,
            open_price=closes[index] - 0.2,
            high=closes[index] + 0.3,
            low=closes[index] - 0.4,
            close=closes[index],
            volume=1000 + index,
        )
    # Bản ghi ngoài khoảng (200 ngày trước) — KHÔNG tính trong khoảng mặc định 90 ngày.
    old_day = today - timedelta(days=200)
    _insert_price(factory, mwg_id, old_day, close=10.0, volume=500)
    before = _price_rows(factory)

    response = client.get(
        "/api/admin/market-data/MWG/history?page=1&page_size=4", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["symbol"] == "MWG"
    assert body["read_only"] is True
    assert body["total"] == 10
    assert body["total_pages"] == 3
    assert body["page"] == 1 and body["page_size"] == 4
    assert len(body["items"]) == 4
    # Trang 1 là mới nhất ⇒ giảm dần theo ngày.
    assert body["items"][0]["trading_date"] == days[-1].isoformat()
    assert body["items"][0]["close_price"] == 28.4
    assert body["latest_trading_date"] == days[-1].isoformat()
    assert body["first_trading_date"] == old_day.isoformat()
    assert body["range_first_date"] == days[0].isoformat()
    assert body["stats"]["records_in_range"] == 10
    assert body["stats"]["missing_ohlc"] == 0
    assert body["stats"]["invalid_rows"] == 0
    assert body["stats"]["zero_volume"] == 0
    assert body["stats"]["duplicate_date_groups"] == 0
    assert body["stats"]["abnormal_days_count"] == 1
    assert body["abnormal_days"][0]["trading_date"] == days[5].isoformat()
    assert body["abnormal_days"][0]["change_percent"] == pytest.approx(29.72, abs=0.1)
    assert [point["date"] for point in body["chart"]] == [day.isoformat() for day in days]
    assert body["chart"][0]["close"] == 20.0
    assert body["chart"][0]["volume"] == 1000

    # Không có thay đổi dữ liệu giá và không ghi audit (chỉ đọc).
    assert _price_rows(factory) == before
    assert _audit_count(factory) == 0

    page3 = client.get(
        "/api/admin/market-data/MWG/history?page=3&page_size=4", headers=headers
    ).json()
    assert len(page3["items"]) == 2


def test_market_history_date_range_validation_and_filter(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_market_range")
    stock_id = _insert_stock(factory, "FPT")
    today = _utcnow().date()
    for offset in (0, 5, 20, 60):
        _insert_price(factory, stock_id, today - timedelta(days=offset))

    start = (today - timedelta(days=6)).isoformat()
    narrow = client.get(
        f"/api/admin/market-data/FPT/history?from_date={start}&to_date={today.isoformat()}",
        headers=headers,
    )
    assert narrow.status_code == 200, narrow.text
    assert narrow.json()["total"] == 2
    assert narrow.json()["to_date"] == today.isoformat()
    assert narrow.json()["from_date"] == start

    reversed_range = client.get(
        f"/api/admin/market-data/FPT/history?from_date={today.isoformat()}"
        f"&to_date={(today - timedelta(days=10)).isoformat()}",
        headers=headers,
    )
    assert reversed_range.status_code == 422
    assert "Khoảng thời gian" in reversed_range.json()["detail"]

    wide_start = (today - timedelta(days=max_range_days() + 50)).isoformat()
    too_wide = client.get(
        f"/api/admin/market-data/FPT/history?from_date={wide_start}&to_date={today.isoformat()}",
        headers=headers,
    )
    assert too_wide.status_code == 422
    assert str(max_range_days()) in too_wide.json()["detail"]

    unknown = client.get("/api/admin/market-data/KHONGCO/history", headers=headers)
    assert unknown.status_code == 404

    bad_page_size = client.get(
        "/api/admin/market-data/FPT/history?page_size=500", headers=headers
    )
    assert bad_page_size.status_code == 422

    bad_date = client.get("/api/admin/market-data/FPT/history?from_date=06-12-2026", headers=headers)
    assert bad_date.status_code == 422


def test_market_history_flags_missing_invalid_and_zero_volume(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_market_bad")
    stock_id = _insert_stock(factory, "HPG")
    today = _utcnow().date()

    _insert_price(
        factory,
        stock_id,
        today - timedelta(days=2),
        open_price=29.5,
        high=30.5,
        low=29.0,
        close=30.0,
        volume=0,
    )
    _insert_price(
        factory,
        stock_id,
        today - timedelta(days=1),
        open_price=None,
        high=None,
        low=None,
        close=31.0,
    )
    _insert_price(
        factory,
        stock_id,
        today,
        open_price=35.0,
        high=32.0,
        low=29.0,
        close=33.0,  # open > high ⇒ giá trị không hợp lệ
    )

    body = client.get("/api/admin/market-data/HPG/history", headers=headers).json()
    assert body["total"] == 3
    assert body["stats"]["missing_ohlc"] == 1
    assert body["stats"]["zero_volume"] == 1
    assert body["stats"]["invalid_rows"] == 1
    assert body["stats"]["duplicate_date_groups"] == 0
    assert body["stats"]["max_gap_days"] == 1


def test_downsample_keeps_endpoints_and_limits_points():
    points = [{"date": str(index)} for index in range(1000)]
    sampled = _downsample(points, 240)
    assert len(sampled) <= 240
    assert sampled[0]["date"] == "0"
    assert sampled[-1]["date"] == "999"
    assert _downsample(points[:10], 240) == points[:10]
