"""Quản trị credential + trạng thái StockMateCollector (ADMIN05A / TASK 02).

Cách dùng (chạy trên máy API chính, KHÔNG cần trên VPS collector):

    python -m app.scripts.collector_admin provision --id collector-01 --name "VPS Collector 01"
    python -m app.scripts.collector_admin revoke --id collector-01
    python -m app.scripts.collector_admin list
    python -m app.scripts.collector_admin status

Nguyên tắc bảo mật:

- Khoá bí mật **không lưu trong DB**. Secret của collector được suy ra từ
  ``COLLECTOR_MASTER_KEY`` (env API chính) + ``collector_id`` bằng HMAC-SHA256.
- ``provision`` in secret **một lần** duy nhất để đưa sang VPS collector (điền
  ``COLLECTOR_SECRET`` trong ``.env`` của collector). Không ghi secret vào log.
- Thu hồi: ``revoke`` tắt bản ghi (``is_active=0``, ``revoked_at``) — mọi request
  của collector đó bị từ chối 401 ngay lập tức.
- Đổi master key = đổi toàn bộ secret (cần provision/cấu hình lại collector).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import sys

from sqlalchemy import text

from app.core.config import get_settings
from app.services.collector_auth import derive_collector_secret
from app.services.collector_service import collector_status_snapshot


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _session():
    from app.db.database import SessionLocal

    return SessionLocal()


def _print(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def cmd_provision(args: argparse.Namespace) -> int:
    settings = get_settings()
    master = (settings.COLLECTOR_MASTER_KEY or "").strip()
    if len(master) < 32:
        print(
            "Thiếu COLLECTOR_MASTER_KEY (>= 32 ký tự) trong môi trường API.",
            file=sys.stderr,
        )
        return 2
    now = _utcnow_naive()
    db = _session()
    try:
        existing = (
            db.execute(
                text(
                    "SELECT collector_id, is_active, revoked_at FROM collector_credentials "
                    "WHERE collector_id = :cid"
                ),
                {"cid": args.id},
            )
            .mappings()
            .first()
        )
        if existing is None:
            db.execute(
                text(
                    "INSERT INTO collector_credentials (collector_id, name, is_active, "
                    "created_at, notes) VALUES (:cid, :name, 1, :now, :notes)"
                ),
                {
                    "cid": args.id,
                    "name": args.name or args.id,
                    "now": now,
                    "notes": args.notes,
                },
            )
        else:
            db.execute(
                text(
                    "UPDATE collector_credentials SET name = :name, is_active = 1, "
                    "revoked_at = NULL, notes = :notes WHERE collector_id = :cid"
                ),
                {
                    "cid": args.id,
                    "name": args.name or args.id,
                    "notes": args.notes,
                },
            )
        db.commit()
        secret = derive_collector_secret(master, args.id)
        _print(
            {
                "collector_id": args.id,
                "name": args.name or args.id,
                "reactivated": existing is not None,
                "feature_flag_enabled": bool(settings.COLLECTOR_API_ENABLED),
                "secret": secret,
                "warning": (
                    "Secret chỉ hiển thị ở đây. Điền COLLECTOR_ID/COLLECTOR_SECRET "
                    "trong .env của VPS collector; không lưu vào log/chat."
                ),
            }
        )
        return 0
    finally:
        db.close()


def cmd_revoke(args: argparse.Namespace) -> int:
    now = _utcnow_naive()
    db = _session()
    try:
        result = db.execute(
            text(
                "UPDATE collector_credentials SET is_active = 0, revoked_at = :now "
                "WHERE collector_id = :cid AND revoked_at IS NULL"
            ),
            {"cid": args.id, "now": now},
        )
        db.commit()
        _print(
            {
                "collector_id": args.id,
                "revoked": bool(result.rowcount),
                "revoked_at": now.isoformat(),
            }
        )
        return 0 if result.rowcount else 1
    finally:
        db.close()


def cmd_list(_args: argparse.Namespace) -> int:
    db = _session()
    try:
        rows = (
            db.execute(
                text(
                    "SELECT collector_id, name, is_active, created_at, revoked_at, "
                    "last_seen_at, last_ip FROM collector_credentials "
                    "ORDER BY collector_id"
                )
            )
            .mappings()
            .all()
        )
        _print({"collectors": [dict(row) for row in rows]})
        return 0
    finally:
        db.close()


def cmd_status(_args: argparse.Namespace) -> int:
    db = _session()
    try:
        _print(collector_status_snapshot(db))
        return 0
    finally:
        db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    provision = sub.add_parser("provision", help="Tạo/kích hoạt collector + in secret")
    provision.add_argument("--id", required=True, help="Collector id (vd collector-01)")
    provision.add_argument("--name", default=None, help="Tên hiển thị")
    provision.add_argument("--notes", default=None, help="Ghi chú vận hành")
    provision.set_defaults(func=cmd_provision)

    revoke = sub.add_parser("revoke", help="Thu hồi credential collector")
    revoke.add_argument("--id", required=True)
    revoke.set_defaults(func=cmd_revoke)

    listing = sub.add_parser("list", help="Liệt kê collector (không có secret)")
    listing.set_defaults(func=cmd_list)

    status = sub.add_parser("status", help="Trạng thái hàng đợi/heartbeat/kết quả")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())