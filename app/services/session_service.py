"""Quản lý phiên đăng nhập & refresh-token rotation (Phase 02B).

Nguyên tắc bảo mật:
- Refresh token là chuỗi **opaque ngẫu nhiên** (không phải JWT), đủ entropy.
- Chỉ lưu **SHA-256** của refresh token trong DB (không plaintext).
- Mỗi lần refresh → **rotate**: token cũ bị thay bằng token mới; token cũ không dùng lại được.
- Nếu một token **đã rotate** được trình lại (reuse) → coi như bị đánh cắp, thu hồi
  toàn bộ họ token (``token_family_id``).
- Rotation dùng khoá dòng (``SELECT ... FOR UPDATE`` trên DB thật) để tránh 2 request
  đồng thời cùng rotate thành công.

Module dùng ORM (portable) nên test được trên SQLite in-memory.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.models import User, UserSession, UserSessionTokenHistory

logger = logging.getLogger(__name__)

#: Độ dài refresh token (byte ngẫu nhiên ⇒ ~64 ký tự base64-url).
REFRESH_TOKEN_BYTES = 48


class SessionError(Exception):
    """Lỗi phiên — ``status_code`` dùng cho HTTP response."""

    status_code = 401
    code = "session_error"

    def __init__(self, message: str = "Phiên đăng nhập không hợp lệ"):
        super().__init__(message)
        self.message = message


class SessionInvalidError(SessionError):
    code = "session_invalid"


class SessionExpiredError(SessionError):
    code = "session_expired"


class SessionRevokedError(SessionError):
    code = "session_revoked"


class SessionReuseDetectedError(SessionError):
    code = "session_reuse_detected"


def utcnow_naive() -> datetime:
    """Thời gian UTC dạng naive (khớp cột DateTime không timezone hiện có)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_refresh_token() -> str:
    return secrets.token_urlsafe(REFRESH_TOKEN_BYTES)


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def _default_expiry() -> datetime:
    days = get_settings().REFRESH_TOKEN_EXPIRE_DAYS
    return utcnow_naive() + timedelta(days=days)


def create_session(
    db: Session,
    user: User,
    *,
    device_name: str | None = None,
    user_agent: str | None = None,
    ip_address: str | None = None,
    refresh_token: str | None = None,
    expires_at: datetime | None = None,
    commit: bool = True,
) -> tuple[UserSession, str]:
    """Tạo phiên mới; trả về (session, refresh_token plaintext)."""
    raw = refresh_token or generate_refresh_token()
    session = UserSession(
        user_id=user.id,
        refresh_token_hash=hash_refresh_token(raw),
        previous_token_hash=None,
        token_family_id=secrets.token_hex(16),
        device_name=(device_name or None),
        user_agent=(user_agent[:255] if user_agent else None),
        ip_address=ip_address,
        last_used_at=utcnow_naive(),
        expires_at=expires_at or _default_expiry(),
    )
    db.add(session)
    if commit:
        db.commit()
        db.refresh(session)
    else:
        db.flush()
    return session, raw


def get_active_session(db: Session, session_id: int) -> UserSession | None:
    """Trả về phiên nếu tồn tại, chưa thu hồi và chưa hết hạn."""
    session = db.get(UserSession, session_id)
    if session is None:
        return None
    if session.revoked_at is not None:
        return None
    if session.expires_at is not None and session.expires_at <= utcnow_naive():
        return None
    return session


def _lookup_by_current_hash(db: Session, token_hash: str) -> UserSession | None:
    stmt = select(UserSession).where(UserSession.refresh_token_hash == token_hash)
    # Khoá dòng trên DB hỗ trợ (MariaDB/InnoDB). SQLite bỏ qua an toàn.
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalars().first()


def _lookup_by_previous_hash(db: Session, token_hash: str) -> UserSession | None:
    stmt = select(UserSession).where(
        UserSession.previous_token_hash == token_hash
    )
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalars().first()


