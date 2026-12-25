"""Nghiệp vụ quản trị người dùng & phiên đăng nhập (ADMIN02 → siết chặt ADMIN03).

Nguyên tắc:

- **Không trả dữ liệu nhạy cảm**: không bao giờ serialize ``password_hash``,
  refresh token, hash token hay lịch sử token.
- **Không xóa cứng tài khoản** trong phase này (chỉ khóa/mở khóa).
- **Khóa tài khoản** ⇒ thu hồi toàn bộ phiên trong CÙNG transaction với cập nhật
  user + ghi nhật ký quản trị.
- **Bảo vệ quản trị**: không cho admin tự khóa mình; không cho khóa quản trị
  viên đang hoạt động cuối cùng — **kể cả khi nhiều thao tác khóa chạy đồng
  thời** (ADMIN03 / TASK 00): thao tác khóa đọc danh sách admin đang hoạt động
  bằng khoá dòng ``SELECT ... FOR UPDATE`` (MariaDB/InnoDB) + mutex trong
  process, sau khi chờ khoá thì đọc lại dòng đích ⇒ 2 request khóa 2 admin khác
  nhau được tuần tự hoá, request sau thấy đúng số admin còn hoạt động.
- **Audit bắt buộc, cùng transaction**: thay đổi dữ liệu + nhật ký quản trị
  commit trong một transaction; audit lỗi ⇒ rollback + lỗi 503 (không commit
  nửa vời).
- **Không tự nâng quyền**: API sửa thông tin chỉ nhận họ tên + email; không nhận
  ``role``/``is_active``/``username``.
- Lọc/tìm kiếm/phân trang thực hiện ở **backend** (SQL), dữ liệu thật.
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Literal

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.models import User, UserSession, UserSessionTokenHistory
from app.services.admin_audit import (
    ACTION_SESSION_REVOKE,
    ACTION_SESSION_REVOKE_ALL,
    ACTION_USER_LOCK,
    ACTION_USER_UNLOCK,
    ACTION_USER_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    AdminActionError,
    audited_transaction,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_datetime
from app.services.session_service import revoke_all_sessions, revoke_session

#: Alias nội bộ — giữ nguyên tên cũ cho các lời gọi bên dưới.
_audited_transaction = audited_transaction
_escape_like = escape_like
_clamp_page = clamp_page
_total_pages = total_pages

logger = logging.getLogger(__name__)

#: Mutex trong process cho thao tác đổi trạng thái tài khoản quản trị. Kết hợp
#: với khoá dòng DB (``SELECT ... FOR UPDATE``) để:
#: - 1 process (uvicorn 1 worker): tuần tự hoá hoàn toàn, không cần chờ DB;
#: - nhiều worker/process: khoá dòng DB đảm bảo đúng trên MariaDB/InnoDB.
_ADMIN_STATUS_GUARD = threading.Lock()

#: Giá trị ``status`` hợp lệ cho bộ lọc.
USER_STATUS_VALUES = ("all", "active", "inactive")
#: Giá trị ``role`` hợp lệ cho bộ lọc.
USER_ROLE_VALUES = ("all", "user", "admin")
#: Cột được phép sắp xếp (whitelist — không nhận tên cột từ client).
SORT_FIELDS = {
    "created_at": User.created_at,
    "last_login_at": User.last_login_at,
    "username": User.username,
    "email": User.email,
    "id": User.id,
}
#: Lý do thu hồi phiên khi admin thao tác.
REVOKE_REASON_ADMIN = "admin_revoked"
REVOKE_REASON_ADMIN_ALL = "admin_revoke_all"
REVOKE_REASON_ACCOUNT_LOCKED = "account_locked"


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _user_filters(
    *,
    search: str | None,
    status: str,
    role: str,
    registered_from: date | None,
    registered_to: date | None,
) -> list[Any]:
    conditions: list[Any] = []

    term = (search or "").strip()
    if term:
        pattern = f"%{_escape_like(term)}%"
        conditions.append(
            or_(
                User.username.ilike(pattern, escape="\\"),
                User.email.ilike(pattern, escape="\\"),
                User.full_name.ilike(pattern, escape="\\"),
            )
        )

    if status == "active":
        conditions.append(User.is_active.is_(True))
    elif status == "inactive":
        conditions.append(User.is_active.is_(False))

    if role in {"user", "admin"}:
        conditions.append(User.role == role)

    if registered_from is not None:
        conditions.append(
            User.created_at >= datetime.combine(registered_from, time.min)
        )
    if registered_to is not None:
        conditions.append(
            User.created_at
            < datetime.combine(registered_to + timedelta(days=1), time.min)
        )

    return conditions


def _active_session_counts(db: Session, user_ids: Iterable[int]) -> dict[int, int]:
    ids = [int(value) for value in user_ids]
    if not ids:
        return {}
    now = utcnow_naive()
    rows = db.execute(
        select(UserSession.user_id, func.count(UserSession.id))
        .where(
            UserSession.user_id.in_(ids),
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        .group_by(UserSession.user_id)
    ).all()
    return {int(user_id): int(count) for user_id, count in rows}


def serialize_admin_user(user: User, *, active_sessions: int = 0) -> dict[str, Any]:
    """Thông tin người dùng an toàn cho API quản trị (KHÔNG có password_hash)."""
    return {
        "id": int(user.id),
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": bool(user.is_active),
        "created_at": iso_datetime(user.created_at),
        "updated_at": iso_datetime(user.updated_at),
        "last_login_at": iso_datetime(user.last_login_at),
        "active_sessions": int(active_sessions or 0),
    }


def list_admin_users(
    db: Session,
    *,
    search: str | None = None,
    status: str = "all",
    role: str = "all",
    registered_from: date | None = None,
    registered_to: date | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort_by: str = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Danh sách người dùng từ database: tìm kiếm, lọc, sắp xếp, phân trang."""
    if registered_from and registered_to and registered_from > registered_to:
        raise AdminActionError(
            422, "Khoảng ngày đăng ký không hợp lệ (từ ngày phải trước đến ngày)."
        )

    safe_page, safe_size = _clamp_page(page, page_size)
    conditions = _user_filters(
        search=search,
        status=status if status in USER_STATUS_VALUES else "all",
        role=role if role in USER_ROLE_VALUES else "all",
        registered_from=registered_from,
        registered_to=registered_to,
    )

    count_stmt = select(func.count(User.id))
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total = int(db.scalar(count_stmt) or 0)

    column = SORT_FIELDS.get(sort_by, User.created_at)
    order = column.asc() if sort_order == "asc" else column.desc()

    stmt = select(User)
    if conditions:
        stmt = stmt.where(*conditions)
    stmt = (
        stmt.order_by(order, User.id.desc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    )
    users = list(db.scalars(stmt).all())
    counts = _active_session_counts(db, (user.id for user in users))

    return {
        "items": [
            serialize_admin_user(user, active_sessions=counts.get(int(user.id), 0))
            for user in users
        ],
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": _total_pages(total, safe_size),
    }


def _get_user_or_404(db: Session, user_id: int) -> User:
    user = db.get(User, int(user_id))
    if user is None:
        raise AdminActionError(404, "Không tìm thấy người dùng.")
    return user


def get_admin_user_detail(db: Session, user_id: int) -> dict[str, Any]:
    """Chi tiết 1 người dùng + thống kê phiên (không gồm dữ liệu nhạy cảm)."""
    user = _get_user_or_404(db, user_id)
    now = utcnow_naive()
    total_sessions = int(
        db.scalar(
            select(func.count(UserSession.id)).where(UserSession.user_id == user.id)
        )
        or 0
    )
    active_sessions = int(
        db.scalar(
            select(func.count(UserSession.id)).where(
                UserSession.user_id == user.id,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
            )
        )
        or 0
    )
    last_activity = db.scalar(
        select(func.max(UserSession.last_used_at)).where(
            UserSession.user_id == user.id
        )
    )
    payload = serialize_admin_user(user, active_sessions=active_sessions)
    payload["total_sessions"] = total_sessions
    payload["last_session_activity_at"] = iso_datetime(last_activity)
    return payload


def _locked_admin_accounts_stmt():
    """Câu SELECT khoá **mọi** dòng quản trị (dùng cho test biên dịch).

    Cố ý **không** lọc ``is_active`` trong WHERE:
    - Cần đọc trạng thái ``is_active`` mới nhất sau khi chờ khoá (bản đã commit
      của transaction khác) ⇒ lọc trong Python.
    - Tránh lỗi MariaDB 1020 ("Record has changed since last read in table
      'users'") — lỗi này xảy ra khi locking read dùng WHERE mà bản cập nhật
      mới nhất của dòng không còn thoả điều kiện (ví dụ ``is_active = 1`` vừa
      bị transaction khác đổi thành 0) trong khi transaction đã có snapshot
      REPEATABLE READ.
    - ``ORDER BY users.id`` ⇒ thứ tự khoá cố định giữa các transaction ⇒ không
      deadlock khi 2 thao tác khóa chạy đồng thời.
    """
    return select(User.id, User.is_active).where(User.role == "admin").order_by(User.id)


def _active_admin_count(db: Session) -> int:
    return int(
        db.scalar(
            select(func.count(User.id)).where(
                User.role == "admin", User.is_active.is_(True)
            )
        )
        or 0
    )


def _lock_active_admin_ids(db: Session) -> list[int]:
    """Khoá các dòng admin rồi trả về danh sách id admin **đang hoạt động**.

    Trên MariaDB/InnoDB, locking read đọc **phiên bản đã commit mới nhất** và
    giữ khoá tới khi transaction kết thúc ⇒ 2 thao tác khóa 2 admin khác nhau
    đồng thời được tuần tự hoá: request thứ hai chờ, sau đó đọc lại thấy đúng
    số admin còn hoạt động (không thể khóa tới 0 admin).

    SQLite (unit test offline) không hỗ trợ ``FOR UPDATE`` nên bỏ qua mệnh đề
    này (mutex trong process + transaction tuần tự đảm bảo ở môi trường test).
    """
    stmt = _locked_admin_accounts_stmt()
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    rows = db.execute(stmt.execution_options(populate_existing=True)).all()
    return [int(user_id) for user_id, is_active in rows if bool(is_active)]


def _load_user_for_update(db: Session, user_id: int) -> User | None:
    """Đọc lại người dùng bằng locking read (giá trị mới nhất sau khi chờ khoá)."""
    stmt = select(User).where(User.id == int(user_id))
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return (
        db.execute(stmt.execution_options(populate_existing=True)).scalars().first()
    )


def _prepare_admin_status_transaction(db: Session) -> None:
    """Chuẩn bị transaction để khoá dòng admin an toàn trên MariaDB/InnoDB.

    Request đã ``SELECT`` trong ``get_current_user``/``require_admin`` ⇒
    transaction hiện tại đã có snapshot REPEATABLE READ. Nếu sau khi chờ khoá,
    locking read gặp dòng đã bị transaction khác cập nhật, MariaDB ném lỗi
    **1020** ("Record has changed since last read in table 'users'").

    Cách xử lý: kết thúc transaction đọc hiện tại (chưa có thay đổi nào trong
    service này) rồi đặt isolation ``READ COMMITTED`` cho transaction kế tiếp
    ⇒ ``SELECT ... FOR UPDATE`` chờ khoá xong sẽ đọc **bản đã commit mới nhất**
    của đúng dòng đó (đã kiểm chứng trên MariaDB test: 2 request khóa 2 admin
    đồng thời ⇒ 1 thành công, 1 nhận lỗi "admin cuối cùng", không còn 1020).

    SQLite (unit test offline) không có khái niệm isolation này ⇒ bỏ qua.
    """
    if db.bind is None or db.bind.dialect.name == "sqlite":
        return
    db.rollback()
    db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))


