"""API quản trị (ADMIN01 dashboard + ADMIN02 người dùng / phiên / nhật ký).

Nguyên tắc bảo mật:
- **Chỉ admin**: **mọi** endpoint dùng ``require_admin`` ⇒ kiểm tra
  ``users.role == "admin"`` + ``is_active`` tại **backend** (người dùng thường
  nhận 403, chưa đăng nhập nhận 401). Frontend chỉ là lớp hiển thị.
- **Không lộ secret**: không trả DSN/mật khẩu/token/hash token hay thông báo lỗi SQL.
- **Không nâng quyền / không xóa cứng**: API sửa chỉ nhận họ tên + email; không
  có endpoint cấp quyền admin mới hay xóa tài khoản trong phase này.
- **Nhật ký quản trị**: khóa/mở khóa, sửa thông tin, thu hồi phiên đều ghi
  ``admin_audit_logs`` (không chứa mật khẩu/token/secret).
"""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.orm import Session

from app.core.rate_limit import get_client_ip
from app.core.security import get_current_session_id, require_admin
from app.db.database import get_db
from app.models.models import User
from app.services.admin_audit import AUDIT_ACTIONS
from app.services.admin_dashboard import (
    REGISTRATION_DAYS_DEFAULT,
    REGISTRATION_DAYS_MAX,
    REGISTRATION_DAYS_MIN,
    collect_admin_dashboard,
)
from app.services.admin_users import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    AdminActionError,
    get_admin_user_detail,
    list_admin_audit_logs,
    list_admin_user_sessions,
    list_admin_users,
    revoke_admin_user_session,
    revoke_all_admin_user_sessions,
    set_admin_user_active,
    update_admin_user,
)

router = APIRouter()


class AdminUserUpdateRequest(BaseModel):
    """Thông tin cơ bản được phép sửa. ``role``/``is_active`` bị bỏ qua."""

    model_config = ConfigDict(extra="ignore")

    full_name: str | None = Field(default=None, min_length=1, max_length=100)
    email: EmailStr | None = None


def _http_error(exc: AdminActionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/api/admin/dashboard")
def admin_dashboard(
    days: int = Query(
        REGISTRATION_DAYS_DEFAULT,
        ge=REGISTRATION_DAYS_MIN,
        le=REGISTRATION_DAYS_MAX,
        description="Số ngày của biểu đồ đăng ký tài khoản (7–90).",
    ),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Số liệu tổng quan cho trang quản trị — CHỈ admin đã xác thực (ADMIN01)."""
    return collect_admin_dashboard(db, days=days)


# ----------------------------------------------------------- Người dùng (ADMIN02)
@router.get("/api/admin/users")
def admin_list_users(
    search: str | None = Query(None, max_length=100, description="username/email/họ tên"),
    status: Literal["all", "active", "inactive"] = "all",
    role: Literal["all", "user", "admin"] = "all",
    registered_from: date | None = Query(None, description="Ngày đăng ký từ (YYYY-MM-DD)"),
    registered_to: date | None = Query(None, description="Ngày đăng ký đến (YYYY-MM-DD)"),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    sort_by: Literal["created_at", "last_login_at", "username", "email", "id"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách người dùng thật từ DB — tìm kiếm/lọc/phân trang backend."""
    try:
        return list_admin_users(
            db,
            search=search,
            status=status,
            role=role,
            registered_from=registered_from,
            registered_to=registered_to,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/users/{user_id}")
def admin_get_user(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết 1 người dùng (không gồm mật khẩu/token)."""
    try:
        return get_admin_user_detail(db, user_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    data: AdminUserUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Sửa thông tin cơ bản (họ tên, email). Không đổi role/trạng thái."""
    try:
        return update_admin_user(
            db,
            admin=admin,
            user_id=user_id,
            full_name=data.full_name,
            email=str(data.email) if data.email is not None else None,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/users/{user_id}/lock")
def admin_lock_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Khóa tài khoản + thu hồi toàn bộ phiên đăng nhập (cùng transaction)."""
    try:
        return set_admin_user_active(
            db,
            admin=admin,
            user_id=user_id,
            active=False,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/users/{user_id}/unlock")
def admin_unlock_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Mở khóa tài khoản."""
    try:
        return set_admin_user_active(
            db,
            admin=admin,
            user_id=user_id,
            active=True,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ------------------------------------------------------ Phiên đăng nhập (ADMIN02)
@router.get("/api/admin/users/{user_id}/sessions")
def admin_list_user_sessions(
    user_id: int,
    status: Literal["all", "active", "revoked", "expired"] = "all",
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
    current_session_id: int | None = Depends(get_current_session_id),
):
    """Danh sách phiên đăng nhập của người dùng (không hiển thị token/hash)."""
    try:
        return list_admin_user_sessions(
            db,
            user_id,
            status=status,
            page=page,
            page_size=page_size,
            current_session_id=current_session_id,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/users/{user_id}/sessions/revoke-all")
def admin_revoke_all_user_sessions(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Thu hồi tất cả phiên đang hoạt động của người dùng."""
    try:
        return revoke_all_admin_user_sessions(
            db, admin=admin, user_id=user_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/users/{user_id}/sessions/{session_id}/revoke")
def admin_revoke_user_session(
    user_id: int,
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Thu hồi 1 phiên đăng nhập cụ thể của người dùng."""
    try:
        return revoke_admin_user_session(
            db,
            admin=admin,
            user_id=user_id,
            session_id=session_id,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ------------------------------------------------------- Nhật ký quản trị (ADMIN02)
@router.get("/api/admin/audit-logs")
def admin_list_audit_logs(
    target_user_id: int | None = Query(None, ge=1),
    action: str | None = Query(None, max_length=64),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Nhật ký hoạt động quản trị (không chứa mật khẩu/token/secret)."""
    if action and action not in AUDIT_ACTIONS:
        raise HTTPException(status_code=422, detail="Hành động lọc không hợp lệ.")
    return list_admin_audit_logs(
        db,
        target_user_id=target_user_id,
        action=action,
        page=page,
        page_size=page_size,
    )



