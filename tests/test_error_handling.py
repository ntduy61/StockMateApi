"""Unit test cho xử lý lỗi & logging an toàn (Task 06).

Bao gồm:
- Các hàm mask/redact của ``app.core.sanitize``.
- Endpoint health công khai không tiết lộ thông tin database.
- ``log_exception`` không ghi nội dung exception (tránh lộ SQL/dữ liệu người dùng).
- Kiểm tra tĩnh: script cron không còn log Expo push token.
"""

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.sanitize import (
    GENERIC_SERVER_ERROR,
    log_exception,
    mask_email,
    mask_secret,
    mask_token,
    redact_headers,
    redact_url,
    safe_exception_detail,
)
from app.db.database import get_db
from app.main import app

BASE_DIR = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------- masking
def test_mask_secret_hides_value():
    masked = mask_secret("super-secret-value")
    assert "super-secret-value" not in masked
    assert masked.startswith("***")


def test_mask_secret_handles_empty():
    assert mask_secret("") == "***"
    assert mask_secret(None) == "***"


def test_mask_token_keeps_only_tail():
    token = "ExponentPushToken[abcdef123456]"
    masked = mask_token(token)
    assert token not in masked
    assert masked.endswith("456]")


def test_mask_email_keeps_domain_only():
    assert mask_email("nguyenvana@example.com") == "n***@example.com"


def test_mask_email_without_at_falls_back_to_secret_mask():
    assert "@" not in mask_email("not-an-email")[3:]


def test_redact_headers_hides_authorization_and_cookie():
    headers = {
        "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "Cookie": "session=abcdef",
        "Content-Type": "application/json",
    }
    redacted = redact_headers(headers)

    assert "eyJhbGciOiJIUzI1NiJ9" not in str(redacted)
    assert "abcdef" not in redacted["Cookie"]
    assert redacted["Content-Type"] == "application/json"


def test_redact_url_removes_query_values():
    redacted = redact_url("https://api.example.com/pdf?token=SECRET123&x=1")
    assert "SECRET123" not in redacted
    assert redacted.startswith("https://api.example.com/pdf")


def test_safe_exception_detail_never_returns_internal_message():
    exc = RuntimeError("SQL: SELECT password_hash FROM users WHERE id=1")
    assert safe_exception_detail(exc) == GENERIC_SERVER_ERROR


def test_log_exception_does_not_write_exception_message(caplog):
    logger = logging.getLogger("stockmate.tests.sanitize")
    exc = RuntimeError("Duplicate entry 'admin' for key 'users.username'")

    with caplog.at_level(logging.ERROR):
        log_exception(logger, "Xử lý thất bại", exc)

    assert "RuntimeError" in caplog.text
    assert "Duplicate entry" not in caplog.text
    assert "users.username" not in caplog.text


# ---------------------------------------------------------------- health API
class FailingSession:
    def execute(self, *args, **kwargs):  # noqa: ARG002
        raise RuntimeError(
            "Can't connect to MySQL server on '10.1.2.3:3306' (using password: YES)"
        )


class OkSession:
    def execute(self, *args, **kwargs):  # noqa: ARG002
        return 1


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_health_db_endpoint_does_not_leak_internal_error(client):
    app.dependency_overrides[get_db] = lambda: FailingSession()

    response = client.get("/api/health/db")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["database"] == "disconnected"

    serialized = response.text
    assert "MySQL" not in serialized
    assert "3306" not in serialized
    assert "10.1.2.3" not in serialized
    assert "password" not in serialized.lower()


def test_health_endpoint_degrades_without_leaking_details(client):
    app.dependency_overrides[get_db] = lambda: FailingSession()

    response = client.get("/api/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["database"] == "unavailable"
    assert "10.1.2.3" not in response.text


def test_health_endpoints_happy_path(client):
    app.dependency_overrides[get_db] = lambda: OkSession()

    assert client.get("/api/health").json()["status"] == "healthy"
    assert client.get("/api/health/db").json()["status"] == "success"


# ------------------------------------------------------- static source checks
def test_price_alert_cron_does_not_log_push_token():
    source = (BASE_DIR / "app" / "scripts" / "check_price_alerts.py").read_text(encoding="utf-8")
    assert 'logging.info("expo_push_token:%s"' not in source
    assert "logging.info(\"expo_push_token" not in source


def test_no_raw_os_getenv_in_core_modules():
    for relative in ("app/core/security.py", "app/db/database.py"):
        source = (BASE_DIR / relative).read_text(encoding="utf-8")
        assert "os.getenv" not in source, relative


def test_backend_env_example_has_no_real_secret():
    example = (BASE_DIR / ".env.example").read_text(encoding="utf-8")
    for line in example.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip() == "JWT_SECRET_KEY":
            assert value.strip() == "", "JWT_SECRET_KEY trong .env.example phải để trống"
        if key.strip() == "DB_PASSWORD":
            assert value.strip() == "", "DB_PASSWORD trong .env.example phải để trống"
