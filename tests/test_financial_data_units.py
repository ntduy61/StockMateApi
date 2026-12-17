"""Kiểm thử tính nhất quán dữ liệu tài chính (Phase 02C — Task 09).

Không thay đổi công thức định giá. Kiểm tra:
- Decimal được serialize thành **number** (không phải string).
- ``null`` giữ nguyên ``null`` (không biến thành 0).
- EPS âm, PE thiếu, tỷ lệ phần trăm giữ đúng dấu/độ lớn.
- Không có ``NaN``/``Infinity`` trong JSON.
- Đơn vị: xem ``FINANCIAL_DATA_DICTIONARY.md`` (giá trong ``stocks`` là VNĐ,
  ``stock_prices.close_price`` là nghìn VNĐ) — test "khoá" hành vi hiện tại để
  tránh thay đổi đơn vị ngoài ý muốn.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import text


@pytest.fixture()
def finance_client(api_client):
    client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stocks (id, symbol, name, exchange, "
                "reference_price, current_price, change_percent) "
                "VALUES (1, 'AAA', 'Alpha', 'HOSE', 25000.00, 25500.00, 2.0000)"
            )
        )
        db.execute(
            text(
                "INSERT INTO stock_financials (stock_id, period_end, period_type, "
                "revenue, operating_profit, net_profit, equity, total_assets, "
                "total_debt, eps, roe, roa, roic, source) VALUES "
                "(1, '2025-12-31', 'YEAR', 1500000000000.00, 200000000000.00, "
                "150000000000.00, 900000000000.00, 2000000000000.00, "
                "400000000000.00, -1234.5678, 12.5000, 7.2500, NULL, 'CAFEF')"
            )
        )
        db.execute(
            text(
                "INSERT INTO stock_valuations (stock_id, valuation_date, period_type, "
                "market_cap, pe, pb, ps, source) VALUES "
                "(1, '2026-03-31', 'quarter', 25500000000000.00, NULL, 2.8300, "
                "1.7000, 'CAFEF')"
            )
        )
        db.execute(
            text(
                "INSERT INTO stock_prices (stock_id, trading_date, close_price, "
                "adjusted_close, volume) VALUES (1, '2026-03-31', 25.5000, 25.5000, "
                "1200000)"
            )
        )
        db.commit()
    finally:
        db.close()
    return client


def test_financials_serialize_decimal_as_number_and_keep_negative_eps(finance_client):
    response = finance_client.get("/api/stocks/AAA/financials")
    assert response.status_code == 200
    item = response.json()["items"][0]

    assert isinstance(item["eps"], (int, float))
    assert item["eps"] == pytest.approx(-1234.5678)
    assert isinstance(item["revenue"], (int, float))
    assert item["revenue"] == pytest.approx(1500000000000.0)
    # Tỷ lệ phần trăm giữ nguyên giá trị lưu trong DB (12.5 = 12.5%).
    assert item["roe"] == pytest.approx(12.5)
    assert item["roa"] == pytest.approx(7.25)
    assert item["roic"] is None


def test_valuation_missing_pe_is_null_not_zero(finance_client):
    response = finance_client.get("/api/stocks/AAA/valuation/latest")
    assert response.status_code == 200
    body = response.json()
    assert body["pe"] is None
    assert body["pb"] == pytest.approx(2.83)
    assert body["market_cap"] == pytest.approx(25500000000000.0)


def test_valuation_absent_returns_404(finance_client):
    response = finance_client.get("/api/stocks/BBB/valuation/latest")
    assert response.status_code == 404


def test_responses_never_contain_nan_or_infinity(finance_client):
    for path in (
        "/api/stocks",
        "/api/stocks/AAA",
        "/api/stocks/AAA/financials",
        "/api/stocks/AAA/valuation",
        "/api/stocks/AAA/price/latest",
    ):
        response = finance_client.get(path)
        assert response.status_code == 200, path
        text_body = response.text
        assert "NaN" not in text_body, path
        assert "Infinity" not in text_body, path
        json.loads(text_body, parse_constant=_reject_constant)


def _reject_constant(value: str):
    raise AssertionError(f"JSON chứa giá trị không hợp lệ: {value}")


def test_price_units_are_documented_and_stable(finance_client):
    """Khoá hành vi đơn vị hiện tại (xem FINANCIAL_DATA_DICTIONARY.md).

    - ``stocks.current_price`` = VNĐ (25.500,00).
    - ``stock_prices.close_price`` = nghìn VNĐ (25,5) — lấy trực tiếp từ nguồn.
    """
    stock = finance_client.get("/api/stocks/AAA").json()
    assert stock["current_price"] == pytest.approx(25500.0)

    history = finance_client.get("/api/stocks/AAA/prices").json()
    assert history["total"] == 1
    assert history["items"][0]["close_price"] == pytest.approx(25.5)
