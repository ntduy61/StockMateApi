"""Unit test cho ``app/core/config.py`` (Task 03).

Kiểm tra: không có secret/password mặc định, validate JWT, tách cấu hình theo
môi trường, URL database được encode, ``safe_summary`` không rò secret.
"""

import pytest
from pydantic import ValidationError

from app.core.config import DEFAULT_PDF_PROXY_ALLOWED_HOSTS, Settings

GOOD_SECRET = "a-very-long-and-strong-test-secret-0123456789"


def build(**overrides) -> Settings:
    """Tạo Settings từ biến môi trường hiện tại nhưng KHÔNG đọc .env."""
    data = {"JWT_SECRET_KEY": GOOD_SECRET}
    data.update(overrides)
    return Settings(_env_file=None, **data)


def test_jwt_secret_is_required():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, JWT_SECRET_KEY=None)  # type: ignore[arg-type]


def test_jwt_secret_rejects_empty_value():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, JWT_SECRET_KEY="")


def test_jwt_secret_rejects_placeholder_values():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, JWT_SECRET_KEY="changeme")


def test_jwt_secret_rejects_short_value():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, JWT_SECRET_KEY="too-short-secret")


def test_no_default_database_password():
    settings = build(DB_PASSWORD="")
    assert settings.DB_PASSWORD == ""


def test_database_url_encodes_special_characters():
    settings = build(DB_USER="user", DB_PASSWORD="p@ss:w/ord", DB_HOST="db.local", DB_PORT=3307, DB_NAME="stock")
    url = settings.sqlalchemy_url
    assert "p%40ss%3Aw%2Ford" in url
    assert url.endswith("/stock?charset=utf8mb4")
    assert url.startswith("mysql+pymysql://user:")


def test_database_url_empty_password_has_no_colon():
    settings = build(
        DB_USER="stockmate_user",
        DB_PASSWORD="",
        DB_HOST="127.0.0.1",
        DB_PORT=3306,
        DB_NAME="stockmate",
    )
    assert "://stockmate_user@127.0.0.1:3306/stockmate" in settings.sqlalchemy_url


def test_database_url_override_wins():
    settings = build(DATABASE_URL="mysql+pymysql://u:p@h:3306/d")
    assert settings.sqlalchemy_url == "mysql+pymysql://u:p@h:3306/d"


def test_development_defaults_enable_debug_and_docs_and_localhost_cors():
    settings = build(APP_ENV="development", DEBUG=None, ENABLE_DOCS=None)
    assert settings.DEBUG is True
    assert settings.ENABLE_DOCS is True
    assert "http://localhost:5173" in settings.cors_origins


def test_testing_environment_defaults():
    settings = build(APP_ENV="testing", DEBUG=None, ENABLE_DOCS=None)
    assert settings.DEBUG is True
    assert settings.ENABLE_DOCS is True


def test_production_disables_debug_docs_and_localhost_cors():
    settings = build(APP_ENV="production", DEBUG=True, ENABLE_DOCS=None)
    assert settings.DEBUG is False
    assert settings.ENABLE_DOCS is False
    assert settings.is_production is True
    assert all("localhost" not in origin for origin in settings.cors_origins)
    # Phase 06 (WEB00): allowlist production gồm domain cũ (duyverse.com) và domain
    # chính thức của Website StockMate 2.0 (stockmate.io.vn). Không wildcard.
    # ADMIN01: thêm trang quản trị admin.stockmate.io.vn.
    assert settings.cors_origins == [
        "https://duyverse.com",
        "https://www.duyverse.com",
        "https://stockmate.io.vn",
        "https://www.stockmate.io.vn",
        "https://admin.stockmate.io.vn",
    ]


def test_development_cors_allowlist_includes_web_dev_ports_and_new_domain():
    """WEB00: dev vẫn cho localhost:5173/127.0.0.1:5173 và thêm stockmate.io.vn."""
    settings = build(APP_ENV="development")
    origins = settings.cors_origins
    assert "http://localhost:5173" in origins
    assert "http://127.0.0.1:5173" in origins
    assert "https://stockmate.io.vn" in origins
    assert "https://www.stockmate.io.vn" in origins
    # Không xoá origin cũ khi chưa xác nhận ngừng sử dụng.
    assert "https://duyverse.com" in origins


def test_admin01_cors_allowlist_includes_admin_site_and_dev_port():
    """ADMIN01: cổng dev riêng (5174) + domain quản trị, không đụng origin cũ."""
    dev_origins = build(APP_ENV="development").cors_origins
    assert "http://localhost:5174" in dev_origins
    assert "http://127.0.0.1:5174" in dev_origins
    assert "https://admin.stockmate.io.vn" in dev_origins

    prod_origins = build(APP_ENV="production").cors_origins
    assert "https://admin.stockmate.io.vn" in prod_origins
    assert "https://stockmate.io.vn" in prod_origins
    assert "http://localhost:5174" not in prod_origins


def test_admin_dashboard_count_ttl_default_is_bounded():
    settings = build()
    assert settings.ADMIN_DASHBOARD_COUNT_TTL_SECONDS == 60
    assert build(ADMIN_DASHBOARD_COUNT_TTL_SECONDS=0).ADMIN_DASHBOARD_COUNT_TTL_SECONDS == 0


