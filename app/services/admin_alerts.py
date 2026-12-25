"""Giám sát cảnh báo giá (ADMIN04 / TASK 03) — **CHỈ ĐỌC**.

Phạm vi:

- Thống kê cảnh báo **đang bật / tắt / đã kích hoạt / chưa kích hoạt**, phân bố
  theo hướng (``UP``/``DOWN``) và theo người dùng/mã.
- Thống kê **lịch sử gửi** từ ``notifications`` (``push_status``, receipt) và
  ``watchlist_price_alert_logs``.
- Danh sách cảnh báo có tìm kiếm/lọc theo người dùng, mã cổ phiếu, trạng thái +
  phân trang backend; xem chi tiết 1 cảnh báo kèm lịch sử thông báo.
- **Không có endpoint ghi**: quản trị viên **không** được tự ý sửa ``target_price``,
  bật/tắt hay xóa cảnh báo của người dùng (mọi thao tác đó thuộc về chính người
  dùng qua ``/api/price-alerts``).

Đơn vị: ``price_alerts.target_price`` và ``stocks.current_price`` đều là **VNĐ**
(cùng đơn vị bộ kiểm tra cảnh báo ``check_price_alerts`` dùng để so sánh).
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.admin_common import (
    AdminActionError,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_datetime
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Giá trị lọc trạng thái cảnh báo.
ALERT_STATUS_VALUES = (
    "all",
    "enabled",
    "disabled",
    "triggered",
    "not_triggered",
)
#: Cột được phép sắp xếp (whitelist).
SORT_FIELDS = {
    "created_at": "created_at",
    "updated_at": "updated_at",
    "triggered_at": "triggered_at",
    "target_price": "target_price",
    "symbol": "symbol",
    "id": "id",
}
#: Cỡ trang tối đa cho danh sách cảnh báo.
MAX_PAGE_SIZE = 100
#: Số thông báo gần nhất trả trong chi tiết cảnh báo.
DETAIL_NOTIFICATION_LIMIT = 20


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _direction(value: Any) -> str:
    return str(value).upper() if value else "DOWN"


def get_admin_price_alerts_summary(db: Session) -> dict[str, Any]:
    """Thống kê cảnh báo giá + lịch sử gửi thông báo (chỉ đọc)."""
    try:
        row = db.execute(
            text(
                "SELECT "
                "(SELECT COUNT(*) FROM price_alerts), "
                "(SELECT COUNT(*) FROM price_alerts WHERE is_enabled = 1), "
                "(SELECT COUNT(*) FROM price_alerts WHERE is_enabled = 0), "
                "(SELECT COUNT(*) FROM price_alerts WHERE is_triggered = 1), "
                "(SELECT COUNT(*) FROM price_alerts "
                " WHERE is_triggered = 1 AND is_enabled = 1), "
                "(SELECT COUNT(*) FROM price_alerts "
                " WHERE is_triggered = 0 AND is_enabled = 1), "
                "(SELECT COUNT(DISTINCT user_id) FROM price_alerts), "
                "(SELECT COUNT(DISTINCT symbol) FROM price_alerts), "
                "(SELECT COUNT(*) FROM notifications), "
                "(SELECT COUNT(*) FROM notifications WHERE alert_id IS NOT NULL), "
                "(SELECT COUNT(*) FROM watchlist_price_alert_logs)"
            )
        ).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê cảnh báo giá")
        raise AdminActionError(503, "Không đọc được thống kê cảnh báo giá.")

    try:
        status_rows = db.execute(
            text(
                "SELECT COALESCE(push_status, 'none') AS st, COUNT(*) AS c "
                "FROM notifications GROUP BY COALESCE(push_status, 'none')"
            )
        ).all()
        receipt_rows = db.execute(
            text(
                "SELECT COALESCE(push_receipt_status, 'none') AS st, COUNT(*) AS c "
                "FROM notifications WHERE push_status = 'sent' "
                "GROUP BY COALESCE(push_receipt_status, 'none')"
            )
        ).all()
        direction_rows = db.execute(
            text(
                "SELECT COALESCE(direction, 'DOWN') AS d, COUNT(*) AS c "
                "FROM price_alerts GROUP BY COALESCE(direction, 'DOWN')"
            )
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được chi tiết thống kê cảnh báo giá")
        status_rows = []
        receipt_rows = []
        direction_rows = []

    push_status = {str(item[0]): int(item[1]) for item in status_rows}
    receipts = {str(item[0]): int(item[1]) for item in receipt_rows}
    return {
        "total": int(row[0] or 0),
        "enabled": int(row[1] or 0),
        "disabled": int(row[2] or 0),
        "triggered": int(row[3] or 0),
        "triggered_and_enabled": int(row[4] or 0),
        "enabled_not_triggered": int(row[5] or 0),
        "users_with_alerts": int(row[6] or 0),
        "symbols_with_alerts": int(row[7] or 0),
        "notifications": {
            "total": int(row[8] or 0),
            "linked_to_alert": int(row[9] or 0),
            "sent": push_status.get("sent", 0),
            "failed": push_status.get("failed", 0),
            "pending": push_status.get("pending", 0),
            "processing": push_status.get("processing", 0),
            "not_pushed": push_status.get("none", 0),
            "receipt_ok": receipts.get("ok", 0),
            "receipt_error": receipts.get("error", 0),
            "receipt_pending": receipts.get("pending", 0),
        },
        "watchlist_alert_logs": int(row[10] or 0),
        "by_direction": [
            {"value": _direction(item[0]), "count": int(item[1])}
            for item in direction_rows
        ],
        "push_status_breakdown": [
            {"value": key, "count": value} for key, value in sorted(push_status.items())
        ],
        "price_units": {
            "target_price": "vnd",
            "last_checked_price": "vnd",
            "notification_current_price": "vnd",
        },
        "read_only": True,
        "target_price_immutable": True,
    }


def _alert_filters(
    *,
    search: str | None,
    symbol: str | None,
    status: str,
    user_id: int | None,
) -> tuple[list[str], dict[str, Any]]:
    conditions: list[str] = []
    params: dict[str, Any] = {}

    term = (search or "").strip()
    if term:
        params["search"] = f"%{escape_like(term.lower())}%"
        conditions.append(
            "(LOWER(COALESCE(u.username, '')) LIKE :search "
            "OR LOWER(pa.symbol) LIKE :search)"
        )
    if (symbol or "").strip():
        params["symbol"] = symbol.strip().upper()
        conditions.append("pa.symbol = :symbol")
    if user_id is not None:
        params["user_id"] = int(user_id)
        conditions.append("pa.user_id = :user_id")
    if status == "enabled":
        conditions.append("pa.is_enabled = 1")
    elif status == "disabled":
        conditions.append("pa.is_enabled = 0")
    elif status == "triggered":
        conditions.append("pa.is_triggered = 1")
    elif status == "not_triggered":
        conditions.append("pa.is_triggered = 0")
    return conditions, params


def _notification_stats_for_alerts(
    db: Session, alert_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Đếm + trạng thái push gần nhất cho các cảnh báo trong 1 trang."""
    if not alert_ids:
        return {}
    params = {f"a{index}": int(value) for index, value in enumerate(alert_ids)}
    placeholders = ", ".join(f":a{index}" for index in range(len(alert_ids)))
    stats: dict[int, dict[str, Any]] = {
        alert_id: {
            "notifications_count": 0,
            "last_notified_at": None,
            "last_push_status": None,
        }
        for alert_id in alert_ids
    }
    try:
        rows = db.execute(
            text(
                "SELECT alert_id, COUNT(*) AS c, MAX(created_at) AS last_at "
                f"FROM notifications WHERE alert_id IN ({placeholders}) "
                "GROUP BY alert_id"
            ),
            params,
        ).all()
        latest = db.execute(
            text(
                "SELECT n.alert_id, n.push_status FROM notifications n "
                "INNER JOIN (SELECT alert_id, MAX(id) AS max_id FROM notifications "
                f"WHERE alert_id IN ({placeholders}) GROUP BY alert_id) t "
                "ON t.max_id = n.id"
            ),
            params,
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê thông báo của cảnh báo giá")
        return stats
    for row in rows:
        alert_id = int(row[0])
        if alert_id in stats:
            stats[alert_id]["notifications_count"] = int(row[1] or 0)
            stats[alert_id]["last_notified_at"] = iso_datetime(row[2])
    for row in latest:
        alert_id = int(row[0])
        if alert_id in stats:
            stats[alert_id]["last_push_status"] = row[1]
    return stats


def list_admin_price_alerts(
    db: Session,
    *,
    search: str | None = None,
    symbol: str | None = None,
    status: Literal[
        "all", "enabled", "disabled", "triggered", "not_triggered"
    ] = "all",
    user_id: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort_by: Literal[
        "created_at", "updated_at", "triggered_at", "target_price", "symbol", "id"
    ] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Danh sách cảnh báo giá của người dùng (chỉ đọc) + phân trang backend."""
    safe_page, safe_size = clamp_page(page, page_size)
    safe_size = min(safe_size, MAX_PAGE_SIZE)
    safe_status = status if status in ALERT_STATUS_VALUES else "all"
    conditions, params = _alert_filters(
        search=search,
        symbol=symbol,
        status=safe_status,
        user_id=user_id,
    )
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    try:
        total = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM price_alerts pa "
                    f"LEFT JOIN users u ON u.id = pa.user_id {where_sql}"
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
                    "SELECT pa.id, pa.user_id, pa.symbol, pa.target_price, "
                    "pa.direction, pa.is_enabled, pa.is_triggered, "
                    "pa.last_checked_price, pa.triggered_at, pa.created_at, "
                    "pa.updated_at, u.username, u.is_active AS user_active "
                    "FROM price_alerts pa LEFT JOIN users u ON u.id = pa.user_id "
                    f"{where_sql} ORDER BY pa.{column} {direction}, pa.id DESC "
                    "LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": safe_size, "offset": (safe_page - 1) * safe_size},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được danh sách cảnh báo giá")
        raise AdminActionError(503, "Không đọc được danh sách cảnh báo giá.")

    ids = [int(row["id"]) for row in rows]
    extra = _notification_stats_for_alerts(db, ids)
    items: list[dict[str, Any]] = []
    for row in rows:
        alert_id = int(row["id"])
        stats = extra.get(alert_id, {})
        items.append(
            {
                "id": alert_id,
                "user_id": int(row["user_id"]) if row["user_id"] is not None else None,
                "username": row["username"],
                "user_active": (
                    bool(row["user_active"])
                    if row["user_active"] is not None
                    else None
                ),
                "symbol": row["symbol"],
                "target_price": _to_float(row["target_price"]),
                "direction": _direction(row["direction"]),
                "is_enabled": bool(row["is_enabled"]),
                "is_triggered": bool(row["is_triggered"]),
                "last_checked_price": _to_float(row["last_checked_price"]),
                "triggered_at": iso_datetime(row["triggered_at"]),
                "created_at": iso_datetime(row["created_at"]),
                "updated_at": iso_datetime(row["updated_at"]),
                "notifications_count": int(stats.get("notifications_count") or 0),
                "last_notified_at": stats.get("last_notified_at"),
                "last_push_status": stats.get("last_push_status"),
            }
        )

    return {
        "items": items,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {
            "search": (search or "").strip() or None,
            "symbol": (symbol or "").strip().upper() or None,
            "status": safe_status,
            "user_id": int(user_id) if user_id is not None else None,
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
        "available_statuses": list(ALERT_STATUS_VALUES),
        "price_units": {"target_price": "vnd"},
        "read_only": True,
        "target_price_immutable": True,
    }


def _serialize_notification(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "notification_type": row["notification_type"],
        "symbol": row["symbol"],
        "title": row["title"],
        "message": row["message"],
        "current_price": _to_float(row["current_price"]),
        "target_price": _to_float(row["target_price"]),
        "is_read": bool(row["is_read"]),
        "push_status": row["push_status"],
        "push_sent_at": iso_datetime(row["push_sent_at"]),
        "push_attempts": int(row["push_attempts"] or 0),
        "push_next_retry_at": iso_datetime(row["push_next_retry_at"]),
        "push_receipt_status": row["push_receipt_status"],
        "created_at": iso_datetime(row["created_at"]),
    }


_NOTIFICATION_COLUMNS = (
    "n.id, n.user_id, n.alert_id, n.symbol, n.notification_type, n.title, "
    "n.message, n.current_price, n.target_price, n.is_read, n.push_status, "
    "n.push_sent_at, n.push_attempts, n.push_next_retry_at, "
    "n.push_receipt_status, n.created_at"
)


def get_admin_price_alert_detail(db: Session, alert_id: int) -> dict[str, Any]:
    """Chi tiết 1 cảnh báo + lịch sử thông báo + bối cảnh giá hiện tại (chỉ đọc)."""
    try:
        row = (
            db.execute(
                text(
                    "SELECT pa.id, pa.user_id, pa.symbol, pa.target_price, "
                    "pa.direction, pa.is_enabled, pa.is_triggered, "
                    "pa.last_checked_price, pa.triggered_at, pa.created_at, "
                    "pa.updated_at, u.username, u.is_active AS user_active "
                    "FROM price_alerts pa LEFT JOIN users u ON u.id = pa.user_id "
                    "WHERE pa.id = :alert_id LIMIT 1"
                ),
                {"alert_id": int(alert_id)},
            )
            .mappings()
            .first()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được chi tiết cảnh báo giá")
        raise AdminActionError(503, "Không đọc được chi tiết cảnh báo giá.")
    if row is None:
        raise AdminActionError(404, "Không tìm thấy cảnh báo giá.")

    user_id = int(row["user_id"])
    symbol = row["symbol"]
    try:
        notifications = (
            db.execute(
                text(
                    f"SELECT {_NOTIFICATION_COLUMNS} FROM notifications n "
                    "WHERE n.alert_id = :alert_id ORDER BY n.id DESC LIMIT :limit"
                ),
                {"alert_id": int(alert_id), "limit": DETAIL_NOTIFICATION_LIMIT},
            )
            .mappings()
            .all()
        )
        notifications_total = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM notifications WHERE alert_id = :alert_id"
                ),
                {"alert_id": int(alert_id)},
            ).scalar()
            or 0
        )
        watchlist_logs = (
            db.execute(
                text(
                    "SELECT id, symbol, trading_date, reference_price, current_price, "
                    "change_percent, direction, threshold_level, notification_id, "
                    "created_at FROM watchlist_price_alert_logs "
                    "WHERE user_id = :user_id AND symbol = :symbol "
                    "ORDER BY id DESC LIMIT :limit"
                ),
                {"user_id": user_id, "symbol": symbol, "limit": 10},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được lịch sử thông báo của cảnh báo %s", alert_id)
        notifications = []
        notifications_total = 0
        watchlist_logs = []

    price_row = None
    if symbol:
        try:
            price_row = (
                db.execute(
                    text(
                        "SELECT s.id, s.name, s.exchange, s.status, s.current_price, "
                        "s.reference_price, "
                        "(SELECT p.close_price FROM stock_prices p "
                        " WHERE p.stock_id = s.id "
                        " ORDER BY p.trading_date DESC LIMIT 1) AS latest_close, "
                        "(SELECT MAX(p.trading_date) FROM stock_prices p "
                        " WHERE p.stock_id = s.id) AS latest_trading_date "
                        "FROM stocks s WHERE s.symbol = :symbol LIMIT 1"
                    ),
                    {"symbol": symbol},
                )
                .mappings()
                .first()
            )
        except SQLAlchemyError:
            db.rollback()
            price_row = None

    return {
        "alert": {
            "id": int(row["id"]),
            "user_id": user_id,
            "username": row["username"],
            "user_active": (
                bool(row["user_active"]) if row["user_active"] is not None else None
            ),
            "symbol": symbol,
            "target_price": _to_float(row["target_price"]),
            "direction": _direction(row["direction"]),
            "is_enabled": bool(row["is_enabled"]),
            "is_triggered": bool(row["is_triggered"]),
            "last_checked_price": _to_float(row["last_checked_price"]),
            "triggered_at": iso_datetime(row["triggered_at"]),
            "created_at": iso_datetime(row["created_at"]),
            "updated_at": iso_datetime(row["updated_at"]),
        },
        "notifications": [_serialize_notification(item) for item in notifications],
        "notifications_total": notifications_total,
        "notifications_limit": DETAIL_NOTIFICATION_LIMIT,
        "watchlist_alert_logs": [
            {
                "id": int(item["id"]),
                "symbol": item["symbol"],
                "trading_date": iso_datetime(item["trading_date"]),
                "reference_price": _to_float(item["reference_price"]),
                "current_price": _to_float(item["current_price"]),
                "change_percent": _to_float(item["change_percent"]),
                "direction": _direction(item["direction"]),
                "threshold_level": _to_float(item["threshold_level"]),
                "notification_id": (
                    int(item["notification_id"])
                    if item["notification_id"] is not None
                    else None
                ),
                "created_at": iso_datetime(item["created_at"]),
            }
            for item in watchlist_logs
        ],
        "price_context": (
            {
                "stock_id": int(price_row["id"]),
                "name": price_row["name"],
                "exchange": price_row["exchange"],
                "status": price_row["status"],
                "current_price": _to_float(price_row["current_price"]),
                "reference_price": _to_float(price_row["reference_price"]),
                "latest_close_price": _to_float(price_row["latest_close"]),
                "latest_trading_date": iso_datetime(price_row["latest_trading_date"]),
                "price_unit": "vnd",
                "latest_close_price_unit": "thousand_vnd",
            }
            if price_row is not None
            else None
        ),
        "price_units": {
            "target_price": "vnd",
            "last_checked_price": "vnd",
            "notification_current_price": "vnd",
            "latest_close_price": "thousand_vnd",
        },
        "read_only": True,
        "target_price_immutable": True,
    }


__all__ = [
    "ALERT_STATUS_VALUES",
    "DETAIL_NOTIFICATION_LIMIT",
    "MAX_PAGE_SIZE",
    "SORT_FIELDS",
    "get_admin_price_alert_detail",
    "get_admin_price_alerts_summary",
    "list_admin_price_alerts",
]
