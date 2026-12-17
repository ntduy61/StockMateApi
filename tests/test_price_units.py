"""Kiểm thử đơn vị giá & field bổ sung `*_vnd` (Phase 02D / Task 07)."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text

from app.utils.price_units import (
    PriceUnit,
    add_vnd_fields,
    convert_price,
    thousand_vnd_to_vnd,
    vnd_to_thousand_vnd,
)


def test_thousand_vnd_to_vnd():
    assert thousand_vnd_to_vnd(10.5) == Decimal("10500.0")
    assert thousand_vnd_to_vnd("10.5") == Decimal("10500.0")
    assert thousand_vnd_to_vnd(0) == Decimal("0")


def test_vnd_to_thousand_vnd():
    assert vnd_to_thousand_vnd(10500) == Decimal("10.5")
    assert vnd_to_thousand_vnd("10500") == Decimal("10.5")


def test_convert_same_unit_does_not_multiply_again():
    assert convert_price(
        10500, from_unit=PriceUnit.VND, to_unit=PriceUnit.VND
    ) == Decimal("10500")
    assert convert_price(
        10.5,
        from_unit=PriceUnit.THOUSAND_VND,
        to_unit=PriceUnit.THOUSAND_VND,
    ) == Decimal("10.5")


def test_invalid_values_return_none_not_guess():
    for value in (None, "", "abc", float("nan"), float("inf"), True):
        assert thousand_vnd_to_vnd(value) is None


def test_add_vnd_fields_keeps_original_and_adds_vnd():
    row = {"close_price": 10.5, "open_price": 10.0, "volume": 1000}
    result = add_vnd_fields(row, ("close_price", "open_price"))
    assert result["close_price"] == 10.5  # field gốc không đổi
    assert result["close_price_vnd"] == 10500.0
    assert result["open_price_vnd"] == 10000.0
    assert "volume_vnd" not in result
    assert "close_price_vnd" not in row  # không sửa dict gốc


def test_add_vnd_fields_from_vnd_source_no_double_multiply():
    row = {"close_price": 10500}
    result = add_vnd_fields(
        row, ("close_price",), source_unit=PriceUnit.VND
    )
    assert result["close_price_vnd"] == 10500.0


def _seed_price(factory):
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stocks (symbol, name, exchange, current_price) "
                "VALUES ('AAA', 'Công ty AAA', 'HOSE', 10500)"
            )
        )
        stock_id = int(
            db.execute(text("SELECT id FROM stocks WHERE symbol='AAA'")).scalar()
        )
        db.execute(
            text(
                "INSERT INTO stock_prices "
                "(stock_id, trading_date, open_price, high_price, low_price, "
                "close_price, volume) "
                "VALUES (:s, '2026-12-10', 10.0, 11.0, 9.5, 10.5, 1000)"
            ),
            {"s": stock_id},
        )
        db.commit()
    finally:
        db.close()


def test_prices_api_legacy_field_unchanged_and_vnd_added(api_client):
    client, factory = api_client
    _seed_price(factory)

    response = client.get("/api/stocks/AAA/prices")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["price_unit"] == "thousand_vnd"
    item = body["items"][0]
    assert item["close_price"] == 10.5  # mobile hiện tại vẫn dùng field này
    assert item["close_price_vnd"] == 10500.0
    assert item["open_price_vnd"] == 10000.0

    latest = client.get("/api/stocks/AAA/price/latest")
    assert latest.status_code == 200, latest.text
    latest_body = latest.json()
    assert latest_body["close_price"] == 10.5
    assert latest_body["close_price_vnd"] == 10500.0
    assert latest_body["price_unit"] == "thousand_vnd"


def test_stock_current_price_is_vnd_contract(api_client):
    """`stocks.current_price` là VNĐ — API không nhân 1000 thêm lần nữa."""
    client, factory = api_client
    _seed_price(factory)
    response = client.get("/api/stocks/AAA")
    assert response.status_code == 200
    assert response.json()["current_price"] == 10500