def update_admin_user(
    db: Session,
    *,
    admin: User,
    user_id: int,
    full_name: str | None = None,
    email: str | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Cập nhật thông tin cơ bản (họ tên, email). KHÔNG đổi role/is_active."""
    target = _get_user_or_404(db, user_id)
    changes: dict[str, dict[str, Any]] = {}

    if full_name is not None:
        value = full_name.strip()
        if not value:
            raise AdminActionError(400, "Họ tên không được để trống.")
        if value != (target.full_name or ""):
            changes["full_name"] = {"from": target.full_name, "to": value}
            target.full_name = value

    if email is not None:
        value = str(email).strip().lower()
        if not value or "@" not in value:
            raise AdminActionError(400, "Email không hợp lệ.")
        if value != (target.email or "").strip().lower():
            duplicate = db.scalar(
                select(User.id).where(
                    func.lower(User.email) == value, User.id != target.id
                )
            )
            if duplicate is not None:
                raise AdminActionError(
                    409, "Email đã được sử dụng bởi tài khoản khác."
                )
            changes["email"] = {"from": target.email, "to": value}
            target.email = value

    if not changes:
        serialized = serialize_admin_user(target)
        serialized["active_sessions"] = _active_session_counts(
            db, [int(target.id)]
        ).get(int(target.id), 0)
        return {"user": serialized, "changed_fields": [], "changed": False}

    target.updated_at = utcnow_naive()
    with _audited_transaction(db):
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_USER_UPDATE,
            target_user=target,
            metadata={"changes": changes},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    db.refresh(target)
    serialized = serialize_admin_user(target)
    serialized["active_sessions"] = _active_session_counts(
        db, [int(target.id)]
    ).get(int(target.id), 0)
    return {
        "user": serialized,
        "changed_fields": sorted(changes),
        "changed": True,
    }


def _locked_target_state(payload: dict[str, Any], db: Session) -> dict[str, Any]:
    """Bổ sung số phiên đang hoạt động cho payload người dùng."""
    payload["active_sessions"] = _active_session_counts(
        db, [int(payload["id"])]
    ).get(int(payload["id"]), 0)
    return payload


def set_admin_user_active(
    db: Session,
    *,
    admin: User,
    user_id: int,
    active: bool,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Khóa (``active=False``) hoặc mở khóa (``active=True``) tài khoản.

    - Khóa ⇒ thu hồi TOÀN BỘ phiên của người dùng (cùng transaction với audit).
    - Không cho admin tự khóa mình.
    - Không cho khóa quản trị viên đang hoạt động cuối cùng — bảo vệ cả khi
      nhiều thao tác khóa chạy **đồng thời** (khoá dòng + mutex, xem
      ``_lock_active_admin_ids``).
    - Không xóa cứng tài khoản.
    """
    with _ADMIN_STATUS_GUARD:
        actor_id = int(admin.id)
        _prepare_admin_status_transaction(db)
        target = _get_user_or_404(db, user_id)

        if not active and int(target.id) == actor_id:
            raise AdminActionError(400, "Bạn không thể tự khóa tài khoản của mình.")

        # Khoá các dòng admin TRƯỚC khi quyết định: 2 request đồng thời phải
        # xếp hàng; request sau đọc được trạng thái đã commit của request trước
        # (không dùng bản đọc cũ trong identity map).
        active_admin_ids = _lock_active_admin_ids(db)
        locked_target = _load_user_for_update(db, int(target.id))
        if locked_target is None:
            raise AdminActionError(404, "Không tìm thấy người dùng.")
        target = locked_target

        already = bool(target.is_active) == bool(active)

        if not active and not already and target.role == "admin":
            # ``target`` đang hoạt động ⇒ nằm trong danh sách admin đã khoá.
            if len(active_admin_ids) <= 1:
                raise AdminActionError(
                    400,
                    "Không thể khóa quản trị viên đang hoạt động cuối cùng của hệ thống.",
                )

        if already:
            payload = _locked_target_state(
                serialize_admin_user(target), db
            )
            return {
                "user": payload,
                "revoked_sessions": 0,
                "changed": False,
                "action": ACTION_USER_UNLOCK if active else ACTION_USER_LOCK,
            }

        target.is_active = bool(active)
        target.updated_at = utcnow_naive()
        revoked = 0
        if not active:
            revoked = revoke_all_sessions(
                db,
                int(target.id),
                reason=REVOKE_REASON_ACCOUNT_LOCKED,
                commit=False,
            )
        with _audited_transaction(db):
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_USER_UNLOCK if active else ACTION_USER_LOCK,
                target_user=target,
                metadata={
                    "is_active": bool(active),
                    "revoked_sessions": revoked,
                },
                ip_address=ip_address,
                commit=False,
            )
            db.commit()

    db.refresh(target)
    payload = _locked_target_state(serialize_admin_user(target), db)
    return {
        "user": payload,
        "revoked_sessions": revoked,
        "changed": True,
        "action": ACTION_USER_UNLOCK if active else ACTION_USER_LOCK,
    }


