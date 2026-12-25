
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.models import User
from app.core.rate_limit import get_client_ip
from app.core.security import get_current_user, require_admin
from app.schemas.schemas import NotificationSettingsUpdate
import logging
from pydantic import BaseModel, Field

from app.scripts.check_price_alerts import send_expo_push
from app.services.admin_audit import ACTION_NOTIFICATION_BROADCAST, record_admin_audit
from app.services.admin_common import AdminActionError, audited_transaction

router = APIRouter()

logger = logging.getLogger(__name__)


class BroadcastNotificationRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    message: str = Field(..., min_length=1, max_length=1000)

def notification_dict(row):
    return {
        "id": row["id"],
        "alert_id": row["alert_id"],
        "notification_type": row["notification_type"],
        "symbol": row["symbol"],
        "title": row["title"],
        "message": row["message"],
        "current_price": (
            float(row["current_price"])
            if row["current_price"] is not None else None
        ),
        "target_price": (
            float(row["target_price"])
            if row["target_price"] is not None else None
        ),
        "is_read": bool(row["is_read"]),
        "created_at": str(row["created_at"])
        if row["created_at"] else None,
    }


@router.get("/api/notifications")
def get_notifications(
    unread_only: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conditions = ["user_id = :user_id"]
    params = {
        "user_id": current_user.id,
        "offset": (page - 1) * page_size,
        "page_size": page_size,
    }

    if unread_only:
        conditions.append("is_read = 0")

    where_clause = " AND ".join(conditions)

    total = db.execute(
        text(f"""
            SELECT COUNT(*) FROM notifications
            WHERE {where_clause}
        """),
        params,
    ).scalar() or 0

    rows = db.execute(
        text(f"""
            SELECT id, alert_id, symbol, title, message, notification_type,
                   current_price, target_price, is_read, created_at
            FROM notifications
            WHERE {where_clause}
            ORDER BY created_at DESC, id DESC
            LIMIT :page_size OFFSET :offset
        """),
        params,
    ).mappings().all()

    return {
        "items": [notification_dict(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/api/notifications/unread-count")
def get_unread_count(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    count = db.execute(
        text("""
            SELECT COUNT(*) FROM notifications
            WHERE user_id = :user_id AND is_read = 0
        """),
        {"user_id": current_user.id},
    ).scalar() or 0

    return {"unread_count": count}


@router.patch("/api/notifications/{notification_id}/read")
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = db.execute(
        text("""
            UPDATE notifications
            SET is_read = 1
            WHERE id = :id AND user_id = :user_id
        """),
        {
            "id": notification_id,
            "user_id": current_user.id,
        },
    )
    db.commit()

    if result.rowcount == 0:
        raise HTTPException(
            404, "Không tìm thấy thông báo"
        )

    return {"message": "Đã đánh dấu thông báo đã đọc"}


@router.patch("/api/notifications/read-all")
def mark_all_notifications_read(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = db.execute(
        text("""
            UPDATE notifications
            SET is_read = 1
            WHERE user_id = :user_id AND is_read = 0
        """),
        {"user_id": current_user.id},
    )
    db.commit()

    return {
        "message": "Đã đánh dấu tất cả thông báo đã đọc",
        "updated_count": result.rowcount,
    }

@router.get("/api/notifications/settings")
def notification_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = db.execute(
        text("""
            SELECT
                id,
                user_id,
                news_notification,
                price_notification,
                watchlist_notification,
                system_notification
            FROM notification_settings
            WHERE user_id = :user_id
            LIMIT 1
        """),
        {"user_id": current_user.id},
    ).mappings().first()

    # Chưa có cấu hình thì trả về mặc định bật tất cả
    if row is None:
        return {
            "id": None,
            "user_id": current_user.id,
            "news_notification": True,
            "price_notification": True,
            "watchlist_notification": True,
            "system_notification": True,
        }

    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "news_notification": bool(row["news_notification"]),
        "price_notification": bool(row["price_notification"]),
        "watchlist_notification": bool(row["watchlist_notification"]),
        "system_notification": bool(row["system_notification"]),
    }


@router.put("/api/notifications/settings")
def update_notification_settings(
    settings: NotificationSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    params = {
        "user_id": current_user.id,
        "news_notification": settings.news_notification,
        "price_notification": settings.price_notification,
        "watchlist_notification": settings.watchlist_notification,
        "system_notification": settings.system_notification,
    }

    row = db.execute(
        text("""
            SELECT id
            FROM notification_settings
            WHERE user_id = :user_id
            LIMIT 1
        """),
        {"user_id": current_user.id},
    ).first()

    if row:
        # Đã có cấu hình -> cập nhật
        db.execute(
            text("""
                UPDATE notification_settings
                SET
                    news_notification = :news_notification,
                    price_notification = :price_notification,
                    watchlist_notification = :watchlist_notification,
                    system_notification = :system_notification
                WHERE user_id = :user_id
            """),
            params,
        )
    else:
        # Chưa có cấu hình -> thêm mới
        db.execute(
            text("""
                INSERT INTO notification_settings (
                    user_id,
                    news_notification,
                    price_notification,
                    watchlist_notification,
                    system_notification
                )
                VALUES (
                    :user_id,
                    :news_notification,
                    :price_notification,
                    :watchlist_notification,
                    :system_notification
                )
            """),
            params,
        )

    db.commit()

    return {
        "success": True,
        "message": "Cập nhật cấu hình thông báo thành công",
        "user_id": current_user.id,
        "news_notification": settings.news_notification,
        "price_notification": settings.price_notification,
        "watchlist_notification": settings.watchlist_notification,
        "system_notification": settings.system_notification,
    }


@router.post("/api/admin/notifications/broadcast")
def broadcast_system_notification(
    payload: BroadcastNotificationRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Gửi thông báo hệ thống tới người dùng đã bật ``system_notification``.

    ADMIN04 / TASK 06: dùng ``Depends(require_admin)`` (thống nhất RBAC — thay
    ``check_admin_permission`` viết tay) và **ghi audit bắt buộc cùng transaction**
    (audit lỗi ⇒ rollback toàn bộ thông báo vừa tạo + trả 503).
    """
    title = payload.title.strip()
    message = payload.message.strip()

    if not title or not message:
        raise HTTPException(
            status_code=400,
            detail="Tiêu đề và nội dung không được để trống",
        )

    try:
        # Lấy người dùng đã bật thông báo hệ thống.
        users = db.execute(
            text("""
                SELECT DISTINCT user_id
                FROM notification_settings
                WHERE system_notification = 1
            """)
        ).mappings().all()

        if not users:
            return {
                "success": True,
                "message": "Không có người dùng bật thông báo hệ thống",
                "total_users": 0,
                "push_success": 0,
                "push_failed": 0,
            }

        notification_items = []

        # Tạo thông báo cho từng người dùng.
        for user in users:
            result = db.execute(
                text("""
                    INSERT INTO notifications (
                        user_id,
                        notification_type,
                        symbol,
                        title,
                        message,
                        current_price,
                        target_price,
                        is_read,
                        push_status
                    )
                    VALUES (
                        :user_id,
                        'SYSTEM',
                        NULL,
                        :title,
                        :message,
                        NULL,
                        NULL,
                        0,
                        'pending'
                    )
                """),
                {
                    "user_id": user["user_id"],
                    "title": title,
                    "message": message,
                },
            )

            notification_items.append({
                "user_id": user["user_id"],
                "notification_id": result.lastrowid,
            })

        # Lưu thông báo + audit bắt buộc cùng transaction trước khi gửi Push
        # (ADMIN04 / TASK 06): audit lỗi ⇒ rollback + 503, không gửi push.
        try:
            with audited_transaction(db):
                record_admin_audit(
                    db,
                    admin=admin,
                    action=ACTION_NOTIFICATION_BROADCAST,
                    target_username=None,
                    metadata={
                        "total_users": len(notification_items),
                        "title": title,
                        "notification_ids": [
                            item["notification_id"] for item in notification_items
                        ],
                    },
                    ip_address=get_client_ip(request),
                    commit=False,
                )
                db.commit()
        except AdminActionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)

        total_success = 0
        total_failed = 0
        total_devices = 0

        for item in notification_items:
            user_id = item["user_id"]
            notification_id = item["notification_id"]

            devices = db.execute(
                text("""
                    SELECT expo_push_token
                    FROM push_devices
                    WHERE user_id = :user_id
                      AND is_active = 1
                      AND expo_push_token IS NOT NULL
                      AND expo_push_token != ''
                """),
                {"user_id": user_id},
            ).mappings().all()

            success_count = 0
            failed_count = 0

            for device in devices:
                total_devices += 1

                try:
                    success = send_expo_push(
                        token=device["expo_push_token"],
                        title=title,
                        message=message,
                        data={
                            "type": "SYSTEM",
                            "notification_id": notification_id,
                        },
                    )

                    if success:
                        success_count += 1
                    else:
                        failed_count += 1

                except Exception:
                    failed_count += 1

                    logger.exception(
                        "Lỗi gửi thông báo hệ thống cho user=%s",
                        user_id,
                    )

            push_status = (
                "sent" if success_count > 0
                else "failed"
            )

            db.execute(
                text("""
                    UPDATE notifications
                    SET
                        push_status = :push_status,
                        push_sent_at = CASE
                            WHEN :success_count > 0
                            THEN NOW()
                            ELSE NULL
                        END
                    WHERE id = :notification_id
                """),
                {
                    "push_status": push_status,
                    "success_count": success_count,
                    "notification_id": notification_id,
                },
            )

            total_success += success_count
            total_failed += failed_count

        db.commit()

        return {
            "success": True,
            "message": "Đã gửi thông báo hệ thống",
            "total_users": len(notification_items),
            "total_devices": total_devices,
            "push_success": total_success,
            "push_failed": total_failed,
        }

    except HTTPException:
        # Lỗi nghiệp vụ đã được chuẩn hoá (vd 503 do không ghi được audit) ⇒ giữ nguyên.
        raise
    except Exception:
        db.rollback()

        logger.exception(
            "Lỗi gửi thông báo broadcast hệ thống"
        )

        raise HTTPException(
            status_code=500,
            detail="Không thể gửi thông báo hệ thống",
        )