# ---------------------------------------------------------- token history (02C)
def _history_record(
    db: Session,
    session_id: int,
    token_hash: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Ghi hash token vừa bị rotate vào lịch sử (bỏ qua an toàn nếu bảng chưa có).

    Dùng SAVEPOINT: nếu DB chưa chạy migration 0002 thì rotation vẫn hoạt động
    (chỉ mất khả năng phát hiện reuse > 1 vòng) thay vì làm hỏng toàn bộ refresh.
    """
    max_entries = get_settings().REFRESH_TOKEN_HISTORY_MAX
    try:
        with db.begin_nested():
            db.add(
                UserSessionTokenHistory(
                    session_id=session_id,
                    token_hash=token_hash,
                    replaced_at=now or utcnow_naive(),
                )
            )
            db.flush()
            # Giới hạn số bản ghi/phiên: xoá các bản ghi cũ nhất vượt trần.
            ids = list(
                db.execute(
                    select(UserSessionTokenHistory.id)
                    .where(UserSessionTokenHistory.session_id == session_id)
                    .order_by(UserSessionTokenHistory.id.desc())
                ).scalars()
            )
            if len(ids) > max_entries:
                stale = ids[max_entries:]
                db.execute(
                    delete(UserSessionTokenHistory).where(
                        UserSessionTokenHistory.id.in_(stale)
                    )
                )
        return True
    except Exception as exc:  # noqa: BLE001 - bảng lịch sử có thể chưa tồn tại
        logger.warning(
            "Không ghi được lịch sử token (loại lỗi: %s) — "
            "kiểm tra migration 0002_session_token_history.",
            type(exc).__name__,
        )
        return False


def _lookup_history_session(db: Session, token_hash: str) -> UserSession | None:
    """Tìm phiên sở hữu một hash ĐÃ rotate (lịch sử). None nếu chưa có bảng/không khớp."""
    try:
        stmt = (
            select(UserSession)
            .join(
                UserSessionTokenHistory,
                UserSessionTokenHistory.session_id == UserSession.id,
            )
            .where(UserSessionTokenHistory.token_hash == token_hash)
        )
        return db.execute(stmt).scalars().first()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Không tra được lịch sử token (loại lỗi: %s).", type(exc).__name__
        )
        return None


def _next_expiry(session: UserSession, now: datetime) -> datetime:
    """Tính hạn mới của refresh token sau khi rotate.

    - Mặc định (sliding tắt): **giữ nguyên** hạn tuyệt đối ban đầu (hành vi 02B).
    - Sliding bật: ``now + REFRESH_TOKEN_EXPIRE_DAYS`` nhưng không vượt trần
      ``created_at + REFRESH_TOKEN_ABSOLUTE_MAX_DAYS``.
    """
    settings = get_settings()
    if not session.expires_at or session.expires_at <= now:
        return session.expires_at or _default_expiry()
    if not settings.REFRESH_TOKEN_SLIDING_ENABLED:
        return session.expires_at

    sliding = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    created_at = session.created_at or now
    absolute_cap = created_at + timedelta(
        days=settings.REFRESH_TOKEN_ABSOLUTE_MAX_DAYS
    )
    return min(sliding, absolute_cap)


#: Số lần thử lại khi MariaDB báo deadlock/lock wait (errno 1213 / 1205) trong lúc
#: rotate. Đây là hành vi bình thường của InnoDB khi 2 request refresh cùng phiên
#: chạy song song: một bên thắng, bên còn lại **phải** nhận 401 (reuse/revoked)
#: chứ không phải 500.
ROTATE_LOCK_RETRY_ATTEMPTS = 3


def _is_retryable_lock_error(exc: BaseException) -> bool:
    """MariaDB/MySQL deadlock (1213) hoặc lock wait timeout (1205)?"""
    origin = getattr(exc, "orig", exc)
    args = getattr(origin, "args", ()) or ()
    if not args:
        return False
    return args[0] in {1205, 1213}


def rotate_refresh_token(
    db: Session,
    raw_token: str,
    *,
    device_name: str | None = None,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[UserSession, str]:
    """Xoay vòng refresh token (tự thử lại khi gặp deadlock InnoDB).

    Trả về (session, refresh_token_mới). Raise ``SessionError`` nếu không hợp lệ.

    PRODUCTION_01: 2 request refresh **đồng thời** trên cùng phiên có thể gây
    deadlock (errno 1213) ở MariaDB ⇒ trước đây API trả 500. Nay: rollback và
    thử lại tối đa ``ROTATE_LOCK_RETRY_ATTEMPTS`` lần; sau khi bên thắng commit,
    bên thua đọc thấy token cũ trong lịch sử ⇒ ``SessionReuseDetectedError`` (401)
    đúng như thiết kế.
    """
    last_error: OperationalError | None = None
    for attempt in range(1, ROTATE_LOCK_RETRY_ATTEMPTS + 1):
        try:
            return _rotate_refresh_token_once(
                db,
                raw_token,
                device_name=device_name,
                user_agent=user_agent,
                ip_address=ip_address,
            )
        except OperationalError as exc:
            if not _is_retryable_lock_error(exc) or attempt >= ROTATE_LOCK_RETRY_ATTEMPTS:
                raise
            last_error = exc
            db.rollback()
    raise last_error  # pragma: no cover - vòng lặp luôn return/raise


def _rotate_refresh_token_once(
    db: Session,
    raw_token: str,
    *,
    device_name: str | None = None,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[UserSession, str]:
    """Một lần xoay vòng refresh token.

    Phát hiện reuse **nhiều vòng**: token đã rotate (kể cả cũ hơn ``previous_token_hash``)
    được tra trong ``user_session_token_history``. Nếu khớp ⇒ coi như bị đánh cắp ⇒
    thu hồi phiên và **commit** trạng thái thu hồi trước khi trả lỗi.
    """
    if not raw_token:
        raise SessionInvalidError("Thiếu refresh token")

    token_hash = hash_refresh_token(raw_token)
    session = _lookup_by_current_hash(db, token_hash)

    if session is None:
        # ---- Reuse detection (lịch sử nhiều vòng + previous_token_hash 02B) ----
        reused = _lookup_history_session(db, token_hash) or _lookup_by_previous_hash(
            db, token_hash
        )
        if reused is not None:
            # PRODUCTION_01: khoá dòng trước khi sửa. ``_lookup_history_session``
            # đọc bằng snapshot (không khoá) ⇒ nếu request refresh khác vừa rotate
            # cùng phiên, UPDATE trên bản đọc cũ làm MariaDB trả lỗi 1020
            # ("Record has changed since last read") ⇒ 500 thay vì 401.
            locked = _load_session_for_update(db, reused.id)
            if locked is not None:
                reused = locked
            now = utcnow_naive()
            grace = get_settings().REFRESH_REUSE_GRACE_SECONDS
            recently_used = (
                reused.last_used_at is not None
                and grace > 0
                and (now - reused.last_used_at).total_seconds() <= grace
            )
            if reused.revoked_at is None and not recently_used:
                reused.revoked_at = now
                reused.revoked_reason = "reuse_detected"
                db.commit()
                raise SessionReuseDetectedError(
                    "Phiên đăng nhập đã bị thu hồi do phát hiện tái sử dụng token"
                )
            if recently_used:
                # Cửa sổ gia hạn (mặc định tắt): request trùng do client retry.
                # Không thu hồi để không làm mất phiên hợp lệ.
                raise SessionInvalidError(
                    "Refresh token vừa được sử dụng. Vui lòng thử lại."
                )
            raise SessionReuseDetectedError(
                "Phiên đăng nhập đã bị thu hồi do phát hiện tái sử dụng token"
            )
        raise SessionInvalidError("Refresh token không hợp lệ")

    if session.revoked_at is not None:
        raise SessionRevokedError("Phiên đăng nhập đã bị thu hồi")

    now = utcnow_naive()
    if session.expires_at is not None and session.expires_at <= now:
        session.revoked_at = now
        session.revoked_reason = "expired"
        db.commit()
        raise SessionExpiredError("Phiên đăng nhập đã hết hạn")

    old_hash = session.refresh_token_hash
    new_raw = generate_refresh_token()
    # previous <- hash hiện tại, current <- hash mới (atomic trên 1 dòng ⇒ chống
    # 2 request đồng thời cùng rotate: request thứ 2 sẽ không tìm thấy hash cũ).
    session.previous_token_hash = old_hash
    session.refresh_token_hash = hash_refresh_token(new_raw)
    session.last_used_at = now
    session.expires_at = _next_expiry(session, now)
    if device_name:
        session.device_name = device_name
    if user_agent:
        session.user_agent = user_agent[:255]
    if ip_address:
        session.ip_address = ip_address

    # Lịch sử giới hạn (mặc định 10 hash/phiên) để phát hiện reuse nhiều vòng.
    _history_record(db, session.id, old_hash, now=now)

    db.commit()
    db.refresh(session)
    return session, new_raw


def _load_session_for_update(db: Session, session_id: int) -> UserSession | None:
    """Đọc 1 phiên bằng **khoá dòng** (MariaDB/InnoDB); SQLite đọc thường.

    PRODUCTION_01: trước đây ``revoke_session`` dùng ``db.get()`` (snapshot read
    REPEATABLE READ) rồi UPDATE. Khi một transaction khác (refresh rotation /
    logout khác) vừa sửa dòng đó, MariaDB trả lỗi
    ``1020 Record has changed since last read in table 'user_sessions'`` ⇒ API
    logout có thể trả 500 khi refresh và logout chạy đồng thời.

    ``SELECT ... FOR UPDATE`` + ``populate_existing`` ⇒ luôn đọc giá trị mới
    nhất sau khi chờ khoá, không UPDATE trên bản đọc cũ.
    """
    stmt = select(UserSession).where(UserSession.id == session_id)
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return db.execute(stmt.execution_options(populate_existing=True)).scalars().first()


def revoke_session(
    db: Session,
    session_id: int,
    *,
    reason: str = "logout",
    commit: bool = True,
) -> bool:
    """Thu hồi 1 phiên. Idempotent: trả về True nếu có thay đổi."""
    session = _load_session_for_update(db, session_id)
    if session is None or session.revoked_at is not None:
        return False
    session.revoked_at = utcnow_naive()
    session.revoked_reason = reason
    if commit:
        db.commit()
    return True


def find_session_by_refresh_token(
    db: Session,
    raw_token: str,
    *,
    for_update: bool = False,
) -> UserSession | None:
    """Tìm phiên sở hữu refresh token (current / previous / lịch sử rotation).

    Trả ``None`` nếu token rỗng hoặc không khớp phiên nào. Chỉ đọc, không đổi
    trạng thái — dùng để xác định *phiên nào* đang nắm cookie trước khi thu hồi
    hoặc xoá cookie.

    ``for_update=True``: khoá dòng (MariaDB/InnoDB) khi sắp thu hồi — xem
    ``_load_session_for_update`` (tránh lỗi 1020 khi refresh/logout đồng thời).
    """
    if not raw_token:
        return None
    token_hash = hash_refresh_token(raw_token)
    stmt = select(UserSession).where(
        (UserSession.refresh_token_hash == token_hash)
        | (UserSession.previous_token_hash == token_hash)
    )
    if for_update and db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    session = db.execute(stmt.execution_options(populate_existing=True)).scalars().first()
    if session is None:
        # Token đã rotate từ lâu (lịch sử) — vẫn xác định đúng phiên sở hữu.
        session = _lookup_history_session(db, token_hash)
        if session is not None and for_update:
            session = _load_session_for_update(db, session.id)
    return session


def revoke_by_refresh_token(
    db: Session,
    raw_token: str,
    *,
    reason: str = "logout",
) -> bool:
    """Thu hồi phiên khớp với refresh token (current hoặc previous hash).

    Dùng cho logout khi không có access token hợp lệ. Idempotent.
    """
    if not raw_token:
        return False
    session = find_session_by_refresh_token(db, raw_token, for_update=True)
    if session is None:
        return False
    if session.revoked_at is not None:
        return False
    session.revoked_at = utcnow_naive()
    session.revoked_reason = reason
    db.commit()
    return True



def revoke_all_sessions(
    db: Session,
    user_id: int,
    *,
    except_session_id: int | None = None,
    reason: str = "logout_all",
    commit: bool = True,
) -> int:
    """Thu hồi toàn bộ phiên của user (trừ ``except_session_id`` nếu có)."""
    stmt = select(UserSession).where(
        UserSession.user_id == user_id,
        UserSession.revoked_at.is_(None),
    )
    # Khoá dòng (MariaDB/InnoDB) trước khi sửa: tránh lỗi 1020 khi một phiên
    # đang được refresh/logout đồng thời (xem ``_load_session_for_update``).
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    sessions = db.execute(stmt.execution_options(populate_existing=True)).scalars().all()

    now = utcnow_naive()
    count = 0
    for session in sessions:
        if except_session_id is not None and session.id == except_session_id:
            continue
        session.revoked_at = now
        session.revoked_reason = reason
        count += 1

    if commit and count:
        db.commit()
    return count


def list_active_sessions(db: Session, user_id: int) -> list[UserSession]:
    now = utcnow_naive()
    return list(
        db.execute(
            select(UserSession).where(
                UserSession.user_id == user_id,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > now,
            ).order_by(UserSession.last_used_at.desc())
        ).scalars().all()
    )


def cleanup_expired_sessions(
    db: Session,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    dry_run: bool = False,
    batch_size: int = 500,
    max_batches: int | None = None,
) -> dict[str, int]:
    """Dọn phiên hết hạn/đã thu hồi quá hạn lưu + lịch sử token cũ.

    - Chỉ xoá dữ liệu **phiên** (không phải dữ liệu người dùng).
    - Mặc định giữ ``REFRESH_TOKEN_HISTORY_RETENTION_DAYS`` ngày sau khi hết hạn/thu hồi.
    - ``dry_run=True`` chỉ đếm, không xoá (dùng để kiểm tra trước).
    """
    from sqlalchemy import and_, func, or_

    settings = get_settings()
    current = now or utcnow_naive()
    retention = (
        retention_days
        if retention_days is not None
        else settings.REFRESH_TOKEN_HISTORY_RETENTION_DAYS
    )
    cutoff = current - timedelta(days=int(retention))

    history_cond = UserSessionTokenHistory.replaced_at < cutoff
    session_cond = or_(
        UserSession.expires_at < cutoff,
        and_(
            UserSession.revoked_at.is_not(None),
            UserSession.revoked_at < cutoff,
        ),
    )

    if dry_run:
        history_count = int(
            db.execute(
                select(func.count()).select_from(UserSessionTokenHistory).where(
                    history_cond
                )
            ).scalar()
            or 0
        )
        session_count = int(
            db.execute(
                select(func.count()).select_from(UserSession).where(session_cond)
            ).scalar()
            or 0
        )
        return {
            "token_history_deleted": history_count,
            "sessions_deleted": session_count,
        }

    batches_used = 0

    def _delete_in_batches(model, condition) -> int:
        """Xoá theo lô để transaction ngắn, tránh giữ lock lâu trên VPS yếu."""
        nonlocal batches_used
        total = 0
        while True:
            if max_batches is not None and batches_used >= max_batches:
                break
            ids = (
                db.execute(select(model.id).where(condition).limit(batch_size))
                .scalars()
                .all()
            )
            if not ids:
                break
            result = db.execute(delete(model).where(model.id.in_(ids)))
            db.commit()
            total += int(result.rowcount or 0)
            batches_used += 1
        return total

    # Xoá lịch sử TRƯỚC để không vướng FK; phiên bị xoá kéo theo lịch sử còn lại.
    history_deleted = _delete_in_batches(UserSessionTokenHistory, history_cond)
    sessions_deleted = _delete_in_batches(UserSession, session_cond)
    return {
        "token_history_deleted": history_deleted,
        "sessions_deleted": sessions_deleted,
    }


__all__ = [
    "ROTATE_LOCK_RETRY_ATTEMPTS",
    "SessionError",
    "SessionExpiredError",
    "SessionInvalidError",
    "SessionReuseDetectedError",
    "SessionRevokedError",
    "cleanup_expired_sessions",
    "create_session",
    "find_session_by_refresh_token",
    "generate_refresh_token",
    "get_active_session",
    "hash_refresh_token",
    "list_active_sessions",
    "revoke_all_sessions",
    "revoke_by_refresh_token",
    "revoke_session",
    "rotate_refresh_token",
    "utcnow_naive",
]
