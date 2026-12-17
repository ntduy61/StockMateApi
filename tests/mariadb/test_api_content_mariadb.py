"""Integration test MariaDB cho news / notification settings / financial metrics (Phase 02D).

Mục tiêu:
- Chứng minh 24 câu SQL đã bỏ tiền tố `stockmate.` chạy được trên database test
  có tên khác (`stockmate_test`) — trước Phase 02D các endpoint này lỗi 500.
- Kiểm thử **nhánh thành công** của `report_sumary` (Phase 02C chỉ test nhánh lỗi vì
  thiếu bảng `financial_report_raw_cache`).
- Kiểm thử `financial_indicators` không còn N+1 (vẫn trả đúng dữ liệu).
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.mariadb

PASSWORD = "Passw0rd!123"


def _register_and_login(client, username: str) -> dict:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
            "full_name": username.title(),
        },
    )
    assert response.status_code == 201, response.text
    response = client.post(
        "/api/auth/login", data={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _seed_news(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_categories (id, name, slug, description, is_active) "
            "VALUES (1, 'Doanh nghiệp', 'doanh-nghiep', 'Tin doanh nghiệp', 1)"
        )
        conn.exec_driver_sql(
            "INSERT INTO news (id, category_id, stock_symbol, title, summary, content, "
            "source, source_url, source_url_hash, source_name, published_at, "
            "thumbnail_url, content_type) VALUES "
            "(1, 0, 'AAA', 'Tin AAA', 'Tóm tắt AAA', 'Nội dung AAA', 'CafeF', "
            "'https://cafef.vn/a', REPEAT('a', 64), 'CafeF', '2026-12-10 08:00:00', "
            "NULL, 'article'),"
            "(2, 1, 'BBB', 'Tin BBB', 'Tóm tắt BBB', 'Nội dung BBB', 'CafeF', "
            "'https://cafef.vn/b', REPEAT('b', 64), 'CafeF', '2026-12-11 08:00:00', "
            "NULL, 'article')"
        )
        conn.exec_driver_sql(
            "INSERT INTO news_attachments (news_id, file_name, file_url, file_type) "
            "VALUES (1, 'bao-cao.pdf', 'https://cafef.vn/a.pdf', 'pdf')"
        )


def _seed_metrics(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO financial_metric_definitions "
            "(code, name, metric_number, unit, is_active) VALUES "
            "(%s, %s, %s, %s, %s), (%s, %s, %s, %s, %s)",
            ("ROE", "ROE", 1, "%", 1, "EPS", "EPS", 2, "VNĐ", 1),
        )
        rows = [
            ("AAA", 2025, 4, "QUY", "ROE", 12.5, "CAFEF"),
            ("AAA", 2025, 4, "QUY", "EPS", 1500.0, "CAFEF"),
            ("AAA", 2025, 3, "QUY", "ROE", 11.0, "CAFEF"),
            ("AAA", 2025, 3, "QUY", "EPS", 1400.0, "CAFEF"),
        ]
        for symbol, year, quarter, ptype, code, value, source in rows:
            conn.exec_driver_sql(
                "INSERT INTO stock_financial_metrics "
                "(symbol, fiscal_year, fiscal_quarter, period_type, data_time, "
                "metric_code, metric_value, source) "
                "VALUES (%s, %s, %s, %s, '2026-01-01 00:00:00', %s, %s, %s)",
                (symbol, year, quarter, ptype, code, value, source),
            )


def _seed_report_cache(engine):
    payload = {
        "value": {
            "count": 1,
            "unit": "tỷ đồng",
            "listType": ["QUY"],
            "templace": [{"code": "KQKD", "name": "Kết quả kinh doanh"}],
            "data": [
                {
                    "code": "KQKD",
                    "name": "Kết quả kinh doanh",
                    "data": [
                        {"year": 2025, "quater": 4, "type": "QUY", "time": "2025-Q4"}
                    ],
                }
            ],
        }
    }
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO financial_report_raw_cache "
            "(symbol, report_type, type_time, page_index, page_size, raw_json, data_hash) "
            "VALUES ('AAA', 'ALL', 'QUY', 1, 4, %s, REPEAT('c', 64))",
            (json.dumps(payload, ensure_ascii=False),),
        )


def test_news_endpoints_without_schema_prefix(clean_db, api_client_maria, maria_engine):
    _seed_news(maria_engine)
    client, _factory = api_client_maria

    listing = client.get("/api/news?category_id=0")
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 1
    assert body["items"][0]["title"] == "Tin AAA"

    detail = client.get("/api/news/1")
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["title"] == "Tin AAA"
    assert detail_body["attachments"][0]["file_name"] == "bao-cao.pdf"

    categories = client.get("/api/news-categories")
    assert categories.status_code == 200, categories.text
    assert categories.json()["items"][0]["slug"] == "doanh-nghiep"


def test_notification_settings_without_schema_prefix(clean_db, api_client_maria, maria_engine):
    _seed_news(maria_engine)
    client, _factory = api_client_maria
    tokens = _register_and_login(client, "settings_user")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    current = client.get("/api/notifications/settings", headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["price_notification"] is True

    updated = client.put(
        "/api/notifications/settings",
        headers=headers,
        json={
            "news_notification": False,
            "price_notification": True,
            "watchlist_notification": False,
            "system_notification": True,
        },
    )
    assert updated.status_code == 200, updated.text

    reread = client.get("/api/notifications/settings", headers=headers)
    assert reread.status_code == 200
    assert reread.json()["news_notification"] is False


def test_financial_indicators_success_without_schema_prefix(
    seed_stocks, api_client_maria, maria_engine
):
    _seed_metrics(maria_engine)
    client, _factory = api_client_maria

    response = client.get("/api/stocks/AAA/financial_indicators?pageSize=10")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["isSuccess"] is True
    value = body["value"]
    assert value["count"] == 2
    assert len(value["data"]) == 2
    assert {item["quater"] for item in value["data"]} == {3, 4}
    assert value["templace"][0]["code"] == "ROE"

    metrics = client.get("/api/stock-filters/metrics")
    assert metrics.status_code == 200, metrics.text
    assert metrics.json()["items"][0]["unit"] == "%"


def test_report_summary_success_path(seed_stocks, api_client_maria, maria_engine):
    _seed_report_cache(maria_engine)
    client, _factory = api_client_maria

    response = client.get("/api/stocks/AAA/report_sumary?pageIndex=1&pageSize=4")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["symbol"] == "AAA"
    assert body["count"] == 1
    assert body["unit"] == "tỷ đồng"
    assert body["data"][0]["code"] == "KQKD"
    assert "error" not in body


def test_events_endpoint_success(seed_stocks, api_client_maria, maria_engine):
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO stock_events (id, symbol, event_datetime, event_type, source) "
            "VALUES (1, 'AAA', '2026-12-01 09:00:00', 'DIVIDEND', 'CAFEF')"
        )
        conn.exec_driver_sql(
            "INSERT INTO stock_event_details (event_id, content, sort_order) "
            "VALUES (1, 'Chốt quyền', 0)"
        )
    client, _factory = api_client_maria
    response = client.get("/api/stocks/AAA/events")
    assert response.status_code == 200, response.text
    assert response.json()["events"][0]["texts"] == ["Chốt quyền"]


def test_schema_has_no_production_database_dependency(clean_db, maria_engine):
    """Schema test không chứa bảng thuộc database production khác."""
    with maria_engine.connect() as conn:
        database = conn.exec_driver_sql("SELECT DATABASE()").scalar()
        assert database.startswith("stockmate_test")
        tables = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE()"
            )
        }
    assert "financial_report_raw_cache" in tables
    assert "stock_events" in tables
