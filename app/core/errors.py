"""Xử lý lỗi tập trung & Request ID (Phase 02C — Task 07).

Nguyên tắc:
- **Không bao giờ** trả ``str(exception)``, câu SQL, traceback, đường dẫn file,
  credential hay thông tin người dùng khác cho client.
- Giữ body lỗi dạng ``{"detail": ...}`` để **không phá Mobile App** hiện tại.
- Mọi response đều có header ``X-Request-ID`` để đối chiếu log.
- Mapping HTTP status phù hợp: 400/401/403/404/409/422/429/500/503.
"""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import (
    DBAPIError,
    DataError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.sanitize import (
    GENERIC_DB_ERROR,
    GENERIC_SERVER_ERROR,
    GENERIC_UPSTREAM_ERROR,
)

logger = logging.getLogger("stockmate.errors")
access_logger = logging.getLogger("stockmate.access")

REQUEST_ID_HEADER = "X-Request-ID"


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Gắn ``X-Request-ID`` (nhận từ client nếu hợp lệ, ngược lại sinh mới)."""

    async def dispatch(self, request: Request, call_next):
        incoming = request.headers.get(REQUEST_ID_HEADER, "").strip()
        request_id = (
            incoming
            if incoming and len(incoming) <= 64 and incoming.isprintable()
            else uuid.uuid4().hex
        )
        request.state.request_id = request_id
        started = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - started) * 1000
            access_logger.info(
                "request failed request_id=%s method=%s path=%s duration_ms=%.1f",
                request_id,
                request.method,
                request.url.path,
                duration_ms,
            )
            raise

        duration_ms = (time.perf_counter() - started) * 1000
        response.headers[REQUEST_ID_HEADER] = request_id
        access_logger.info(
            "request request_id=%s method=%s path=%s status=%s duration_ms=%.1f",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        return response


def _request_id(request: Request | None) -> str:
    if request is None:
        return uuid.uuid4().hex
    return getattr(request.state, "request_id", None) or uuid.uuid4().hex


def _json_error(
    request: Request | None,
    status_code: int,
    detail,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    merged_headers = {REQUEST_ID_HEADER: _request_id(request)}
    if headers:
        merged_headers.update(headers)
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail},
        headers=merged_headers,
    )


def install_exception_handlers(app: FastAPI) -> None:
    """Đăng ký handler toàn cục (giữ tương thích response cũ)."""

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException):
        # Giữ nguyên detail/headers (vd 429 + Retry-After, 401 + WWW-Authenticate).
        return _json_error(
            request,
            exc.status_code,
            exc.detail,
            headers=dict(exc.headers or {}),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # Không echo lại giá trị người dùng gửi (có thể là mật khẩu).
        safe_errors = []
        for error in exc.errors():
            safe_errors.append(
                {
                    "loc": list(error.get("loc", [])),
                    "msg": error.get("msg", "Giá trị không hợp lệ"),
                    "type": error.get("type", "value_error"),
                }
            )
        return _json_error(
            request,
            422,
            safe_errors or [{"msg": "Dữ liệu không hợp lệ", "type": "value_error"}],
        )

    @app.exception_handler(OperationalError)
    async def _db_unavailable(request: Request, exc: OperationalError):
        logger.error(
            "DB không khả dụng request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 503, GENERIC_DB_ERROR)

    @app.exception_handler(InterfaceError)
    async def _db_interface(request: Request, exc: InterfaceError):
        logger.error(
            "DB interface lỗi request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 503, GENERIC_DB_ERROR)

    @app.exception_handler(IntegrityError)
    async def _db_integrity(request: Request, exc: IntegrityError):
        logger.warning(
            "Vi phạm ràng buộc DB request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 409, "Dữ liệu bị trùng hoặc vi phạm ràng buộc")

    @app.exception_handler(DataError)
    async def _db_data(request: Request, exc: DataError):
        logger.warning(
            "Dữ liệu không hợp lệ với DB request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 422, "Dữ liệu không hợp lệ")

    @app.exception_handler(SQLAlchemyError)
    async def _db_error(request: Request, exc: SQLAlchemyError):
        logger.error(
            "Lỗi database request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 500, GENERIC_DB_ERROR)

    @app.exception_handler(DBAPIError)
    async def _dbapi_error(request: Request, exc: DBAPIError):
        logger.error(
            "Lỗi driver database request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 503, GENERIC_DB_ERROR)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logger.error(
            "Lỗi không xử lý request_id=%s (loại lỗi: %s)",
            _request_id(request),
            type(exc).__name__,
        )
        return _json_error(request, 500, GENERIC_SERVER_ERROR)


__all__ = [
    "GENERIC_UPSTREAM_ERROR",
    "REQUEST_ID_HEADER",
    "RequestIDMiddleware",
    "install_exception_handlers",
]

