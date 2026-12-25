"""Authentication & account management (Phase 02B).

Gồm: register, login (rate-limited), me (GET/PATCH), refresh (rotation),
logout, logout-all, change-password, delete-account.

Bảo mật:
- Access token ngắn hạn có ``typ=access`` + ``sid`` (thu hồi được).
- Refresh token opaque, rotation + reuse detection (xem ``session_service``).
- Rate limit login theo IP + định danh đã băm; không lộ tài khoản tồn tại.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from pydantic import BaseModel, Field

from app.db.database import get_db
from app.models.models import User
from app.schemas.schemas import RegisterRequest
from app.core.config import get_settings
from app.core.rate_limit import get_client_ip, get_limiter, hash_identity
from app.core.web_auth_cookies import (
    clear_auth_cookies,
    get_refresh_cookie,
    is_allowed_origin,
    is_valid_csrf,
    set_auth_cookies,
    wants_cookie_mode,
    web_auth_payload,
)
from app.core.security import (
    password_hash,
    create_access_token,
    get_current_user,
    get_current_session_id,
    session_id_from_bearer,
    verify_password,
)
from app.services.session_service import (
    SessionError,
    create_session,
    find_session_by_refresh_token,
    revoke_all_sessions,
    revoke_by_refresh_token,
    revoke_session,
    rotate_refresh_token,
)
from app.services.account_deletion import delete_user_account


router = APIRouter()


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=128)


class RefreshRequest(BaseModel):
    #: TASK 03 (WEB10): cho phép bỏ trống khi dùng cookie HttpOnly
    #: (`X-SM-Auth-Mode: cookie`). Android/Website cũ vẫn gửi như trước; thiếu
    #: token ở chế độ thường ⇒ 422 như cũ (kiểm tra thủ công trong endpoint).
    refresh_token: str | None = Field(default=None, min_length=1, max_length=512)


class LogoutRequest(BaseModel):
    refresh_token: str | None = Field(default=None, max_length=512)


class UpdateProfileRequest(BaseModel):
    #: Chỉ cho phép đổi họ tên. Không nhận role / is_active / id từ client.
    full_name: str = Field(min_length=1, max_length=100)


class DeleteAccountRequest(BaseModel):
    #: Xác nhận lại mật khẩu trước khi xóa vĩnh viễn.
    password: str = Field(min_length=1, max_length=128)


# --------------------------------------------------------------- rate limiting
def _too_many(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Quá nhiều yêu cầu. Vui lòng thử lại sau.",
        headers={"Retry-After": str(max(retry_after, 1))},
    )


def _auth_error(
    request: Request,
    status_code: int,
    detail: str,
    *,
    clear_cookies: bool = False,
) -> JSONResponse:
    """Response lỗi auth có thể kèm ``Set-Cookie`` xoá cookie.

    FastAPI **bỏ** header/cookie gắn trên ``Response`` được inject khi raise
    ``HTTPException`` (exception handler tạo response mới) ⇒ với các nhánh cần
    xoá cookie hết hạn/thu hồi, phải trả ``JSONResponse`` trực tiếp để
    ``Set-Cookie`` thực sự đến trình duyệt.
    """
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    if clear_cookies:
        clear_auth_cookies(request, response)
    return response


def _enforce_request_limit(request: Request, scope: str) -> None:
    """Giới hạn số request/phút theo IP cho endpoint nhạy cảm."""
    settings = get_settings()
    if not settings.AUTH_RATE_LIMIT_ENABLED:
        return
    ip = get_client_ip(request)
    key = f"{scope}:{hash_identity(ip)}"
    result = get_limiter().hit(key, settings.AUTH_SENSITIVE_MAX_PER_MINUTE, 60)
    if not result.allowed:
        raise _too_many(result.retry_after)


def _login_key(request: Request, username: str) -> str:
    """Khoá login thất bại = IP + định danh đã chuẩn hoá/băm."""
    ip = get_client_ip(request)
    return f"login:{hash_identity(ip)}:{hash_identity(username)}"


def _issue_tokens(user: User, session_id: int) -> dict:
    settings = get_settings()
    return {
        "access_token": create_access_token(user, session_id=session_id),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.post("/api/auth/register", status_code=201)
def register(
    request: Request,
    data: RegisterRequest,
    db: Session = Depends(get_db),
):
    _enforce_request_limit(request, "register")

    username = data.username.strip()
    email = str(data.email).strip().lower()

    existing = db.scalar(
        select(User).where((User.username == username) | (User.email == email))
    )

    if existing:
        raise HTTPException(
            status_code=409,
            detail="Username hoặc email đã tồn tại",
        )

    user = User(
        username=username,
        email=email,
        password_hash=password_hash.hash(data.password),
        full_name=data.full_name,
        role="user",
        is_active=True,
    )

    db.add(user)
    db.commit()
    db.refresh(user)

    # Tạo cấu hình thông báo mặc định (bảng cá nhân, schema mặc định của DB).
    db.execute(
        text("""
            INSERT INTO notification_settings (
                user_id, news_notification, price_notification,
                watchlist_notification, system_notification
            )
            VALUES (:user_id, 1, 1, 1, 1)
        """),
        {"user_id": user.id},
    )
    db.commit()

    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "role": user.role,
    }


@router.post("/api/auth/login")
def login(
    request: Request,
    response: Response,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    limiter = get_limiter()
    key = _login_key(request, form.username)

    # Đã vượt ngưỡng thất bại ⇒ 429 (không tiết lộ tài khoản có tồn tại).
    if settings.AUTH_RATE_LIMIT_ENABLED:
        peek = limiter.peek(
            key, settings.AUTH_LOGIN_MAX_FAILURES, settings.AUTH_LOGIN_WINDOW_SECONDS
        )
        if not peek.allowed:
            raise HTTPException(
                status_code=429,
                detail="Quá nhiều lần đăng nhập thất bại. Vui lòng thử lại sau.",
                headers={"Retry-After": str(max(peek.retry_after, 1))},
            )

    user = db.scalar(select(User).where(User.username == form.username))

    if (
        user is None
        or not user.is_active
        or not password_hash.verify(form.password, user.password_hash)
    ):
        # Ghi nhận thất bại theo IP + định danh (không khóa vĩnh viễn).
        if settings.AUTH_RATE_LIMIT_ENABLED:
            limiter.record_failure(
                key,
                settings.AUTH_LOGIN_MAX_FAILURES,
                settings.AUTH_LOGIN_WINDOW_SECONDS,
            )
        raise HTTPException(
            status_code=401,
            detail="Sai tài khoản hoặc mật khẩu",
        )

    # Đăng nhập thành công ⇒ reset bộ đếm thất bại.
    if settings.AUTH_RATE_LIMIT_ENABLED:
        limiter.reset(key)

    user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    session, refresh_token = create_session(
        db,
        user,
        device_name=request.headers.get("x-device-name"),
        user_agent=request.headers.get("user-agent"),
        ip_address=get_client_ip(request),
    )

    payload = _issue_tokens(user, session.id)
    payload["refresh_token"] = refresh_token
    payload["refresh_expires_in"] = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400

    # TASK 03 (WEB10): client yêu cầu chế độ cookie (Website bản mới) ⇒ phát hành
    # refresh token trong cookie HttpOnly và KHÔNG trả trong JSON.
    # Android / Website cũ không gửi header ⇒ response giữ nguyên 100%.
    if wants_cookie_mode(request):
        set_auth_cookies(
            request,
            response,
            refresh_token,
            settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        )
        payload.pop("refresh_token", None)
        payload["web_auth"] = web_auth_payload()

    return payload



@router.get("/api/auth/me")
def me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
    }


@router.patch("/api/auth/me")
def update_me(
    data: UpdateProfileRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cập nhật hồ sơ — CHỈ họ tên. Không nhận role/quyền/trạng thái từ client."""
    full_name = (data.full_name or "").strip()
    if not full_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Họ tên không được để trống",
        )

    current_user.full_name = full_name
    db.commit()
    db.refresh(current_user)

    return {
        "id": current_user.id,
        "username": current_user.username,
        "email": current_user.email,
        "full_name": current_user.full_name,
        "role": current_user.role,
        "is_active": current_user.is_active,
    }


