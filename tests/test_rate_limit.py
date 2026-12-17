"""Unit test cho rate limiter in-process (Phase 02B — Task 02)."""

from __future__ import annotations

from app.core.rate_limit import (
    SlidingWindowLimiter,
    get_client_ip,
    get_limiter,
    hash_identity,
)


def test_hit_allows_up_to_limit_then_blocks():
    limiter = SlidingWindowLimiter(max_keys=100, key_ttl_seconds=900)
    for i in range(3):
        result = limiter.hit("k", limit=3, window=60)
        assert result.allowed is True
        assert result.remaining == 3 - (i + 1)
    blocked = limiter.hit("k", limit=3, window=60)
    assert blocked.allowed is False
    assert blocked.retry_after >= 1


def test_peek_does_not_increment():
    limiter = SlidingWindowLimiter()
    limiter.record_failure("k", limit=2, window=60)
    assert limiter.peek("k", limit=2, window=60).allowed is True
    assert limiter.peek("k", limit=2, window=60).allowed is True


def test_record_failure_blocks_after_limit():
    limiter = SlidingWindowLimiter()
    assert limiter.record_failure("k", limit=2, window=60).allowed is True
    assert limiter.record_failure("k", limit=2, window=60).allowed is True
    blocked = limiter.record_failure("k", limit=2, window=60)
    assert blocked.allowed is False
    assert limiter.peek("k", limit=2, window=60).allowed is False


def test_reset_clears_counter():
    limiter = SlidingWindowLimiter()
    for _ in range(5):
        limiter.record_failure("k", limit=5, window=60)
    assert limiter.peek("k", limit=5, window=60).allowed is False
    limiter.reset("k")
    assert limiter.peek("k", limit=5, window=60).allowed is True


def test_window_expiry_resets_counter():
    limiter = SlidingWindowLimiter()
    clock = [1000.0]
    limiter._now = lambda: clock[0]  # type: ignore[assignment]

    for _ in range(5):
        limiter.record_failure("k", limit=5, window=60)
    assert limiter.peek("k", limit=5, window=60).allowed is False

    clock[0] += 61  # vượt cửa sổ
    assert limiter.peek("k", limit=5, window=60).allowed is True


def test_bounded_memory_evicts_oldest_keys():
    limiter = SlidingWindowLimiter(max_keys=3, key_ttl_seconds=900)
    for i in range(10):
        limiter.hit(f"k{i}", limit=5, window=60)
    assert len(limiter) <= 3


def test_ttl_eviction_frees_idle_keys():
    limiter = SlidingWindowLimiter(max_keys=100, key_ttl_seconds=10)
    clock = [1000.0]
    limiter._now = lambda: clock[0]  # type: ignore[assignment]
    limiter.hit("idle", limit=5, window=60)

    clock[0] += 11  # vượt TTL
    limiter.hit("fresh", limit=5, window=60)
    assert len(limiter) == 1  # "idle" đã bị dọn


def test_hash_identity_hides_raw_value():
    assert hash_identity("Alice@Example.com") == hash_identity("alice@example.com")
    assert "alice" not in hash_identity("alice@example.com")


class _DummyRequest:
    def __init__(self, client_host, headers=None):
        self.client = type("C", (), {"host": client_host})()
        self.headers = headers or {}


def test_get_client_ip_ignores_xff_by_default(monkeypatch):
    from app.core import config as config_module

    config_module.get_settings.cache_clear()
    request = _DummyRequest("1.2.3.4", {"x-forwarded-for": "9.9.9.9"})
    assert get_client_ip(request) == "1.2.3.4"


def test_get_client_ip_trusts_xff_only_from_trusted_proxy(monkeypatch):
    from app.core import config as config_module

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    config_module.get_settings.cache_clear()
    try:
        # Peer là loopback (proxy tin cậy mặc định). Lấy hop PHẢI NHẤT do proxy thêm.
        request = _DummyRequest(
            "127.0.0.1", {"x-forwarded-for": "9.9.9.9, 10.0.0.1"}
        )
        assert get_client_ip(request) == "10.0.0.1"
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        config_module.get_settings.cache_clear()


def test_get_client_ip_ignores_xff_from_untrusted_peer(monkeypatch):
    """Client tự gửi X-Forwarded-For không được thay đổi IP (chống giả mạo)."""
    from app.core import config as config_module

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    config_module.get_settings.cache_clear()
    try:
        request = _DummyRequest(
            "1.2.3.4", {"x-forwarded-for": "6.6.6.6, 9.9.9.9"}
        )
        assert get_client_ip(request) == "1.2.3.4"
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        config_module.get_settings.cache_clear()


def test_get_client_ip_uses_rightmost_hop_not_spoofed_leftmost(monkeypatch):
    from app.core import config as config_module

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    config_module.get_settings.cache_clear()
    try:
        # Nginx append IP thật ⇒ giá trị cuối là IP thật, phần đầu do client bịa.
        request = _DummyRequest(
            "127.0.0.1", {"x-forwarded-for": "1.1.1.1, 203.0.113.7"}
        )
        assert get_client_ip(request) == "203.0.113.7"
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        config_module.get_settings.cache_clear()


def test_get_client_ip_rejects_invalid_forwarded_value(monkeypatch):
    from app.core import config as config_module

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    config_module.get_settings.cache_clear()
    try:
        request = _DummyRequest("127.0.0.1", {"x-forwarded-for": "not-an-ip"})
        assert get_client_ip(request) == "127.0.0.1"
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        config_module.get_settings.cache_clear()


def test_get_client_ip_respects_custom_trusted_proxy_list(monkeypatch):
    from app.core import config as config_module

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "10.0.0.0/8")
    config_module.get_settings.cache_clear()
    try:
        trusted = _DummyRequest("10.1.2.3", {"x-forwarded-for": "203.0.113.9"})
        assert get_client_ip(trusted) == "203.0.113.9"

        untrusted = _DummyRequest("192.168.1.5", {"x-forwarded-for": "203.0.113.9"})
        assert get_client_ip(untrusted) == "192.168.1.5"
    finally:
        monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
        monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
        config_module.get_settings.cache_clear()


def test_get_limiter_singleton():
    assert get_limiter() is get_limiter()
