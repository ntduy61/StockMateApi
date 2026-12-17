"""Unit + integration test cho cache in-process (Phase 02D / Task 05)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import text

from app.core.cache import TTLCache, build_cache_key, reset_cache


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_cache_hit_and_miss():
    cache = TTLCache(max_entries=10, max_bytes=100000)
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return {"value": 1}

    first = cache.get_or_set("k", factory, ttl=10)
    second = cache.get_or_set("k", factory, ttl=10)
    assert first.status == "miss"
    assert second.status == "hit"
    assert calls["n"] == 1
    assert cache.stats().hits == 1
    assert cache.stats().misses == 1


def test_cache_ttl_expiration():
    clock = FakeClock()
    cache = TTLCache(max_entries=10, max_bytes=100000, clock=clock)
    cache.set("k", {"value": 1}, ttl=5)
    assert cache.get("k").status == "hit"
    clock.advance(6)
    assert cache.get("k") is None
    assert cache.stats().expirations == 1


def test_cache_eviction_by_entries_and_memory():
    cache = TTLCache(max_entries=2, max_bytes=100000)
    cache.set("a", {"v": 1}, ttl=10)
    cache.set("b", {"v": 2}, ttl=10)
    cache.set("c", {"v": 3}, ttl=10)
    assert cache.stats().entries == 2
    assert cache.stats().evictions >= 1
    assert cache.get("a") is None
    assert cache.get("c") is not None

    tiny = TTLCache(max_entries=10, max_bytes=50)
    tiny.set("big", {"payload": "x" * 500}, ttl=10)
    assert tiny.stats().entries == 0


def test_cache_concurrent_single_flight():
    cache = TTLCache(max_entries=10, max_bytes=100000)
    calls = {"n": 0}
    barrier = threading.Barrier(10)

    def factory():
        calls["n"] += 1
        time.sleep(0.02)
        return {"value": 42}

    results: list = []

    def worker():
        barrier.wait()
        results.append(cache.get_or_set("same-key", factory, ttl=10).value)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls["n"] == 1
    assert all(item == {"value": 42} for item in results)


def test_cache_different_keys_are_independent():
    cache = TTLCache(max_entries=10, max_bytes=100000)
    cache.set(build_cache_key("stock", symbol="AAA", page=1), 1, ttl=10)
    cache.set(build_cache_key("stock", symbol="AAA", page=2), 2, ttl=10)
    assert cache.get(build_cache_key("stock", symbol="AAA", page=1)).value == 1
    assert cache.get(build_cache_key("stock", symbol="AAA", page=2)).value == 2
    assert cache.get(build_cache_key("stock", symbol="BBB", page=1)) is None


def test_cache_does_not_cache_failure_or_none():
    cache = TTLCache(max_entries=10, max_bytes=100000)
    calls = {"n": 0}

    def failing():
        calls["n"] += 1
        raise RuntimeError("upstream down")

    with pytest.raises(RuntimeError):
        cache.get_or_set("k", failing, ttl=10)
    with pytest.raises(RuntimeError):
        cache.get_or_set("k", failing, ttl=10)
    assert calls["n"] == 2
    assert cache.stats().errors == 2
    assert cache.stats().entries == 0

    none_lookup = cache.get_or_set("none", lambda: None, ttl=10)
    assert none_lookup.value is None
    assert cache.get("none") is None


def test_cache_stale_if_error_only_when_enabled():
    clock = FakeClock()
    cache = TTLCache(max_entries=10, max_bytes=100000, clock=clock)
    cache.set("k", {"value": "old"}, ttl=5, stale_ttl=10)
    clock.advance(6)

    def failing():
        raise RuntimeError("upstream down")

    with pytest.raises(RuntimeError):
        cache.get_or_set("k", failing, ttl=5)
    stale = cache.get_or_set("k", failing, ttl=5, serve_stale_on_error=True)
    assert stale.status == "stale"
    assert stale.value == {"value": "old"}


def test_cache_invalidate_prefix():
    cache = TTLCache(max_entries=10, max_bytes=100000)
    cache.set("stock|AAA", 1, ttl=10)
    cache.set("stock|BBB", 2, ttl=10)
    cache.set("news|1", 3, ttl=10)
    assert cache.invalidate("stock|") == 2
    assert cache.get("stock|AAA") is None
    assert cache.get("news|1") is not None


def _insert_stock(factory):
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stocks (symbol, name, exchange, current_price) "
                "VALUES ('AAA', 'Công ty AAA', 'HOSE', 11000)"
            )
        )
        db.commit()
    finally:
        db.close()


def test_public_endpoint_cached_and_private_endpoint_not(api_client):
    client, factory = api_client
    _insert_stock(factory)

    first = client.get("/api/stocks/AAA")
    assert first.status_code == 200
    assert first.headers.get("X-Cache") == "MISS"

    second = client.get("/api/stocks/AAA")
    assert second.status_code == 200
    assert second.headers.get("X-Cache") == "HIT"
    assert second.json()["symbol"] == "AAA"

    # Query khác ⇒ key khác ⇒ MISS.
    other = client.get("/api/stocks?page=2")
    assert other.status_code == 200
    assert other.headers.get("X-Cache") == "MISS"

    # Có Authorization ⇒ middleware bỏ qua cache (kể cả token sai).
    auth = client.get(
        "/api/stocks/AAA", headers={"Authorization": "Bearer invalid-token"}
    )
    assert auth.headers.get("X-Cache") is None

    # Endpoint cá nhân / health không cache.
    assert client.get("/api/watchlist").headers.get("X-Cache") is None
    assert client.get("/api/health").headers.get("X-Cache") is None

    # Lỗi 404 không cache.
    assert client.get("/api/stocks/ZZZ").headers.get("X-Cache") is None
    assert client.get("/api/stocks/ZZZ").headers.get("X-Cache") is None


def test_cache_disabled(api_client, settings_env):
    settings_env(CACHE_ENABLED="false")
    client, factory = api_client
    _insert_stock(factory)
    response = client.get("/api/stocks/AAA")
    assert response.status_code == 200
    assert response.headers.get("X-Cache") is None
    reset_cache()


def test_private_endpoint_modules_do_not_use_public_cache():
    endpoints = Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "endpoints"
    for name in (
        "portfolio.py",
        "watchlist.py",
        "notifications.py",
        "price_alerts.py",
        "auth.py",
        "push.py",
        "sync_logs.py",
    ):
        source = (endpoints / name).read_text(encoding="utf-8")
        assert "cached_public" not in source
        assert "get_cache" not in source
