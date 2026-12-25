"""Báo cáo tài chính — ADMIN03 / TASK 03 (offline SQLite in-memory).

Kiểm tra: rà soát 4 bảng (stock_financials / stock_valuations /
stock_financial_metrics / financial_metric_definitions), xem theo quý/năm, đầy đủ
chỉ tiêu (doanh thu, lợi nhuận, EPS, ROE, ROA, P/E, P/B), cảnh báo dữ liệu thiếu/
bất thường, thời điểm cập nhật gần nhất — CHỈ ĐỌC, không sửa dữ liệu.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import func, select, text

from app.core.security import create_access_token, password_hash
from app.models.models import (
    AdminAuditLog,
    Stock,
    StockFinancial,
    StockValuation,
    User,
)
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _admin_headers(factory, username: str = "adm_fin") -> dict[str, str]:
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


def _insert_stock(factory, symbol: str, *, name: str | None = None) -> int:
    db = factory()
    try:
        stock = Stock(
            symbol=symbol,
            name=name or f"Công ty {symbol}",
            exchange="HOSE",
            industry="Ngân hàng",
            status="active",
        )
        db.add(stock)
        db.commit()
        db.refresh(stock)
        return int(stock.id)
    finally:
        db.close()


def _insert_financial(factory, stock_id: int, period_end: date, **overrides) -> None:
    db = factory()
    try:
        payload = {
            "stock_id": stock_id,
            "period_end": period_end,
            "period_type": "year",
            "fiscal_quarter_txt": f"Quý 4/{period_end.year}",
            "revenue": 17_800_000_000.0,
            "operating_profit": 9_000_000_000.0,
            "net_profit": 8_900_000_000.0,
            "equity": 40_000_000_000.0,
            "total_assets": 70_000_000_000.0,
            "total_debt": 20_000_000_000.0,
            "eps": 4_650.0,
            "roe": 24.1,
            "roa": 12.4,
            "roic": 15.0,
            "source": "CAFEF",
        }
        payload.update(overrides)
        db.add(StockFinancial(**payload))
        db.commit()
    finally:
        db.close()


def _insert_valuation(factory, stock_id: int, valuation_date: date, **overrides) -> None:
    db = factory()
    try:
        payload = {
            "stock_id": stock_id,
            "valuation_date": valuation_date,
            "period_type": "year",
            "fiscal_quarter_txt": f"Quý 4/{valuation_date.year}",
            "market_cap": 176_000_000_000.0,
            "pe": 25.8,
            "pb": 6.4,
            "ps": 2.1,
            "source": "CAFEF",
        }
        payload.update(overrides)
        db.add(StockValuation(**payload))
        db.commit()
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


def _insert_metric(
    factory,
    symbol: str,
    year: int,
    quarter: int,
    code: str,
    value: float,
    *,
    data_time: datetime | None = None,
    period_type: str | None = None,
    source: str = "CAFEF",
) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stock_financial_metrics "
                "(symbol, fiscal_year, fiscal_quarter, period_type, data_time, metric_code, metric_value, source) "
                "VALUES (:symbol, :year, :quarter, :period_type, :data_time, :code, :value, :source)"
            ),
            {
                "symbol": symbol,
                "year": year,
                "quarter": quarter,
                "period_type": period_type,
                "data_time": data_time,
                "code": code,
                "value": value,
                "source": source,
            },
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


def _seed_financials(factory) -> int:
    stock_id = _insert_stock(factory, "FPT", name="Công ty CP FPT")
    _insert_stock(factory, "ACB", name="Ngân hàng Á Châu")
    _insert_definition(factory, "EPS", "Thu nhập trên mỗi cổ phần (EPS)", 1, "đồng")
    _insert_definition(factory, "ROE", "Tỷ suất lợi nhuận trên vốn chủ sở hữu", 7, "%")
    _insert_definition(factory, "PE", "Chỉ số giá thị trường trên thu nhập (P/E)", 3, "lần")
    _insert_definition(factory, "PB", "Chỉ số giá thị trường trên giá trị sổ sách (P/B)", 4, "lần")

    _insert_financial(factory, stock_id, date(2025, 12, 31))
    _insert_financial(
        factory,
        stock_id,
        date(2024, 12, 31),
        revenue=15_000_000_000.0,
        net_profit=7_000_000_000.0,
        eps=4_000.0,
        roe=21.0,
        roa=11.0,
    )
    _insert_valuation(factory, stock_id, date(2025, 12, 31))
    _insert_metric(factory, "FPT", 2025, 0, "EPS", 5_220.0)
    _insert_metric(factory, "FPT", 2025, 0, "ROE", 21.43)
    _insert_metric(
        factory, "FPT", 2025, 4, "PE", 18.39, data_time=datetime(2025, 12, 31), period_type="year"
    )
    _insert_metric(
        factory, "FPT", 2025, 4, "PB", 2.64, data_time=datetime(2025, 12, 31), period_type="year"
    )
    return stock_id


# ------------------------------------------------------------------ tổng quan
def test_financials_overview_covers_four_tables_and_latest_update(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_fin_overview")
    _seed_financials(factory)

    response = client.get("/api/admin/financials/overview", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["stock_financials"]["records"] == 2
    assert body["stock_financials"]["stocks"] == 1
    assert body["stock_financials"]["latest_period"] == "2025-12-31"
    assert body["stock_valuations"]["records"] == 1
    assert body["stock_valuations"]["latest_date"] == "2025-12-31"
    assert body["stock_financial_metrics"]["records"] == 4
    assert body["stock_financial_metrics"]["stocks"] == 1
    assert body["stock_financial_metrics"]["first_year"] == 2025
    assert body["stock_financial_metrics"]["last_year"] == 2025
    definitions = body["financial_metric_definitions"]
    assert definitions["records"] == 4 and definitions["active"] == 4
    assert [item["code"] for item in definitions["items"]] == ["EPS", "PE", "PB", "ROE"]
    assert body["stocks"]["total"] == 2
    assert body["stocks"]["with_financials"] == 1
    assert body["stocks"]["without_financials"] == 1
    assert body["stocks"]["without_metrics"] == 1
    assert body["latest_update"] is not None
    assert _audit_count(factory) == 0


# --------------------------------------------------------------- chi tiết mã
def test_financials_detail_shows_report_indicators_and_metrics(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_fin_detail")
    _seed_financials(factory)

    response = client.get("/api/admin/financials/FPT", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["stock"]["symbol"] == "FPT"
    assert body["periods_total"] == 2
    latest = body["periods"][0]
    assert latest["period_end"] == "2025-12-31"
    assert latest["period_type"] == "year"
    assert latest["revenue"] == 17_800_000_000.0
    assert latest["net_profit"] == 8_900_000_000.0
    assert latest["eps"] == 4_650.0
    assert latest["roe"] == 24.1
    assert latest["roa"] == 12.4
    assert latest["source"] == "CAFEF"
    assert latest["updated_at"] is not None

    assert body["valuations_total"] == 1
    valuation = body["valuations"][0]
    assert valuation["pe"] == 25.8 and valuation["pb"] == 6.4
    assert valuation["market_cap"] == 176_000_000_000.0

    # Chỉ tiêu theo kỳ + tên/đơn vị từ financial_metric_definitions.
    assert body["metric_periods_total"] == 2
    first_period = body["metric_periods"][0]
    assert first_period["fiscal_year"] == 2025
    assert first_period["fiscal_quarter"] == 4
    assert [item["code"] for item in first_period["values"]] == ["PE", "PB"]
    eps_definition = next(item for item in body["metric_definitions"] if item["code"] == "EPS")
    assert eps_definition["unit"] == "đồng"
    annual_period = next(
        period for period in body["metric_periods"] if period["fiscal_quarter"] == 0
    )
    assert [item["code"] for item in annual_period["values"]] == ["EPS", "ROE"]
    assert annual_period["values"][0]["name"].startswith("Thu nhập")

    # Lọc theo năm + loại kỳ.
    only_2024 = client.get("/api/admin/financials/FPT?year=2024", headers=headers).json()
    assert [item["period_end"] for item in only_2024["periods"]] == ["2024-12-31"]
    assert only_2024["metric_periods_total"] == 0
    assert only_2024["valuations_total"] == 0

    quarter_only = client.get(
        "/api/admin/financials/FPT?period_type=quarter", headers=headers
    ).json()
    assert quarter_only["periods_total"] == 0

    unknown = client.get("/api/admin/financials/KHONGCO", headers=headers)
    assert unknown.status_code == 404
    bad_year = client.get("/api/admin/financials/FPT?year=1800", headers=headers)
    assert bad_year.status_code == 422

    # Chỉ đọc: không ghi audit, dữ liệu giữ nguyên.
    assert _audit_count(factory) == 0
    db = factory()
    try:
        assert int(db.scalar(select(func.count(StockFinancial.id))) or 0) == 2
        assert int(db.scalar(select(func.count(StockValuation.id))) or 0) == 1
    finally:
        db.close()


def test_financials_checks_flag_missing_and_abnormal_data(api_client):
    client, factory = api_client
    headers = _admin_headers(factory, "adm_fin_checks")
    stock_id = _insert_stock(factory, "HPG")
    _insert_definition(factory, "EPS", "Thu nhập trên mỗi cổ phần (EPS)", 1, "đồng")
    _insert_financial(
        factory,
        stock_id,
        date(2025, 12, 31),
        eps=None,
        revenue=-100.0,
        net_profit=None,
        roe=None,
    )
    _insert_valuation(
        factory, stock_id, date(2025, 12, 31), pe=None, pb=None, market_cap=None
    )
    # Thiếu data_time + mã chỉ tiêu không có định nghĩa + trùng nhóm + thiếu năm 2022
    _insert_metric(factory, "HPG", 2021, 0, "EPS", 1_500.0)
    _insert_metric(factory, "HPG", 2021, 0, "EPS", 1_500.0)
    _insert_metric(factory, "HPG", 2023, 0, "KHONG_DINH_NGHIA", 1.0)

    body = client.get("/api/admin/financials/HPG", headers=headers).json()
    checks = body["checks"]
    assert checks["financials_missing_eps"] == 1
    assert checks["financials_missing_net_profit"] == 1
    assert checks["financials_missing_roe_roa"] == 1
    assert checks["financials_negative_revenue"] == 1
    assert checks["valuations_missing_pe"] == 1
    assert checks["valuations_missing_pb"] == 1
    assert checks["valuations_missing_market_cap"] == 1
    assert checks["metrics_unknown_codes"] == 1
    assert checks["metrics_missing_data_time"] == 3
    assert checks["metrics_duplicate_groups"] == 1
    assert checks["metrics_missing_years"] == [2022]
    issue_codes = {issue["code"] for issue in checks["issues"]}
    assert "financials_negative_revenue" in issue_codes
    assert "metrics_duplicate_groups" in issue_codes
    negative_issue = next(
        issue for issue in checks["issues"] if issue["code"] == "financials_negative_revenue"
    )
    assert negative_issue["level"] == "danger"

    # Dữ liệu KHÔNG bị tự động sửa (chỉ báo cáo) và không ghi audit.
    assert _audit_count(factory) == 0
    db = factory()
    try:
        period = db.scalar(select(StockFinancial).where(StockFinancial.stock_id == stock_id))
        assert period is not None
        assert period.eps is None
        assert period.revenue == -100.0
        metric_rows = int(
            db.execute(text("SELECT COUNT(*) FROM stock_financial_metrics WHERE symbol = 'HPG'")).scalar()
            or 0
        )
        assert metric_rows == 3
    finally:
        db.close()
