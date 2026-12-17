"""Kiểm thử hành vi cache với Authorization (Phase 02E / Task 13).

Mục tiêu: xác minh **cache hit/miss/bypass** đúng như báo cáo benchmark:
- Request công khai KHÔNG có Authorization ⇒ MISS lần đầu, HIT lần sau.
- Request có Authorization ⇒ **bypass** cache (không đọc/không ghi cache) để
  không rò dữ liệu/không làm sai thống kê.
- Axios mobile chỉ gắn Authorization khi `requiresAuth === true` ⇒ request công
  khai không bị bypass ngoài ý muốn.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

MOBILE = Path(__file__).resolve().parents[2] / "StockMate"


def _seed_stock(factory):
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stocks (id, symbol, name, exchange, reference_price, "
                "current_price, change_percent) VALUES "
                "(1, 'AAA', 'Alpha', 'HOSE', 11000, 11000, 0)"
            )
        )
        db.commit()
    finally:
        db.close()


def test_public_request_is_cached_without_authorization(api_client):
    client, factory = api_client
    _seed_stock(factory)

    first = client.get("/api/stocks")
    second = client.get("/api/stocks")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.headers.get("x-cache") == "MISS"
    assert second.headers.get("x-cache") == "HIT"
    assert second.headers.get("x-cache-age") is not None


def test_request_with_authorization_bypasses_cache(api_client):
    client, factory = api_client
    _seed_stock(factory)

    # Token không hợp lệ vẫn đủ để middleware coi là request riêng tư.
    headers = {"Authorization": "Bearer dummy-token-for-cache-test"}

    first = client.get("/api/stocks", headers=headers)
    second = client.get("/api/stocks", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    # Không đọc/ghi cache ⇒ không có header cache.
    assert first.headers.get("x-cache") is None
    assert second.headers.get("x-cache") is None

    # Sau đó request công khai vẫn MISS (chứng minh request có auth không ghi cache).
    public = client.get("/api/stocks")
    assert public.headers.get("x-cache") == "MISS"


def test_mobile_axios_only_attaches_authorization_when_required():
    source = (MOBILE / "src/services/apiCore.ts").read_text(encoding="utf-8")
    assert "if (config.requiresAuth === true)" in source
    # Không set Authorization mặc định trong axios.create.
    create_block = source[source.index("axios.create({") : source.index("})", source.index("axios.create({"))]
    assert "Authorization" not in create_block
