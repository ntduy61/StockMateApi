"""Xác thực riêng cho StockMateCollector (ADMIN05A / TASK 02).

Nguyên tắc:

- **Credential riêng, thu hồi được**: mỗi collector có 1 ``collector_id``. Khoá
  bí mật được **suy ra** từ ``COLLECTOR_MASTER_KEY`` (chỉ nằm trong ``.env`` API
  chính, không bao giờ gửi xuống collector) bằng
  ``HMAC-SHA256(master, "stockmate-collector:" + collector_id)``. Database chỉ lưu
  metadata (``collector_credentials``) — không lưu secret; thu hồi bằng cách tắt
  bản ghi (``is_active=0`` / ``revoked_at``).
- **Không dùng JWT admin**: collector không có token quản trị; header
  ``Authorization: Bearer <jwt>`` không được chấp nhận cho endpoint collector.
- **Chống replay**: timestamp trong cửa sổ ``COLLECTOR_SIGNATURE_TOLERANCE_SECONDS``
  + nonce duy nhất theo collector (bảng ``collector_request_nonces``, UNIQUE).
- **Chữ ký**: ``HMAC-SHA256(secret, canonical)`` với canonical =
  ``METHOD\\nPATH\\nTIMESTAMP\\nNONCE\\nSHA256(body_hex)``; so sánh
  ``hmac.compare_digest``.
- **Giới hạn tần suất** theo collector id (limiter in-process sẵn có, không cần Redis).
- Không log secret/chữ ký; log lý do từ chối ở mức warning.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import re
from typing import Any, Mapping

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.rate_limit import get_limiter

logger = logging.getLogger(__name__)

HEADER_ID = "X-Collector-Id"
HEADER_TIMESTAMP = "X-Collector-Timestamp"
HEADER_NONCE = "X-Collector-Nonce"
HEADER_SIGNATURE = "X-Collector-Signature"

_MASTER_CONTEXT = "stockmate-collector:"
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SIGNATURE_RE = re.compile(r"^[0-9a-f]{64}$")

AUTH_ERROR_DETAIL = "Xác thực collector thất bại"


@dataclass(frozen=True)
class CollectorContext:
    """Thông tin collector đã xác thực cho 1 request."""

    collector_id: str
    name: str | None
    body: bytes
    nonce: str
    timestamp: int


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def derive_collector_secret(master_key: str, collector_id: str) -> str:
    """Suy ra khoá riêng cho collector (hex 64 ký tự) từ master key."""
    key_material = (master_key or "").strip().encode("utf-8")
    message = f"{_MASTER_CONTEXT}{str(collector_id).strip()}".encode("utf-8")
    return hmac.new(key_material, message, hashlib.sha256).hexdigest()


def canonical_request(
    *, method: str, path: str, timestamp: str, nonce: str, body: bytes
) -> str:
    """Chuỗi canonical để ký (không chứa secret)."""
    body_hash = hashlib.sha256(body or b"").hexdigest()
    return "\n".join(
        [
            str(method or "").upper(),
            str(path or ""),
            str(timestamp or ""),
            str(nonce or ""),
            body_hash,
        ]
    )


def sign_request(
    secret: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    """Tính chữ ký HMAC-SHA256 (hex) cho request collector."""
    payload = canonical_request(
        method=method, path=path, timestamp=timestamp, nonce=nonce, body=body
    )
    return hmac.new(
        str(secret).encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def verify_signature(
    secret: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    signature: str,
) -> bool:
    expected = sign_request(
        secret,
        method=method,
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
    )
    return hmac.compare_digest(expected, str(signature or "").strip().lower())


def get_active_credential(db: Session, collector_id: str) -> dict[str, Any] | None:
    """Bản ghi credential còn hiệu lực (chưa bị thu hồi)."""
    row = (
        db.execute(
            text(
                "SELECT collector_id, name, is_active, revoked_at "
                "FROM collector_credentials WHERE collector_id = :cid LIMIT 1"
            ),
            {"cid": collector_id},
        )
        .mappings()
        .first()
    )
    if not row:
        return None
    if not int(row["is_active"] or 0) or row["revoked_at"] is not None:
        return None
    return dict(row)


def _utc_naive_from_ts(value: int) -> datetime:
    return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)


def consume_nonce(
    db: Session,
    *,
    collector_id: str,
    nonce: str,
    now: datetime,
    ttl_seconds: int,
) -> bool:
    """Ghi nhận nonce (chống replay). Trả ``False`` nếu nonce đã dùng."""
    try:
        db.execute(
            text(
                "DELETE FROM collector_request_nonces "
                "WHERE collector_id = :cid AND expires_at < :now"
            ),
            {"cid": collector_id, "now": now},
        )
        db.execute(
            text(
                "INSERT INTO collector_request_nonces "
                "(collector_id, nonce, created_at, expires_at) "
                "VALUES (:cid, :nonce, :now, :expires)"
            ),
            {
                "cid": collector_id,
                "nonce": nonce,
                "now": now,
                "expires": now + timedelta(seconds=max(1, int(ttl_seconds))),
            },
        )
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False
    except SQLAlchemyError:
        db.rollback()
        raise


def touch_credential(db: Session, collector_id: str, ip: str | None) -> None:
    """Cập nhật lần cuối collector gọi API (không chứa secret)."""
    try:
        db.execute(
            text(
                "UPDATE collector_credentials "
                "SET last_seen_at = :now, last_ip = :ip "
                "WHERE collector_id = :cid"
            ),
            {
                "now": utcnow_naive(),
                "ip": (ip or "")[:64] or None,
                "cid": collector_id,
            },
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.debug("Không cập nhật được last_seen cho collector %s", collector_id)


def _auth_failed(reason: str) -> HTTPException:
    logger.warning("Collector auth bị từ chối: %s", reason)
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail=AUTH_ERROR_DETAIL
    )


def enforce_rate_limit(collector_id: str) -> None:
    settings = get_settings()
    limiter = get_limiter()
    result = limiter.hit(
        f"collector:{collector_id}",
        settings.COLLECTOR_RATE_LIMIT_PER_MINUTE,
        60,
    )
    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Collector gửi quá nhiều yêu cầu. Vui lòng thử lại sau.",
            headers={"Retry-After": str(max(result.retry_after, 1))},
        )


def authenticate_collector(
    db: Session,
    *,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    now: datetime | None = None,
) -> CollectorContext:
    """Xác thực request collector (header + HMAC + timestamp + nonce + rate limit)."""
    settings = get_settings()
    if not settings.COLLECTOR_API_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    collector_id = (headers.get(HEADER_ID) or "").strip()
    timestamp_raw = (headers.get(HEADER_TIMESTAMP) or "").strip()
    nonce = (headers.get(HEADER_NONCE) or "").strip()
    signature = (headers.get(HEADER_SIGNATURE) or "").strip().lower()

    if not collector_id or not _ID_RE.match(collector_id):
        raise _auth_failed("thiếu/sai X-Collector-Id")
    if not timestamp_raw or not timestamp_raw.isdigit():
        raise _auth_failed("thiếu/sai X-Collector-Timestamp")
    if not _NONCE_RE.match(nonce):
        raise _auth_failed("thiếu/sai X-Collector-Nonce")
    if not _SIGNATURE_RE.match(signature):
        raise _auth_failed("thiếu/sai X-Collector-Signature")

    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    timestamp = int(timestamp_raw)
    tolerance = settings.COLLECTOR_SIGNATURE_TOLERANCE_SECONDS
    try:
        request_time = _utc_naive_from_ts(timestamp)
    except (OverflowError, OSError, ValueError):
        raise _auth_failed("timestamp ngoài phạm vi")
    if abs((stamp - request_time).total_seconds()) > tolerance:
        raise _auth_failed("timestamp ngoài cửa sổ cho phép")

    credential = get_active_credential(db, collector_id)
    if credential is None:
        raise _auth_failed("collector không tồn tại hoặc đã bị thu hồi")

    master_key = (settings.COLLECTOR_MASTER_KEY or "").strip()
    if len(master_key) < 32:
        # Feature flag bật nhưng thiếu master key ⇒ cấu hình sai, không cho qua.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Collector API chưa được cấu hình đầy đủ",
        )
    secret = derive_collector_secret(master_key, collector_id)
    if not verify_signature(
        secret,
        method=method,
        path=path,
        timestamp=timestamp_raw,
        nonce=nonce,
        body=body,
        signature=signature,
    ):
        raise _auth_failed("chữ ký HMAC không khớp")

    # Chỉ ghi nonce SAU khi chữ ký hợp lệ (tránh kẻ tấn công đốt nonce).
    if not consume_nonce(
        db,
        collector_id=collector_id,
        nonce=nonce,
        now=stamp,
        ttl_seconds=tolerance * 2,
    ):
        raise _auth_failed("nonce đã được sử dụng (replay)")

    enforce_rate_limit(collector_id)
    return CollectorContext(
        collector_id=collector_id,
        name=credential.get("name"),
        body=body,
        nonce=nonce,
        timestamp=timestamp,
    )


__all__ = [
    "AUTH_ERROR_DETAIL",
    "CollectorContext",
    "HEADER_ID",
    "HEADER_NONCE",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "authenticate_collector",
    "canonical_request",
    "consume_nonce",
    "derive_collector_secret",
    "enforce_rate_limit",
    "get_active_credential",
    "sign_request",
    "touch_credential",
    "utcnow_naive",
    "verify_signature",
]