def _device_label(device_name: str | None, user_agent: str | None) -> str | None:
    """Nhãn thiết bị dễ đọc (ưu tiên ``device_name``; fallback theo User-Agent)."""
    if device_name and device_name.strip():
        return device_name.strip()[:120]
    if not user_agent:
        return None
    ua = user_agent.lower()
    for keyword, label in (
        ("expo", "Ứng dụng StockMate (Android/iOS)"),
        ("okhttp", "Ứng dụng StockMate (Android/iOS)"),
        ("edg/", "Microsoft Edge"),
        ("chrome/", "Google Chrome"),
        ("firefox/", "Mozilla Firefox"),
        ("safari/", "Safari"),
    ):
        if keyword in ua:
            return label
    return user_agent[:60]


def serialize_admin_session(
    session: UserSession,
    *,
    now: datetime | None = None,
    token_rotations: int = 0,
    current_session_id: int | None = None,
) -> dict[str, Any]:
    """Phiên đăng nhập an toàn cho API quản trị (KHÔNG có hash/token)."""
    current = now or utcnow_naive()
    if session.revoked_at is not None:
        status = "revoked"
    elif session.expires_at is not None and session.expires_at <= current:
        status = "expired"
    else:
        status = "active"

    return {
        "id": int(session.id),
        "user_id": int(session.user_id),
        "device_name": _device_label(session.device_name, session.user_agent),
        "user_agent": session.user_agent,
        "ip_address": session.ip_address,
        "created_at": iso_datetime(session.created_at),
        "last_used_at": iso_datetime(session.last_used_at),
        "expires_at": iso_datetime(session.expires_at),
        "revoked_at": iso_datetime(session.revoked_at),
        "revoked_reason": session.revoked_reason,
        "status": status,
        "token_rotations": int(token_rotations or 0),
        "is_current": (
            current_session_id is not None
            and int(session.id) == int(current_session_id)
        ),
    }


