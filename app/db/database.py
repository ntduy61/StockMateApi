"""Kết nối database tập trung (cấu hình lấy từ ``app.core.config``).

Ghi chú Phase 02A:
- Không còn đọc biến môi trường rải rác trong module này (tất cả đi qua
  ``app.core.config``).
- Password được URL-encode nên mật khẩu chứa ký tự đặc biệt (``@``, ``:``, ``/``)
  không làm hỏng DATABASE_URL.
- Giữ nguyên tên các export cũ (``DATABASE_URL``, ``engine``, ``SessionLocal``,
  ``Base``, ``get_db``) để toàn bộ script ETL hiện có không bị ảnh hưởng.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import get_settings
from app.core.db_safety import assert_safe_settings, create_safe_engine

settings = get_settings()

#: Phase 05 / Task 00: chặn cấu hình DB không an toàn TRƯỚC khi tạo engine.
#: (Development/Testing chỉ loopback + DB test; production cần opt-in tường minh.)
DB_SAFETY_SUMMARY = assert_safe_settings(settings)

#: Các hằng số giữ lại để tương thích ngược với code cũ (không chứa secret).
DB_HOST = settings.DB_HOST
DB_PORT = str(settings.DB_PORT)
DB_NAME = settings.DB_NAME
DB_USER = settings.DB_USER

#: KHÔNG log giá trị này (có chứa password).
DATABASE_URL = settings.sqlalchemy_url

engine = create_safe_engine(
    settings,
    create_engine,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_recycle=settings.DB_POOL_RECYCLE,
    pool_pre_ping=True,
    connect_args={"connect_timeout": settings.DB_CONNECT_TIMEOUT},
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

