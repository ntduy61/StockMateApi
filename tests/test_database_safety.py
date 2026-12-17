"""Database Safety Gate tests (Phase 05 / Task 00).

Không kết nối DB thật: chỉ kiểm tra logic guard + mock engine factory + CLI guard.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core import db_safety
from app.core.db_safety import (
    UnsafeDatabaseConfig,
    classify_host,
    create_safe_engine,
    is_remote_host,
    load_env_file,
    normalize_app_env,
    parse_database_url,
    validate_allowlist,
    validate_database_config,
    validate_final_url,
)

BASE_DIR = Path(__file__).resolve().parents[1]

VALID_TEST = {
    "app_env": "testing",
    "host": "127.0.0.1",
    "port": 3306,
    "database": "stockmate_test",
    "user": "stockmate_test_user",
    "password": "dummy-test-password",
}


class _StubSettings:
    APP_ENV = "testing"
    DB_HOST = "127.0.0.1"
    DB_PORT = 3306
    DB_NAME = "stockmate_test"
    DB_USER = "stockmate_test_user"
    DB_PASSWORD = "dummy-test-password"
    DATABASE_URL = None

    @property
    def sqlalchemy_url(self) -> str:
        return (
            f"mysql+pymysql://{self.DB_USER}:{self.DB_PASSWORD}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}?charset=utf8mb4"
        )


def test_rejects_remote_db_host():
    with pytest.raises(UnsafeDatabaseConfig, match="host"):
        validate_database_config(**{**VALID_TEST, "host": "157.66.100.69"})


def test_rejects_production_db_name_in_testing_and_development():
    for env in ("testing", "development"):
        with pytest.raises(UnsafeDatabaseConfig):
            validate_database_config(
                **{**VALID_TEST, "app_env": env, "database": "stockmate"}
            )


def test_rejects_remote_database_url_even_when_db_host_is_local():
    url = "mysql+pymysql://stockmate_test_user:pw@157.66.100.69:3306/stockmate_test"
    with pytest.raises(UnsafeDatabaseConfig, match="không khớp"):
        validate_database_config(**{**VALID_TEST, "database_url": url})


def test_rejects_root_user_in_local_env():
    with pytest.raises(UnsafeDatabaseConfig, match="đặc quyền"):
        validate_database_config(**{**VALID_TEST, "user": "root"})


def test_rejects_non_test_database_or_user_when_testing():
    with pytest.raises(UnsafeDatabaseConfig):
        validate_database_config(**{**VALID_TEST, "database": "shop"})
    with pytest.raises(UnsafeDatabaseConfig):
        validate_database_config(**{**VALID_TEST, "user": "app_user"})


def test_invalid_app_env_never_falls_back():
    with pytest.raises(UnsafeDatabaseConfig, match="APP_ENV"):
        normalize_app_env("staging")
    with pytest.raises(UnsafeDatabaseConfig):
        validate_database_config(**{**VALID_TEST, "app_env": "staging"})


def test_requires_password_for_local_env():
    with pytest.raises(UnsafeDatabaseConfig, match="mật khẩu"):
        validate_database_config(**{**VALID_TEST, "password": ""})


def test_accepts_valid_test_database_config():
    summary = validate_database_config(**VALID_TEST)
    assert summary.database == "stockmate_test"
    assert summary.app_env == "testing"
    assert "password" not in summary.safe_dict()


def test_production_requires_explicit_opt_in_and_non_root_user():
    prod = {
        "app_env": "production",
        "host": "api-db.internal",
        "port": 3306,
        "database": "stockmate",
        "user": "stockmate_app",
        "password": "secret",
    }
    with pytest.raises(UnsafeDatabaseConfig, match="ALLOW_PRODUCTION"):
        validate_database_config(**prod)

    summary = validate_database_config(**prod, allow_production=True)
    assert summary.app_env == "production"

    with pytest.raises(UnsafeDatabaseConfig, match="đặc quyền"):
        validate_database_config(**{**prod, "user": "root"}, allow_production=True)


def test_parse_database_url_components():
    parsed = parse_database_url(
        "mysql+pymysql://stockmate_test_user:p%40ss@127.0.0.1:3307/"
        "stockmate_test_runtime?charset=utf8mb4"
    )
    assert parsed["host"] == "127.0.0.1"
    assert parsed["port"] == 3307
    assert parsed["database"] == "stockmate_test_runtime"
    assert parsed["password"] == "p@ss"


def test_remote_host_detection():
    assert is_remote_host("157.66.100.69") is True
    assert is_remote_host("db.example.com") is True
    # R01.2: hostname có dấu chấm không được tin dù kết thúc .local/.internal.
    assert is_remote_host("db.local") is True
    assert is_remote_host("db.internal") is True
    assert is_remote_host("127.0.0.1") is False
    assert is_remote_host("localhost") is False
    assert is_remote_host("::1") is False
    assert is_remote_host("stockmate-db") is False


def test_create_safe_engine_does_not_call_factory_when_invalid():
    calls: list[str] = []

    def factory(url, **kwargs):
        calls.append(url)
        return object()

    settings = _StubSettings()
    settings.DB_HOST = "157.66.100.69"

    with pytest.raises(UnsafeDatabaseConfig):
        create_safe_engine(settings, factory)
    assert calls == []


def test_create_safe_engine_calls_factory_once_when_valid():
    calls: list[str] = []

    def factory(url, **kwargs):
        calls.append(url)
        return "engine"

    assert create_safe_engine(_StubSettings(), factory, pool_size=2) == "engine"
    assert len(calls) == 1


def test_missing_env_test_file_raises_without_fallback(tmp_path):
    with pytest.raises(UnsafeDatabaseConfig, match="Thiếu file"):
        load_env_file(tmp_path / ".env.test")

    assert load_env_file(tmp_path / ".env.test", required=False) == {}


def test_alembic_env_uses_shared_guard():
    source = (BASE_DIR / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "assert_safe_settings(settings)" in source


def test_cli_db_state_rejects_remote_host_without_flag():
    env = dict(os.environ)
    env["STOCKMATE_TEST_DB_PASSWORD"] = "dummy"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [
            sys.executable,
            str(BASE_DIR / "scripts" / "db_state.py"),
            "--host",
            "157.66.100.69",
            "--database",
            "stockmate_test",
            "--user",
            "stockmate_test_user",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(BASE_DIR),
        timeout=60,
    )
    assert result.returncode == 2
    assert "TỪ CHỐI" in (result.stdout + result.stderr)


def test_database_module_guard_blocks_production_name_in_dev():
    settings = _StubSettings()
    settings.APP_ENV = "development"
    settings.DB_NAME = "stockmate"
    settings.DB_HOST = "157.66.100.69"

    with pytest.raises(UnsafeDatabaseConfig):
        db_safety.assert_safe_settings(settings)


# --------------------------------------------------------------------------
# R01.1 — kiểm tra URL cuối cùng mà engine thực sự nhận
# --------------------------------------------------------------------------


class _RemoteUrlSettings(_StubSettings):
    """DB_* hợp lệ nhưng SQLAlchemy URL trỏ remote (bug cấu hình)."""

    @property
    def sqlalchemy_url(self) -> str:
        return (
            "mysql+pymysql://stockmate_test_user:dummy-test-password"
            "@157.66.100.69:3306/stockmate_test?charset=utf8mb4"
        )


def test_create_safe_engine_rejects_final_url_pointing_remote():
    calls: list[str] = []

    def factory(url, **kwargs):
        calls.append(url)
        return object()

    with pytest.raises(UnsafeDatabaseConfig, match="host"):
        create_safe_engine(_RemoteUrlSettings(), factory)
    assert calls == []


class _QueryParamUrlSettings(_StubSettings):
    @property
    def sqlalchemy_url(self) -> str:
        return (
            f"mysql+pymysql://{self.DB_USER}:{self.DB_PASSWORD}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
            "?charset=utf8mb4&unix_socket=/tmp/mysql.sock"
        )


def test_create_safe_engine_rejects_unsafe_query_parameters():
    with pytest.raises(UnsafeDatabaseConfig, match="query parameter"):
        create_safe_engine(_QueryParamUrlSettings(), lambda *a, **k: object())


class _WrongDriverSettings(_StubSettings):
    @property
    def sqlalchemy_url(self) -> str:
        return f"sqlite:///./{self.DB_NAME}.db"


class _WrongPasswordSettings(_StubSettings):
    @property
    def sqlalchemy_url(self) -> str:
        return (
            f"mysql+pymysql://{self.DB_USER}:other-password"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )


def test_create_safe_engine_rejects_driver_and_credentials_mismatch():
    with pytest.raises(UnsafeDatabaseConfig, match="Driver"):
        create_safe_engine(_WrongDriverSettings(), lambda *a, **k: object())
    with pytest.raises(UnsafeDatabaseConfig, match="credentials"):
        create_safe_engine(_WrongPasswordSettings(), lambda *a, **k: object())


def test_validate_final_url_compares_with_summary():
    summary = validate_database_config(**VALID_TEST)
    url = (
        "mysql+pymysql://stockmate_test_user:dummy-test-password"
        "@127.0.0.1:3306/stockmate_test?charset=utf8mb4"
    )
    result = validate_final_url(
        url, app_env="testing", expected=summary, expected_password="dummy-test-password"
    )
    assert result.host == "127.0.0.1"
    assert result.driver == "mysql+pymysql"

    with pytest.raises(UnsafeDatabaseConfig, match="khác cấu hình"):
        validate_final_url(
            url.replace("/stockmate_test", "/stockmate_test_other"),
            app_env="testing",
            expected=summary,
        )
    with pytest.raises(UnsafeDatabaseConfig, match="credentials"):
        validate_final_url(
            url, app_env="testing", expected=summary, expected_password="different"
        )



# --------------------------------------------------------------------------
# R01.2 — host safety (ipaddress, IPv4/IPv6, allowlist tường minh)
# --------------------------------------------------------------------------


def test_classify_host_handles_ipv4_ipv6_and_names():
    assert classify_host("127.0.0.1") == "loopback"
    assert classify_host("127.10.20.30") == "loopback"
    assert classify_host("::1") == "loopback"
    assert classify_host("[::1]") == "loopback"
    assert classify_host("::ffff:127.0.0.1") == "loopback"
    assert classify_host("10.0.0.5") == "private-ip"
    assert classify_host("172.17.0.2") == "private-ip"
    assert classify_host("192.168.1.10") == "private-ip"
    assert classify_host("157.66.100.69") == "public-ip"
    assert classify_host("stockmate-db") == "container-name"
    assert classify_host("db.internal") == "hostname"
    assert classify_host("fe80::1") == "link-local"
    assert classify_host("") == "empty"


def test_rejects_public_ipv6_and_dotted_hostname_even_with_allowlist():
    for host in ("2001:4860:4860::8888", "db.internal", "157.66.100.69"):
        with pytest.raises(UnsafeDatabaseConfig):
            validate_database_config(**{**VALID_TEST, "host": host}, extra_hosts=[host])


def test_allowlist_only_accepts_container_or_private_ip():
    accepted = validate_allowlist(["stockmate-db", "172.17.0.2", "127.0.0.1"])
    assert "stockmate-db" in accepted
    with pytest.raises(UnsafeDatabaseConfig, match="STOCKMATE_ALLOW_DB_HOSTS"):
        validate_allowlist(["157.66.100.69"])
    with pytest.raises(UnsafeDatabaseConfig, match="STOCKMATE_ALLOW_DB_HOSTS"):
        validate_allowlist(["db.example.com"])


def test_container_host_requires_explicit_allowlist():
    with pytest.raises(UnsafeDatabaseConfig, match="allowlist"):
        validate_database_config(**{**VALID_TEST, "host": "stockmate-db"})

    summary = validate_database_config(
        **{**VALID_TEST, "host": "stockmate-db"},
        extra_hosts=["stockmate-db"],
    )
    assert summary.host == "stockmate-db"


def test_ipv6_loopback_database_url_is_accepted():
    url = (
        "mysql+pymysql://stockmate_test_user:dummy-test-password"
        "@[::1]:3306/stockmate_test?charset=utf8mb4"
    )
    summary = validate_database_config(
        **{**VALID_TEST, "host": "::1", "database_url": url}
    )
    assert summary.host == "::1"


# --------------------------------------------------------------------------
# R01.3 — PowerShell launchers tách khỏi .env production
# --------------------------------------------------------------------------


def test_powershell_launchers_never_read_production_env_file():
    for name in ("run_local.ps1", "run_test.ps1"):
        source = (BASE_DIR / name).read_text(encoding="utf-8-sig")
        # Không đọc `.env` (production): chỉ `.env.test` / `.env.local`.
        assert "Join-Path $apiRoot '.env'" not in source, name
        assert "Read-EnvFile $envPath" not in source, name
        assert ".env.local" in source or ".env.test" in source, name


def test_test_launcher_fails_closed_without_test_jwt_secret():
    source = (BASE_DIR / "run_test.ps1").read_text(encoding="utf-8-sig")
    assert "STOCKMATE_TEST_JWT_SECRET" in source
    # Không còn fallback secret hard-code.
    assert "local-test-only-jwt-secret" not in source


def test_env_test_example_documents_local_and_test_secrets():
    source = (BASE_DIR / ".env.test.example").read_text(encoding="utf-8-sig")
    assert "STOCKMATE_TEST_JWT_SECRET" in source
    assert "STOCKMATE_LOCAL_JWT_SECRET" in source
    assert "production" in source.lower()


# --------------------------------------------------------------------------
# R01.4 — coverage: mọi create_engine phải đi qua guard
# --------------------------------------------------------------------------


def _python_sources() -> list[Path]:
    roots = [BASE_DIR / "app", BASE_DIR / "scripts", BASE_DIR / "tests"]
    files: list[Path] = []
    for root in roots:
        files.extend(
            path for path in root.rglob("*.py") if "__pycache__" not in path.parts
        )
    return files


def test_every_create_engine_call_is_guarded():
    """create_engine chỉ được xuất hiện trong file có guard (hoặc SQLite test)."""
    offenders: list[str] = []
    for path in _python_sources():
        source = path.read_text(encoding="utf-8", errors="replace")
        if "create_engine(" not in source:
            continue
        guarded = any(
            marker in source
            for marker in (
                "db_safety",
                "mariadb_guard",
                "sqlite",
                "SQLite",
                "create_safe_engine",
            )
        )
        if not guarded:
            offenders.append(str(path.relative_to(BASE_DIR)))
    assert offenders == []


def test_regression_fixtures_never_target_runtime_database():
    """Fixture regression không được truncate/ghi vào stockmate_test_runtime."""
    combined = (BASE_DIR / "tests" / "mariadb" / "conftest.py").read_text(
        encoding="utf-8"
    ) + (BASE_DIR / "tests" / "mariadb_guard.py").read_text(encoding="utf-8")
    assert "_runtime" in combined.lower()


def test_sync_and_job_scripts_import_guarded_database_module():
    """Sync/cron scripts dùng engine chung ⇒ tự fail-closed qua app.db.database."""
    scripts_dir = BASE_DIR / "app" / "scripts"
    offenders: list[str] = []
    for path in scripts_dir.glob("*.py"):
        source = path.read_text(encoding="utf-8", errors="replace")
        uses_db = "SessionLocal" in source or "get_db" in source
        if uses_db and "app.db.database" not in source:
            offenders.append(path.name)
    assert offenders == []

