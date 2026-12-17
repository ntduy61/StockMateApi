"""Cấu hình pytest cho StockMate API (Phase 02A).

Toàn bộ test chạy **offline**: không kết nối database thật, không gọi mạng.
Các biến môi trường dưới đây được set TRƯỚC khi import bất kỳ module ``app.*``
nào để ``app.core.config.Settings`` không đọc giá trị thật từ ``.env``.
"""

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Secret giả chỉ dùng cho unit test — KHÔNG phải giá trị production.
TEST_JWT_SECRET = "unit-test-only-jwt-secret-0123456789abcdef"

os.environ["APP_ENV"] = "testing"
os.environ["DEBUG"] = "false"
os.environ["ENABLE_DOCS"] = "true"
os.environ["JWT_SECRET_KEY"] = TEST_JWT_SECRET
os.environ["JWT_ALGORITHM"] = "HS256"
os.environ["JWT_EXPIRE_MINUTES"] = "60"
os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "3306"
os.environ["DB_NAME"] = "stockmate_test"
os.environ["DB_USER"] = "stockmate_test_user"
os.environ["DB_PASSWORD"] = "unit-test-db-password"
os.environ["STORE_ENDPOINT_ENABLED"] = "false"

import pytest  # noqa: E402

from app.core.config import get_settings  # noqa: E402


@pytest.fixture()
def settings_env(monkeypatch):
    """Đổi biến môi trường + xoá cache settings trong phạm vi 1 test."""
    monkeypatch.setenv("JWT_SECRET_KEY", TEST_JWT_SECRET)

    def _apply(**kwargs):
        for key, value in kwargs.items():
            monkeypatch.setenv(key, str(value))
        get_settings.cache_clear()
        return get_settings()

    yield _apply

    get_settings.cache_clear()


# --------------------------------------------------------- Phase 02B fixtures
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


@pytest.fixture()
def api_client():
    """TestClient dùng DB SQLite in-memory + reset rate limiter mỗi test.

    Trả về ``(client, SessionFactory)``.
    """
    from fastapi.testclient import TestClient

    import db_factory
    from app.core.cache import reset_cache
    from app.core.pdf_delivery import reset_pdf_limiter
    from app.core.rate_limit import reset_limiter_singleton
    from app.db.database import get_db
    from app.main import app

    # Phase 05 / Task 00: khẳng định guard đã resolve đúng môi trường test
    # trước khi cấp client (không cho test chạm DB remote/production).
    from app.core.config import get_settings
    from app.core.db_safety import assert_safe_settings

    summary = assert_safe_settings(get_settings())
    assert summary.app_env == "testing", summary.safe_dict()
    assert summary.database.startswith("stockmate_test"), summary.safe_dict()

    reset_limiter_singleton()
    reset_pdf_limiter()
    reset_cache()

    engine = db_factory.create_sqlite_engine()
    session_factory = db_factory.create_session_factory(engine)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            yield client, session_factory
    finally:
        app.dependency_overrides.clear()
        reset_limiter_singleton()
        reset_pdf_limiter()
        reset_cache()

