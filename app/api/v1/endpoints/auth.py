"""Authentication & account management (Phase 02B).

Gồm: register, login (rate-limited), me (GET/PATCH), refresh (rotation),
logout, logout-all, change-password, delete-account.

Bảo mật:
- Access token ngắn hạn có ``typ=access`` + ``sid`` (thu hồi được).
- Refresh token opaque, rotation + reuse detection (xem ``session_service``).
- Rate limit login theo IP + định danh đã băm; không lộ tài khoản tồn tại.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from pydantic import BaseModel, Field

from app.db.database import get_db
from app.models.models import User
from app.schemas.schemas import RegisterRequest
from app.core.config import get_settings
from app.core.rate_limit import get_client_ip, get_limiter, hash_identity
from app.core.security import (
    password_hash,
    create_access_token,
    decode_access_token,
    get_current_user,
    get_current_session_id,
    verify_password,
)
from app.services.session_service import (
    SessionError,
    create_session,
    revoke_all_sessions,
    revoke_by_refresh_token,
    revoke_session,
    rotate_refresh_token,
)
from app.services.account_deletion import delete_user_account


router = APIRouter()


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=512)


class LogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, max_length=512)


class UpdateProfileRequest(BaseModel):
    #: Chỉ cho phép đổi họ tên. Không nhận role / is_active / id từ client.
    full_name: str = Field(min_length=1, max_length=100)


class DeleteAccountRequest(BaseModel):
    #: Xác nhận lại mật khẩu trước khi xóa vĩnh viễn.
    password: str = Field(min_length=1, max_length=128)


# --------------------------------------------------------------- rate limiting
def _too_many(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Quá nhiều yêu cầu. Vui lòng thử lại sau.",
        headers={"Retry-After": str(max(retry_after, 1))},
    )


def _enforce_request_limit(request: Request, scope: str) -> None:
    """Giới hạn số request/phút theo IP cho endpoint nhạy cảm."""
    settings = get_settings()
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    ip = get_client_ip(request)
    key = f"{scope}:{hash_identity(ip)}"
    result = get_limiter().hit(key, settings.AUTH_SENSITIVE_MAX_PER_MINUTE, 60)
    if not result.allowed:
        raise _too_many(result.retry_after)


def _login_key(request: Request, username: str) -> str:
    """Khoá login thất bại = IP + định danh đã chuẩn hoá/băm."""
    ip = get_client_ip(request)
    return f"login:{hash_identity(ip)}:{hash_identity(username)}"


def _issue_tokens(user: User, session_id: int) -> dict:
    settings = get_settings()
    return {
        "access_token": create_access_token(user, session_id=session_id),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post("/api/auth/register", status_code=201)
def register(
    request: Request,
    data: RegisterRequest,
    db: Session = Depends(get_db),
):
    _enforce_request_limit(request, "register")

    username = data.username.strip()
    email = str(data.email).strip().lower()

    existing = db.scalar(
        select(User).where((User.username == username) | (User.email == email))
    )

    if existing:
        raise HTTPException(
            status_code=409,
            detail="Username hoặc email đã tồn tại",
        )

    user = User(
        username=username,
        email=email,
        password_hash=password_hash.hash(data.password),
        full_name=data.full_name,
        role="user",
        is_active=True,
    )

    db.add(user)
    db.commit()
    db.refresh(user)

    # Tạo cấu hình thông báo mặc định (bảng cá nhân, schema mặc định của DB).
    db.execute(
        text("""
            INSERT INTO notification_settings (
                user_id, news_notification, price_notification,
                watchlist_notification, system_notification
            )
            VALUES (:user_id, 1, 1, 1, 1)
        """),
        {"user_id": user.id},
    )
    db.commit()

    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": user.role,
    }


@router.post("/api/auth/login")
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    limiter = get_limiter()
    key = _login_key(request, form.username)

    # Đã vượt ngưỡng thất bại ⇒ 429 (không tiết lộ tài khoản có tồn tại).
    if settings.AUTH_RATE_LIMIT_ENABLED:
        peek = limiter.peek(
            key, settings.AUTH_LOGIN_MAX_FAILURES, settings.AUTH_LOGIN_WINDOW_SECONDS
        )
        if not peek.allowed:
            raise HTTPException(
                status_code=429,
                detail="Quá nhiều lần đăng nhập thất bại. Vui lòng thử lại sau.",
                headers={"Retry-After": str(max(peek.retry_after, 1))},
            )

    user = db.scalar(select(User).where(User.username == form.username))

    if (
        user is None
        or not user.is_active
        or not password_hash.verify(form.password, user.password_hash)
    ):
        # Ghi nhận thất bại theo IP + định danh (không khóa vĩnh viễn).
        if settings.AUTH_RATE_LIMIT_ENABLED:
            limiter.record_failure(
                key,
                settings.AUTH_LOGIN_MAX_FAILURES,
                settings.AUTH_LOGIN_WINDOW_SECONDS,
            )
        raise HTTPException(
            status_code=401,
            detail="Sai tài khoản hoặc mật khẩu",
        )

    # Đăng nhập thành công ⇒ reset bộ đếm thất bại.
    if settings.AUTH_RATE_LIMIT_ENABLED:
        limiter.reset(key)

    user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    session, refresh_token = create_session(
        db,
        user,
        device_name=request.headers.get("x-device-name"),
        user_agent=request.headers.get("user-agent"),
        ip_address=get_client_ip(request),
    )

    payload = _issue_tokens(user, session.id)
    payload["refresh_token"] = refresh_token
    payload["refresh_expires_in"] = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    return payload



@router.get("/api/auth/me")
def me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
    }


@router.patch("/api/auth/me")
def update_me(
    data: UpdateProfileRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cập nhật hồ sơ — CHỈ họ tên. Không nhận role/quyền/trạng thái từ client."""
    full_name = (data.full_name or "").strip()
    if not full_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Họ tên không được để trống",
        )

    current_user.full_name = full_name
    db.commit()
    db.refresh(current_user)

    return {
        "id": current_user.id,
        "username": current_user.username,
        "email": current_user.email,
        "full_name": current_user.full_name,
        "role": current_user.role,
        "is_active": current_user.is_active,
    }


