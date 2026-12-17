"""Cache TTL in-process cho dữ liệu công khai (Phase 02D / Task 05).

Thiết kế có chủ đích **không dùng Redis** (VPS 1 CPU / 2 GB):
- Chỉ cache dữ liệu **công khai** (không token, không dữ liệu cá nhân).
- Giới hạn số entry + bộ nhớ ước lượng ⇒ không phình RAM.
- TTL tuyệt đối, thread-safe, chống cache stampede bằng lock theo key.
- Không cache exception/HTTP 5xx: factory ném lỗi ⇒ không ghi cache.
- Stale-if-error **chỉ khi endpoint chủ động bật** (dữ liệu công khai, không dùng
  cho giá realtime hay nghiệp vụ cần chính xác tức thời).

Giới hạn đã biết: cache nằm trong từng process. Khi chạy nhiều Uvicorn worker,
mỗi worker có cache riêng ⇒ hit ratio thấp hơn và dữ liệu có thể lệch nhau trong
tối đa TTL. Với VPS 1 CPU, khuyến nghị **1 worker** (xem
`14_VPS_OPTIMIZATION_GUIDE.md`). Chỉ cân nhắc Redis ở phase sau nếu thật cần.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_MAX_ENTRIES = 512
DEFAULT_MAX_BYTES = 8 * 1024 * 1024  # 8 MB ước lượng


def _estimate_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return sys.getsizeof(value)


def build_cache_key(namespace: str, **params: Any) -> str:
    """Tạo cache key đầy đủ (symbol, exchange, query, page, filter...) ổn định."""
    parts: list[str] = [str(namespace)]
    for name in sorted(params):
        value = params[name]
        if value is None:
            continue
        if isinstance(value, (list, tuple, set, dict)):
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            normalized = "h:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        else:
            normalized = str(value).strip()
        if normalized == "":
            continue
        parts.append(f"{name}={normalized}")
    return "|".join(parts)


@dataclass
class CacheEntry:
    value: Any
    created_at: float
    expires_at: float
    stale_until: float
    size: int


@dataclass
class CacheLookup:
    value: Any
    status: str  # "hit" | "miss" | "stale"
    age_seconds: float = 0.0

    @property
    def hit(self) -> bool:
        return self.status == "hit"

    @property
    def stale(self) -> bool:
        return self.status == "stale"


@dataclass
class CacheStats:
    entries: int = 0
    approx_bytes: int = 0
    hits: int = 0
    misses: int = 0
    stale_hits: int = 0
    evictions: int = 0
    expirations: int = 0
    errors: int = 0
    key_locks: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "entries": self.entries,
            "approx_bytes": self.approx_bytes,
            "hits": self.hits,
            "misses": self.misses,
            "stale_hits": self.stale_hits,
            "evictions": self.evictions,
            "expirations": self.expirations,
            "errors": self.errors,
            "key_locks": self.key_locks,
        }

    @property
    def hit_ratio(self) -> float:
        total = self.hits + self.misses
        return round(self.hits / total, 4) if total else 0.0


class TTLCache:
    """Cache TTL thread-safe, giới hạn entry + bộ nhớ, chống stampede."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries phải > 0")
        if max_bytes <= 0:
            raise ValueError("max_bytes phải > 0")
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._entries: "OrderedDict[str, CacheEntry]" = OrderedDict()
        self._key_locks: dict[str, threading.Lock] = {}
        self._hits = 0
        self._misses = 0
        self._stale_hits = 0
        self._evictions = 0
        self._expirations = 0
        self._errors = 0
        self._approx_bytes = 0

    def _get_locked(self, key: str, now: float) -> tuple[CacheEntry | None, bool]:
        entry = self._entries.get(key)
        if entry is None:
            return None, False
        if now >= entry.expires_at:
            if now < entry.stale_until:
                return entry, True
            self._entries.pop(key, None)
            self._approx_bytes -= entry.size
            self._expirations += 1
            return None, False
        self._entries.move_to_end(key)
        return entry, False

    def _evict_until_fits(self, incoming_size: int) -> None:
        while self._entries and (
            len(self._entries) + 1 > self.max_entries
            or self._approx_bytes + incoming_size > self.max_bytes
        ):
            _old_key, old_entry = self._entries.popitem(last=False)
            self._approx_bytes -= old_entry.size
            self._evictions += 1

    def _lock_for_key(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                if len(self._key_locks) > self.max_entries * 2:
                    self._key_locks.clear()
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def get(self, key: str) -> CacheLookup | None:
        now = self._clock()
        with self._lock:
            entry, is_stale = self._get_locked(key, now)
            if entry is None:
                return None
            age = max(now - entry.created_at, 0.0)
            if is_stale:
                self._stale_hits += 1
                return CacheLookup(value=entry.value, status="stale", age_seconds=age)
            self._hits += 1
            return CacheLookup(value=entry.value, status="hit", age_seconds=age)

    def set(
        self,
        key: str,
        value: Any,
        *,
        ttl: float,
        stale_ttl: float = 0.0,
    ) -> None:
        if ttl <= 0:
            raise ValueError("ttl phải > 0")
        now = self._clock()
        size = _estimate_size(value)
        if size > self.max_bytes:
            logger.debug("Bỏ cache key=%s vì size=%s > max_bytes", key, size)
            return
        entry = CacheEntry(
            value=value,
            created_at=now,
            expires_at=now + float(ttl),
            stale_until=now + float(ttl) + max(float(stale_ttl), 0.0),
            size=size,
        )
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._approx_bytes -= old.size
            self._evict_until_fits(size)
            self._entries[key] = entry
            self._approx_bytes += size

    def get_or_set(
        self,
        key: str,
        factory: Callable[[], Any],
        *,
        ttl: float,
        stale_ttl: float = 0.0,
        serve_stale_on_error: bool = False,
    ) -> CacheLookup:
        """Trả cache hoặc gọi ``factory`` đúng một lần mỗi key (chống stampede)."""
        found = self.get(key)
        if found is not None and not found.stale:
            return found

        key_lock = self._lock_for_key(key)
        with key_lock:
            found = self.get(key)
            if found is not None and not found.stale:
                return found

            try:
                value = factory()
            except Exception:
                with self._lock:
                    self._errors += 1
                if serve_stale_on_error and found is not None and found.stale:
                    logger.warning("Nguồn dữ liệu lỗi, dùng stale cache key=%s", key)
                    return found
                raise

            if value is None:
                with self._lock:
                    self._misses += 1
                return CacheLookup(value=None, status="miss")

            self.set(key, value, ttl=ttl, stale_ttl=stale_ttl)
            with self._lock:
                self._misses += 1
            return CacheLookup(value=value, status="miss")

    def record_miss(self) -> None:
        """Ghi nhận miss khi caller tự quản lý get/set (vd middleware)."""
        with self._lock:
            self._misses += 1

    def invalidate(self, prefix: str) -> int:
        with self._lock:
            keys = [key for key in self._entries if key.startswith(prefix)]
            for key in keys:
                entry = self._entries.pop(key)
                self._approx_bytes -= entry.size
            return len(keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._key_locks.clear()
            self._approx_bytes = 0

    def stats(self) -> CacheStats:
        with self._lock:
            return CacheStats(
                entries=len(self._entries),
                approx_bytes=max(self._approx_bytes, 0),
                hits=self._hits,
                misses=self._misses,
                stale_hits=self._stale_hits,
                evictions=self._evictions,
                expirations=self._expirations,
                errors=self._errors,
                key_locks=len(self._key_locks),
            )


_cache: TTLCache | None = None
_cache_lock = threading.Lock()


def get_cache() -> TTLCache:
    global _cache
    with _cache_lock:
        if _cache is None:
            from app.core.config import get_settings

            settings = get_settings()
            _cache = TTLCache(
                max_entries=settings.CACHE_MAX_ENTRIES,
                max_bytes=settings.CACHE_MAX_BYTES,
            )
        return _cache


def reset_cache() -> None:
    global _cache
    with _cache_lock:
        if _cache is not None:
            _cache.clear()
        _cache = None


def cache_headers(response, lookup: CacheLookup, ttl: float) -> None:
    """Gắn header minh bạch trạng thái cache; không đổi body API cũ."""
    if response is None:
        return
    response.headers["X-Cache"] = lookup.status.upper()
    response.headers["X-Cache-Age"] = f"{lookup.age_seconds:.0f}"
    if lookup.stale:
        response.headers["Warning"] = '110 - "Response is Stale"'
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
    else:
        response.headers["Cache-Control"] = f"public, max-age={int(max(ttl, 0))}"


def cached_public(
    response,
    key: str,
    ttl: float,
    factory: Callable[[], Any],
    *,
    stale_ttl: float = 0,
    serve_stale_on_error: bool = False,
) -> Any:
    """Wrapper cho endpoint công khai: cache + header, tôn trọng CACHE_ENABLED.

    Tuyệt đối không dùng cho endpoint trả dữ liệu cá nhân (xem test isolation).
    """
    from app.core.config import get_settings

    if not get_settings().CACHE_ENABLED:
        return factory()

    lookup = get_cache().get_or_set(
        key,
        factory,
        ttl=ttl,
        stale_ttl=stale_ttl,
        serve_stale_on_error=serve_stale_on_error,
    )
    cache_headers(response, lookup, ttl)
    return lookup.value


__all__ = [
    "CacheLookup",
    "CacheStats",
    "TTLCache",
    "build_cache_key",
    "cache_headers",
    "cached_public",
    "get_cache",
    "reset_cache",
]
