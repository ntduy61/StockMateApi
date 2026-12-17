"""Rate limiter nhẹ, chạy in-process (không cần Redis) — Phase 02B.

Thiết kế cho VPS cấu hình thấp (1 CPU / 2 GB):

- Cửa sổ đếm cố định (fixed window) theo từng khoá, đủ chính xác cho login/proxy.
- **Bộ nhớ có giới hạn**: tối đa ``RATE_LIMIT_MAX_KEYS`` khoá; khoá cũ/rảnh bị đẩy ra
  (LRU) và có TTL để tránh phình RAM.
- **Thread-safe** bằng ``threading.Lock`` (uvicorn/threadpool có thể gọi song song).
- **Không log** email/username thô: khoá được băm SHA-256 trước khi dùng.

Giới hạn đã biết (báo cáo trung thực):
- In-process ⇒ mỗi worker/instance có bộ đếm riêng. Nếu chạy nhiều worker
  (``uvicorn --workers N``) hoặc nhiều instance, giới hạn hiệu dụng = N × limit.
  Khuyến nghị: chạy 1 worker cho API nhỏ, hoặc tăng cường bằng Nginx ``limit_req``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

from fastapi import Request

from app.core.config import get_settings


@dataclass(frozen=True)
class RateLimitResult:
    """Kết quả kiểm tra giới hạn."""

    allowed: bool
    limit: int
    remaining: int
    retry_after: int  # giây tới khi cửa sổ reset (chỉ có ý nghĩa khi bị chặn)

    def as_headers(self) -> dict[str, str]:
        headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(self.remaining, 0)),
        }
        if not self.allowed:
            headers["Retry-After"] = str(max(self.retry_after, 1))
        return headers


@dataclass
class _Bucket:
    count: int
    window_start: float  # giây kể từ lúc khởi tạo (monotonic)
    last_seen: float


class SlidingWindowLimiter:
    """Bộ đếm cửa sổ cố định, bộ nhớ giới hạn, thread-safe."""

    def __init__(self, max_keys: int = 20000, key_ttl_seconds: int = 900) -> None:
        self._buckets: "OrderedDict[str, _Bucket]" = OrderedDict()
        self._lock = threading.Lock()
        self._max_keys = int(max_keys)
        self._key_ttl = int(key_ttl_seconds)
        self._start = time.monotonic()

    def _now(self) -> float:
        return time.monotonic()

    def _evict_locked(self, now: float) -> None:
        # Xoá khoá rảnh quá TTL (quét phần đầu OrderedDict).
        while self._buckets:
            key, bucket = next(iter(self._buckets.items()))
            if now - bucket.last_seen <= self._key_ttl:
                break
            self._buckets.popitem(last=False)

    def _bucket_locked(self, key: str, window: int, now: float) -> _Bucket:
        bucket = self._buckets.get(key)
        if bucket is None or (now - bucket.window_start) >= window:
            bucket = _Bucket(count=0, window_start=now, last_seen=now)
            self._buckets[key] = bucket
        else:
            bucket.last_seen = now
        self._buckets.move_to_end(key)
        # Giới hạn bộ nhớ: đẩy khoá cũ nhất khi vượt trần.
        while len(self._buckets) > self._max_keys:
            self._buckets.popitem(last=False)
        return bucket

    @staticmethod
    def _retry_after(bucket: _Bucket, window: int, now: float) -> int:
        remaining = window - (now - bucket.window_start)
        return max(int(remaining) + (1 if remaining % 1 else 0), 1)

    # -------------------------------------------------------------------- public
    def peek(self, key: str, limit: int, window: int) -> RateLimitResult:
        """Xem trạng thái hiện tại mà **không** tăng bộ đếm."""
        now = self._now()
        with self._lock:
            self._evict_locked(now)
            bucket = self._bucket_locked(key, window, now)
            blocked = bucket.count >= limit
            return RateLimitResult(
                allowed=not blocked,
                limit=limit,
                remaining=max(limit - bucket.count, 0),
                retry_after=self._retry_after(bucket, window, now) if blocked else 0,
            )

    def hit(self, key: str, limit: int, window: int) -> RateLimitResult:
        """Tăng bộ đếm rồi trả kết quả (dùng cho request-count limit)."""
        now = self._now()
        with self._lock:
            self._evict_locked(now)
            bucket = self._bucket_locked(key, window, now)
            bucket.count += 1
            allowed = bucket.count <= limit
            return RateLimitResult(
                allowed=allowed,
                limit=limit,
                remaining=max(limit - bucket.count, 0),
                retry_after=self._retry_after(bucket, window, now) if not allowed else 0,
            )

    def record_failure(self, key: str, limit: int, window: int) -> RateLimitResult:
        """Ghi nhận 1 lần thất bại (login sai) — chặn khi đã đủ ``limit``."""
        now = self._now()
        with self._lock:
            self._evict_locked(now)
            bucket = self._bucket_locked(key, window, now)
            bucket.count += 1
            blocked = bucket.count > limit
            return RateLimitResult(
                allowed=not blocked,
                limit=limit,
                remaining=max(limit - bucket.count, 0),
                retry_after=self._retry_after(bucket, window, now) if blocked else 0,
            )

    def reset(self, key: str) -> None:
        """Xoá bộ đếm (dùng sau khi đăng nhập thành công)."""
        with self._lock:
            self._buckets.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)


# ---------------------------------------------------------------------- helpers
def hash_identity(value: str | None) -> str:
    """Băm định danh (username/email) — KHÔNG dùng giá trị thô làm khoá/log."""
    normalized = (value or "").strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def get_client_ip(request: Request) -> str:
    """Lấy IP client an toàn (Phase 02C).

    - Mặc định dùng ``request.client.host`` (không tin header).
    - Chỉ đọc ``X-Forwarded-For`` khi ``TRUST_PROXY_HEADERS=true`` **và** peer kết nối
      nằm trong ``TRUSTED_PROXY_IPS`` (mặc định loopback).
    - Lấy hop **phải nhất** — giá trị do proxy gần nhất thêm vào. Nhờ vậy client tự
      gửi ``X-Forwarded-For: 1.2.3.4`` không thể giả IP (Nginx append sẽ đặt IP thật
      ở cuối; nếu Nginx dùng ``$remote_addr`` thì header chỉ còn 1 giá trị).
    - Giá trị không phải IP hợp lệ bị bỏ qua.
    """
    settings = get_settings()
    peer = request.client.host if request.client and request.client.host else None

    if settings.TRUST_PROXY_HEADERS and _is_trusted_proxy(
        peer, settings.trusted_proxy_ips
    ):
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            for candidate in reversed(hops):
                normalized = _normalize_ip(candidate)
                if normalized:
                    return normalized
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            normalized = _normalize_ip(real_ip)
            if normalized:
                return normalized

    return peer or "unknown"


def _normalize_ip(value: str) -> str | None:
    """Chuẩn hoá IP; trả ``None`` nếu không hợp lệ (chống header rác/giả mạo)."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def _is_trusted_proxy(peer: str | None, trusted: tuple[str, ...]) -> bool:
    """Peer có nằm trong danh sách proxy tin cậy (hỗ trợ CIDR)?"""
    if not peer:
        return False
    normalized = _normalize_ip(peer)
    if normalized is None:
        return False
    if normalized.lower() in {item.lower() for item in trusted if item}:
        return True
    peer_ip = ipaddress.ip_address(normalized)
    for item in trusted:
        item = (item or "").strip()
        if "/" not in item:
            continue
        try:
            if peer_ip in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


# ------------------------------------------------------------------ singletons
def _build_limiter() -> SlidingWindowLimiter:
    settings = get_settings()
    return SlidingWindowLimiter(
        max_keys=settings.RATE_LIMIT_MAX_KEYS,
        key_ttl_seconds=settings.RATE_LIMIT_KEY_TTL_SECONDS,
    )


_limiter: SlidingWindowLimiter | None = None
_limiter_lock = threading.Lock()


def get_limiter() -> SlidingWindowLimiter:
    """Trả về limiter dùng chung cho tiến trình (khởi tạo lười)."""
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = _build_limiter()
    return _limiter


def reset_limiter_singleton() -> None:
    """Xoá singleton (dùng cho test)."""
    global _limiter
    with _limiter_lock:
        _limiter = None


__all__ = [
    "RateLimitResult",
    "SlidingWindowLimiter",
    "get_client_ip",
    "get_limiter",
    "hash_identity",
    "reset_limiter_singleton",
]
