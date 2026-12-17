"""HTTP client dùng chung cho script đồng bộ (Phase 02D / Task 08).

Đặc điểm:
- Reuse ``requests.Session`` theo thread (connection pool) ⇒ giảm handshake.
- Timeout tường minh (connect, read) — không để request treo vô hạn.
- Retry có giới hạn + exponential backoff + jitter cho lỗi mạng, 429, 5xx.
- Tôn trọng ``Retry-After`` (giây hoặc HTTP-date), có trần cấu hình.
- Không retry 4xx khác 429 (tránh đập nguồn khi request sai).
- Kiểm tra JSON + giới hạn kích thước payload.
- Không log URL có query chứa token/credential; chỉ log host/path và loại lỗi.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_thread_local = threading.local()


class HttpError(RuntimeError):
    """Lỗi HTTP đã được chuẩn hoá (không chứa credential)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class RetryPolicy:
    max_retries: int = 3
    backoff: float = 0.5
    backoff_max: float = 8.0
    retry_after_max: float = 30.0
    timeout: tuple[float, float] = (5.0, 15.0)
    max_json_bytes: int = 5 * 1024 * 1024


def _safe_target(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def reset_http_sessions() -> None:
    """Đóng session của thread hiện tại (dùng cho test/shutdown)."""
    session = getattr(_thread_local, "session", None)
    if session is not None:
        session.close()
        _thread_local.session = None


def _retry_after_seconds(response) -> float:
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return 0.0
    try:
        return max(float(raw), 0.0)
    except ValueError:
        try:
            target = parsedate_to_datetime(raw)
            return max(target.timestamp() - time.time(), 0.0)
        except (TypeError, ValueError, OverflowError):
            return 0.0


def _backoff_delay(attempt: int, policy: RetryPolicy) -> float:
    delay = min(policy.backoff * (2 ** (attempt - 1)), policy.backoff_max)
    # Jitter 0–30% để nhiều worker không retry đồng loạt.
    return delay + random.uniform(0, delay * 0.3)


def request(
    method: str,
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    json_body: Any = None,
    policy: RetryPolicy | None = None,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """Gửi request với retry an toàn; trả ``Response`` đã raise_for_status."""
    settings = get_settings()
    policy = policy or RetryPolicy(
        max_retries=settings.HTTP_MAX_RETRIES,
        backoff=settings.HTTP_RETRY_BACKOFF,
        backoff_max=settings.HTTP_RETRY_BACKOFF_MAX,
        retry_after_max=settings.HTTP_RETRY_AFTER_MAX,
        timeout=(min(5.0, settings.HTTP_TIMEOUT), settings.HTTP_TIMEOUT),
        max_json_bytes=settings.HTTP_MAX_JSON_BYTES,
    )
    client = session or _session()
    target = _safe_target(url)
    last_error: Exception | None = None

    for attempt in range(1, policy.max_retries + 2):
        try:
            response = client.request(
                method,
                url,
                params=params,
                headers=headers,
                json=json_body,
                timeout=policy.timeout,
            )
        except requests.RequestException as exc:
            last_error = exc
            if attempt > policy.max_retries:
                raise HttpError(
                    f"Lỗi kết nối nguồn dữ liệu ({type(exc).__name__})"
                ) from exc
            delay = _backoff_delay(attempt, policy)
            logger.warning(
                "HTTP lỗi %s %s (lần %s/%s, %s) — thử lại sau %.2fs",
                method,
                target,
                attempt,
                policy.max_retries + 1,
                type(exc).__name__,
                delay,
            )
            sleep(delay)
            continue

        status = response.status_code
        if status == 429 or 500 <= status < 600:
            if attempt > policy.max_retries:
                raise HttpError(
                    f"Nguồn dữ liệu trả HTTP {status} sau {attempt} lần thử",
                    status_code=status,
                )
            retry_after = min(
                _retry_after_seconds(response), policy.retry_after_max
            )
            delay = max(retry_after, _backoff_delay(attempt, policy))
            logger.warning(
                "HTTP %s %s %s (lần %s/%s) — thử lại sau %.2fs",
                status,
                method,
                target,
                attempt,
                policy.max_retries + 1,
                delay,
            )
            response.close()
            sleep(delay)
            continue

        if 400 <= status < 500:
            response.close()
            raise HttpError(
                f"Nguồn dữ liệu trả HTTP {status}", status_code=status
            )

        return response

    raise HttpError(
        f"Không gọi được nguồn dữ liệu ({type(last_error).__name__ if last_error else 'unknown'})"
    )


def get_json(
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    policy: RetryPolicy | None = None,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """GET + parse JSON có kiểm tra kích thước/định dạng."""
    settings = get_settings()
    max_bytes = (policy or RetryPolicy()).max_json_bytes
    if policy is None:
        max_bytes = settings.HTTP_MAX_JSON_BYTES
    response = request(
        "GET",
        url,
        params=params,
        headers=headers,
        policy=policy,
        session=session,
        sleep=sleep,
    )
    try:
        content = response.content or b""
        if len(content) > max_bytes:
            raise HttpError("Dữ liệu nguồn vượt quá giới hạn kích thước")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise HttpError("Nguồn dữ liệu trả JSON không hợp lệ") from exc
    finally:
        response.close()


def post_json(
    url: str,
    payload: Any,
    *,
    headers: dict | None = None,
    policy: RetryPolicy | None = None,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """POST JSON (dùng cho push provider) với cùng chính sách retry."""
    settings = get_settings()
    max_bytes = (policy.max_json_bytes if policy else settings.HTTP_MAX_JSON_BYTES)
    response = request(
        "POST",
        url,
        headers=headers,
        json_body=payload,
        policy=policy,
        session=session,
        sleep=sleep,
    )
    try:
        content = response.content or b""
        if len(content) > max_bytes:
            raise HttpError("Phản hồi nguồn vượt quá giới hạn kích thước")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise HttpError("Nguồn dữ liệu trả JSON không hợp lệ") from exc
    finally:
        response.close()


def get_text(
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    policy: RetryPolicy | None = None,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """GET + trả text (dùng cho trang HTML tin tức)."""
    response = request(
        "GET",
        url,
        params=params,
        headers=headers,
        policy=policy,
        session=session,
        sleep=sleep,
    )
    try:
        response.raise_for_status()
        return response.text
    finally:
        response.close()


__all__ = [
    "HttpError",
    "RetryPolicy",
    "get_json",
    "get_text",
    "post_json",
    "request",
    "reset_http_sessions",
]
