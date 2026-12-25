"""HttpOnly refresh cookie cho Website (TASK 03 — WEB10).

Mục tiêu: Website **không còn lưu refresh token trong sessionStorage** (XSS đọc
được) mà dùng cookie ``HttpOnly; Secure; SameSite`` do API phát hành.

Nguyên tắc tương thích:

- **Additive 100%**: chỉ áp dụng khi client gửi header
  ``X-SM-Auth-Mode: cookie`` (Website bản mới). Android và Website cũ không gửi
  header này ⇒ hành vi y như trước (refresh token nằm trong JSON body).
- **Không đổi endpoint, không đổi tên field**: chỉ thêm cookie + field
  ``web_auth`` (client cũ bỏ qua field lạ).
- **CSRF**: cookie CSRF (không HttpOnly) + header ``X-CSRF-Token``
  (double-submit, so sánh constant-time). Bổ sung cho ``SameSite=Lax``.
- **Không tắt** rotation / reuse detection / rate limit: mọi kiểm tra hiện có vẫn
  chạy trên giá trị token lấy từ cookie.

Cookie:
  - ``sm_refresh`` : HttpOnly, Path=/api/auth, SameSite=Lax, Secure (prod/https).
  - ``sm_csrf``    : KHÔNG HttpOnly, Path=/, SameSite=Lax, Secure — để JS đọc và
                     gửi lại trong header ``X-CSRF-Token``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from urllib.parse import urlsplit

from fastapi import Request, Response

from app.core.config import get_settings

#: Domain hợp lệ cho cookie: các nhãn DNS, cho phép tiền tố `.` (domain-wide).
_COOKIE_DOMAIN_RE = re.compile(
    r"^\.?[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

#: Header Website bản mới gửi lên để bật chế độ cookie.
WEB_AUTH_MODE_HEADER = "X-SM-Auth-Mode"
#: Giá trị header yêu cầu chế độ cookie.
WEB_AUTH_MODE_COOKIE = "cookie"
#: Header nhận diện Website (chỉ để log/phân loại, không bắt buộc).
WEB_CLIENT_HEADER = "X-SM-Client"

#: Cookie refresh token chỉ gửi cho các endpoint xác thực.
REFRESH_COOKIE_PATH = "/api/auth"


def wants_cookie_mode(request: Request) -> bool:
    """Client có yêu cầu chế độ cookie và server có bật cơ chế này không?"""
    if not get_settings().web_auth_cookie_enabled:
        return False
    header = request.headers.get(WEB_AUTH_MODE_HEADER, "")
    return header.strip().lower() == WEB_AUTH_MODE_COOKIE


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    settings = get_settings()
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return forwarded == "https"
    return False


def cookie_secure(request: Request) -> bool:
    """``Secure`` của cookie: cấu hình tường minh → production/HTTPS."""
    settings = get_settings()
    if settings.WEB_AUTH_COOKIE_SECURE is not None:
        return bool(settings.WEB_AUTH_COOKIE_SECURE)
    return settings.is_production or _is_https(request)


def get_refresh_cookie(request: Request) -> str | None:
    settings = get_settings()
    value = request.cookies.get(settings.WEB_AUTH_COOKIE_NAME)
    return value or None


def get_csrf_cookie(request: Request) -> str | None:
    settings = get_settings()
    value = request.cookies.get(settings.WEB_CSRF_COOKIE_NAME)
    return value or None


def normalize_cookie_domain(raw: str | None) -> str:
    """Chuẩn hoá + kiểm tra ``WEB_AUTH_COOKIE_DOMAIN`` (rỗng ⇒ host-only)."""
    value = (raw or "").strip().lower()
    if not value:
        return ""
    if not _COOKIE_DOMAIN_RE.match(value):
        raise ValueError(
            "WEB_AUTH_COOKIE_DOMAIN không hợp lệ: chỉ nhận tên miền DNS "
            "(ví dụ stockmate.io.vn hoặc .stockmate.io.vn), không nhận scheme/port/path/IP."
        )
    host_part = value.lstrip(".")
    if host_part == "localhost" or all(ch.isdigit() or ch == "." for ch in host_part):
        raise ValueError(
            "WEB_AUTH_COOKIE_DOMAIN không được là localhost hoặc địa chỉ IP."
        )
    return value


def _cookie_domain() -> str | None:
    """Domain cookie (None ⇒ host-only — mặc định an toàn nhất)."""
    raw = normalize_cookie_domain(get_settings().WEB_AUTH_COOKIE_DOMAIN)
    return raw or None


def derive_csrf_token(refresh_token: str) -> str:
    """Sinh CSRF token **gắn với phiên** (refresh token) bằng HMAC.

    Double-submit thuần (header == cookie) bị vô hiệu nếu kẻ tấn công đặt được
    cookie CSRF (ví dụ từ subdomain cùng site). Vì token CSRF được suy ra từ
    refresh token (chỉ server và cookie HttpOnly biết), attacker không thể tạo
    giá trị khớp với phiên hiện tại. Token đổi mỗi lần rotation.
    """
    settings = get_settings()
    key = hashlib.sha256(
        (settings.JWT_SECRET_KEY + "|stockmate-csrf-v1").encode("utf-8")
    ).digest()
    digest = hmac.new(
        key, f"csrf:{refresh_token}".encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_allowed_origin(request: Request) -> bool:
    """Kiểm tra ``Origin`` (hoặc ``Referer``) của request dùng cookie.

    - Có ``Origin`` ⇒ phải nằm trong danh sách CORS origin đã phê duyệt.
    - Không có ``Origin`` nhưng có ``Referer`` ⇒ origin của Referer phải hợp lệ.
    - Không có cả hai (client không phải trình duyệt / test) ⇒ cho qua; CSRF
      session-bound vẫn là lớp kiểm soát chính.
    """
    allowed = {
        origin.strip().lower().rstrip("/")
        for origin in get_settings().cors_origins
        if origin.strip()
    }
    origin = (request.headers.get("origin") or "").strip().lower().rstrip("/")
    if origin:
        return origin in allowed
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parts = urlsplit(referer)
        if not parts.scheme or not parts.netloc:
            return False
        candidate = f"{parts.scheme}://{parts.netloc}".lower().rstrip("/")
        return candidate in allowed
    return True


def set_auth_cookies(
    request: Request,
    response: Response,
    refresh_token: str,
    max_age_seconds: int,
) -> str:
    """Ghi cookie refresh (HttpOnly) + cookie CSRF mới; trả về giá trị CSRF."""
    settings = get_settings()
    secure = cookie_secure(request)
    same_site = settings.web_auth_cookie_samesite.capitalize()  # "lax" → "Lax"
    if same_site == "None":
        # SameSite=None bắt buộc Secure (trình duyệt từ chối cookie không Secure).
        secure = True
    domain = _cookie_domain()
    csrf_token = derive_csrf_token(refresh_token)

    response.set_cookie(
        key=settings.WEB_AUTH_COOKIE_NAME,
        value=refresh_token,
        max_age=max_age_seconds,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=secure,
        samesite=same_site,
        domain=domain,
    )
    response.set_cookie(
        key=settings.WEB_CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age_seconds,
        path="/",
        httponly=False,
        secure=secure,
        samesite=same_site,
        domain=domain,
    )
    return csrf_token


def clear_auth_cookies(request: Request, response: Response) -> None:
    """Xoá cả 2 cookie (dùng khi logout / logout-all / xoá tài khoản)."""
    settings = get_settings()
    secure = cookie_secure(request)
    same_site = settings.web_auth_cookie_samesite.capitalize()
    if same_site == "None":
        secure = True
    domain = _cookie_domain()
    response.delete_cookie(
        key=settings.WEB_AUTH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        secure=secure,
        httponly=True,
        samesite=same_site,
        domain=domain,
    )
    response.delete_cookie(
        key=settings.WEB_CSRF_COOKIE_NAME,
        path="/",
        secure=secure,
        httponly=False,
        samesite=same_site,
        domain=domain,
    )


def websocket_safe_compare(a: str | None, b: str | None) -> bool:
    """So sánh CSRF theo thời gian hằng (tránh timing attack)."""
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def is_valid_csrf(request: Request, refresh_token: str | None = None) -> bool:
    """Double-submit gắn phiên: header == cookie CSRF == HMAC(refresh token).

    - Header phải khớp cookie (so sánh constant-time).
    - Nếu có ``refresh_token`` (cookie phiên hiện tại) thì cookie CSRF phải đúng
      giá trị suy ra từ refresh token đó ⇒ CSRF không thể bị ghép từ phiên khác
      hay đặt tay bởi subdomain khác.
    """
    settings = get_settings()
    header_value = request.headers.get(settings.WEB_CSRF_HEADER_NAME)
    cookie_value = get_csrf_cookie(request)
    if not websocket_safe_compare(header_value, cookie_value):
        return False
    if refresh_token is not None:
        return websocket_safe_compare(cookie_value, derive_csrf_token(refresh_token))
    return True


def web_auth_payload(csrf_header_name: str | None = None) -> dict[str, object]:
    """Field bổ sung trong response JSON khi dùng chế độ cookie."""
    settings = get_settings()
    return {
        "cookie": True,
        "csrf_header": csrf_header_name or settings.WEB_CSRF_HEADER_NAME,
    }


__all__ = [
    "REFRESH_COOKIE_PATH",
    "WEB_AUTH_MODE_COOKIE",
    "WEB_AUTH_MODE_HEADER",
    "WEB_CLIENT_HEADER",
    "clear_auth_cookies",
    "cookie_secure",
    "derive_csrf_token",
    "get_csrf_cookie",
    "get_refresh_cookie",
    "is_allowed_origin",
    "is_valid_csrf",
    "normalize_cookie_domain",
    "set_auth_cookies",
    "wants_cookie_mode",
    "web_auth_payload",
]
