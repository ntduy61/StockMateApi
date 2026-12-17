"""Chuyển đổi đơn vị giá tập trung (Phase 02D / Task 07).

Bối cảnh (Financial Data Dictionary Phase 02C):
- ``stocks.current_price`` / ``reference_price``: **VNĐ**.
- ``stock_prices.close_price`` (và OHLC): **nghìn VNĐ**.
- ``investment_transactions.price``: **VNĐ** (người dùng nhập).
- CafeF trả giá realtime/lịch sử theo **nghìn VNĐ**.

Nguyên tắc:
- **Không đoán đơn vị dựa trên độ lớn giá trị** (10.5 có thể là 10.500đ hoặc
  10,5 nghìn tuỳ nguồn). Mọi hàm bắt buộc truyền đơn vị nguồn tường minh.
- Không thay đổi field API cũ; chỉ tạo field bổ sung ``*_vnd`` rõ ràng.
- Xử lý ``None``/``NaN``/``Infinity`` an toàn, không ném lỗi vào response.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from enum import Enum


class PriceUnit(str, Enum):
    VND = "vnd"
    THOUSAND_VND = "thousand_vnd"


#: 1 nghìn VNĐ = 1.000 VNĐ.
THOUSAND = Decimal("1000")

#: Field OHLC/giá thường gặp trong dữ liệu lịch sử.
OHLC_FIELDS = (
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "adjusted_close",
    "basic_price",
    "average_price",
    "adjust_price",
    "average_adjust_price",
    "ceiling",
    "floor",
)


def to_decimal(value) -> Decimal | None:
    """Decimal hữu hạn hoặc ``None`` (không nhận bool/NaN/Infinity)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError):
        return None
    return number if number.is_finite() else None


def convert_price(value, *, from_unit: PriceUnit, to_unit: PriceUnit) -> Decimal | None:
    """Chuyển đổi giữa VNĐ và nghìn VNĐ. Cùng đơn vị ⇒ trả nguyên giá trị."""
    number = to_decimal(value)
    if number is None:
        return None
    if from_unit == to_unit:
        return number
    if from_unit == PriceUnit.THOUSAND_VND and to_unit == PriceUnit.VND:
        return number * THOUSAND
    if from_unit == PriceUnit.VND and to_unit == PriceUnit.THOUSAND_VND:
        return number / THOUSAND
    raise ValueError(f"Không hỗ trợ chuyển {from_unit} → {to_unit}")


def thousand_vnd_to_vnd(value) -> Decimal | None:
    """10.5 (nghìn VNĐ) → 10500 (VNĐ)."""
    return convert_price(
        value, from_unit=PriceUnit.THOUSAND_VND, to_unit=PriceUnit.VND
    )


def vnd_to_thousand_vnd(value) -> Decimal | None:
    """10500 (VNĐ) → 10.5 (nghìn VNĐ)."""
    return convert_price(
        value, from_unit=PriceUnit.VND, to_unit=PriceUnit.THOUSAND_VND
    )


def ensure_vnd(value) -> Decimal | None:
    """Alias rõ nghĩa cho dữ liệu nguồn nghìn VNĐ cần chuẩn hoá về VNĐ."""
    return thousand_vnd_to_vnd(value)


def add_vnd_fields(
    row: dict,
    fields=OHLC_FIELDS,
    *,
    source_unit: PriceUnit = PriceUnit.THOUSAND_VND,
    suffix: str = "_vnd",
) -> dict:
    """Trả bản copy có thêm field ``*_vnd``; giữ nguyên field gốc.

    Không sửa ``row`` gốc để tránh vô tình đổi dữ liệu đang được mobile dùng.
    """
    result = dict(row)
    for field in fields:
        if field not in row:
            continue
        converted = convert_price(
            row.get(field), from_unit=source_unit, to_unit=PriceUnit.VND
        )
        result[f"{field}{suffix}"] = (
            float(converted) if converted is not None else None
        )
    return result


__all__ = [
    "OHLC_FIELDS",
    "PriceUnit",
    "add_vnd_fields",
    "convert_price",
    "ensure_vnd",
    "thousand_vnd_to_vnd",
    "to_decimal",
    "vnd_to_thousand_vnd",
]
