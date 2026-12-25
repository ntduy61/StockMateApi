"""Kiểm tra chất lượng dữ liệu — ADMIN03 / TASK 04 (offline SQLite in-memory).

Kiểm tra: thống kê cổ phiếu chưa có giá, thiếu báo cáo tài chính, dữ liệu quá hạn
cập nhật, dữ liệu trùng / giá trị không hợp lệ; lọc danh sách để xác định mã cần
đồng bộ lại; CHỈ ĐỌC — không sửa dữ liệu, không có scheduler/đồng bộ tự động.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select, text

from app.core.security import create_access_token, password_hash
from app.models.models import (
    AdminAuditLog,
    Stock,
    StockFinancial,
    StockPrice,
    StockValuation,
    User,
)
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _admin_headers(factory, username: str = "adm_quality") -> dict[str, str]:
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


def _insert_stock(
    factory, symbol: str, *, name: str | None = None, exchange: str = "HOSE", status: str = "active"
) -> int:
    db = factory()
    try:
        stock = Stock(
            symbol=symbol,
            name=name if name is not None else f"Công ty {symbol}",
            exchange=exchange,
            industry="Công nghệ",
            status=status,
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


def _insert_financial(factory, stock_id: int, *, updated_at: datetime | None = None) -> None:
    db = factory()
    try:
        row = StockFinancial(
            stock_id=stock_id,
            period_end=date(2025, 12, 31),
            period_type="year",
            fiscal_quarter_txt="Quý 4/2025",
            revenue=1_000_000.0,
            net_profit=200_000.0,
            eps=1_500.0,
            roe=18.5,
            roa=7.2,
            source="CAFEF",
        )
        if updated_at is not None:
            row.updated_at = updated_at
        db.add(row)
        db.commit()
    finally:
        db.close()


def _insert_valuation(factory, stock_id: int) -> None:
    db = factory()
    try:
        db.add(
            StockValuation(
                stock_id=stock_id,
                valuation_date=date(2025, 12, 31),
                period_type="year",
                fiscal_quarter_txt="Quý 4/2025",
                market_cap=50_000.0,
                pe=15.5,
                pb=2.4,
                ps=1.8,
                source="CAFEF",
            )
        )
        db.commit()
    finally:
        db.close()


def _insert_metric(factory, symbol: str, year: int, code: str, value: float) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stock_financial_metrics "
                "(symbol, fiscal_year, fiscal_quarter, period_type, data_time, metric_code, metric_value, source) "
                "VALUES (:symbol, :year, 0, NULL, NULL, :code, :value, 'CAFEF')"
            ),
            {"symbol": symbol, "year": year, "code": code, "value": value},
        )
        db.commit()
    finally:
        db.close()


def _audit_count(factory) -> int:
    db = factory()
    try:
        return int(db.scalar(select(func.count(AdminAuditLog.id))) or 0)
    finally:
        db.close()


def _insert_definition(factory, code: str, name: str, number: int, unit: str | None) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO financial_metric_definitions (code, name, metric_number, unit, is_active) "
                "VALUES (:code, :name, :number, :unit, 1)"
            ),
            {"code": code, "name": name, "number": number, "unit": unit},
        )
        db.commit()
    finally:
        db.close()


def _seed_quality_data(factory) -> dict[str, int]:
    """MWG=đủ & mới; ACB=không có gì; OLD=quá hạn; BAD=giá lỗi + trùng; BLANK=tên rỗng."""
    today = _utcnow().date()
    now = _utcnow()
    _insert_definition(factory, "EPS", "Thu nhập trên mỗi cổ phần (EPS)", 1, "đồng")
    ids = {
        "mwg": _insert_stock(factory, "MWG", name="Thế Giới Di Động"),
        "acb": _insert_stock(factory, "ACB", name="Ngân hàng Á Châu"),
        "old": _insert_stock(factory, "OLD", name="Mã cũ", exchange="HNX", status="inactive"),
        "bad": _insert_stock(factory, "BAD", name="Mã lỗi dữ liệu"),
        "blank": _insert_stock(factory, "BLANK", name="   "),
    }
    # MWG: đủ dữ liệu, giá mới, báo cáo mới.
    _insert_price(factory, ids["mwg"], today - timedelta(days=1))
    _insert_financial(factory, ids["mwg"], updated_at=now - timedelta(days=2))
    _insert_valuation(factory, ids["mwg"])
    _insert_metric(factory, "MWG", 2025, "EPS", 1_500.0)
    # OLD: giá cách đây 40 ngày (> 10 ngày) + báo cáo cập nhật 100 ngày trước (> 60).
    _insert_price(factory, ids["old"], today - timedelta(days=40))
    _insert_financial(factory, ids["old"], updated_at=now - timedelta(days=100))
    _insert_valuation(factory, ids["old"])
    _insert_metric(factory, "OLD", 2025, "EPS", 900.0)
    # BAD: bản ghi giá bất thường (high < low) + trùng chỉ tiêu.
    _insert_price(factory, ids["bad"], today - timedelta(days=1), high=20.0, low=30.0)
    _insert_financial(factory, ids["bad"], updated_at=now - timedelta(days=1))
    _insert_valuation(factory, ids["bad"])
    _insert_metric(factory, "BAD", 2025, "EPS", 1_000.0)
    _insert_metric(factory, "BAD", 2025, "EPS", 1_000.0)
    # BLANK: tên rỗng.
    _insert_price(factory, ids["blank"], today - timedelta(days=1))
    _insert_financial(factory, ids["blank"], updated_at=now - timedelta(days=1))
    _insert_valuation(factory, ids["blank"])
    _insert_metric(factory, "BLANK", 2025, "EPS", 1_000.0)
    return ids


# ------------------------------------------------------------------ tổng quan
def test_data_quality_summary_counts_missing_stale_duplicate_and_invalid(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_quality_sum")
    _seed_quality_data(factory)

    response = client.get("/api/admin/data-quality/summary", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["auto_sync_enabled"] is False
    assert body["stocks_total"] == 5
    assert body["stocks_active"] == 4
    assert body["price_records"] == 4
    assert body["stocks_without_prices"] == 1
    assert body["stocks_stale_prices"] == 1
    assert body["stocks_without_financials"] == 1
    assert body["stocks_stale_financials"] == 1
    assert body["stocks_without_metrics"] == 1
    assert body["stocks_without_valuations"] == 1
    assert body["invalid_price_rows"] == 1
    assert body["duplicate_price_groups"] == 0
    assert body["duplicate_metric_groups"] == 1
    assert body["metrics_missing_data_time"] == 5
    assert body["metrics_unknown_codes"] == 0
    assert body["stocks_needing_sync"] == 3
    assert body["latest_trading_date"] is not None
    assert body["latest_data_age_days"] == 1
    assert body["thresholds"]["stale_price_days"] == 10
    assert body["thresholds"]["stale_financial_days"] == 60
    issue_codes = {issue["code"] for issue in body["issues"]}
    assert "stocks_without_prices" in issue_codes
    assert "stocks_without_financials" in issue_codes
    assert "invalid_price_rows" in issue_codes
    assert "duplicate_metric_groups" in issue_codes
    assert _audit_count(factory) == 0


# ------------------------------------------------------- danh sách theo mã
def _quality_symbols(client, headers, query: str) -> list[str]:
    response = client.get(f"/api/admin/data-quality/stocks{query}", headers=headers)
    assert response.status_code == 200, response.text
    return [item["symbol"] for item in response.json()["items"]]


def test_data_quality_stocks_filters_identify_symbols_needing_sync(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_quality_list")
    _seed_quality_data(factory)

    all_symbols = _quality_symbols(client, headers, "?page_size=20")
    assert all_symbols == ["ACB", "BAD", "BLANK", "MWG", "OLD"]

    assert _quality_symbols(client, headers, "?issue=no_prices") == ["ACB"]
    assert _quality_symbols(client, headers, "?issue=stale_prices") == ["OLD"]
    assert _quality_symbols(client, headers, "?issue=invalid_prices") == ["BAD"]
    assert _quality_symbols(client, headers, "?issue=no_financials") == ["ACB"]
    assert _quality_symbols(client, headers, "?issue=stale_financials") == ["OLD"]
    assert _quality_symbols(client, headers, "?issue=needs_sync") == ["ACB", "BAD", "OLD"]
    assert _quality_symbols(client, headers, "?issue=ok") == ["MWG"]
    assert _quality_symbols(client, headers, "?issue=invalid_values") == ["BLANK"]
    assert _quality_symbols(client, headers, "?issue=no_metrics") == ["ACB"]
    assert _quality_symbols(client, headers, "?issue=no_valuations") == ["ACB"]

    assert _quality_symbols(client, headers, "?exchange=HNX") == ["OLD"]
    assert _quality_symbols(client, headers, "?status=inactive") == ["OLD"]
    assert _quality_symbols(client, headers, "?search=mw") == ["MWG"]
    assert _quality_symbols(client, headers, "?issue=needs_sync&exchange=HNX") == ["OLD"]

    bad_issue = client.get("/api/admin/data-quality/stocks?issue=khong_hop_le", headers=headers)
    assert bad_issue.status_code == 422


def test_data_quality_stock_items_include_issue_details_and_paging(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_quality_items")
    _seed_quality_data(factory)

    response = client.get(
        "/api/admin/data-quality/stocks?page=1&page_size=2", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 5
    assert body["total_pages"] == 3
    assert body["read_only"] is True
    assert [item["symbol"] for item in body["items"]] == ["ACB", "BAD"]

    acb = body["items"][0]
    assert acb["price_records"] == 0
    assert acb["financial_periods"] == 0
    assert acb["needs_sync"] is True
    assert set(acb["issues"]) == {
        "no_prices",
        "no_financials",
        "no_metrics",
        "no_valuations",
    }
    bad = body["items"][1]
    assert bad["invalid_price_rows"] == 1
    assert "invalid_prices" in bad["issues"]
    assert bad["needs_sync"] is True

    page2 = client.get(
        "/api/admin/data-quality/stocks?page=2&page_size=2", headers=headers
    ).json()
    assert [item["symbol"] for item in page2["items"]] == ["BLANK", "MWG"]
    blank = page2["items"][0]
    assert "invalid_values" in blank["issues"]
    assert blank["needs_sync"] is False
    mwg = page2["items"][1]
    assert mwg["issues"] == []
    assert mwg["needs_sync"] is False
    assert mwg["price_age_days"] == 1
    assert mwg["metric_records"] == 1

    # Chỉ đọc: dữ liệu không thay đổi, không ghi audit.
    assert _audit_count(factory) == 0
    db = factory()
    try:
        assert int(db.scalar(select(func.count(Stock.id))) or 0) == 5
        assert int(db.scalar(select(func.count(StockPrice.id))) or 0) == 4
    finally:
        db.close()
