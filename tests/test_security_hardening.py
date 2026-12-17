"""Kiểm thử gia cố bảo mật bổ sung (Phase 02B — Task 13).

- Không log mật khẩu/token trong auth.
- Token type: refresh không dùng được như access; token hết hạn bị từ chối.
- Cấu hình mặc định token/rate limit đúng.
- OpenAPI có endpoint mới & không trùng operation id.
"""

from __future__ import annotations

import collections
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt

from app.core.config import Settings
from app.core.security import JWT_ALGORITHM, JWT_SECRET_KEY
from app.main import app

API_DIR = Path(__file__).resolve().parents[1]


def _make_token(*, typ: str, expires_minutes: int = 30) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": "1",
        "role": "user",
        "typ": typ,
        "iat": now,
        "exp": now + timedelta(minutes=expires_minutes),
    }
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def test_refresh_token_type_cannot_be_used_as_access(api_client):
    client, _ = api_client
    token = _make_token(typ="refresh")
    response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_expired_access_token_is_rejected(api_client):
    client, _ = api_client
    token = _make_token(typ="access", expires_minutes=-1)
    response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_auth_source_does_not_log_credentials():
    source = (API_DIR / "app/api/v1/endpoints/auth.py").read_text(encoding="utf-8")
    lowered = source.lower()
    for needle in ("log password", "logger.info(password", "password=%s", "token=%s"):
        assert needle not in lowered


def test_default_token_and_rate_limit_config():
    settings = Settings(_env_file=None, JWT_SECRET_KEY="a-very-long-strong-secret-0123456789")
    assert settings.ACCESS_TOKEN_EXPIRE_MINUTES == 30
    assert settings.REFRESH_TOKEN_EXPIRE_DAYS == 30
    assert settings.AUTH_LOGIN_MAX_FAILURES == 5
    assert settings.AUTH_LOGIN_WINDOW_SECONDS == 60
    assert settings.TRUST_PROXY_HEADERS is False


def test_openapi_has_new_auth_endpoints_and_no_duplicates():
    spec = app.openapi()
    paths = spec["paths"]

    assert "/api/auth/refresh" in paths
    assert "/api/auth/logout" in paths
    assert "/api/auth/logout-all" in paths
    assert "patch" in paths["/api/auth/me"]
    assert "delete" in paths["/api/auth/me"]

    ids = [
        op.get("operationId")
        for methods in paths.values()
        for method, op in methods.items()
        if method in ("get", "post", "put", "patch", "delete")
    ]
    duplicates = [k for k, v in collections.Counter(ids).items() if v > 1]
    assert duplicates == []
