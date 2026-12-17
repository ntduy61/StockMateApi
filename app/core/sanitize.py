"""Tiện ích che (mask) dữ liệu nhạy cảm và xử lý lỗi an toàn.

Dùng cho logging phía server và cho response trả về client.
Nguyên tắc: **không bao giờ** đưa ``str(exception)`` của database/SQL ra client,
và **không bao giờ** ghi token / email / header Authorization vào log.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

#: Thông báo lỗi chung — client chỉ nhận nội dung này.
GENERIC_SERVER_ERROR = "Đã xảy ra lỗi hệ thống. Vui lòng thử lại sau."
GENERIC_DB_ERROR = "Không thể xử lý yêu cầu với cơ sở dữ liệu."
GENERIC_UPSTREAM_ERROR = "Không thể tải dữ liệu từ máy chủ nguồn."

_SENSITIVE_HEADERS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
)


def mask_secret(value: Any, visible_tail: int = 4) -> str:
    """Che một secret/token, chỉ giữ tối đa ``visible_tail`` ký tự cuối."""
    if value is None:
        return "***"
    text = str(value)
    if not text:
        return "***"
    if len(text) <= visible_tail:
        return "***"
    return f"***{text[-visible_tail:]}"


def mask_token(value: Any) -> str:
    """Che Expo push token / JWT / API key."""
    return mask_secret(value, visible_tail=4)


def mask_email(value: Any) -> str:
    """Che email: ``nguyenvana@example.com`` → ``n***@example.com``."""
    if not value:
        return "***"
    text = str(value)
    if "@" not in text:
        return mask_secret(text)
    local, _, domain = text.partition("@")
    if not local:
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


def redact_headers(headers: Any) -> dict[str, str]:
    """Trả về bản sao header đã che các header nhạy cảm."""
    if not headers:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        return {}

    redacted: dict[str, str] = {}
    for key, value in items:
        if str(key).lower() in _SENSITIVE_HEADERS:
            redacted[str(key)] = mask_secret(value)
        else:
            redacted[str(key)] = str(value)
    return redacted


def redact_url(url: Any) -> str:
    """Bỏ query/fragment của URL trước khi ghi log (tránh lộ token trong query)."""
    if not url:
        return "***"
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "***"
    host = parts.hostname or ""
    if not host:
        return "***"
    safe = f"{parts.scheme}://{host}"
    if parts.port:
        safe = f"{safe}:{parts.port}"
    safe = f"{safe}{parts.path}"
    if parts.query:
        safe = f"{safe}?<redacted>"
    return safe


def safe_exception_detail(exc: BaseException | None, fallback: str = GENERIC_SERVER_ERROR) -> str:
    """Luôn trả về ``fallback`` — không bao giờ trả nội dung exception cho client."""
    return fallback


def log_exception(
    logger: logging.Logger,
    context: str,
    exc: BaseException | None = None,
    *,
    include_traceback: bool = False,
) -> None:
    """Ghi log lỗi **an toàn**: chỉ tên class exception, không có message/SQL.

    ``include_traceback=True`` chỉ nên dùng khi DEBUG ở môi trường development.
    """
    exc_type = type(exc).__name__ if exc is not None else "UnknownError"
    if include_traceback and exc is not None:
        logger.error("%s (loại lỗi: %s)", context, exc_type, exc_info=exc)
    else:
        logger.error("%s (loại lỗi: %s)", context, exc_type)


__all__ = [
    "GENERIC_DB_ERROR",
    "GENERIC_SERVER_ERROR",
    "GENERIC_UPSTREAM_ERROR",
    "log_exception",
    "mask_email",
    "mask_secret",
    "mask_token",
    "redact_headers",
    "redact_url",
    "safe_exception_detail",
]