@router.post("/api/auth/change-password")
def change_password(
    request: Request,
    data: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session_id: int | None = Depends(get_current_session_id),
):
    _enforce_request_limit(request, "change-password")

    if not verify_password(data.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu hiện tại không chính xác",
        )

    if data.current_password == data.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu mới phải khác mật khẩu hiện tại",
        )

    current_user.password_hash = password_hash.hash(data.new_password)
    db.commit()

    # Chính sách: đổi mật khẩu ⇒ thu hồi mọi phiên KHÁC (giữ phiên hiện tại).
    revoked = revoke_all_sessions(
        db,
        current_user.id,
        except_session_id=current_session_id,
        reason="password_changed",
    )

    return {
        "message": "Đổi mật khẩu thành công",
        "revoked_sessions": revoked,
    }



@router.post("/api/auth/refresh")
def refresh_tokens(
    request: Request,
    response: Response,
    data: RefreshRequest | None = None,
    db: Session = Depends(get_db),
):
    """Xoay vòng access + refresh token. Token cũ bị vô hiệu (rotation).

    Hai cách gửi (tương thích hai chiều):

    1. **Body `{refresh_token}`** (Android + Website cũ): hành vi y như trước,
       response vẫn chứa `refresh_token` mới.
    2. **Cookie HttpOnly `sm_refresh`** (Website bản mới — gửi header
       `X-SM-Auth-Mode: cookie`, body rỗng): bắt buộc Origin hợp lệ + CSRF
       double-submit gắn phiên (`X-CSRF-Token` == cookie `sm_csrf` ==
       HMAC(refresh token)), response **không** chứa `refresh_token` (chỉ set
       cookie mới). Mọi 401 ở nhánh cookie đều gửi ``Set-Cookie`` xoá cookie.
    """
    _enforce_request_limit(request, "refresh")
    settings = get_settings()
    cookie_mode = wants_cookie_mode(request)

    body_token = data.refresh_token if data else None
    using_cookie = False
    if body_token:
        refresh_value = body_token
    elif cookie_mode:
        refresh_value = get_refresh_cookie(request)
        using_cookie = True
        if not is_allowed_origin(request):
            return _auth_error(request, 403, "Origin không được phép")
        if not refresh_value:
            # Không có cookie phiên ⇒ 401 kèm Set-Cookie xoá cookie CSRF còn sót.
            return _auth_error(
                request, 401, "Phiên đăng nhập không hợp lệ", clear_cookies=True
            )
        if not is_valid_csrf(request, refresh_value):
            return _auth_error(request, 403, "CSRF token không hợp lệ")
    else:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body", "refresh_token"],
                    "msg": "Field required",
                    "type": "missing",
                }
            ],
        )

    try:
        session, new_refresh = rotate_refresh_token(
            db,
            refresh_value,
            device_name=request.headers.get("x-device-name"),
            user_agent=request.headers.get("user-agent"),
            ip_address=get_client_ip(request),
        )
    except SessionError as exc:
        if using_cookie:
            # Cookie hỏng/hết hạn/bị thu hồi ⇒ 401 **thực sự** kèm Set-Cookie xoá
            # cookie (trả JSONResponse trực tiếp; raise HTTPException sẽ mất cookie).
            return _auth_error(request, 401, exc.message, clear_cookies=True)
        raise HTTPException(status_code=401, detail=exc.message)

    user = db.get(User, session.user_id)
    if user is None or not user.is_active:
        revoke_session(db, session.id, reason="user_inactive")
        if using_cookie:
            return _auth_error(
                request, 401, "Phiên đăng nhập không hợp lệ", clear_cookies=True
            )
        raise HTTPException(status_code=401, detail="Phiên đăng nhập không hợp lệ")

    payload = _issue_tokens(user, session.id)
    payload["refresh_token"] = new_refresh
    payload["refresh_expires_in"] = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400

    if cookie_mode and using_cookie:
        # Xoay cookie (rotation vẫn giữ nguyên phía server).
        set_auth_cookies(
            request,
            response,
            new_refresh,
            settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        )
        # Chỉ bỏ refresh_token khỏi JSON khi KHÔNG gửi token trong body
        # (Android/Website cũ vẫn nhận token trong body như trước).
        if using_cookie:
            payload.pop("refresh_token", None)
        payload["web_auth"] = web_auth_payload()

    return payload


