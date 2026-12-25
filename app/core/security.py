import jwt
from datetime import datetime, timedelta, timezone

from pwdlib import PasswordHash
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.database import get_db
from app.models.models import User
from app.services.session_service import get_active_session

settings = get_settings()

#: Giữ nguyên tên hằng số để endpoint health.py và các module khác không phải sửa.
JWT_SECRET_KEY = settings.JWT_SECRET_KEY
JWT_ALGORITHM = settings.JWT_ALGORITHM
JWT_EXPIRE_MINUTES = settings.JWT_EXPIRE_MINUTES

#: Loại token được chấp nhận làm access token.
TOKEN_TYPE_ACCESS = "access"


password_hash = PasswordHash.recommended()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not hashed_password:
        return False

    try:
        return password_hash.verify(plain_password, hashed_password)
    except Exception:
        return False


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def create_access_token(
    user: User,
    session_id: int | None = None,
    expires_minutes: int | None = None,
) -> str:
    """Tạo access token ngắn hạn.

    - ``typ="access"`` để phân biệt với refresh token (không dùng chéo được).
    - ``sid`` gắn với phiên trong ``user_sessions`` để thu hồi token khi logout.
    """
    now = datetime.now(timezone.utc)
    minutes = (
        expires_minutes
        if expires_minutes is not None
        else get_settings().ACCESS_TOKEN_EXPIRE_MINUTES
    )
    payload = {
        "sub": str(user.id),
        "role": user.role,
        "typ": TOKEN_TYPE_ACCESS,
        "iat": now,
        "exp": now + timedelta(minutes=minutes),
    }
    if session_id is not None:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode + verify chữ ký/hạn. Raise ``jwt.InvalidTokenError`` nếu sai."""
    return jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])


def decode_access_token_hint(token: str) -> dict:
    """Decode **chỉ để đọc ``sid``** (bỏ kiểm tra ``exp``) — dùng cho logout.

    Logout phải thu hồi đúng phiên mà access token (kể cả vừa hết hạn nhưng chữ
    ký hợp lệ) đại diện, thay vì rơi về cookie phiên dùng chung của trình duyệt
    (có thể thuộc tài khoản khác đang đăng nhập ở tab khác). Không dùng hàm này
    để xác thực request thường.
    """
    return jwt.decode(
        token,
        JWT_SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        options={"verify_exp": False},
    )


def _unauthorized(detail: str = "Token không hợp lệ hoặc đã hết hạn") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _legacy_token_rejected(payload: dict) -> bool:
    """Token kiểu cũ (không ``sid``) có bị từ chối không?

    - ``ALLOW_LEGACY_TOKENS=false`` ⇒ từ chối toàn bộ.
    - ``LEGACY_TOKEN_CUTOFF`` được đặt ⇒ từ chối token phát hành trước mốc đó.
      Đây là cơ chế chuyển tiếp an toàn: không cần đổi ``JWT_SECRET_KEY`` mà vẫn
      vô hiệu hoá được mọi token cũ tại một thời điểm.
    """
    settings = get_settings()
    if not settings.ALLOW_LEGACY_TOKENS:
        return True
    cutoff = settings.legacy_token_cutoff
    if cutoff is None:
        return False
    issued_at = payload.get("iat")
    if issued_at is None:
        # Không xác định được thời điểm phát hành ⇒ không thể chứng minh hợp lệ.
        return True
    try:
        issued = datetime.fromtimestamp(int(issued_at), tz=timezone.utc).replace(
            tzinfo=None
        )
    except (TypeError, ValueError, OSError):
        return True
    return issued < cutoff


def get_token_payload(token: str = Depends(oauth2_scheme)) -> dict:
    """Dependency trả về payload đã verify (dùng cho logout cần ``sid``)."""
    try:
        payload = decode_access_token(token)
    except jwt.InvalidTokenError:
        raise _unauthorized()
    if not isinstance(payload, dict):
        raise _unauthorized()
    typ = payload.get("typ")
    # Chỉ chấp nhận token kiểu access; từ chối token có typ khác (vd refresh).
    if typ is not None and typ != TOKEN_TYPE_ACCESS:
        raise _unauthorized()
    return payload


def get_current_user(
    payload: dict = Depends(get_token_payload),
    db: Session = Depends(get_db),
):
    try:
        user_id = int(payload["sub"])
    except (KeyError, ValueError, TypeError):
        raise _unauthorized()

    sid = payload.get("sid")
    if sid is not None:
        try:
            session_id = int(sid)
        except (ValueError, TypeError):
            raise _unauthorized()
        session = get_active_session(db, session_id)
        if session is None or session.user_id != user_id:
            # Phiên đã bị thu hồi/hết hạn ⇒ access token không còn hiệu lực.
            raise _unauthorized()
    else:
        # Token kiểu cũ (không có sid). Chỉ chấp nhận trong giai đoạn chuyển tiếp.
        if _legacy_token_rejected(payload):
            raise _unauthorized()

    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise _unauthorized()
    return user


def get_current_session_id(
    payload: dict = Depends(get_token_payload),
) -> int | None:
    sid = payload.get("sid")
    if sid is None:
        return None
    try:
        return int(sid)
    except (ValueError, TypeError):
        return None


def require_admin(user: User = Depends(get_current_user)):
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail="Bạn không có quyền thực hiện thao tác này",
        )
    return user


def session_id_from_bearer(request: Request) -> int | None:
    """Đọc ``sid`` từ Authorization header (bỏ qua mọi lỗi).

    Chấp nhận access token đã hết hạn ``exp`` nhưng chữ ký hợp lệ: logout phải
    thu hồi đúng phiên mà tab đang giữ, không được rơi về cookie dùng chung của
    trình duyệt (có thể thuộc tài khoản khác ở tab khác).

    Dùng chung cho ``POST /api/auth/logout`` (Website/Android) và
    ``POST /api/auth/admin/logout`` (Admin — ADMIN02).
    """
    header = request.headers.get("authorization")
    if not header or not header.lower().startswith("bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    try:
        payload = decode_access_token_hint(token)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    typ = payload.get("typ")
    if typ is not None and typ != TOKEN_TYPE_ACCESS:
        return None
    sid = payload.get("sid")
    try:
        return int(sid) if sid is not None else None
    except (ValueError, TypeError):
        return None

