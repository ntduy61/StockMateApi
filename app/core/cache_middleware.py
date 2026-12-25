"""Middleware cache HTTP cho endpoint công khai (Phase 02D / Task 05).

- Giữ nguyên body/contract; chỉ thêm header `X-Cache*`.
- Cache key = path + toàn bộ query ⇒ tự gồm symbol/exchange/page/filter.
- Chỉ áp dụng allowlist công khai; request có Authorization/Cookie bị bỏ qua.
- Không cache 4xx/5xx, payload có `error` hoặc `Success=false`.
- Lock async theo key chống stampede; stale-if-error chỉ cho dữ liệu công khai
  tài chính, không cho realtime.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.cache import build_cache_key, get_cache
from app.core.config import get_settings

logger = logging.getLogger(__name__)

DENY_PREFIXES = (
    "/api/auth",
    "/api/admin",
    "/api/notifications",
    "/api/portfolio",
    "/api/watchlist",
    "/api/price-alerts",
    "/api/push",
    "/api/sync-logs",
    "/api/health",
    "/api/store",
    # ADMIN05A — endpoint collector luôn xác thực HMAC, không cache công khai.
    "/api/collector",
)


@dataclass(frozen=True)
class CacheRule:
    pattern: re.Pattern[str]
    ttl_setting: str
    allow_stale: bool = False


_RULES: tuple[CacheRule, ...] = (
    CacheRule(re.compile(r"^/api/stocks/[^/]+/realtime$"), "CACHE_TTL_REALTIME"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/market_info$"), "CACHE_TTL_MARKET"),
    CacheRule(re.compile(r"^/api/StockMarket$"), "CACHE_TTL_MARKET"),
    CacheRule(re.compile(r"^/api/StockMarketBoard$"), "CACHE_TTL_MARKET"),
    CacheRule(re.compile(r"^/api/stocks_top10$"), "CACHE_TTL_TOP10"),
    CacheRule(re.compile(r"^/api/stocks_market_map$"), "CACHE_TTL_MARKET_MAP"),
    CacheRule(re.compile(r"^/api/market/index-history$"), "CACHE_TTL_PRICE_HISTORY"),
    CacheRule(
        re.compile(r"^/api/stocks/[^/]+/financial_index$"),
        "CACHE_TTL_FINANCIAL",
        allow_stale=True,
    ),
    CacheRule(
        re.compile(r"^/api/stocks/[^/]+/financial_indicators$"),
        "CACHE_TTL_FINANCIAL",
        allow_stale=True,
    ),
    CacheRule(
        re.compile(r"^/api/stocks/[^/]+/report_sumary$"),
        "CACHE_TTL_FINANCIAL",
        allow_stale=True,
    ),
    CacheRule(
        re.compile(r"^/api/stocks/[^/]+/financials$"),
        "CACHE_TTL_FINANCIAL",
        allow_stale=True,
    ),
    CacheRule(
        re.compile(r"^/api/stocks/[^/]+/valuation(?:/latest)?$"),
        "CACHE_TTL_FINANCIAL",
        allow_stale=True,
    ),
    CacheRule(re.compile(r"^/api/stock-filters/metrics$"), "CACHE_TTL_FINANCIAL"),
    CacheRule(re.compile(r"^/api/stock-filters/search$"), "CACHE_TTL_STOCK_LIST"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/price-history$"), "CACHE_TTL_PRICE_HISTORY"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/prices$"), "CACHE_TTL_PRICE_HISTORY"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/price/latest$"), "CACHE_TTL_PRICE_HISTORY"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/ownership$"), "CACHE_TTL_STOCK_PROFILE"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/foreign-trading$"), "CACHE_TTL_STOCK_PROFILE"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/documents$"), "CACHE_TTL_STOCK_PROFILE"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/list_ceo$"), "CACHE_TTL_STOCK_PROFILE"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+/events$"), "CACHE_TTL_NEWS"),
    CacheRule(re.compile(r"^/api/events$"), "CACHE_TTL_NEWS"),
    CacheRule(re.compile(r"^/api/news-categories$"), "CACHE_TTL_NEWS_CATEGORIES"),
    CacheRule(re.compile(r"^/api/news(?:/\d+)?$"), "CACHE_TTL_NEWS"),
    CacheRule(re.compile(r"^/api/stocks$"), "CACHE_TTL_STOCK_LIST"),
    CacheRule(re.compile(r"^/api/stocks/[^/]+$"), "CACHE_TTL_STOCK_PROFILE"),
)


def _match_rule(path: str) -> CacheRule | None:
    if any(path == prefix or path.startswith(prefix + "/") for prefix in DENY_PREFIXES):
        return None
    for rule in _RULES:
        if rule.pattern.match(path):
            return rule
    return None


def _rule_ttl(rule: CacheRule) -> int:
    return int(getattr(get_settings(), rule.ttl_setting, 0) or 0)


def _is_cacheable_body(body: bytes, content_type: str) -> bool:
    if not body or "application/json" not in (content_type or "").lower():
        return False
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if isinstance(payload, dict):
        if payload.get("error"):
            return False
        if payload.get("success") is False or payload.get("Success") is False:
            return False
        if payload.get("isSuccess") is False:
            return False
    return True


def _public_request(request: Request) -> bool:
    if request.headers.get("authorization") or request.headers.get("cookie"):
        return False
    return request.method in ("GET", "HEAD")


def _stale_response(entry_body: bytes, status_code: int, content_type: str) -> Response:
    return Response(
        content=entry_body,
        status_code=status_code,
        media_type=content_type or "application/json",
        headers={
            "X-Cache": "STALE",
            "X-Cache-Age": "0",
            "Warning": '110 - "Response is Stale"',
            "Cache-Control": "public, max-age=0, must-revalidate",
        },
    )


class PublicCacheMiddleware(BaseHTTPMiddleware):
    """Cache response JSON cho allowlist endpoint công khai."""

    def __init__(self, app):
        super().__init__(app)
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _lock_for(self, key: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                if len(self._locks) > 4096:
                    self._locks.clear()
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    @staticmethod
    def _hit_response(lookup, ttl: int) -> Response:
        return Response(
            content=lookup.value["body"],
            status_code=lookup.value["status"],
            media_type=lookup.value["content_type"],
            headers={
                "X-Cache": "HIT",
                "X-Cache-Age": f"{lookup.age_seconds:.0f}",
                "Cache-Control": f"public, max-age={max(ttl - int(lookup.age_seconds), 0)}",
            },
        )

    async def dispatch(self, request: Request, call_next):
        settings = get_settings()
        rule = _match_rule(request.url.path)
        if not settings.CACHE_ENABLED or rule is None or not _public_request(request):
            return await call_next(request)

        ttl = _rule_ttl(rule)
        if ttl <= 0:
            return await call_next(request)

        cache = get_cache()
        key = build_cache_key(
            "http",
            path=request.url.path,
            query=sorted(request.query_params.multi_items()),
        )

        lookup = cache.get(key)
        if lookup is not None and not lookup.stale:
            return self._hit_response(lookup, ttl)

        lock = await self._lock_for(key)
        async with lock:
            lookup = cache.get(key)
            if lookup is not None and not lookup.stale:
                return self._hit_response(lookup, ttl)

            response = await call_next(request)

            if response.status_code >= 500:
                if rule.allow_stale and lookup is not None and lookup.stale:
                    return _stale_response(
                        lookup.value["body"],
                        lookup.value["status"],
                        lookup.value["content_type"],
                    )
                return response

            if response.status_code != 200:
                return response

            content_type = response.headers.get("content-type", "")
            if "application/json" not in content_type.lower():
                return response

            body = b""
            async for chunk in response.body_iterator:
                body += chunk
                if len(body) > settings.CACHE_MAX_BYTES:
                    break

            if (
                len(body) <= settings.CACHE_MAX_BYTES
                and _is_cacheable_body(body, content_type)
            ):
                stale_ttl = (
                    settings.CACHE_STALE_FINANCIAL if rule.allow_stale else 0
                )
                cache.set(
                    key,
                    {
                        "body": body,
                        "status": response.status_code,
                        "content_type": content_type,
                    },
                    ttl=ttl,
                    stale_ttl=stale_ttl,
                )
                cache_status = "MISS"
            else:
                cache_status = "BYPASS"
            cache.record_miss()

            headers = dict(response.headers)
            headers["X-Cache"] = cache_status
            headers["X-Cache-Age"] = "0"
            if cache_status == "MISS":
                headers["Cache-Control"] = f"public, max-age={ttl}"
            else:
                headers.pop("Cache-Control", None)

            return Response(
                content=body,
                status_code=response.status_code,
                headers=headers,
                media_type=response.media_type,
                background=response.background,
            )


__all__ = ["DENY_PREFIXES", "PublicCacheMiddleware"]
