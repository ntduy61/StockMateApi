"""Kiểm thử API dashboard quản trị (ADMIN01).

Khẳng định các yêu cầu bảo mật/dữ liệu:
- Chưa đăng nhập ⇒ 401; tài khoản thường ⇒ 403 (kiểm tra ở BACKEND).
- Chỉ tài khoản ``users.role == "admin"`` mới đọc được số liệu.
- Người dùng không thể tự nâng quyền admin qua ``register`` / ``PATCH /api/auth/me``.
- Số liệu dashboard là dữ liệu thật (đếm đúng bản ghi đã chèn) và không lộ secret.
- Chuỗi biểu đồ đăng ký có đủ ngày, kể cả ngày 0 đăng ký.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import text

from app.core.security import create_access_token
from app.services.admin_dashboard import (
    build_registration_series,
    collect_admin_dashboard,
    iso_datetime,
    serialize_sync_log,
)


def _insert_user(
    factory,
    username: str,
    role: str = "user",
    *,
    is_active: int = 1,
    created_at: str | None = None,
) -> tuple[int, str]:
    db = factory()
    try:
        params = {
            "u": username,
            "e": f"{username}@example.com",
            "r": role,
            "a": is_active,
        }
        if created_at is None:
            db.execute(
                text(
                    "INSERT INTO users (username, email, password_hash, role, is_active) "
                    "VALUES (:u, :e, 'x', :r, :a)"
                ),
                params,
            )
        else:
            db.execute(
                text(
                    "INSERT INTO users (username, email, password_hash, role, is_active, created_at) "
                    "VALUES (:u, :e, 'x', :r, :a, :c)"
                ),
                {**params, "c": created_at},
            )
        db.commit()
        row = db.execute(
            text("SELECT * FROM users WHERE username = :u"), {"u": username}
        ).mappings().first()
        user = SimpleNamespace(**dict(row))
        return int(user.id), create_access_token(user)
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --------------------------------------------------------------------- authz
def test_admin_dashboard_requires_authentication(api_client):
    client, _factory = api_client
    response = client.get("/api/admin/dashboard")
    assert response.status_code == 401
    assert "detail" in response.json()


def test_admin_dashboard_forbids_normal_user(api_client):
    client, factory = api_client
    _uid, token = _insert_user(factory, "normal_dash_user", "user")
    response = client.get("/api/admin/dashboard", headers=_auth(token))
    assert response.status_code == 403
    body = response.json()
    assert "detail" in body
    # Không rò rỉ bất kỳ số liệu nào cho tài khoản thường.
    for forbidden in ("users", "stocks", "prices", "sync", "registrations"):
        assert forbidden not in body


def test_admin_dashboard_forbids_inactive_admin(api_client):
    client, factory = api_client
    _uid, token = _insert_user(factory, "inactive_admin", "admin", is_active=0)
    response = client.get("/api/admin/dashboard", headers=_auth(token))
    assert response.status_code == 401


def test_admin_dashboard_validates_days_range(api_client):
    client, factory = api_client
    _uid, token = _insert_user(factory, "admin_days", "admin")
    assert client.get("/api/admin/dashboard?days=1", headers=_auth(token)).status_code == 422
    assert client.get("/api/admin/dashboard?days=91", headers=_auth(token)).status_code == 422
    assert client.get("/api/admin/dashboard?days=7", headers=_auth(token)).status_code == 200


# ------------------------------------------------------- self-elevation guard
def test_register_and_profile_update_cannot_self_elevate_to_admin(api_client):
    """Người dùng thường KHÔNG thể tự đổi role thành admin."""
    client, _factory = api_client

    register = client.post(
        "/api/auth/register",
        json={
            "username": "self_elevate",
            "email": "self_elevate@example.com",
            "password": "matkhau-manh-123",
            "full_name": "Self Elevate",
            "role": "admin",  # cố tình gửi kèm — phải bị bỏ qua
        },
    )
    assert register.status_code == 201, register.text
    assert register.json()["role"] == "user"

    login = client.post(
        "/api/auth/login",
        data={"username": "self_elevate", "password": "matkhau-manh-123"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]

    patch = client.patch(
        "/api/auth/me",
        json={"full_name": "Self Elevate 2", "role": "admin", "is_active": True},
        headers=_auth(token),
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["role"] == "user"

    me = client.get("/api/auth/me", headers=_auth(token))
    assert me.json()["role"] == "user"

    dashboard = client.get("/api/admin/dashboard", headers=_auth(token))
    assert dashboard.status_code == 403


# ----------------------------------------------------------- real dashboard
def _seed_dashboard_data(factory, now: datetime) -> None:
    # `failed_24h` của dashboard tính theo giờ thực ⇒ dòng lỗi seed theo giờ hiện tại
    # (các mốc cố định `now` vẫn dùng cho những assert khác).
    real_now = datetime.utcnow()
    db = factory()
    try:
        # Users: 1 admin + 1 active user + 1 inactive user; 2 đăng ký trong 30 ngày.
        for username, role, active, created_at in (
            ("dash_admin", "admin", 1, (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")),
            ("dash_user", "user", 1, now.strftime("%Y-%m-%d %H:%M:%S")),
            ("dash_old", "user", 0, (now - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")),
        ):
            db.execute(
                text(
                    "INSERT INTO users (username, email, password_hash, role, is_active, created_at) "
                    "VALUES (:u, :e, 'x', :r, :a, :c)"
                ),
                {
                    "u": username,
                    "e": f"{username}@example.com",
                    "r": role,
                    "a": active,
                    "c": created_at,
                },
            )

        # Stocks: 2 active + 1 inactive.
        for symbol, status in (("AAA", "active"), ("BBB", "active"), ("CCC", "inactive")):
            db.execute(
                text(
                    "INSERT INTO stocks (symbol, name, exchange, status) "
                    "VALUES (:s, :n, 'HOSE', :st)"
                ),
                {"s": symbol, "n": f"{symbol} Corp", "st": status},
            )
        stock_id = db.execute(text("SELECT id FROM stocks WHERE symbol = 'AAA'")).scalar()

        # 3 bản ghi giá (2 mã khác nhau).
        for index, trading_date in enumerate(("2026-12-16", "2026-12-17", "2026-12-18")):
            db.execute(
                text(
                    "INSERT INTO stock_prices (stock_id, trading_date, close_price, volume) "
                    "VALUES (:sid, :d, 10000, 1000)"
                ),
                {"sid": stock_id if index != 2 else stock_id + 1, "d": trading_date},
            )

        # 2 tin tức.
        for title in ("Tin 1", "Tin 2"):
            db.execute(
                text(
                    "INSERT INTO news (category_id, stock_symbol, title, summary, content) "
                    "VALUES (1, 'AAA', :t, 'src', 'body')"
                ),
                {"t": title},
            )

        # 3 cảnh báo giá (2 bật, 1 đã kích hoạt).
        user_id = db.execute(
            text("SELECT id FROM users WHERE username = 'dash_user'")
        ).scalar()
        for target, enabled, triggered in ((9000, 1, 0), (9500, 1, 1), (8000, 0, 0)):
            db.execute(
                text(
                    "INSERT INTO price_alerts (user_id, symbol, target_price, direction, "
                    "is_enabled, is_triggered) VALUES (:u, 'AAA', :p, 'DOWN', :e, :t)"
                ),
                {"u": user_id, "p": target, "e": enabled, "t": triggered},
            )

        # sync_logs: 1 success, 1 failed (error_message rất dài), 1 running.
        db.execute(
            text(
                "INSERT INTO sync_logs (task_name, started_at, finished_at, status, records_affected) "
                "VALUES ('sync_prices', :st, :fi, 'success', 42)"
            ),
            {
                "st": (real_now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
                "fi": (real_now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        db.execute(
            text(
                "INSERT INTO sync_logs (task_name, started_at, finished_at, status, records_affected, error_message) "
                "VALUES ('sync_news', :st, :fi, 'failed', 0, :err)"
            ),
            {
                "st": (real_now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                "fi": real_now.strftime("%Y-%m-%d %H:%M:%S"),
                "err": "E" * 500,
            },
        )
        db.execute(
            text(
                "INSERT INTO sync_logs (task_name, started_at, status, records_affected) "
                "VALUES ('sync_info', :st, 'running', 0)"
            ),
            {"st": now.strftime("%Y-%m-%d %H:%M:%S")},
        )
        db.commit()
    finally:
        db.close()


def test_admin_dashboard_returns_real_counts_for_admin(api_client):
    client, factory = api_client
    now = datetime(2026, 12, 19, 10, 0, 0)
    _uid, admin_token = _insert_user(factory, "dash_admin_token", "admin")
    _seed_dashboard_data(factory, now)

    response = client.get("/api/admin/dashboard?days=7", headers=_auth(admin_token))
    assert response.status_code == 200, response.text
    body = response.json()

    # Users
    assert body["users"]["total"] == 4  # 1 admin token + 3 seeded
    assert body["users"]["active"] == 3
    assert body["users"]["inactive"] == 1
    assert body["users"]["admins"] == 2

    # Stocks / prices / news / alerts
    assert body["stocks"]["total"] == 3
    assert body["stocks"]["active"] == 2
    assert body["stocks"]["latest_trading_date"] == "2026-12-18"
    assert body["prices"]["records"] == 3
    assert body["prices"]["stocks_with_prices"] == 2
    assert body["news"]["total"] == 2
    assert body["price_alerts"] == {"total": 3, "enabled": 2, "triggered": 1}

    # Sync history (mới nhất trước)
    sync = body["sync"]
    assert [item["status"] for item in sync["history"]] == ["running", "failed", "success"]
    assert sync["last_success"]["task_name"] == "sync_prices"
    assert sync["last_success"]["records_affected"] == 42
    assert sync["running"] == 1
    assert sync["failed_24h"] >= 1
    assert sync["success_24h"] >= 1
    failed_item = next(item for item in sync["history"] if item["status"] == "failed")
    assert failed_item["error_message"].endswith("…")
    assert len(failed_item["error_message"]) == 301

    # Registrations series: liên tục, có ngày 0 đăng ký.
    registrations = body["registrations"]
    assert registrations["days"] == 7
    assert len(registrations["series"]) == 7
    assert all(set(item) == {"date", "count"} for item in registrations["series"])
    assert registrations["total"] == sum(item["count"] for item in registrations["series"])

    # System status + không lộ secret
    assert body["system"] == {"api": "ok", "database": "connected"}
    lowered = response.text.lower()
    for secret_word in ("password", "jwt_secret", "mysql+pymysql"):
        assert secret_word not in lowered


def test_admin_dashboard_is_not_cached_by_browser_or_proxy(api_client):
    client, factory = api_client
    _uid, admin_token = _insert_user(factory, "admin_nostore", "admin")
    response = client.get("/api/admin/dashboard", headers=_auth(admin_token))
    assert response.status_code == 200
    assert "no-store" in response.headers.get("cache-control", "")
    assert response.headers.get("X-Cache") is None


# --------------------------------------------------------------- unit helpers
def test_build_registration_series_fills_every_day():
    end = date(2026, 12, 19)
    series = build_registration_series(
        [date(2026, 12, 19), date(2026, 12, 19), date(2026, 12, 17), None, date(2026, 1, 1)],
        days=5,
        end_date=end,
    )
    assert [item["date"] for item in series] == [
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-19",
    ]
    assert [item["count"] for item in series] == [0, 0, 1, 0, 2]


def test_iso_datetime_marks_utc_for_naive_values():
    assert iso_datetime(datetime(2026, 12, 19, 10, 0, 0)) == "2026-12-19T10:00:00Z"
    assert iso_datetime("2026-12-19 10:00:00") == "2026-12-19T10:00:00Z"
    assert iso_datetime(None) is None


def test_serialize_sync_log_truncates_error_message():
    row = SimpleNamespace(
        id=5,
        task_name="sync_prices",
        symbol="AAA",
        started_at=datetime(2026, 12, 19, 1, 0, 0),
        finished_at=None,
        status="running",
        records_affected=0,
        error_message="x" * 400,
    )
    payload = serialize_sync_log(row)
    assert payload["id"] == 5
    assert payload["started_at"] == "2026-12-19T01:00:00Z"
    assert payload["finished_at"] is None
    assert len(payload["error_message"]) == 301


def test_collect_admin_dashboard_with_empty_database(api_client):
    _client, factory = api_client
    db = factory()
    try:
        payload = collect_admin_dashboard(db, days=30, now=datetime(2026, 12, 19, 10, 0, 0))
    finally:
        db.close()

    assert payload["users"]["total"] == 0
    assert payload["stocks"]["total"] == 0
    assert payload["prices"]["records"] == 0
    assert payload["news"]["total"] == 0
    assert payload["price_alerts"]["total"] == 0
    assert payload["sync"]["last_success"] is None
    assert payload["sync"]["history"] == []
    assert payload["registrations"]["days"] == 30
    assert len(payload["registrations"]["series"]) == 30
    assert payload["registrations"]["total"] == 0
    assert payload["system"]["database"] == "connected"
