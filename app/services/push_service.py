"""Push provider abstraction (Phase 02D / Task 10/11).

Cho phép test bằng fake provider — **không gửi push thật** trong test.
Provider mặc định dùng Expo push API với timeout/retry của ``http_client``.
Không log token; chỉ log mã lỗi.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.http_client import HttpError, RetryPolicy, post_json

logger = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
VALID_TOKEN_PREFIXES = ("ExponentPushToken[", "ExpoPushToken[")


def is_valid_expo_token(token: str | None) -> bool:
    if not token or not isinstance(token, str):
        return False
    token = token.strip()
    return token.startswith(VALID_TOKEN_PREFIXES) and token.endswith("]")


@dataclass
class PushResult:
    ok: bool
    error_code: str | None = None
    retryable: bool = False
    #: Ticket Expo trả về (``data.id``) — dùng để kiểm tra receipt sau này.
    #: Không phải token thiết bị, an toàn để lưu trong DB.
    ticket_id: str | None = None


@dataclass
class ReceiptResult:
    """Kết quả tra receipt của một ticket."""

    ticket_id: str
    status: str  # "ok" | "error" | "pending" | "unknown"
    error_code: str | None = None
    retryable: bool = False


class PushProvider(Protocol):
    def send(
        self, token: str, title: str, message: str, data: dict | None = None
    ) -> PushResult: ...

    def get_receipts(self, ticket_ids: list[str]) -> dict[str, ReceiptResult]: ...


class ExpoPushProvider:
    def __init__(self, *, timeout: float = 15.0) -> None:
        self.timeout = timeout

    def send(
        self, token: str, title: str, message: str, data: dict | None = None
    ) -> PushResult:
        if not is_valid_expo_token(token):
            return PushResult(ok=False, error_code="InvalidToken")
        payload = {
            "to": token,
            "title": title,
            "body": message,
            "sound": "default",
            "data": data or {},
        }
        try:
            result = post_json(
                EXPO_PUSH_URL,
                payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                policy=RetryPolicy(
                    max_retries=1,
                    timeout=(5.0, float(self.timeout)),
                ),
            )
        except HttpError as exc:
            logger.warning("Expo push lỗi HTTP status=%s", exc.status_code)
            return PushResult(
                ok=False,
                error_code="HttpError",
                retryable=bool(exc.status_code and exc.status_code >= 500),
            )

        ticket = result.get("data", {}) if isinstance(result, dict) else {}
        if isinstance(ticket, list):
            ticket = ticket[0] if ticket else {}
        if isinstance(ticket, dict) and ticket.get("status") == "ok":
            ticket_id = ticket.get("id")
            return PushResult(
                ok=True,
                ticket_id=str(ticket_id) if ticket_id else None,
            )
        details = ticket.get("details") if isinstance(ticket, dict) else None
        error_code = None
        if isinstance(details, dict):
            error_code = details.get("error")
        logger.warning("Expo từ chối push (error_code=%s)", error_code)
        return PushResult(
            ok=False,
            error_code=str(error_code) if error_code else "Rejected",
            retryable=False,
        )

    def get_receipts(self, ticket_ids: list[str]) -> dict[str, ReceiptResult]:
        """Tra receipt theo batch. Không log token; chỉ log mã lỗi.

        Expo trả ``{"data": {ticketId: {"status": "ok"|"error", ...}}}``.
        Ticket chưa có receipt (gửi chưa đủ lâu) sẽ **không** xuất hiện trong
        ``data`` ⇒ trả ``pending`` để lần sau kiểm tra lại.
        """
        ids = [str(ticket) for ticket in ticket_ids if ticket]
        if not ids:
            return {}
        try:
            result = post_json(
                EXPO_RECEIPTS_URL,
                {"ids": ids},
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                policy=RetryPolicy(
                    max_retries=1,
                    timeout=(5.0, float(self.timeout)),
                ),
            )
        except HttpError as exc:
            logger.warning("Expo receipts lỗi HTTP status=%s", exc.status_code)
            return {
                ticket: ReceiptResult(
                    ticket_id=ticket,
                    status="pending",
                    error_code="HttpError",
                    retryable=True,
                )
                for ticket in ids
            }

        data = result.get("data", {}) if isinstance(result, dict) else {}
        if not isinstance(data, dict):
            data = {}

        receipts: dict[str, ReceiptResult] = {}
        for ticket in ids:
            item = data.get(ticket)
            if not isinstance(item, dict):
                receipts[ticket] = ReceiptResult(ticket_id=ticket, status="pending")
                continue
            details = item.get("details")
            error_code = (
                details.get("error") if isinstance(details, dict) else None
            )
            status = str(item.get("status") or "unknown").lower()
            if status == "ok":
                receipts[ticket] = ReceiptResult(ticket_id=ticket, status="ok")
            else:
                receipts[ticket] = ReceiptResult(
                    ticket_id=ticket,
                    status="error",
                    error_code=str(error_code) if error_code else "Rejected",
                    retryable=False,
                )
        return receipts


_provider: PushProvider | None = None
_provider_lock = threading.Lock()


def get_push_provider() -> PushProvider:
    global _provider
    with _provider_lock:
        if _provider is None:
            _provider = ExpoPushProvider()
        return _provider


def set_push_provider(provider: PushProvider | None) -> None:
    """Dùng trong test để cài fake provider (không gửi ra ngoài)."""
    global _provider
    with _provider_lock:
        _provider = provider


def send_push_result(
    token: str, title: str, message: str, data: dict | None = None
) -> PushResult:
    try:
        return get_push_provider().send(token, title, message, data)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Push provider lỗi (%s)", type(exc).__name__)
        return PushResult(ok=False, error_code="ProviderError", retryable=True)


def send_push(
    token: str, title: str, message: str, data: dict | None = None
) -> bool:
    """Wrapper tương thích code cũ — trả bool."""
    return send_push_result(token, title, message, data).ok


def fetch_push_receipts(ticket_ids: list[str]) -> dict[str, ReceiptResult]:
    """Tra receipt qua provider hiện hành (fake provider khi test)."""
    ids = [str(ticket) for ticket in ticket_ids if ticket]
    if not ids:
        return {}
    provider = get_push_provider()
    getter = getattr(provider, "get_receipts", None)
    if not callable(getter):
        return {
            ticket: ReceiptResult(
                ticket_id=ticket, status="pending", error_code="Unsupported"
            )
            for ticket in ids
        }
    try:
        return getter(ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Push receipts lỗi provider (%s)", type(exc).__name__
        )
        return {
            ticket: ReceiptResult(
                ticket_id=ticket,
                status="pending",
                error_code="ProviderError",
                retryable=True,
            )
            for ticket in ids
        }


__all__ = [
    "ExpoPushProvider",
    "PushProvider",
    "PushResult",
    "ReceiptResult",
    "fetch_push_receipts",
    "get_push_provider",
    "is_valid_expo_token",
    "send_push",
    "send_push_result",
    "set_push_provider",
]
