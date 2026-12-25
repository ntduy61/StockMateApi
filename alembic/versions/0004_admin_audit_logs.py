"""Bảng nhật ký hoạt động quản trị (ADMIN02).

Migration **bổ sung**, tương thích MariaDB 10.1.48 (không dùng kiểu ``JSON``,
``CHECK`` hay cột ``TIMESTAMP`` nhiều default):

- Tạo bảng ``admin_audit_logs``: người thực hiện (snapshot ``admin_username``),
  hành động, đối tượng bị tác động (snapshot ``target_username``), chi tiết JSON
  dạng ``TEXT``, IP, thời điểm.
- **Không** đặt FK tới ``users``: nhật ký phải còn nguyên khi tài khoản bị xoá
  theo yêu cầu người dùng (và tránh ràng buộc khoá ngoài khi nâng cấp).
- Idempotent: bảng đã tồn tại ⇒ kiểm tra cột bắt buộc, thiếu ⇒ dừng rõ ràng
  (không tự ALTER); thiếu index ⇒ tạo index.
- Downgrade chỉ drop bảng do migration này tạo — không đụng dữ liệu khác.
- **Không chạy migration này trên production** trong Phase ADMIN02.

Revision ID: 0004_admin_audit_logs
Revises: 0003_alert_direction_push
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0004_admin_audit_logs"
down_revision = "0003_alert_direction_push"
branch_labels = None
depends_on = None

TABLE = "admin_audit_logs"
REQUIRED_COLUMNS = {
    "id",
    "admin_user_id",
    "admin_username",
    "action",
    "target_user_id",
    "target_username",
    "details",
    "ip_address",
    "created_at",
}
INDEXES = (
    ("idx_admin_audit_created", ["created_at"]),
    ("idx_admin_audit_admin", ["admin_user_id"]),
    ("idx_admin_audit_target", ["target_user_id"]),
    ("idx_admin_audit_action", ["action"]),
)


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    if _online() and _inspector().has_table(TABLE):
        existing = {column["name"] for column in _inspector().get_columns(TABLE)}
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
            sa.Column("admin_user_id", sa.BigInteger(), nullable=True),
            sa.Column("admin_username", sa.String(length=50), nullable=True),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("target_user_id", sa.BigInteger(), nullable=True),
            sa.Column("target_username", sa.String(length=50), nullable=True),
            sa.Column("details", sa.Text(), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP"),
                nullable=False,
            ),
        )

    if _online():
        existing_indexes = {
            index["name"] for index in _inspector().get_indexes(TABLE)
        }
    else:
        existing_indexes = set()

    for name, columns in INDEXES:
        if name in existing_indexes:
            continue
        op.create_index(name, TABLE, columns)


def downgrade() -> None:
    # Drop cả bảng là đủ: MariaDB xoá index theo bảng (không drop index riêng
    # để tránh lỗi khi index đang phục vụ ràng buộc).
    if not _online() or _inspector().has_table(TABLE):
        op.drop_table(TABLE)