@router.post("/api/auth/change-password")
def change_password(
    request: Request,
    data: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session_id: int | None = Depends(get_current_session_id),
):
    _enforce_request_limit(request, "change-password")

    if not verify_password(data.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu hiện tại không chính xác",
        )

    if data.current_password == data.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu mới phải khác mật khẩu hiện tại",
        )

    current_user.password_hash = password_hash.hash(data.new_password)
    db.commit()

    # Chính sách: đổi mật khẩu ⇒ thu hồi mọi phiên KHÁC (giữ phiên hiện tại).
    revoked = revoke_all_sessions(
        db,
        current_user.id,
        except_session_id=current_session_id,
        reason="password_changed",
    )

    return {
        "message": "Đổi mật khẩu thành công",
        "revoked_sessions": revoked,
    }



@router.post("/api/auth/refresh")
def refresh_tokens(
    request: Request,
    data: RefreshRequest,
    db: Session = Depends(get_db),
):
    """Xoay vòng access + refresh token. Token cũ bị vô hiệu (rotation)."""
    _enforce_request_limit(request, "refresh")

    try:
        session, new_refresh = rotate_refresh_token(
            db,
            data.refresh_token,
            device_name=request.headers.get("x-device-name"),
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
        )
    except SessionError as exc:
        raise HTTPException(status_code=401, detail=exc.message)

    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        revoke_session(db, session.id, reason="user_inactive")
        raise HTTPException(status_code=401, detail="Phiên đăng nhập không hợp lệ")

    payload = _issue_tokens(user, session.id)
    payload["refresh_token"] = new_refresh
    settings = get_settings()
    payload["refresh_expires_in"] = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    return payload


def _session_id_from_bearer(request: Request) -> int | None:
    """Đọc ``sid`` từ Authorization header (bỏ qua mọi lỗi)."""
    header = request.headers.get("authorization")
    if not header or not header.lower().startswith("bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    try:
        payload = decode_access_token(token)
    except Exception:
        return None
    sid = payload.get("sid")
    try:
        return int(sid) if sid is not None else None
    except (ValueError, TypeError):
        return None


@router.post("/api/auth/logout")
def logout(
    request: Request,
    data: LogoutRequest | None = None,
    db: Session = Depends(get_db),
):
    """Thu hồi phiên HIỆN TẠI. Idempotent — luôn 200 nếu request hợp lệ."""
    revoked = False

    sid = _session_id_from_bearer(request)
    if sid is not None:
        revoked = revoke_session(db, sid, reason="logout") or revoked

    refresh_token = data.refresh_token if data else None
    if refresh_token:
        revoked = (
            revoke_by_refresh_token(db, refresh_token, reason="logout") or revoked
        )

    return {
        "message": "Đăng xuất thành công",
        "revoked": revoked,
    }


@router.post("/api/auth/logout-all")
def logout_all(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Thu hồi TOÀN BỘ phiên của người dùng (mọi thiết bị)."""
    count = revoke_all_sessions(db, current_user.id, reason="logout_all")
    return {
        "message": "Đã đăng xuất khỏi tất cả thiết bị",
        "revoked_sessions": count,
    }


@router.delete("/api/auth/me")
def delete_my_account(
    request: Request,
    data: DeleteAccountRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa vĩnh viễn tài khoản + dữ liệu cá nhân. Yêu cầu xác nhận mật khẩu."""
    _enforce_request_limit(request, "delete-account")

    if not verify_password(data.password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu không chính xác",
        )

    try:
        counts = delete_user_account(db, current_user)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể xóa tài khoản. Vui lòng thử lại sau.",
        )

    return {
        "message": "Tài khoản đã được xóa vĩnh viễn",
        "deleted": counts,
    }
