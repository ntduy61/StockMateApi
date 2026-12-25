"""Xóa tài khoản & dữ liệu cá nhân liên quan (Phase 02B — Task 05).

Nguyên tắc:
- **Hard delete**: không giữ dữ liệu cá nhân vô thời hạn dưới dạng soft-delete.
- **Chỉ dữ liệu của chính user**: mọi bảng cá nhân đều lọc theo ``user_id`` (hoặc
  ``portfolio_id`` thuộc user).
- **Không xóa dữ liệu thị trường dùng chung** (stocks, stock_prices, news, ...).
- **Một transaction**: lỗi giữa chừng ⇒ rollback toàn bộ, không để dữ liệu nửa vời.
- Bảng có thể chưa tồn tại ở deployment cũ ⇒ bỏ qua an toàn (dò qua Inspector).

Bảng dữ liệu cá nhân (xem ``ACCOUNT_DELETION_DATA_MAP.md``):
``investment_transactions``, ``investment_fee_settings``, ``investment_portfolios``,
``watchlist_price_alert_logs``, ``news_push_logs``, ``push_devices``,
``notifications``, ``notification_settings``, ``price_alerts``, ``watchlists``,
``user_sessions`` và cuối cùng ``users``.
"""

from __future__ import annotations

import logging

from sqlalchemy import bindparam, inspect, text
from sqlalchemy.orm import Session

from app.models.models import User

logger = logging.getLogger(__name__)


def _existing_tables(db: Session) -> set[str]:
    try:
        return set(inspect(db.bind).get_table_names())
    except Exception:  # pragma: no cover - phòng hờ engine đặc biệt
        return set()


def _delete(db: Session, sql: str, params: dict) -> int:
    result = db.execute(text(sql), params)
    return int(result.rowcount or 0)


def delete_user_account(db: Session, user: User) -> dict[str, int]:
    """Xóa toàn bộ dữ liệu cá nhân của ``user`` trong 1 transaction.

    Trả về bảng đếm số dòng đã xóa (không chứa PII).
    """
    user_id = int(user.id)
    counts: dict[str, int] = {}
    tables = _existing_tables(db)

    def has(name: str) -> bool:
        return name in tables

    try:
        # 1) Danh mục đầu tư: xóa con trước (transactions, fee settings) rồi portfolio.
        portfolio_ids: list[int] = []
        if has("investment_portfolios"):
            portfolio_ids = [
                int(row[0])
                for row in db.execute(
                    text("SELECT id FROM investment_portfolios WHERE user_id = :uid"),
                    {"uid": user_id},
                ).all()
            ]

        if portfolio_ids:
            ids_stmt = text(
                "DELETE FROM investment_transactions WHERE portfolio_id IN :ids"
            ).bindparams(bindparam("ids", expanding=True))
            counts["investment_transactions"] = int(
                db.execute(
                    ids_stmt, {"ids": portfolio_ids}
                ).rowcount or 0
            )

            if has("investment_fee_settings"):
                fee_stmt = text(
                    "DELETE FROM investment_fee_settings WHERE portfolio_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True))
                counts["investment_fee_settings"] = int(
                    db.execute(fee_stmt, {"ids": portfolio_ids}).rowcount or 0
                )

            counts["investment_portfolios"] = _delete(
                db,
                "DELETE FROM investment_portfolios WHERE user_id = :uid",
                {"uid": user_id},
            )

        # 2) Các bảng cá nhân có cột user_id.
        per_user_tables = [
            "watchlist_price_alert_logs",
            "news_push_logs",
            "push_devices",
            "notifications",
            "notification_settings",
            "price_alerts",
            "watchlists",
        ]
        for name in per_user_tables:
            if not has(name):
                continue
            counts[name] = _delete(
                db,
                f"DELETE FROM {name} WHERE user_id = :uid",
                {"uid": user_id},
            )

        # 3) Thu hồi + xóa phiên đăng nhập (không để refresh token sống sót).
        if has("user_sessions"):
            session_ids = [
                int(row[0])
                for row in db.execute(
                    text("SELECT id FROM user_sessions WHERE user_id = :uid"),
                    {"uid": user_id},
                ).all()
            ]
            # Lịch sử token đã rotate cũng là dữ liệu phiên của user: xoá tường
            # minh (không chỉ dựa vào FK ON DELETE CASCADE — SQLite/test schema
            # không có cascade, và cần bảo đảm không sót hash token).
            if session_ids and has("user_session_token_history"):
                history_stmt = text(
                    "DELETE FROM user_session_token_history WHERE session_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True))
                counts["user_session_token_history"] = int(
                    db.execute(history_stmt, {"ids": session_ids}).rowcount or 0
                )
            counts["user_sessions"] = _delete(
                db,
                "DELETE FROM user_sessions WHERE user_id = :uid",
                {"uid": user_id},
            )

        # 4) Xóa tài khoản (hard delete).
        counts["users"] = _delete(
            db,
            "DELETE FROM users WHERE id = :uid",
            {"uid": user_id},
        )

        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        # Chỉ log loại lỗi, không log dữ liệu người dùng.
        logger.error("Xóa tài khoản thất bại (loại lỗi: %s)", type(exc).__name__)
        raise

    return counts


__all__ = ["delete_user_account"]
