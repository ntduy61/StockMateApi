"""Tạo bảng user_sessions cho refresh-token rotation & thu hồi.

Phase 02B (draft) → Phase 02C (verified trên MariaDB test).

Chiến lược baseline an toàn:
- Bảng **chưa tồn tại** ⇒ tạo mới (DB mới hoàn toàn hoặc DB cũ chưa có bảng).
- Bảng **đã tồn tại** (DB có sẵn, chưa được Alembic quản lý) ⇒ **không tạo lại**;
  kiểm tra các cột bắt buộc; thiếu cột ⇒ báo lỗi rõ ràng để chủ dự án xử lý tay
  (không tự ý ALTER/drop dữ liệu phiên).
- Index được tạo nếu thiếu (idempotent).

Downgrade chỉ drop index + bảng do migration này tạo — **mất toàn bộ phiên đăng nhập**
(người dùng phải đăng nhập lại). Không ảnh hưởng dữ liệu tài khoản/danh mục.

Revision ID: 0001_user_sessions
Revises:
Create Date: 2026-12-12
"""

from alembic import context, op
import sqlalchemy as sa

revision = "0001_user_sessions"
down_revision = None
branch_labels = None
depends_on = None

REQUIRED_COLUMNS = {
    "id",
    "user_id",
    "refresh_token_hash",
    "previous_token_hash",
    "token_family_id",
    "device_name",
    "user_agent",
    "ip_address",
    "created_at",
    "last_used_at",
    "expires_at",
    "revoked_at",
    "revoked_reason",
}

INDEXES = {
    "idx_user_sessions_user": ["user_id"],
    "idx_user_sessions_family": ["token_family_id"],
    "idx_user_sessions_expires": ["expires_at"],
}


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _inspector().has_table(name)


def _column_names(table: str) -> set[str]:
    return {column["name"] for column in _inspector().get_columns(table)}


def _index_names(table: str) -> set[str]:
    names = {index["name"] for index in _inspector().get_indexes(table)}
    # unique constraint (refresh_token_hash) do create_table tạo — không nằm trong get_indexes
    return names


def upgrade() -> None:
    if _online() and _has_table("user_sessions"):
        missing = REQUIRED_COLUMNS - _column_names("user_sessions")
        if missing:
            raise RuntimeError(
                "Bảng user_sessions đã tồn tại nhưng THIẾU cột: "
                f"{sorted(missing)}. Không tự động ALTER — cần chủ dự án xác minh "
                "schema và xử lý thủ công (xem 05_ALEMBIC_MIGRATION_REPORT.md)."
            )
    else:
        op.create_table(
            "user_sessions",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column(
                "user_id",
                sa.BigInteger(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("refresh_token_hash", sa.String(length=128), nullable=False),
            sa.Column("previous_token_hash", sa.String(length=128), nullable=True),
            sa.Column("token_family_id", sa.String(length=64), nullable=False),
            sa.Column("device_name", sa.String(length=255), nullable=True),
            sa.Column("user_agent", sa.String(length=255), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP"),
                nullable=False,
            ),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_reason", sa.String(length=64), nullable=True),
            sa.UniqueConstraint(
                "refresh_token_hash", name="uq_user_sessions_refresh_hash"
            ),
        )

    _create_missing_indexes()


def _create_missing_indexes() -> None:
    existing = _index_names("user_sessions") if _online() else set()
    for name, columns in INDEXES.items():
        if name in existing:
            continue
        op.create_index(name, "user_sessions", columns)


def downgrade() -> None:
    # Drop cả bảng là đủ (MariaDB xoá index + FK theo bảng).
    # Không drop index riêng: idx_user_sessions_user phục vụ FK ⇒ lỗi 1553.
    if not _online() or _has_table("user_sessions"):
        op.drop_table("user_sessions")

