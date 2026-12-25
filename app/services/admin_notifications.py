"""Giám sát thông báo & push notification (ADMIN04 / TASK 04) — **CHỈ ĐỌC**.

Phạm vi:

- Thống kê + danh sách + chi tiết ``notifications`` (loại thông báo, thời điểm
  tạo, trạng thái gửi ``push_status``, số lần thử, ``push_receipt_status``).
- Thống kê ``news_push_logs`` (log gửi tin theo người dùng/tin) và ``push_devices``
  ở mức **đếm**.
- **Không bao giờ** trả ``push_devices.expo_push_token``, ``push_ticket_id``, mật
  khẩu hay bất kỳ thông tin xác thực nào; chỉ trả cờ ``has_ticket`` (bool).
- **Rà soát chống gửi trùng**: đếm nhóm trùng của khóa chống trùng của bộ thu
  thập (``news_push_logs`` UNIQUE ``user_id, news_id``) và nhóm đã gửi > 1 lần
  cho cùng ``(user_id, alert_id)`` (thông tin, không sửa dữ liệu).
- Schema **không có cột lưu thông điệp lỗi** ⇒ UI hiển thị trạng thái gửi, số
  lần thử và receipt status (không bịa “lỗi” khi không có dữ liệu).
- **Chưa có chức năng gửi thông báo hàng loạt mới** trong phase này.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services.admin_common import (
    AdminActionError,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_datetime
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Cỡ trang tối đa cho danh sách thông báo.
MAX_PAGE_SIZE = 100
#: Giá trị lọc ``push_status`` hợp lệ (``none`` = chưa từng gửi).
PUSH_STATUS_VALUES = ("all", "sent", "failed", "pending", "processing", "none")
#: Giá trị lọc ``push_receipt_status``.
RECEIPT_STATUS_VALUES = ("all", "ok", "error", "pending", "unknown")
#: Cột được phép sắp xếp (whitelist).
SORT_FIELDS = {
    "created_at": "created_at",
    "push_sent_at": "push_sent_at",
    "id": "id",
}
#: Độ dài tối đa của ``message`` trả trong danh sách.
MESSAGE_PREVIEW_LENGTH = 200


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _max_attempts() -> int:
    try:
        return int(get_settings().PUSH_MAX_ATTEMPTS)
    except Exception:  # noqa: BLE001
        return 3


def _preview(message: Any) -> str | None:
    if message is None:
        return None
    value = str(message)
    if len(value) <= MESSAGE_PREVIEW_LENGTH:
        return value
    return value[: MESSAGE_PREVIEW_LENGTH - 1] + "…"


def get_admin_notifications_summary(db: Session) -> dict[str, Any]:
    """Thống kê giám sát thông báo + push (đếm thiết bị, không lộ token)."""
    try:
        row = db.execute(
            text(
                "SELECT "
                "(SELECT COUNT(*) FROM notifications), "
                "(SELECT COUNT(*) FROM notifications WHERE is_read = 0), "
                "(SELECT COALESCE(SUM(push_attempts), 0) FROM notifications), "
                "(SELECT COUNT(*) FROM notifications "
                " WHERE push_status IN ('pending', 'failed') "
                " AND push_next_retry_at IS NOT NULL), "
                "(SELECT COUNT(*) FROM notifications "
                " WHERE push_status = 'processing'), "
                "(SELECT COUNT(*) FROM push_devices), "
                "(SELECT COUNT(*) FROM push_devices WHERE is_active = 1), "
                "(SELECT COUNT(*) FROM push_devices WHERE is_active = 0), "
                "(SELECT COUNT(DISTINCT user_id) FROM push_devices "
                " WHERE is_active = 1), "
                "(SELECT COUNT(*) FROM news_push_logs), "
                "(SELECT COUNT(*) FROM news_push_logs WHERE ticket_id IS NOT NULL), "
                "(SELECT COUNT(DISTINCT user_id) FROM news_push_logs), "
                "(SELECT COUNT(*) FROM ("
                "  SELECT user_id, news_id FROM news_push_logs "
                "  GROUP BY user_id, news_id HAVING COUNT(*) > 1) dup_news_logs), "
                "(SELECT COUNT(*) FROM ("
                "  SELECT user_id, alert_id FROM notifications "
                "  WHERE alert_id IS NOT NULL AND push_status = 'sent' "
                "  GROUP BY user_id, alert_id HAVING COUNT(*) > 1) dup_alerts)"
            )
        ).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê thông báo")
        raise AdminActionError(503, "Không đọc được thống kê thông báo.")

    try:
        type_rows = db.execute(
            text(
                "SELECT COALESCE(notification_type, 'UNKNOWN') AS t, COUNT(*) AS c "
                "FROM notifications GROUP BY COALESCE(notification_type, 'UNKNOWN') "
                "ORDER BY c DESC"
            )
        ).all()
        status_rows = db.execute(
            text(
                "SELECT COALESCE(push_status, 'none') AS st, COUNT(*) AS c "
                "FROM notifications GROUP BY COALESCE(push_status, 'none') "
                "ORDER BY c DESC"
            )
        ).all()
        receipt_rows = db.execute(
            text(
                "SELECT COALESCE(push_receipt_status, 'none') AS st, COUNT(*) AS c "
                "FROM notifications WHERE push_status = 'sent' "
                "GROUP BY COALESCE(push_receipt_status, 'none') ORDER BY c DESC"
            )
        ).all()
        platform_rows = db.execute(
            text(
                "SELECT COALESCE(platform, 'unknown') AS p, COUNT(*) AS c "
                "FROM push_devices WHERE is_active = 1 "
                "GROUP BY COALESCE(platform, 'unknown') ORDER BY c DESC"
            )
        ).all()
        news_status_rows = db.execute(
            text(
                "SELECT COALESCE(status, 'unknown') AS st, COUNT(*) AS c "
                "FROM news_push_logs GROUP BY COALESCE(status, 'unknown') "
                "ORDER BY c DESC"
            )
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được chi tiết thống kê thông báo")
        type_rows = []
        status_rows = []
        receipt_rows = []
        platform_rows = []
        news_status_rows = []

    by_status = {str(item[0]): int(item[1]) for item in status_rows}
    by_receipt = {str(item[0]): int(item[1]) for item in receipt_rows}
    by_news_status = {str(item[0]): int(item[1]) for item in news_status_rows}

    return {
        "total": _to_int(row[0]),
        "unread": _to_int(row[1]),
        "push_attempts_total": _to_int(row[2]),
        "retry_scheduled": _to_int(row[3]),
        "processing": _to_int(row[4]),
        "max_attempts": _max_attempts(),
        "by_type": [
            {"value": str(item[0]), "count": int(item[1])} for item in type_rows
        ],
        "by_push_status": [
            {"value": key, "count": by_status[key]}
            for key in ("sent", "failed", "pending", "processing", "none")
            if key in by_status
        ],
        "receipt_status": {
            "ok": by_receipt.get("ok", 0),
            "error": by_receipt.get("error", 0),
            "pending": by_receipt.get("pending", 0),
            "unknown": by_receipt.get("unknown", 0) + by_receipt.get("none", 0),
        },
        "devices": {
            "total": _to_int(row[5]),
            "active": _to_int(row[6]),
            "inactive": _to_int(row[7]),
            "users_with_active_devices": _to_int(row[8]),
            "by_platform": [
                {"value": str(item[0]), "count": int(item[1])}
                for item in platform_rows
            ],
            "tokens_exposed": False,
        },
        "news_push_logs": {
            "total": _to_int(row[9]),
            "with_ticket": _to_int(row[10]),
            "users": _to_int(row[11]),
            "by_status": [
                {"value": str(item[0]), "count": int(item[1])}
                for item in news_status_rows
            ],
            "sent": by_news_status.get("sent", 0),
            "failed": by_news_status.get("failed", 0),
            "pending": by_news_status.get("pending", 0),
            "processing": by_news_status.get("processing", 0),
        },
        "dedupe": {
            "news_push_log_duplicate_groups": _to_int(row[12]),
            "notifications_multi_sent_alert_groups": _to_int(row[13]),
            "news_push_log_unique_key": "user_id,news_id",
            "note": (
                "news_push_logs có UNIQUE (user_id, news_id) + INSERT IGNORE trước "
                "khi gửi; notifications dùng claim nguyên tử "
                "(push_status/push_attempts) để tránh gửi trùng."
            ),
        },
        "error_message_column_available": False,
        "tokens_exposed": False,
        "read_only": True,
    }


def _notification_filters(
    *,
    search: str | None,
    user_id: int | None,
    notification_type: str | None,
    push_status: str,
    receipt_status: str,
    symbol: str | None,
    date_from: date | None,
    date_to: date | None,
) -> tuple[list[str], dict[str, Any]]:
    conditions: list[str] = []
    params: dict[str, Any] = {}

    term = (search or "").strip()
    if term:
        params["search"] = f"%{escape_like(term.lower())}%"
        conditions.append(
            "(LOWER(COALESCE(u.username, '')) LIKE :search "
            "OR LOWER(COALESCE(n.title, '')) LIKE :search "
            "OR LOWER(COALESCE(n.symbol, '')) LIKE :search)"
        )
    if user_id is not None:
        params["user_id"] = int(user_id)
        conditions.append("n.user_id = :user_id")
    type_term = (notification_type or "").strip()
    if type_term and type_term.lower() != "all":
        params["notification_type"] = type_term.upper()
        conditions.append("UPPER(COALESCE(n.notification_type, '')) = :notification_type")
    if push_status and push_status != "all":
        if push_status == "none":
            conditions.append("n.push_status IS NULL")
        elif push_status in PUSH_STATUS_VALUES:
            params["push_status"] = push_status
            conditions.append("n.push_status = :push_status")
    if receipt_status and receipt_status != "all":
        if receipt_status == "unknown":
            conditions.append(
                "(n.push_receipt_status IS NULL OR n.push_receipt_status NOT IN "
                "('ok', 'error', 'pending'))"
            )
        elif receipt_status in RECEIPT_STATUS_VALUES:
            params["receipt_status"] = receipt_status
            conditions.append("n.push_receipt_status = :receipt_status")
    if (symbol or "").strip():
        params["symbol"] = symbol.strip().upper()
        conditions.append("UPPER(COALESCE(n.symbol, '')) = :symbol")
    if date_from is not None:
        params["date_from"] = datetime.combine(date_from, time.min)
        conditions.append("n.created_at >= :date_from")
    if date_to is not None:
        params["date_to_exclusive"] = datetime.combine(date_to + timedelta(days=1), time.min)
        conditions.append("n.created_at < :date_to_exclusive")
    return conditions, params


_NOTIFICATION_SELECT = (
    "SELECT n.id, n.user_id, n.alert_id, n.symbol, n.notification_type, n.title, "
    "n.message, n.current_price, n.target_price, n.is_read, n.push_status, "
    "n.push_sent_at, n.push_attempts, n.push_next_retry_at, "
    "n.push_receipt_status, n.push_ticket_id, n.created_at, u.username "
    "FROM notifications n LEFT JOIN users u ON u.id = n.user_id "
)


def _serialize_notification_item(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]) if row["user_id"] is not None else None,
        "username": row["username"],
        "alert_id": int(row["alert_id"]) if row["alert_id"] is not None else None,
        "symbol": row["symbol"],
        "notification_type": row["notification_type"],
        "title": row["title"],
        "message": _preview(row["message"]),
        "current_price": _to_float(row["current_price"]),
        "target_price": _to_float(row["target_price"]),
        "is_read": bool(row["is_read"]),
        "push_status": row["push_status"],
        "push_sent_at": iso_datetime(row["push_sent_at"]),
        "push_attempts": int(row["push_attempts"] or 0),
        "push_next_retry_at": iso_datetime(row["push_next_retry_at"]),
        "push_receipt_status": row["push_receipt_status"],
        "has_ticket": bool(row["push_ticket_id"]),
        "created_at": iso_datetime(row["created_at"]),
    }


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def list_admin_notifications(
    db: Session,
    *,
    search: str | None = None,
    user_id: int | None = None,
    notification_type: str | None = None,
    push_status: Literal[
        "all", "sent", "failed", "pending", "processing", "none"
    ] = "all",
    receipt_status: Literal["all", "ok", "error", "pending", "unknown"] = "all",
    symbol: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort_by: Literal["created_at", "push_sent_at", "id"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Danh sách thông báo (chỉ đọc): lọc theo người dùng/loại/trạng thái/ngày."""
    if date_from is not None and date_to is not None and date_from > date_to:
        raise AdminActionError(422, "Khoảng ngày không hợp lệ (từ ngày > đến ngày).")

    safe_page, safe_size = clamp_page(page, page_size)
    safe_size = min(safe_size, MAX_PAGE_SIZE)
    conditions, params = _notification_filters(
        search=search,
        user_id=user_id,
        notification_type=notification_type,
        push_status=push_status,
        receipt_status=receipt_status,
        symbol=symbol,
        date_from=date_from,
        date_to=date_to,
    )
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    try:
        total = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM notifications n "
                    f"LEFT JOIN users u ON u.id = n.user_id {where_sql}"
                ),
                params,
            ).scalar()
            or 0
        )
        column = SORT_FIELDS.get(sort_by, "created_at")
        direction = "DESC" if sort_order == "desc" else "ASC"
        rows = (
            db.execute(
                text(
                    _NOTIFICATION_SELECT
                    + f"{where_sql} ORDER BY n.{column} {direction}, n.id DESC "
                    "LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": safe_size, "offset": (safe_page - 1) * safe_size},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được danh sách thông báo")
        raise AdminActionError(503, "Không đọc được danh sách thông báo.")

    return {
        "items": [_serialize_notification_item(row) for row in rows],
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {
            "search": (search or "").strip() or None,
            "user_id": int(user_id) if user_id is not None else None,
            "notification_type": (notification_type or "").strip() or None,
            "push_status": push_status,
            "receipt_status": receipt_status,
            "symbol": (symbol or "").strip().upper() or None,
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
        "available_push_statuses": list(PUSH_STATUS_VALUES),
        "available_receipt_statuses": list(RECEIPT_STATUS_VALUES),
        "tokens_exposed": False,
        "read_only": True,
    }


def get_admin_notification_detail(db: Session, notification_id: int) -> dict[str, Any]:
    """Chi tiết 1 thông báo (không có push token) + thống kê thiết bị của người nhận."""
    try:
        row = (
            db.execute(
                text(_NOTIFICATION_SELECT + "WHERE n.id = :notification_id LIMIT 1"),
                {"notification_id": int(notification_id)},
            )
            .mappings()
            .first()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được chi tiết thông báo")
        raise AdminActionError(503, "Không đọc được chi tiết thông báo.")
    if row is None:
        raise AdminActionError(404, "Không tìm thấy thông báo.")

    user_id = int(row["user_id"]) if row["user_id"] is not None else None
    device_stats: dict[str, Any] = {
        "active": 0,
        "inactive": 0,
        "by_platform": [],
        "tokens_exposed": False,
    }
    if user_id is not None:
        try:
            counts = db.execute(
                text(
                    "SELECT "
                    "SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), "
                    "SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) "
                    "FROM push_devices WHERE user_id = :user_id"
                ),
                {"user_id": user_id},
            ).one()
            platforms = db.execute(
                text(
                    "SELECT COALESCE(platform, 'unknown') AS p, COUNT(*) AS c "
                    "FROM push_devices WHERE user_id = :user_id AND is_active = 1 "
                    "GROUP BY COALESCE(platform, 'unknown') ORDER BY c DESC"
                ),
                {"user_id": user_id},
            ).all()
            device_stats = {
                "active": _to_int(counts[0]),
                "inactive": _to_int(counts[1]),
                "by_platform": [
                    {"value": str(item[0]), "count": int(item[1])}
                    for item in platforms
                ],
                "tokens_exposed": False,
            }
        except SQLAlchemyError:
            db.rollback()

    alert = None
    if row["alert_id"] is not None:
        try:
            alert_row = (
                db.execute(
                    text(
                        "SELECT id, symbol, target_price, direction, is_enabled, "
                        "is_triggered, triggered_at FROM price_alerts WHERE id = :id"
                    ),
                    {"id": int(row["alert_id"])},
                )
                .mappings()
                .first()
            )
        except SQLAlchemyError:
            db.rollback()
            alert_row = None
        if alert_row is not None:
            alert = {
                "id": int(alert_row["id"]),
                "symbol": alert_row["symbol"],
                "target_price": _to_float(alert_row["target_price"]),
                "direction": (
                    str(alert_row["direction"]).upper()
                    if alert_row["direction"]
                    else "DOWN"
                ),
                "is_enabled": bool(alert_row["is_enabled"]),
                "is_triggered": bool(alert_row["is_triggered"]),
                "triggered_at": iso_datetime(alert_row["triggered_at"]),
            }

    detail = _serialize_notification_item(row)
    detail["message"] = row["message"]
    detail.update(
        {
            "user": (
                {
                    "id": user_id,
                    "username": row["username"],
                }
                if user_id is not None
                else None
            ),
            "alert": alert,
            "device_stats": device_stats,
            "error_message_available": False,
            "tokens_exposed": False,
            "read_only": True,
        }
    )
    return detail


__all__ = [
    "MAX_PAGE_SIZE",
    "MESSAGE_PREVIEW_LENGTH",
    "PUSH_STATUS_VALUES",
    "RECEIPT_STATUS_VALUES",
    "SORT_FIELDS",
    "get_admin_notification_detail",
    "get_admin_notifications_summary",
    "list_admin_notifications",
]