def _session_id_from_bearer(request: Request) -> int | None:
    """Đọc ``sid`` từ Authorization header (bỏ qua mọi lỗi).

    Ủy quyền cho ``app.core.security.session_id_from_bearer`` (dùng chung với
    ``/api/auth/admin/logout`` — ADMIN02) để hai luồng logout nhất quán.
    """
    return session_id_from_bearer(request)


@router.post("/api/auth/logout")
def logout(
    request: Request,
    response: Response,
    data: LogoutRequest | None = None,
    db: Session = Depends(get_db),
):
    """Thu hồi phiên HIỆN TẠI. Idempotent — luôn 200 nếu request hợp lệ.

    Hỗ trợ chế độ cookie (Website bản mới):

    - **Có Bearer**: chỉ thu hồi phiên của ``sid`` trong access token (và token
      body nếu gửi kèm). **Không** dùng cookie dùng chung để thu hồi phiên của
      tài khoản khác đang đăng nhập ở tab khác; cookie chỉ bị xoá khi nó thuộc
      đúng phiên đang logout.
    - **Không Bearer + cookie mode**: thu hồi theo cookie ``sm_refresh`` (bắt buộc
      Origin hợp lệ + CSRF gắn phiên) và xoá cookie.
    """
    revoked = False
    cookie_mode = wants_cookie_mode(request)
    cookie_token = get_refresh_cookie(request)
    sid = _session_id_from_bearer(request)

    if cookie_mode and not is_allowed_origin(request):
        return _auth_error(request, 403, "Origin không được phép")

    if sid is not None:
        revoked = revoke_session(db, sid, reason="logout") or revoked

    body_token = data.refresh_token if data else None
    if body_token:
        revoked = revoke_by_refresh_token(db, body_token, reason="logout") or revoked
    elif sid is None and cookie_mode and cookie_token:
        if not is_valid_csrf(request, cookie_token):
            return _auth_error(request, 403, "CSRF token không hợp lệ")
        revoked = (
            revoke_by_refresh_token(db, cookie_token, reason="logout") or revoked
        )

    clear_cookies = False
    if sid is None:
        # Nhánh cookie thuần (không có Bearer): kết thúc phiên cookie hiện tại.
        clear_cookies = cookie_mode or bool(cookie_token)
    elif cookie_token:
        # Có Bearer: chỉ xoá cookie nếu cookie thuộc đúng phiên vừa thu hồi.
        cookie_session = find_session_by_refresh_token(db, cookie_token)
        if cookie_session is not None and int(cookie_session.id) == int(sid):
            clear_cookies = True
    if clear_cookies:
        clear_auth_cookies(request, response)

    return {
        "message": "Đăng xuất thành công",
        "revoked": revoked,
    }


