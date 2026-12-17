"""Test endpoint lịch sử chỉ số thị trường (Phase 04 / Task 05).

Không gọi mạng: phần fetch được monkeypatch, phần làm sạch dữ liệu test trực tiếp.
"""

from datetime import date

import pytest

from app.api.v1.endpoints import market
from app.core.cache_middleware import _match_rule


def _row(
    trade_date: str,
    open_price: float | None = None,
    high: float | None = None,
    low: float | None = None,
    close: float = 1672.03,
    volume: float = 393504200,
    total_value: float = 7026811990000,
) -> dict:
    resolved_open = close if open_price is None else open_price
    resolved_low = min(resolved_open, close) if low is None else low
    resolved_high = (
        max(resolved_open, close, resolved_low) if high is None else high
    )
    return {
        "TradeDate": trade_date,
        "OpenPrice": resolved_open,
        "HighPrice": resolved_high,
        "LowPrice": resolved_low,
        "ClosePrice": close,
        "Volume": volume,
        "TotalValue": total_value,
    }


def test_supported_symbols_are_only_real_sources():
    assert market.supported_index_symbols() == ["VN30", "VNINDEX"]
    assert market.INDEX_RANGE_DAYS == {"1W": 7, "1M": 31, "3M": 92, "1Y": 366}


def test_clean_index_history_drops_invalid_rows():
    rows = [
        _row("2026-12-10T00:00:00"),
        # Dòng rác thực tế của CafeF (ngày 1932 nhưng giá của 2026).
        _row("1932-12-01T00:00:00", close=1772.15),
        _row("khong-phai-ngay"),
        _row("2026-12-09T00:00:00", open_price=0, close=0),
        _row("2026-12-08T00:00:00", high=1600, low=1700),
    ]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert len(points) == 1
    assert points[0]["trade_date"] == "2026-12-10"
    assert points[0]["close"] == pytest.approx(1672.03)
    assert set(points[0]) == {
        "trade_date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "total_value",
    }


def test_clean_index_history_sorts_ascending():
    rows = [
        _row("2026-12-10T00:00:00", close=1672.03),
        _row("2026-12-08T00:00:00", close=1650.10),
        _row("2026-12-09T00:00:00", close=1660.00),
    ]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert [point["trade_date"] for point in points] == [
        "2026-12-08",
        "2026-12-09",
        "2026-12-10",
    ]


def test_clean_index_history_respects_range_window():
    rows = [
        _row("2026-10-01T00:00:00", close=1600.00),
        _row("2026-12-10T00:00:00", close=1672.03),
    ]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert [point["trade_date"] for point in points] == ["2026-12-10"]


def test_clean_index_history_rejects_non_finite_and_invalid_ohlc():
    rows = [
        _row("2026-12-10T00:00:00", close=float("nan")),
        _row("2026-12-09T00:00:00", open_price=float("inf")),
        # high thấp hơn open ⇒ OHLC không hợp lệ
        _row("2026-12-08T00:00:00", open_price=1700, high=1650, low=1600, close=1660),
        # volume âm ⇒ loại
        _row("2026-12-07T00:00:00", volume=-1),
        # hợp lệ
        _row("2026-12-06T00:00:00", close=1650.0),
    ]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert [point["trade_date"] for point in points] == ["2026-12-06"]


def test_clean_index_history_deduplicates_dates_keeping_latest_row():
    rows = [
        _row("2026-12-10T00:00:00", close=1600.0),
        _row("2026-12-10T00:00:00", close=1672.03),
    ]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert len(points) == 1
    assert points[0]["close"] == pytest.approx(1672.03)


def test_clean_index_history_rejects_future_dates():
    rows = [_row("2027-01-05T00:00:00", close=1700.0)]

    points = market.clean_index_history(rows, days=31, today=date(2026, 12, 13))

    assert points == []


def test_index_history_upstream_error_does_not_leak_exception(api_client, monkeypatch):
    client, _ = api_client

    def boom(url, **kwargs):
        raise market.requests.RequestException("SECRET internal detail 12345")

    monkeypatch.setattr(market.requests, "get", boom)

    response = client.get("/api/market/index-history?symbol=VNINDEX&range=1M")

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "SECRET" not in detail
    assert "12345" not in detail
    assert "thử lại" in detail.lower()


def test_cache_rule_uses_price_history_ttl():
    rule = _match_rule("/api/market/index-history")

    assert rule is not None
    assert rule.ttl_setting == "CACHE_TTL_PRICE_HISTORY"


def test_index_history_rejects_unsupported_symbol(api_client):
    client, _ = api_client

    response = client.get("/api/market/index-history?symbol=HNX")

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "VNINDEX" in detail and "VN30" in detail


def test_index_history_rejects_invalid_range(api_client):
    client, _ = api_client

    response = client.get("/api/market/index-history?symbol=VNINDEX&range=5Y")

    assert response.status_code == 400
    assert "1W" in response.json()["detail"]


def test_index_history_maps_units_and_source_symbol(api_client, monkeypatch):
    client, _ = api_client
    captured: dict[str, str] = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return [
                _row("2026-12-10T00:00:00", close=1672.03),
                _row("2026-12-09T00:00:00", close=1660.00),
            ]

    def fake_get(url, **kwargs):
        captured["url"] = url
        return FakeResponse()

    monkeypatch.setattr(market.requests, "get", fake_get)

    response = client.get("/api/market/index-history?symbol=vn30&range=1M")

    assert response.status_code == 200
    body = response.json()

    assert body["symbol"] == "VN30"
    assert body["unit"] == "index_point"
    assert body["source"] == "cafef"
    assert body["total"] == 2
    assert body["source_updated_at"] == "2026-12-10"
    assert [row["trade_date"] for row in body["data"]] == [
        "2026-12-09",
        "2026-12-10",
    ]
    # Chỉ số VN30 đọc đúng file nguồn VN30INDEX.
    assert "VN30INDEX_PriceHistory.json" in captured["url"]
