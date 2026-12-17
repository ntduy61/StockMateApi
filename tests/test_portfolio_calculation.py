"""Kiểm thử nghiệp vụ danh mục đầu tư (Phase 02C — Task 10).

Không đổi công thức: giá vốn bình quân (average cost), phí/thuế tính đúng chiều.
Các ca kiểm thử có kết quả tính **độc lập** (tính tay trong docstring).

Chạy trên SQLite in-memory + gọi trực tiếp ``calculate_portfolio``.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1.endpoints.portfolio import calculate_portfolio


def _seed_portfolio(db, user_id: int = 1, name: str = "P1") -> int:
    db.execute(
        text(
            "INSERT INTO investment_portfolios (user_id, name, description) "
            "VALUES (:u, :n, 'test')"
        ),
        {"u": user_id, "n": name},
    )
    db.commit()
    return int(
        db.execute(
            text("SELECT id FROM investment_portfolios WHERE user_id = :u"),
            {"u": user_id},
        ).scalar()
    )


def _add_tx(
    db,
    portfolio_id: int,
    tx_type: str,
    quantity: float,
    price: float,
    fee: float = 0,
    tax: float = 0,
    symbol: str = "AAA",
    day: str = "2026-01-02 09:00:00",
) -> None:
    db.execute(
        text(
            "INSERT INTO investment_transactions (portfolio_id, symbol, "
            "transaction_type, quantity, price, fee, tax, transaction_date) "
            "VALUES (:p, :s, :t, :q, :pr, :f, :tax, :d)"
        ),
        {
            "p": portfolio_id,
            "s": symbol,
            "t": tx_type,
            "q": quantity,
            "pr": price,
            "f": fee,
            "tax": tax,
            "d": day,
        },
    )
    db.commit()


def _add_stock(db, symbol: str, current_price: float | None) -> None:
    db.execute(
        text(
            "INSERT INTO stocks (symbol, name, exchange, current_price) "
            "VALUES (:s, :n, 'HOSE', :p)"
        ),
        {"s": symbol, "n": f"{symbol} Corp", "p": current_price},
    )
    db.commit()


@pytest.fixture()
def db(api_client):
    _client, factory = api_client
    session = factory()
    try:
        yield session
    finally:
        session.close()


def test_multiple_buys_use_average_cost_including_fees(db):
    """Mua 100@10 phí 1.5; mua 100@12 phí 1.8.

    cost = 1000 + 1200 + 1.5 + 1.8 = 2203.3 → average = 11.0165/CP (200 CP).
    """
    _add_stock(db, "AAA", 13.0)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 100, 10.0, fee=1.5)
    _add_tx(db, portfolio_id, "BUY", 100, 12.0, fee=1.8)

    result = calculate_portfolio(db, portfolio_id)
    holding = result["holdings"][0]

    assert holding["quantity"] == pytest.approx(200.0)
    assert holding["cost_value"] == pytest.approx(2203.3)
    assert holding["average_cost"] == pytest.approx(11.0165)
    assert holding["market_value"] == pytest.approx(2600.0)
    assert holding["unrealized_profit"] == pytest.approx(396.7)
    assert result["summary"]["total_realized_profit"] == pytest.approx(0.0)


def test_partial_sell_realizes_profit_and_reduces_cost(db):
    """Mua 100@10 phí 0; bán 40@12 phí 0.5, thuế 0.6.

    sold_cost = 10 * 40 = 400; proceeds = 480 - 1.1 = 478.9
    realized = 78.9; còn 60 CP, cost_value 600, avg 10.
    """
    _add_stock(db, "AAA", 11.0)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 100, 10.0)
    _add_tx(
        db, portfolio_id, "SELL", 40, 12.0, fee=0.5, tax=0.6,
        day="2026-02-02 09:00:00",
    )

    result = calculate_portfolio(db, portfolio_id)
    holding = result["holdings"][0]

    assert holding["quantity"] == pytest.approx(60.0)
    assert holding["cost_value"] == pytest.approx(600.0)
    assert holding["average_cost"] == pytest.approx(10.0)
    assert holding["realized_profit"] == pytest.approx(78.9)


def test_sell_all_then_buy_again_resets_average(db):
    _add_stock(db, "AAA", 21.0)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 100, 10.0)
    _add_tx(db, portfolio_id, "SELL", 100, 12.0, day="2026-02-02 09:00:00")
    _add_tx(db, portfolio_id, "BUY", 50, 20.0, day="2026-03-02 09:00:00")

    result = calculate_portfolio(db, portfolio_id)
    holding = result["holdings"][0]

    assert holding["quantity"] == pytest.approx(50.0)
    assert holding["average_cost"] == pytest.approx(20.0)
    assert holding["cost_value"] == pytest.approx(1000.0)
    assert holding["realized_profit"] == pytest.approx(200.0)


def test_sell_everything_leaves_no_holding(db):
    _add_stock(db, "AAA", 12.0)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 100, 10.0)
    _add_tx(db, portfolio_id, "SELL", 100, 12.0, day="2026-02-02 09:00:00")

    result = calculate_portfolio(db, portfolio_id)
    assert result["holdings"] == []
    assert result["summary"]["total_symbols"] == 0
    assert result["summary"]["total_cost"] == pytest.approx(0.0)


def test_oversell_raises_400(db):
    _add_stock(db, "AAA", 10.0)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 10, 10.0)
    _add_tx(db, portfolio_id, "SELL", 11, 10.0, day="2026-02-02 09:00:00")

    with pytest.raises(HTTPException) as excinfo:
        calculate_portfolio(db, portfolio_id)
    assert excinfo.value.status_code == 400
    assert "vượt quá số lượng" in excinfo.value.detail


def test_missing_market_price_returns_null_totals(db):
    """Mã chưa có ``current_price`` ⇒ total_market_value/unrealized = None (không NaN)."""
    _add_stock(db, "AAA", None)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 100, 10.0)

    result = calculate_portfolio(db, portfolio_id)
    holding = result["holdings"][0]
    assert holding["current_price"] is None
    assert holding["market_value"] is None
    assert holding["unrealized_profit"] is None
    assert result["summary"]["total_market_value"] is None
    assert result["summary"]["total_unrealized_profit"] is None


def test_decimal_precision_is_preserved(db):
    """Số lẻ 4 chữ số thập phân (khớp DECIMAL(18,4)) không bị sai số float."""
    _add_stock(db, "AAA", 10.1234)
    portfolio_id = _seed_portfolio(db)
    _add_tx(db, portfolio_id, "BUY", 3, 10.1234)

    result = calculate_portfolio(db, portfolio_id)
    holding = result["holdings"][0]
    assert holding["cost_value"] == pytest.approx(30.3702, abs=1e-4)
    assert holding["average_cost"] == pytest.approx(10.1234, abs=1e-4)


def test_transaction_order_is_by_date_then_id(db):
    """Giao dịch sắp theo ngày (không theo thứ tự chèn) ⇒ giá vốn đúng."""
    _add_stock(db, "AAA", 15.0)
    portfolio_id = _seed_portfolio(db)
    # Chèn SELL trước BUY nhưng ngày SELL sau ⇒ phải xử lý BUY trước.
    _add_tx(db, portfolio_id, "SELL", 10, 14.0, day="2026-03-01 09:00:00")
    _add_tx(db, portfolio_id, "BUY", 10, 10.0, day="2026-01-05 09:00:00")

    result = calculate_portfolio(db, portfolio_id)
    assert result["holdings"] == []
    assert result["summary"]["total_realized_profit"] == pytest.approx(40.0)

