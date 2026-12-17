
# app/scripts/check_price_alerts.py
"""Kiểm tra cảnh báo giá theo hướng UP/DOWN (Phase 02E / Task 04–06).

Thay đổi so với Phase 02D:

- Thêm ``direction``: ``DOWN`` = cảnh báo khi giá **giảm tới** ngưỡng
  (``current_price <= target_price`` — hành vi legacy), ``UP`` = cảnh báo khi giá
  **tăng tới** ngưỡng (``current_price >= target_price``).
  Giá trị thiếu/không hợp lệ ⇒ mặc định ``DOWN`` để không đổi hành vi alert cũ.
- Không hỗ trợ ``BOTH``: với cùng một ngưỡng ``UP OR DOWN`` luôn đúng ⇒ alert
  kích hoạt ngay khi tạo (vô nghĩa).
- Push dùng state machine ``pending → processing → sent/failed`` có thể phục hồi:
  commit trước khi push, lease chống treo, retry có giới hạn.
- Lưu ticket Expo vào ``notifications.push_ticket_id`` để job receipt xử lý
  ``DeviceNotRegistered`` đến muộn.
"""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import text

from app.core.config import get_settings
from app.db.database import get_db
from app.services.push_delivery import (
    active_device_tokens,
    claim_notification,
    deactivate_token,
    fetch_due_deliveries,
    mark_failed,
    mark_sent,
    recover_stale_deliveries,
)
from app.services.push_service import send_push, send_push_result

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

DIRECTION_UP = "UP"
DIRECTION_DOWN = "DOWN"
VALID_DIRECTIONS = {DIRECTION_UP, DIRECTION_DOWN}


def send_expo_push(token: str, title: str, message: str, data=None) -> bool:
    """Wrapper tương thích code cũ — provider được inject khi test."""
    return send_push(token, title, message, data)


def _decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _parse_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _is_stale(updated_at, max_age_minutes: int) -> bool:
    """Giá cũ hơn ngưỡng ⇒ True. Không có timestamp ⇒ coi là stale (an toàn)."""
    if max_age_minutes <= 0:
        return False
    parsed = _parse_datetime(updated_at)
    if parsed is None:
        return True
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        minutes=max_age_minutes
    )
    return parsed < cutoff


def normalize_direction(value) -> str:
    """Chuẩn hoá hướng cảnh báo; giá trị lạ ⇒ DOWN (tương thích legacy)."""
    direction = str(value or "").strip().upper()
    return direction if direction in VALID_DIRECTIONS else DIRECTION_DOWN


def should_trigger(current_price, target_price, direction) -> bool:
    """Điều kiện kích hoạt cảnh báo (chỉ một chiều, không OR hai chiều)."""
    if current_price is None or target_price is None:
        return False
    if normalize_direction(direction) == DIRECTION_UP:
        return current_price >= target_price
    return current_price <= target_price


def _dispatch_notification_push(
    db,
    *,
    notification_id: int,
    user_id: int,
    title: str,
    message: str,
    data: dict,
) -> dict:
    """Gửi push cho một notification theo state machine có thể phục hồi.

    Trả ``{"status": "sent"|"failed"|"skipped", "success": n, "failed": n,
    "tickets": [...]}``. Không log token.
    """
    if not claim_notification(db, notification_id):
        return {"status": "skipped", "success": 0, "failed": 0, "tickets": []}

    tokens = active_device_tokens(db, user_id)
    if not tokens:
        outcome = mark_failed(db, notification_id, retryable=False)
        logging.info(
            "Notification %s: user_id=%s không có thiết bị active (attempts=%s)",
            notification_id,
            user_id,
            outcome["attempts"],
        )
        return {"status": "failed", "success": 0, "failed": 0, "tickets": []}

    tickets: list[str] = []
    success = 0
    failed = 0
    retryable = False

    for token in tokens:
        result = send_push_result(
            token=token, title=title, message=message, data=data
        )
        if result.ok:
            success += 1
            if result.ticket_id:
                tickets.append(result.ticket_id)
            db.execute(
                text(
                    """
                    UPDATE push_devices
                    SET last_ticket_id = :ticket, last_seen_at = :now
                    WHERE expo_push_token = :token
                    """
                ),
                {
                    "ticket": result.ticket_id,
                    "now": datetime.now(timezone.utc).replace(tzinfo=None),
                    "token": token,
                },
            )
            db.commit()
            continue

        failed += 1
        retryable = retryable or bool(result.retryable)
        if result.error_code in ("DeviceNotRegistered", "InvalidToken"):
            deactivate_token(db, token)
            db.commit()

    if success > 0:
        mark_sent(db, notification_id, tickets)
        return {
            "status": "sent",
            "success": success,
            "failed": failed,
            "tickets": tickets,
        }

    mark_failed(db, notification_id, retryable=retryable)
    return {
        "status": "failed",
        "success": 0,
        "failed": failed,
        "tickets": [],
    }


