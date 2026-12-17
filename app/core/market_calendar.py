"""Lịch giao dịch cấu hình được (Phase 02E / Task 12).

Trước đây cron cảnh báo giả định "Thứ 2–Thứ 6 luôn là ngày giao dịch". Điều này
sai vào các ngày lễ (Tết, 30/4–1/5, 2/9, Giáng sinh tuỳ sàn…) ⇒ có thể gửi cảnh
báo dựa trên giá phiên trước hoặc bỏ lỡ phiên đặc biệt.

Module này **không tự suy đoán lịch lễ của từng năm** (không thể đúng vĩnh viễn).
Chủ dự án cấu hình:

- ``MARKET_HOLIDAYS``: CSV ``YYYY-MM-DD`` (ngày nghỉ toàn bộ).
- ``MARKET_CLOSED_WEEKDAYS``: CSV thứ đóng cửa (0=Thứ 2 … 6=Chủ nhật).

Giờ phiên mặc định: 09:00–11:30 và 13:00–15:00 (Asia/Ho_Chi_Minh), có thể truyền
``sessions`` khi cần.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from app.core.config import get_settings

DEFAULT_TIMEZONE = "Asia/Ho_Chi_Minh"
DEFAULT_SESSIONS: tuple[tuple[time, time], ...] = (
    (time(9, 0), time(11, 30)),
    (time(13, 0), time(15, 0)),
)


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def parse_holidays(raw: str | None) -> frozenset[date]:
    """Đọc danh sách ngày lễ; bỏ qua giá trị không hợp lệ (không crash cron)."""
    holidays: set[date] = set()
    for item in _split_csv(raw):
        try:
            holidays.add(date.fromisoformat(item))
        except ValueError:
            continue
    return frozenset(holidays)


def parse_closed_weekdays(raw: str | None) -> frozenset[int]:
    values: set[int] = set()
    for item in _split_csv(raw):
        try:
            number = int(item)
        except ValueError:
            continue
        if 0 <= number <= 6:
            values.add(number)
    return frozenset(values)


@dataclass(frozen=True)
class MarketCalendar:
    timezone_name: str = DEFAULT_TIMEZONE
    holidays: frozenset[date] = frozenset()
    closed_weekdays: frozenset[int] = frozenset({5, 6})
    sessions: tuple[tuple[time, time], ...] = DEFAULT_SESSIONS

    @classmethod
    def from_settings(cls) -> "MarketCalendar":
        settings = get_settings()
        return cls(
            holidays=parse_holidays(settings.MARKET_HOLIDAYS),
            closed_weekdays=parse_closed_weekdays(settings.MARKET_CLOSED_WEEKDAYS),
        )

    def is_trading_day(self, value: date) -> bool:
        if value.weekday() in self.closed_weekdays:
            return False
        return value not in self.holidays

    def is_market_open(self, now: datetime | None = None) -> bool:
        tz = ZoneInfo(self.timezone_name)
        current = now.astimezone(tz) if now is not None else datetime.now(tz)
        if not self.is_trading_day(current.date()):
            return False
        current_time = current.time()
        return any(start <= current_time <= end for start, end in self.sessions)


def is_market_open(now: datetime | None = None) -> bool:
    """Tiện ích dùng cấu hình hiện hành (cron gọi hàm này)."""
    return MarketCalendar.from_settings().is_market_open(now)


__all__ = [
    "DEFAULT_SESSIONS",
    "DEFAULT_TIMEZONE",
    "MarketCalendar",
    "is_market_open",
    "parse_closed_weekdays",
    "parse_holidays",
]
