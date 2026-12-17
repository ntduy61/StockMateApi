"""Unit test lịch giao dịch cấu hình được (Phase 02E / Task 12)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.core.market_calendar import (
    MarketCalendar,
    parse_closed_weekdays,
    parse_holidays,
)

TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _dt(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def test_parse_holidays_ignores_invalid_values():
    holidays = parse_holidays("2026-01-01, 2026-04-30,khong-hop-le,,2026-09-02")
    assert holidays == {
        date(2026, 1, 1),
        date(2026, 4, 30),
        date(2026, 9, 2),
    }


def test_parse_closed_weekdays():
    assert parse_closed_weekdays("5,6") == frozenset({5, 6})
    assert parse_closed_weekdays("5,6,9,-1,x") == frozenset({5, 6})


def test_weekend_closed_weekday_open():
    calendar = MarketCalendar(
        holidays=frozenset(),
        closed_weekdays=frozenset({5, 6}),
    )
    # 2026-12-12 là Thứ 7
    assert calendar.is_market_open(_dt(2026, 12, 12, 10, 0)) is False
    # 2026-12-14 là Thứ 2
    assert calendar.is_market_open(_dt(2026, 12, 14, 10, 0)) is True


def test_holiday_closed_even_if_weekday():
    calendar = MarketCalendar(
        holidays=frozenset({date(2026, 12, 14)}),
        closed_weekdays=frozenset({5, 6}),
    )
    assert calendar.is_market_open(_dt(2026, 12, 14, 10, 0)) is False


def test_session_times():
    calendar = MarketCalendar(closed_weekdays=frozenset({5, 6}))
    assert calendar.is_market_open(_dt(2026, 12, 14, 8, 59)) is False
    assert calendar.is_market_open(_dt(2026, 12, 14, 9, 0)) is True
    assert calendar.is_market_open(_dt(2026, 12, 14, 11, 30)) is True
    assert calendar.is_market_open(_dt(2026, 12, 14, 12, 0)) is False
    assert calendar.is_market_open(_dt(2026, 12, 14, 13, 0)) is True
    assert calendar.is_market_open(_dt(2026, 12, 14, 15, 0)) is True
    assert calendar.is_market_open(_dt(2026, 12, 14, 15, 1)) is False
