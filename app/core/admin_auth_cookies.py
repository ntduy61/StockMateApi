"""Cookie HttpOnly **riêng cho trang quản trị** (ADMIN02).

Mục tiêu: cách ly hoàn toàn phiên đăng nhập Admin khỏi Website và Android.

- **Cookie riêng**: ``sm_admin_refresh`` (HttpOnly, ``Path=/api/auth/admin``) và
  ``sm_admin_csrf`` (JS đọc được để gửi header ``X-SM-Admin-CSRF``).
- **Không đụng cookie Website** (``sm_refresh`` / ``sm_csrf``): endpoint admin chỉ
  đọc cookie ``sm_admin_*``; không bao giờ đọc/ghi/xoá ``sm_refresh``.
- **CSRF gắn phiên**: cookie CSRF = HMAC(refresh token) với khoá/context riêng
  cho Admin ⇒ token CSRF của Website không dùng được cho Admin (và ngược lại).
- **Rotation + reuse detection** giữ nguyên: mọi kiểm tra của
  ``session_service.rotate_refresh_token`` vẫn chạy trên token lấy từ cookie.
- **Không trả refresh token trong JSON** ⇒ JavaScript không bao giờ giữ refresh
  token quản trị (kể cả trong ``sessionStorage``/``localStorage``).

Cookie refresh quản trị chỉ được trình duyệt gửi tới các đường dẫn dưới
``/api/auth/admin`` (mặc định), nên không rò sang các endpoint khác của API.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from fastapi import Request, Response

from app.core.config import get_settings
from app.core.web_auth_cookies import _is_https, is_allowed_origin, websocket_safe_compare

#: Context HMAC riêng cho CSRF quản trị (khác Website: ``stockmate-csrf-v1``).
_ADMIN_CSRF_CONTEXT = "stockmate-admin-csrf-v1"
_ADMIN_CSRF_PREFIX = "admin-csrf:"


def admin_auth_cookie_enabled() -> bool:
    """Cookie HttpOnly cho Admin có bật không?"""
    return get_settings().admin_auth_cookie_enabled


def admin_cookie_secure(request: Request) -> bool:
    """``Secure`` của cookie quản trị: cấu hình tường minh → production/HTTPS."""
    settings = get_settings()
    if settings.ADMIN_AUTH_COOKIE_SECURE is not None:
        return bool(settings.ADMIN_AUTH_COOKIE_SECURE)
    return settings.is_production or _is_https(request)


def _admin_cookie_domain() -> str | None:
    """Domain cookie quản trị (None ⇒ host-only — mặc định an toàn nhất)."""
    return get_settings().ADMIN_AUTH_COOKIE_DOMAIN or None


def get_admin_refresh_cookie(request: Request) -> str | None:
    """Đọc cookie refresh token quản trị (KHÔNG bao giờ đọc ``sm_refresh``)."""
    settings = get_settings()
    value = request.cookies.get(settings.ADMIN_AUTH_COOKIE_NAME)
    return value or None


def get_admin_csrf_cookie(request: Request) -> str | None:
    settings = get_settings()
    value = request.cookies.get(settings.ADMIN_CSRF_COOKIE_NAME)
    return value or None


def derive_admin_csrf_token(refresh_token: str) -> str:
    """Sinh CSRF token **gắn với phiên quản trị** (HMAC với context riêng)."""
    settings = get_settings()
    key = hashlib.sha256(
        (settings.JWT_SECRET_KEY + f"|{_ADMIN_CSRF_CONTEXT}").encode("utf-8")
    ).digest()
    digest = hmac.new(
        key, f"{_ADMIN_CSRF_PREFIX}{refresh_token}".encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_allowed_admin_origin(request: Request) -> bool:
    """``Origin``/``Referer`` phải nằm trong danh sách CORS đã phê duyệt."""
    return is_allowed_origin(request)


def is_valid_admin_csrf(request: Request, refresh_token: str | None = None) -> bool:
    """Double-submit gắn phiên: header ``X-SM-Admin-CSRF`` == cookie == HMAC(token)."""
    settings = get_settings()
    header_value = request.headers.get(settings.ADMIN_CSRF_HEADER_NAME)
    cookie_value = get_admin_csrf_cookie(request)
    if not websocket_safe_compare(header_value, cookie_value):
        return False
    if refresh_token is not None:
        return websocket_safe_compare(
            cookie_value, derive_admin_csrf_token(refresh_token)
        )
    return True


def set_admin_auth_cookies(
    request: Request,
    response: Response,
    refresh_token: str,
    max_age_seconds: int,
) -> str:
    """Ghi cookie refresh (HttpOnly) + cookie CSRF quản trị; trả về CSRF token."""
    settings = get_settings()
    secure = admin_cookie_secure(request)
    same_site = settings.admin_auth_cookie_samesite.capitalize()  # "lax" → "Lax"
    if same_site == "None":
        # SameSite=None bắt buộc Secure (trình duyệt từ chối cookie không Secure).
        secure = True
    domain = _admin_cookie_domain()
    csrf_token = derive_admin_csrf_token(refresh_token)

    response.set_cookie(
        key=settings.ADMIN_AUTH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age_seconds,
        path=settings.ADMIN_AUTH_COOKIE_PATH,
        httponly=True,
        secure=secure,
        samesite=same_site,
        domain=domain,
    )
    response.set_cookie(
        key=settings.ADMIN_CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age_seconds,
        path="/",
        httponly=False,
        secure=secure,
        samesite=same_site,
        domain=domain,
    )
    return csrf_token


def clear_admin_auth_cookies(request: Request, response: Response) -> None:
    """Xoá cả 2 cookie quản trị (logout / phiên hết hạn). KHÔNG đụng cookie Website."""
    settings = get_settings()
    secure = admin_cookie_secure(request)
    same_site = settings.admin_auth_cookie_samesite.capitalize()
    if same_site == "None":
        secure = True
    domain = _admin_cookie_domain()
    response.delete_cookie(
        key=settings.ADMIN_AUTH_COOKIE_NAME,
        path=settings.ADMIN_AUTH_COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite=same_site,
        domain=domain,
    )
    response.delete_cookie(
        key=settings.ADMIN_CSRF_COOKIE_NAME,
        path="/",
        secure=secure,
        httponly=False,
        samesite=same_site,
        domain=domain,
    )


def admin_auth_payload() -> dict[str, object]:
    """Field bổ sung trong response JSON của endpoint quản trị."""
    settings = get_settings()
    return {
        "cookie": True,
        "csrf_header": settings.ADMIN_CSRF_HEADER_NAME,
    }


__all__ = [
    "admin_auth_cookie_enabled",
    "admin_auth_payload",
    "admin_cookie_secure",
    "clear_admin_auth_cookies",
    "derive_admin_csrf_token",
    "get_admin_csrf_cookie",
    "get_admin_refresh_cookie",
    "is_allowed_admin_origin",
    "is_valid_admin_csrf",
    "set_admin_auth_cookies",
]