def _rotation_counts(db: Session, session_ids: Iterable[int]) -> dict[int, int]:
    """Số lần xoay vòng token của từng phiên (từ lịch sử rotation, không lộ hash)."""
    ids = [int(value) for value in session_ids]
    if not ids:
        return {}
    try:
        rows = db.execute(
            select(
                UserSessionTokenHistory.session_id,
                func.count(UserSessionTokenHistory.id),
            )
            .where(UserSessionTokenHistory.session_id.in_(ids))
            .group_by(UserSessionTokenHistory.session_id)
        ).all()
    except SQLAlchemyError:
        # Bảng lịch sử chưa tồn tại ⇒ coi như 0 lần xoay vòng.
        db.rollback()
        return {}
    return {int(session_id): int(count) for session_id, count in rows}


def list_admin_user_sessions(
    db: Session,
    user_id: int,
    *,
    status: str = "all",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    current_session_id: int | None = None,
) -> dict[str, Any]:
    """Danh sách phiên đăng nhập của 1 người dùng (phân trang, mới nhất trước)."""
    user = _get_user_or_404(db, user_id)
    safe_page, safe_size = _clamp_page(page, page_size)
    now = utcnow_naive()

    base_conditions: list[Any] = [UserSession.user_id == user.id]
    if status == "active":
        base_conditions.extend(
            [UserSession.revoked_at.is_(None), UserSession.expires_at > now]
        )
    elif status == "revoked":
        base_conditions.append(UserSession.revoked_at.is_not(None))
    elif status == "expired":
        base_conditions.extend(
            [UserSession.revoked_at.is_(None), UserSession.expires_at <= now]
        )

    total = int(
        db.scalar(select(func.count(UserSession.id)).where(*base_conditions)) or 0
    )
    rows = list(
        db.scalars(
            select(UserSession)
            .where(*base_conditions)
            .order_by(UserSession.created_at.desc(), UserSession.id.desc())
            .offset((safe_page - 1) * safe_size)
            .limit(safe_size)
        ).all()
    )
    rotations = _rotation_counts(db, (row.id for row in rows))
    active_sessions = int(
        db.scalar(
            select(func.count(UserSession.id)).where(
                UserSession.user_id == user.id,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
            )
        )
        or 0
    )
    return {
        "items": [
            serialize_admin_session(
                row,
                now=now,
                token_rotations=rotations.get(int(row.id), 0),
                current_session_id=current_session_id,
            )
            for row in rows
        ],
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": _total_pages(total, safe_size),
        "active_sessions": active_sessions,
        "user_id": int(user.id),
    }


