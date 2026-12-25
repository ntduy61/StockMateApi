"""Security headers cho StockMate API (TASK 03 — WEB10).

Bổ sung các header phòng thủ cơ bản cho **mọi** response của API. Không đổi
endpoint, không đổi body ⇒ tương thích hoàn toàn với Android.

- ``X-Content-Type-Options: nosniff`` — chặn đoán kiểu MIME.
- ``X-Frame-Options: DENY`` + ``frame-ancestors 'none'`` — chống clickjacking.
- ``Referrer-Policy: no-referrer`` — không rò URL/query sang nguồn khác.
- ``Cross-Origin-Opener-Policy: same-origin`` — cô lập browsing context.
- ``Permissions-Policy`` — tắt các API trình duyệt không dùng.
- ``Cache-Control: no-store`` cho endpoint xác thực/cá nhân (``/api/auth/*`,
  ``/api/notifications``, ``/api/price-alerts``, ``/api/watchlist``,
  ``/api/portfolio``) ⇒ trình duyệt/proxy không lưu dữ liệu nhạy cảm.
- ``Strict-Transport-Security`` chỉ gửi khi request là HTTPS (production).
- ``Content-Security-Policy`` dạng chặt (``default-src 'none'``) cho API JSON.

Lưu ý: ``PublicCacheMiddleware`` có thể bỏ qua các path riêng tư (đã whitelist
GET công khai) nên header ``no-store`` không bị cache đè.
"""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.config import get_settings

#: Tiền tố endpoint chứa dữ liệu riêng tư ⇒ không được cache.
NO_STORE_PREFIXES = (
    "/api/auth",
    # ADMIN01: số liệu quản trị chỉ dành cho admin ⇒ trình duyệt/proxy không lưu.
    "/api/admin",
    "/api/notifications",
    "/api/price-alerts",
    "/api/watchlist",
    "/api/portfolio",
)

#: CSP tối thiểu cho API JSON (không có HTML nào được phục vụ ở production vì
#: /docs bị tắt). `default-src 'none'` chặn mọi tài nguyên nếu bị diễn giải sai.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    settings = get_settings()
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return forwarded == "https"
    return False


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Gắn bộ header bảo mật cho mọi response."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        response: Response = await call_next(request)
        headers = response.headers

        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        headers.setdefault("Cross-Origin-Resource-Policy", "same-site")
        headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        headers.setdefault("Content-Security-Policy", API_CSP)

        path = request.url.path
        if path.startswith("/docs") or path.startswith("/redoc"):
            # Swagger/ReDoc dùng script/style nội tuyến — chỉ tồn tại ở môi trường
            # bật ENABLE_DOCS (production đã tắt) ⇒ không áp CSP chặt cho tài liệu.
            del headers["Content-Security-Policy"]
        if path.startswith(NO_STORE_PREFIXES):
            headers["Cache-Control"] = "no-store"
            headers["Pragma"] = "no-cache"
            response.headers["Vary"] = _append_vary(response.headers.get("Vary"), "Cookie")

        if _is_https(request):
            headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )

        return response


def _append_vary(current: str | None, value: str) -> str:
    existing = [item.strip() for item in (current or "").split(",") if item.strip()]
    if value not in existing:
        existing.append(value)
    return ", ".join(existing)


__all__ = ["API_CSP", "NO_STORE_PREFIXES", "SecurityHeadersMiddleware"]