def check_price_alerts(*, session_factory=None):
    """Kiểm tra cảnh báo giá đã bật và gửi push (one-shot mỗi alert).

    Trả thống kê: ``checked``, ``records_affected`` (số alert kích hoạt),
    ``failed`` (số lần push lỗi), ``recovered`` (delivery treo được phục hồi).
    """

    settings = get_settings()
    if session_factory is None:
        db = next(get_db())
    else:
        db = session_factory()

    triggered = 0
    push_failed = 0
    checked = 0
    recovered = 0

    try:
        recovered = recover_stale_deliveries(db)

        alerts = db.execute(
            text(
                """
                SELECT
                    pa.id,
                    pa.user_id,
                    pa.symbol,
                    pa.target_price,
                    pa.direction,
                    s.current_price,
                    s.updated_at
                FROM price_alerts pa
                LEFT JOIN notification_settings ns
                    ON ns.user_id = pa.user_id
                LEFT JOIN stocks s
                    ON s.symbol = pa.symbol
                WHERE pa.is_enabled = 1
                  AND pa.is_triggered = 0
                  AND COALESCE(ns.price_notification, 1) = 1
                  AND s.current_price IS NOT NULL
                """
            )
        ).mappings().all()

        logging.info("Có %s cảnh báo cần kiểm tra", len(alerts))

        for alert in alerts:
            checked += 1
            alert_id = alert["id"]
            user_id = alert["user_id"]
            symbol = alert["symbol"]
            direction = normalize_direction(alert["direction"])
            target_price = _decimal(alert["target_price"])
            current_price = _decimal(alert["current_price"])

            if target_price is None or current_price is None:
                logging.warning("%s: giá hoặc ngưỡng không hợp lệ", symbol)
                continue

            if _is_stale(
                alert["updated_at"],
                settings.PRICE_ALERT_MAX_PRICE_AGE_MINUTES,
            ):
                logging.warning("%s: bỏ qua cảnh báo vì giá stale", symbol)
                continue

            if not should_trigger(current_price, target_price, direction):
                continue

            if direction == DIRECTION_UP:
                title = f"Cảnh báo giá tăng {symbol}"
                message = (
                    f"{symbol} đã tăng tới giá mục tiêu {target_price:,.0f} đồng "
                    f"(giá hiện tại {current_price:,.0f} đồng)"
                )
            else:
                title = f"Cảnh báo giá giảm {symbol}"
                message = (
                    f"{symbol} đã giảm tới giá mục tiêu {target_price:,.0f} đồng "
                    f"(giá hiện tại {current_price:,.0f} đồng)"
                )

            # Cập nhật có điều kiện: hai cron chạy song song chỉ một bên thắng.
            updated = db.execute(
                text(
                    """
                    UPDATE price_alerts
                    SET is_triggered = 1,
                        triggered_at = CURRENT_TIMESTAMP,
                        last_checked_price = :current_price
                    WHERE id = :id
                      AND is_enabled = 1
                      AND is_triggered = 0
                    """
                ),
                {"id": alert_id, "current_price": float(current_price)},
            )

            if updated.rowcount != 1:
                db.rollback()
                continue

            notification_id = db.execute(
                text(
                    """
                    INSERT INTO notifications
                        (user_id, alert_id, symbol, notification_type,
                         title, message, current_price, target_price,
                         is_read, push_status, push_attempts)
                    VALUES
                        (:user_id, :alert_id, :symbol, 'PRICE',
                         :title, :message, :current_price, :target_price,
                         0, 'pending', 0)
                    """
                ),
                {
                    "user_id": user_id,
                    "alert_id": alert_id,
                    "symbol": symbol,
                    "title": title,
                    "message": message,
                    "current_price": float(current_price),
                    "target_price": float(target_price),
                },
            ).lastrowid

            # Commit trước khi push: alert đã đánh dấu + notification pending
            # ⇒ process chết vẫn có thể phục hồi/retry, không kích hoạt lại alert.
            db.commit()
            triggered += 1

            outcome = _dispatch_notification_push(
                db,
                notification_id=notification_id,
                user_id=user_id,
                title=title,
                message=message,
                data={
                    "symbol": symbol,
                    "alert_id": alert_id,
                    "notification_id": notification_id,
                    "direction": direction,
                    "type": "PRICE_ALERT",
                },
            )
            push_failed += outcome["failed"]

            logging.info(
                "%s: direction=%s, giá=%s, mục tiêu=%s, user_id=%s, push=%s/%s",
                symbol,
                direction,
                current_price,
                target_price,
                user_id,
                outcome["success"],
                outcome["success"] + outcome["failed"],
            )

    except Exception:
        db.rollback()
        logging.exception("Lỗi kiểm tra cảnh báo giá")
        raise

    finally:
        db.close()

    return {
        "checked": checked,
        "records_affected": triggered,
        "failed": push_failed,
        "recovered": recovered,
    }


def retry_pending_pushes(*, limit: int = 50, session_factory=None) -> dict:
    """Retry các push ``pending``/``failed`` còn lượt (job riêng, có kiểm soát).

    An toàn khi chạy song song: mỗi notification được ``claim_notification``
    nguyên tử, chỉ một tiến trình gửi.
    """
    if session_factory is None:
        db = next(get_db())
    else:
        db = session_factory()

    sent = 0
    failed = 0
    skipped = 0
    checked = 0
    recovered = 0
    try:
        recovered = recover_stale_deliveries(db)
        rows = fetch_due_deliveries(db, limit=limit)
        checked = len(rows)
        for row in rows:
            data = {
                "type": row["notification_type"] or "NOTIFICATION",
                "notification_id": row["id"],
                "symbol": row["symbol"],
                "alert_id": row["alert_id"],
            }
            outcome = _dispatch_notification_push(
                db,
                notification_id=row["id"],
                user_id=row["user_id"],
                title=row["title"] or "StockMate",
                message=row["message"] or "",
                data=data,
            )
            if outcome["status"] == "sent":
                sent += 1
            elif outcome["status"] == "failed":
                failed += 1
            else:
                skipped += 1
    except Exception:
        db.rollback()
        logging.exception("Lỗi retry push")
        raise
    finally:
        db.close()

    return {
        "checked": checked,
        "records_affected": sent,
        "sent": sent,
        "failed": failed,
        "skipped": skipped,
        "recovered": recovered,
    }


if __name__ == "__main__":
    print(check_price_alerts())
