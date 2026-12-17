"""Kiểm thử monitoring/health (Phase 02D / Task 15)."""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import text

from app.core.security import create_access_token
from app.services.monitoring import (
    alert_monitor,
    disk_usage,
    process_memory_bytes,
    sync_monitor,
)


def _user(factory, name: str, role: str) -> tuple[int, str]:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO users (username, email, password_hash, role, is_active) "
                "VALUES (:u, :e, 'x', :r, 1)"
            ),
            {"u": name, "e": f"{name}@example.com", "r": role},
        )
        db.commit()
        row = db.execute(
            text("SELECT * FROM users WHERE username = :u"), {"u": name}
        ).mappings().first()
        user = SimpleNamespace(**dict(row))
        return int(user.id), create_access_token(user)
    finally:
        db.close()


def test_public_health_does_not_expose_internals(api_client):
    client, _factory = api_client
    live = client.get("/api/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}

    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert set(body) == {"status", "database", "time"}
    assert "password" not in health.text.lower()
    assert "mysql" not in health.text.lower()


def test_admin_health_requires_admin(api_client):
    client, factory = api_client
    _uid, user_token = _user(factory, "normal_user", "user")
    response = client.get(
        "/api/admin/health",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert response.status_code == 403
    assert client.get("/api/admin/health").status_code == 401


def test_admin_health_returns_operational_data(api_client):
    client, factory = api_client
    admin_id, admin_token = _user(factory, "admin_user", "admin")

    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO sync_logs "
                "(task_name, started_at, finished_at, status, records_affected) "
                "VALUES ('sync_prices', '2026-12-12 01:00:00', "
                "'2026-12-12 01:05:00', 'success', 10)"
            )
        )
        db.execute(
            text(
                "INSERT INTO notifications "
                "(user_id, title, message, push_status) "
                "VALUES (:u, 't', 'm', 'sent')"
            ),
            {"u": admin_id},
        )
        db.commit()
    finally:
        db.close()

    response = client.get(
        "/api/admin/health",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    for key in ("status", "time", "cache", "sync", "alerts", "process", "disk"):
        assert key in body
    assert body["sync"]["last_success"]["task_name"] == "sync_prices"
    assert body["alerts"]["by_status"]["sent"] == 1
    assert "hit_ratio" in body["cache"]
    # Không lộ DSN/password trong payload.
    assert "password" not in response.text.lower()


def test_monitoring_helpers(api_client):
    _client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO sync_logs "
                "(task_name, started_at, finished_at, status) "
                "VALUES ('sync_news', '2026-12-12 02:00:00', "
                "'2026-12-12 02:01:00', 'failed')"
            )
        )
        db.commit()
        sync = sync_monitor(db, now=__import__("datetime").datetime(2026, 12, 12, 3))
        assert sync["jobs"]["sync_news"]["failed_24h"] == 1
        alerts = alert_monitor(db)
        assert alerts["total"] == 0
    finally:
        db.close()

    assert process_memory_bytes() is None or process_memory_bytes() > 0
    usage = disk_usage(".")
    assert usage is None or usage["total_bytes"] > 0
