"""Đăng nhập / làm mới / đăng xuất **riêng cho trang quản trị** (ADMIN02).

Cách ly phiên Admin khỏi Website và Android:

- Endpoint riêng: ``/api/auth/admin/login|refresh|logout``.
- Cookie riêng: ``sm_admin_refresh`` (HttpOnly, Path=/api/auth/admin) +
  ``sm_admin_csrf`` (JS đọc được để gửi header ``X-SM-Admin-CSRF``).
- CSRF suy ra từ refresh token bằng HMAC với context riêng cho Admin ⇒ token
  CSRF của Website không dùng được cho Admin và ngược lại.
- **Không** đọc cookie ``sm_refresh`` của Website; **không** trả refresh token
  quản trị trong JSON ⇒ JavaScript không bao giờ giữ refresh token quản trị.
- Chỉ tài khoản ``role='admin'`` và ``is_active=1`` mới được cấp phiên; refresh
  kiểm tra lại quyền (bị hạ quyền/khoá ⇒ thu hồi phiên + xoá cookie).
- Không thay đổi endpoint ``/api/auth/login|refresh|logout`` của Website/Android.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.admin_auth_cookies import (
    admin_auth_cookie_enabled,
    admin_auth_payload,
    clear_admin_auth_cookies,
    get_admin_refresh_cookie,
    is_allowed_admin_origin,
    is_valid_admin_csrf,
    set_admin_auth_cookies,
)
from app.core.config import get_settings
from app.core.rate_limit import get_client_ip, get_limiter, hash_identity
from app.core.security import (
    create_access_token,
    password_hash,
    session_id_from_bearer,
)
from app.db.database import get_db
from app.models.models import User
from app.services.session_service import (
    SessionError,
    create_session,
    find_session_by_refresh_token,
    revoke_by_refresh_token,
    revoke_session,
    rotate_refresh_token,
)

router = APIRouter()

#: Vai trò duy nhất được phép có phiên quản trị.
ADMIN_ROLE = "admin"
#: Thông báo khi tài khoản hợp lệ nhưng không phải quản trị viên.
ADMIN_ACCESS_DENIED_DETAIL = (
    "Tài khoản này không có quyền truy cập trang quản trị. "
    "Vui lòng dùng tài khoản quản trị viên."
)
#: Tên thiết bị mặc định cho phiên quản trị (khi client không gửi `X-Device-Name`).
DEFAULT_ADMIN_DEVICE = "StockMate Admin"


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _admin_auth_error(
    request: Request,
    status_code: int,
    detail: str,
    *,
    clear_cookies: bool = False,
) -> JSONResponse:
    """Response lỗi auth quản trị (có thể kèm ``Set-Cookie`` xoá cookie quản trị).

    Trả ``JSONResponse`` trực tiếp vì FastAPI bỏ header/cookie gắn trên ``Response``
    khi raise ``HTTPException`` (exception handler tạo response mới). Chỉ xoá
    cookie ``sm_admin_*`` — KHÔNG bao giờ đụng cookie Website.
    """
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    if clear_cookies:
        clear_admin_auth_cookies(request, response)
    return response


def _ensure_enabled() -> None:
    if not admin_auth_cookie_enabled():
        raise HTTPException(
            status_code=503,
            detail="Đăng nhập quản trị tạm thời không khả dụng trên máy chủ này.",
        )


def _enforce_limit(request: Request, scope: str) -> None:
    settings = get_settings()
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    ip = get_client_ip(request)
    key = f"{scope}:{hash_identity(ip)}"
    result = get_limiter().hit(key, settings.AUTH_SENSITIVE_MAX_PER_MINUTE, 60)
    if not result.allowed:
        raise HTTPException(
            status_code=429,
            detail="Quá nhiều yêu cầu. Vui lòng thử lại sau.",
            headers={"Retry-After": str(max(result.retry_after, 1))},
        )


def _issue_admin_tokens(user: User, session_id: int) -> dict:
    settings = get_settings()
    return {
        "access_token": create_access_token(user, session_id=session_id),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "refresh_expires_in": settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        "admin_auth": admin_auth_payload(),
    }


def _refresh_max_age() -> int:
    return get_settings().REFRESH_TOKEN_EXPIRE_DAYS * 86400


@router.post("/api/auth/admin/login")
def admin_login(
    request: Request,
    response: Response,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """Đăng nhập quản trị — cấp access token (bộ nhớ) + cookie HttpOnly riêng.

    - Sai thông tin ⇒ 401 (giới hạn tần suất như ``/api/auth/login``).
    - Tài khoản hợp lệ nhưng **không phải admin** ⇒ 403, **không tạo phiên**,
      không đặt cookie.
    - Không bao giờ trả ``refresh_token`` trong JSON.
    """
    _ensure_enabled()
    if not is_allowed_admin_origin(request):
        return _admin_auth_error(request, 403, "Origin không được phép")

    settings = get_settings()
    limiter = get_limiter()
    key = (
        f"admin_login:{hash_identity(get_client_ip(request))}:"
        f"{hash_identity(form.username)}"
    )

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
        if settings.AUTH_RATE_LIMIT_ENABLED:
            limiter.record_failure(
                key,
                settings.AUTH_LOGIN_MAX_FAILURES,
                settings.AUTH_LOGIN_WINDOW_SECONDS,
            )
        raise HTTPException(status_code=401, detail="Sai tài khoản hoặc mật khẩu")

    if user.role != ADMIN_ROLE:
        # Không tạo phiên cho tài khoản không phải quản trị viên.
        raise HTTPException(status_code=403, detail=ADMIN_ACCESS_DENIED_DETAIL)

    if settings.AUTH_RATE_LIMIT_ENABLED:
        limiter.reset(key)

    user.last_login_at = _utcnow_naive()
    db.commit()

    session, refresh_token = create_session(
        db,
        user,
        device_name=request.headers.get("x-device-name") or DEFAULT_ADMIN_DEVICE,
        user_agent=request.headers.get("user-agent"),
        ip_address=get_client_ip(request),
    )

    payload = _issue_admin_tokens(user, session.id)
    set_admin_auth_cookies(request, response, refresh_token, _refresh_max_age())
    return payload


@router.post("/api/auth/admin/refresh")
def admin_refresh(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """Xoay vòng refresh token quản trị (cookie HttpOnly + CSRF riêng).

    Bắt buộc: Origin hợp lệ + ``X-SM-Admin-CSRF`` == cookie == HMAC(refresh token).
    Response **không** chứa refresh token (chỉ set cookie mới).
    """
    _ensure_enabled()
    _enforce_limit(request, "admin_refresh")
    if not is_allowed_admin_origin(request):
        return _admin_auth_error(request, 403, "Origin không được phép")

    refresh_value = get_admin_refresh_cookie(request)
    if not refresh_value:
        return _admin_auth_error(
            request, 401, "Phiên đăng nhập không hợp lệ", clear_cookies=True
        )
    if not is_valid_admin_csrf(request, refresh_value):
        return _admin_auth_error(request, 403, "CSRF token không hợp lệ")

    try:
        session, new_refresh = rotate_refresh_token(
            db,
            refresh_value,
            device_name=request.headers.get("x-device-name"),
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
        )
    except SessionError as exc:
        return _admin_auth_error(request, 401, exc.message, clear_cookies=True)

    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        revoke_session(db, session.id, reason="user_inactive")
        return _admin_auth_error(
            request, 401, "Phiên đăng nhập không hợp lệ", clear_cookies=True
        )
    if user.role != ADMIN_ROLE:
        # Đã bị hạ quyền ⇒ thu hồi phiên quản trị ngay.
        revoke_session(db, session.id, reason="not_admin")
        return _admin_auth_error(
            request, 403, ADMIN_ACCESS_DENIED_DETAIL, clear_cookies=True
        )

    payload = _issue_admin_tokens(user, session.id)
    set_admin_auth_cookies(request, response, new_refresh, _refresh_max_age())
    return payload


@router.post("/api/auth/admin/logout")
def admin_logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """Thu hồi phiên quản trị hiện tại + xoá cookie quản trị. Idempotent.

    - Có Bearer: thu hồi đúng phiên ``sid``; chỉ xoá cookie khi cookie thuộc
      đúng phiên đó (tránh làm mất phiên của tab quản trị khác).
    - Không Bearer: dùng cookie ``sm_admin_refresh`` + CSRF để thu hồi.
    - **Không** đụng cookie/phiên Website trong cùng trình duyệt.
    """
    if not is_allowed_admin_origin(request):
        return _admin_auth_error(request, 403, "Origin không được phép")

    revoked = False
    sid = session_id_from_bearer(request)
    cookie_token = get_admin_refresh_cookie(request)
    if sid is not None:
        revoked = revoke_session(db, sid, reason="admin_logout") or revoked
    elif cookie_token:
        if not is_valid_admin_csrf(request, cookie_token):
            return _admin_auth_error(request, 403, "CSRF token không hợp lệ")
        revoked = (
            revoke_by_refresh_token(db, cookie_token, reason="admin_logout") or revoked
        )

    clear_cookies = sid is None
    if sid is not None and cookie_token:
        cookie_session = find_session_by_refresh_token(db, cookie_token)
        if cookie_session is not None and int(cookie_session.id) == int(sid):
            clear_cookies = True
    if clear_cookies:
        clear_admin_auth_cookies(request, response)

    return {"message": "Đăng xuất thành công", "revoked": revoked}


__all__ = [
    "ADMIN_ACCESS_DENIED_DETAIL",
    "ADMIN_ROLE",
    "DEFAULT_ADMIN_DEVICE",
    "admin_login",
    "admin_logout",
    "admin_refresh",
    "router",
]