def test_cors_allowlist_never_uses_wildcard():
    """Không mở wildcard cho request có credentials (allow_credentials=True)."""
    for env in ("development", "testing", "production"):
        origins = build(APP_ENV=env).cors_origins
        assert "*" not in origins
        assert all(origin.startswith("http://") or origin.startswith("https://") for origin in origins)
        assert all(not origin.endswith("/") for origin in origins)


def test_cors_origins_env_override():
    settings = build(CORS_ORIGINS="https://a.example , https://b.example")
    assert settings.cors_origins == ["https://a.example", "https://b.example"]


def test_app_env_alias_normalisation():
    assert build(APP_ENV="prod").APP_ENV == "production"
    assert build(APP_ENV="DEV").APP_ENV == "development"


def test_jwt_algorithm_must_be_hmac():
    with pytest.raises(ValidationError):
        build(JWT_ALGORITHM="none")


def test_pdf_proxy_defaults_are_allowlist_not_wildcard():
    settings = build(PDF_PROXY_ALLOWED_HOSTS="")
    assert settings.pdf_proxy_allowed_hosts == ()
    default_settings = build()
    assert default_settings.pdf_proxy_allowed_hosts == DEFAULT_PDF_PROXY_ALLOWED_HOSTS
    assert "*" not in default_settings.pdf_proxy_allowed_hosts


def test_pdf_proxy_default_limit_is_20mb():
    assert build().PDF_PROXY_MAX_BYTES == 20 * 1024 * 1024


def test_store_endpoint_disabled_by_default():
    assert build().STORE_ENDPOINT_ENABLED is False


def test_safe_summary_never_contains_secrets():
    settings = build(DB_PASSWORD="super-secret-db-pass")
    summary = settings.safe_summary()

    assert summary["DB_PASSWORD_SET"] is True
    assert summary["JWT_SECRET_KEY_SET"] is True

    serialized = repr(summary)
    assert "super-secret-db-pass" not in serialized
    assert GOOD_SECRET not in serialized


# ------------------------------------------------- ADMIN02: cookie quản trị riêng
def test_admin_auth_cookie_defaults_are_enabled_in_every_environment():
    """Cookie HttpOnly quản trị bật mặc định (kể cả production) — tách khỏi Website."""
    for env in ("development", "testing", "production"):
        settings = build(APP_ENV=env)
        assert settings.admin_auth_cookie_enabled is True
        assert settings.ADMIN_AUTH_COOKIE_NAME == "sm_admin_refresh"
        assert settings.ADMIN_CSRF_COOKIE_NAME == "sm_admin_csrf"
        assert settings.ADMIN_CSRF_HEADER_NAME == "X-SM-Admin-CSRF"
        assert settings.ADMIN_AUTH_COOKIE_PATH == "/api/auth/admin"
        # Không trùng tên cookie/header với Website.
        assert settings.ADMIN_AUTH_COOKIE_NAME != settings.WEB_AUTH_COOKIE_NAME
        assert settings.ADMIN_CSRF_COOKIE_NAME != settings.WEB_CSRF_COOKIE_NAME
        assert settings.ADMIN_CSRF_HEADER_NAME != settings.WEB_CSRF_HEADER_NAME


def test_admin_auth_cookie_can_be_disabled_explicitly():
    assert build(ADMIN_AUTH_COOKIE_ENABLED="false").admin_auth_cookie_enabled is False
    assert build(ADMIN_AUTH_COOKIE_ENABLED="").admin_auth_cookie_enabled is True


def test_admin_auth_cookie_path_must_be_under_admin_auth():
    with pytest.raises(ValidationError):
        build(ADMIN_AUTH_COOKIE_PATH="/")
    with pytest.raises(ValidationError):
        build(ADMIN_AUTH_COOKIE_PATH="/api/auth")
    assert build(ADMIN_AUTH_COOKIE_PATH="/api/auth/admin/").ADMIN_AUTH_COOKIE_PATH == (
        "/api/auth/admin"
    )


def test_admin_auth_cookie_domain_validation():
    assert build(ADMIN_AUTH_COOKIE_DOMAIN=".stockmate.io.vn").ADMIN_AUTH_COOKIE_DOMAIN == (
        ".stockmate.io.vn"
    )
    assert build(ADMIN_AUTH_COOKIE_DOMAIN="").ADMIN_AUTH_COOKIE_DOMAIN == ""
    with pytest.raises(ValidationError):
        build(ADMIN_AUTH_COOKIE_DOMAIN="https://admin.stockmate.io.vn")
    with pytest.raises(ValidationError):
        build(ADMIN_AUTH_COOKIE_DOMAIN="127.0.0.1")


def test_admin_cookie_settings_in_safe_summary():
    summary = build().safe_summary()
    assert summary["ADMIN_AUTH_COOKIE_ENABLED"] is True
    assert summary["ADMIN_AUTH_COOKIE_NAME"] == "sm_admin_refresh"
    assert summary["ADMIN_CSRF_HEADER_NAME"] == "X-SM-Admin-CSRF"