def revoke_admin_user_session(
    db: Session,
    *,
    admin: User,
    user_id: int,
    session_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Thu hồi 1 phiên của người dùng (idempotent) + ghi nhật ký."""
    target = _get_user_or_404(db, user_id)
    session = db.get(UserSession, int(session_id))
    if session is None or int(session.user_id) != int(target.id):
        raise AdminActionError(404, "Không tìm thấy phiên đăng nhập.")

    already_revoked = session.revoked_at is not None
    device_name = _device_label(session.device_name, session.user_agent)
    revoked = False
    if not already_revoked:
        revoked = revoke_session(
            db,
            int(session.id),
            reason=REVOKE_REASON_ADMIN,
            commit=False,
        )
        with _audited_transaction(db):
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_SESSION_REVOKE,
                target_user=target,
                metadata={
                    "session_id": int(session.id),
                    "device_name": device_name,
                },
                ip_address=ip_address,
                commit=False,
            )
            db.commit()

    return {
        "revoked": bool(revoked),
        "session_id": int(session.id),
        "user_id": int(target.id),
        "already_revoked": already_revoked,
    }


def revoke_all_admin_user_sessions(
    db: Session,
    *,
    admin: User,
    user_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Thu hồi TẤT CẢ phiên đang hoạt động của người dùng + ghi nhật ký."""
    target = _get_user_or_404(db, user_id)
    count = revoke_all_sessions(
        db,
        int(target.id),
        reason=REVOKE_REASON_ADMIN_ALL,
        commit=False,
    )
    if count:
        with _audited_transaction(db):
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_SESSION_REVOKE_ALL,
                target_user=target,
                metadata={"revoked_sessions": int(count)},
                ip_address=ip_address,
                commit=False,
            )
            db.commit()
    return {
        "revoked_sessions": int(count),
        "user_id": int(target.id),
    }


