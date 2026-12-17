"""Bảng lịch sử hash refresh token đã rotate (Phase 02C).

Mục đích: phát hiện **reuse nhiều vòng** (A → B → C rồi dùng lại A). Phase 02B chỉ
so sánh ``previous_token_hash`` nên bỏ sót token cũ hơn 1 vòng.

- Chỉ lưu SHA-256 (không plaintext).
- Giới hạn số bản ghi/phiên ở tầng ứng dụng (``REFRESH_TOKEN_HISTORY_MAX``).
- Xoá theo ``session_id`` (FK CASCADE) khi phiên bị xoá.
- Idempotent: bảng đã tồn tại ⇒ bỏ qua (DB có sẵn ngoài Alembic).

Revision ID: 0002_session_token_history
Revises: 0001_user_sessions
Create Date: 2026-12-12
"""

from alembic import context, op
import sqlalchemy as sa

revision = "0002_session_token_history"
down_revision = "0001_user_sessions"
branch_labels = None
depends_on = None

TABLE = "user_session_token_history"
INDEX_NAME = "idx_session_history_session"
REQUIRED_COLUMNS = {"id", "session_id", "token_hash", "replaced_at"}


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    if _online() and _inspector().has_table(TABLE):
        existing = {c["name"] for c in _inspector().get_columns(TABLE)}
        missing = REQUIRED_COLUMNS - existing
        if missing:
            raise RuntimeError(
                f"Bảng {TABLE} đã tồn tại nhưng thiếu cột {sorted(missing)}. "
                "Cần xử lý thủ công trước khi chạy tiếp."
            )
    else:
        op.create_table(
            TABLE,
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column(
                "session_id",
                sa.BigInteger(),
                sa.ForeignKey("user_sessions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_hash", sa.String(length=128), nullable=False),
            sa.Column(
                "replaced_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP"),
                nullable=False,
            ),
            sa.UniqueConstraint("token_hash", name="uq_session_history_hash"),
        )

    if _online():
        indexes = {index["name"] for index in _inspector().get_indexes(TABLE)}
        if INDEX_NAME in indexes:
            return
    op.create_index(INDEX_NAME, TABLE, ["session_id"])


def downgrade() -> None:
    # Drop cả bảng là đủ: MariaDB xoá index + FK constraint theo bảng.
    # (Không drop index riêng vì index đang phục vụ FK ⇒ lỗi 1553.)
    if not _online() or _inspector().has_table(TABLE):
        op.drop_table(TABLE)
        return