@router.post("/api/auth/logout-all")
def logout_all(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Thu hồi TOÀN BỘ phiên của người dùng (mọi thiết bị)."""
    count = revoke_all_sessions(db, current_user.id, reason="logout_all")
    cookie_token = get_refresh_cookie(request)
    cookie_session = (
        find_session_by_refresh_token(db, cookie_token) if cookie_token else None
    )
    # Chỉ xoá cookie khi cookie thuộc chính tài khoản đang logout-all (hoặc cookie
    # không còn gắn phiên nào). Cookie của tài khoản khác trong cùng trình duyệt
    # không bị xoá.
    if cookie_session is None or int(cookie_session.user_id) == int(current_user.id):
        if wants_cookie_mode(request) or cookie_token:
            clear_auth_cookies(request, response)
    return {
        "message": "Đã đăng xuất khỏi tất cả thiết bị",
        "revoked_sessions": count,
    }


@router.delete("/api/auth/me")
def delete_my_account(
    request: Request,
    response: Response,
    data: DeleteAccountRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Xóa vĩnh viễn tài khoản + dữ liệu cá nhân. Yêu cầu xác nhận mật khẩu."""
    _enforce_request_limit(request, "delete-account")

    if not verify_password(data.password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Mật khẩu không chính xác",
        )

    # Xác định cookie thuộc phiên nào TRƯỚC khi xoá user_sessions.
    deleted_user_id = int(current_user.id)
    cookie_token = get_refresh_cookie(request)
    cookie_session = (
        find_session_by_refresh_token(db, cookie_token) if cookie_token else None
    )
    cookie_owner_id = int(cookie_session.user_id) if cookie_session is not None else None

    try:
        counts = delete_user_account(db, current_user)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Không thể xóa tài khoản. Vui lòng thử lại sau.",
        )

    # Tài khoản đã bị xoá (kèm user_sessions) ⇒ xoá cookie phiên trên máy nếu
    # cookie thuộc tài khoản vừa xoá (hoặc không còn gắn phiên hợp lệ). Cookie
    # của tài khoản khác trong cùng trình duyệt được giữ nguyên.
    if cookie_owner_id is None or cookie_owner_id == deleted_user_id:
        if wants_cookie_mode(request) or cookie_token:
            clear_auth_cookies(request, response)

    return {
        "message": "Tài khoản đã được xóa vĩnh viễn",
        "deleted": counts,
    }
