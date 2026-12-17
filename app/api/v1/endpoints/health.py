"""Health check công khai.

Phase 02A: endpoint public **không** được tiết lộ thông tin nội bộ của database
(tên host, driver, thông báo lỗi SQL...). Chỉ trả trạng thái tổng quát.
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.sanitize import log_exception
from app.core.security import require_admin
from app.db.database import get_db
from app.models.models import User
from app.services.monitoring import collect_admin_health

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/health/live")
def liveness():
    """Liveness thuần (không chạm DB) — dùng cho systemd/uptime monitor."""
    return {"status": "alive"}


@router.get("/api/health")
def health(db: Session = Depends(get_db)):
    """Liveness/readiness tổng quát — không lộ chi tiết database."""
    database_state = "connected"
    try:
        db.execute(select(1))
    except Exception as exc:
        database_state = "unavailable"
        log_exception(logger, "Health check: database không phản hồi", exc)

    return {
        "status": "healthy" if database_state == "connected" else "degraded",
        "database": database_state,
        "time": datetime.now(timezone.utc),
    }


@router.get("/api/health/db")
def check_database(db: Session = Depends(get_db)):
    """Kiểm tra kết nối DB — chỉ trả trạng thái, không trả ``str(exception)``."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        log_exception(logger, "Health check DB thất bại", exc)
        return {
            "status": "error",
            "database": "disconnected",
            "message": "Không thể kết nối cơ sở dữ liệu",
        }

    return {
        "status": "success",
        "database": "connected",
        "message": "Kết nối cơ sở dữ liệu thành công",
    }


@router.get("/api/admin/health")
def admin_health(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết vận hành — CHỈ admin đã xác thực.

    Không trả mật khẩu/DSN/token. Dùng cho monitoring nội bộ hoặc curl có token.
    """
    return collect_admin_health(db)