def list_admin_audit_logs(
    db: Session,
    *,
    target_user_id: int | None = None,
    action: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """Nhật ký quản trị (mới nhất trước). An toàn khi bảng chưa tồn tại."""
    import json

    from app.models.models import AdminAuditLog

    safe_page, safe_size = _clamp_page(page, page_size)
    conditions: list[Any] = []
    if target_user_id is not None:
        conditions.append(AdminAuditLog.target_user_id == int(target_user_id))
    if action:
        conditions.append(AdminAuditLog.action == action)

    try:
        count_stmt = select(func.count(AdminAuditLog.id))
        stmt = select(AdminAuditLog)
        if conditions:
            count_stmt = count_stmt.where(*conditions)
            stmt = stmt.where(*conditions)
        total = int(db.scalar(count_stmt) or 0)
        rows = list(
            db.scalars(
                stmt.order_by(AdminAuditLog.id.desc())
                .offset((safe_page - 1) * safe_size)
                .limit(safe_size)
            ).all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "Bảng admin_audit_logs chưa tồn tại — trả danh sách nhật ký rỗng."
        )
        return {
            "items": [],
            "page": safe_page,
            "page_size": safe_size,
            "total": 0,
            "total_pages": 0,
            "available": False,
        }

    items: list[dict[str, Any]] = []
    for row in rows:
        details: Any = None
        if row.details:
            try:
                details = json.loads(row.details)
            except (TypeError, ValueError):
                details = None
        items.append(
            {
                "id": int(row.id),
                "admin_user_id": row.admin_user_id,
                "admin_username": row.admin_username,
                "action": row.action,
                "target_user_id": row.target_user_id,
                "target_username": row.target_username,
                "details": details,
                "ip_address": row.ip_address,
                "created_at": iso_datetime(row.created_at),
            }
        )
    return {
        "items": items,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": _total_pages(total, safe_size),
        "available": True,
    }


__all__ = [
    "AdminActionError",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "REVOKE_REASON_ACCOUNT_LOCKED",
    "REVOKE_REASON_ADMIN",
    "REVOKE_REASON_ADMIN_ALL",
    "SORT_FIELDS",
    "USER_ROLE_VALUES",
    "USER_STATUS_VALUES",
    "get_admin_user_detail",
    "list_admin_audit_logs",
    "list_admin_user_sessions",
    "list_admin_users",
    "revoke_admin_user_session",
    "revoke_all_admin_user_sessions",
    "serialize_admin_session",
    "serialize_admin_user",
    "set_admin_user_active",
    "update_admin_user",
]





