# JWT 鉴权与 session 校验入口。
import hashlib
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

import bcrypt
import jwt
from cryptography.hazmat.primitives import serialization
from fastapi import BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer
from jwt import PyJWTError
from sqlmodel import Session, select

from app.core.config import _get_cached_pem_if_fresh, settings
from app.core.constants import ACTIVITY_DEBOUNCE_SECONDS, BEARER_PREFIX_LEN
from app.core.request_utils import get_client_ip
from app.core.time_utils import get_utc_now
from app.database import engine, get_db
from app.models.user import User, UserRole
from app.models.user_session import UserSession
from app.services.sse_manager import sse_manager

logger = logging.getLogger(__name__)

# HTTP Bearer 鉴权方案
security = HTTPBearer()

_KEY_OBJECT_CACHE_MAX = 8
_TOKEN_CACHE_MAX = 2048
_key_cache_lock = threading.Lock()
_private_key_obj_cache: dict[str, object] = {}
_public_key_obj_cache: dict[str, tuple[object, str]] = {}
_secret_fp_cache: dict[str, str] = {}
_token_cache_lock = threading.Lock()
_decoded_token_cache: OrderedDict[tuple[str, str, str], dict] = OrderedDict()


def _pem_fingerprint(pem: str) -> str:
    return hashlib.sha256(pem.encode("utf-8")).hexdigest()


def _get_loaded_private_key(pem: str):
    with _key_cache_lock:
        cached = _private_key_obj_cache.get(pem)
        if cached is not None:
            return cached
        loaded = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
        if len(_private_key_obj_cache) >= _KEY_OBJECT_CACHE_MAX:
            _private_key_obj_cache.clear()
        _private_key_obj_cache[pem] = loaded
        return loaded


def _get_loaded_public_key_and_fp(pem: str) -> tuple[object, str]:
    cached = _public_key_obj_cache.get(pem)
    if cached is not None:
        return cached
    with _key_cache_lock:
        cached = _public_key_obj_cache.get(pem)
        if cached is not None:
            return cached
        loaded = serialization.load_pem_public_key(pem.encode("utf-8"))
        fp = _pem_fingerprint(pem)
        if len(_public_key_obj_cache) >= _KEY_OBJECT_CACHE_MAX:
            _public_key_obj_cache.clear()
        entry = (loaded, fp)
        _public_key_obj_cache[pem] = entry
        return entry


def _current_verify_key_and_fingerprint():
    if settings.algorithm == "RS256":
        return _get_loaded_public_key_and_fp(settings.get_public_key())
    secret = settings.secret_key
    fp = _secret_fp_cache.get(secret)
    if fp is None:
        with _key_cache_lock:
            fp = _secret_fp_cache.get(secret)
            if fp is None:
                if len(_secret_fp_cache) >= _KEY_OBJECT_CACHE_MAX:
                    _secret_fp_cache.clear()
                fp = _pem_fingerprint(secret)
                _secret_fp_cache[secret] = fp
    return secret, fp


def _get_cached_token_payload(cache_key: tuple[str, str, str], now_ts: float) -> dict | None:
    with _token_cache_lock:
        payload = _decoded_token_cache.get(cache_key)
        if payload is None:
            return None
        exp = payload.get("exp")
        if exp is None or float(exp) <= now_ts:
            _decoded_token_cache.pop(cache_key, None)
            return None
        _decoded_token_cache.move_to_end(cache_key)
        return payload


def decode_token_cached_fast(token: str) -> dict | None:
    """Return cached decoded payload purely from memory (zero disk I/O)."""
    if settings.algorithm == "RS256":
        pem = _get_cached_pem_if_fresh(Path(settings.public_key_path))
        if pem is None:
            return None
        cached = _public_key_obj_cache.get(pem)
        if cached is None:
            return None
        fingerprint = cached[1]
    else:
        fingerprint = _secret_fp_cache.get(settings.secret_key)
        if fingerprint is None:
            return None
    return _get_cached_token_payload((token, settings.algorithm, fingerprint), time.time())


AUTH_ERROR_CODE_HEADER = "X-Auth-Error-Code"


class AuthErrorCode:
    MISSING_TOKEN = "AUTH_MISSING_TOKEN"
    INVALID_TOKEN = "AUTH_INVALID_TOKEN"
    USER_NOT_FOUND = "AUTH_USER_NOT_FOUND"
    USER_DISABLED = "AUTH_USER_DISABLED"
    SESSION_REVOKED = "AUTH_SESSION_REVOKED"
    SESSION_EXPIRED = "AUTH_SESSION_EXPIRED"
    SESSION_VERSION_MISMATCH = "AUTH_SESSION_VERSION_MISMATCH"
    SESSION_IP_CHANGED = "AUTH_SESSION_IP_CHANGED"
    SESSION_USER_MISMATCH = "AUTH_SESSION_USER_MISMATCH"


def _auth_exception(
    *,
    status_code: int,
    detail: str,
    code: str,
    include_www_authenticate: bool = False,
) -> HTTPException:
    headers = {AUTH_ERROR_CODE_HEADER: code}
    if include_www_authenticate:
        headers["WWW-Authenticate"] = "Bearer"
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


def _raise_session_revoked() -> None:
    raise _auth_exception(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Session has been revoked, please login again",
        code=AuthErrorCode.SESSION_REVOKED,
        include_www_authenticate=True,
    )


def extract_access_token(request: Request) -> str | None:
    # 先取 cookie，保持浏览器端和 API 客户端共用一套鉴权入口。
    cookie_token = request.cookies.get("access_token")
    if cookie_token:
        return cookie_token

    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        return auth_header[BEARER_PREFIX_LEN:]

    return None


def _compute_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _should_update_activity(*, session: UserSession, client_ip: str, now_utc: datetime) -> bool:
    if session.last_active_at is None:
        return True
    if (now_utc - session.last_active_at).total_seconds() >= ACTIVITY_DEBOUNCE_SECONDS:
        return True
    return session.last_ip_address != client_ip


def _update_user_activity_task(token_hash: str, client_ip: str) -> None:
    try:
        _update_user_activity(token_hash, client_ip)
    except Exception:
        # 非关键任务失败不能中断同一响应后续的 SSE 通知。
        logger.exception("Session activity refresh failed")


def _resolve_sse_revoke_reason(code: str) -> str:
    if code == AuthErrorCode.SESSION_EXPIRED:
        return "session_revalidation_failed"
    return "session_revoked"


def _notify_session_revoked_sse(token_hash: str, *, reason: str) -> None:
    try:
        sse_manager.notify_session_revoked(token_hash=token_hash, reason=reason)
    except Exception:
        logger.exception("Failed to notify SSE of revoked session reason=%s", reason)


def _update_user_activity(token_hash: str, client_ip: str) -> None:
    # 活跃度刷新放到后台，避免每个受保护请求都同步写数据库。
    now_utc = get_utc_now()
    with Session(engine) as db:
        session = db.exec(
            select(UserSession).where(UserSession.token_hash == token_hash)
        ).first()
        if not session:
            return

        if session.expires_at <= now_utc:
            expired_token_hash = session.token_hash
            db.delete(session)
            db.commit()
            _notify_session_revoked_sse(expired_token_hash, reason="session_revalidation_failed")
            return

        if not _should_update_activity(session=session, client_ip=client_ip, now_utc=now_utc):
            return

        user = db.get(User, session.user_id)
        if not user:
            orphan_token_hash = session.token_hash
            db.delete(session)
            db.commit()
            _notify_session_revoked_sse(orphan_token_hash, reason="session_revoked")
            return

        session.last_active_at = now_utc
        session.last_ip_address = client_ip
        db.add(session)
        db.commit()


def _load_user_and_session_by_token_hash(
    db: Session,
    token_hash: str,
) -> tuple[User, UserSession] | None:
    result = db.exec(
        select(User, UserSession)
        .join(UserSession, UserSession.user_id == User.id)
        .where(UserSession.token_hash == token_hash)
    ).first()
    if result is None:
        return None

    user, session = result
    return user, session


def _resolve_access_identity(request: Request) -> tuple[str, dict, int]:
    token = extract_access_token(request)
    if not token:
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            code=AuthErrorCode.MISSING_TOKEN,
            include_www_authenticate=True,
        )

    cached_state = getattr(request.state, "_decoded_access_token", None)
    if cached_state is not None and cached_state[0] == token:
        payload = cached_state[1]
        exp = payload.get("exp")
        if exp is None or float(exp) <= time.time():
            payload = decode_token(token)
    else:
        payload = decode_token(token)
        request.state._decoded_access_token = (token, payload)
    if payload.get("type") != "access":
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            code=AuthErrorCode.INVALID_TOKEN,
            include_www_authenticate=True,
        )

    try:
        user_id = int(payload.get("sub"))
    except (TypeError, ValueError) as exc:
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            code=AuthErrorCode.INVALID_TOKEN,
            include_www_authenticate=True,
        ) from exc

    return token, payload, user_id


def _validate_token_username_version(payload: dict, user: User) -> None:
    token_version = payload.get("username_version")
    if token_version is None:
        return

    try:
        token_version_int = int(token_version)
    except (TypeError, ValueError) as exc:
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            code=AuthErrorCode.INVALID_TOKEN,
            include_www_authenticate=True,
        ) from exc

    if token_version_int != user.username_version:
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired, please login again",
            code=AuthErrorCode.SESSION_VERSION_MISMATCH,
            include_www_authenticate=True,
        )


def _ensure_active_user(user: User) -> None:
    if not user.is_active:
        raise _auth_exception(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
            code=AuthErrorCode.USER_DISABLED,
        )


def _schedule_activity_refresh(
    *,
    background_tasks: BackgroundTasks | None,
    token_hash: str,
    client_ip: str,
    session: UserSession,
    now_utc: datetime,
) -> None:
    if not _should_update_activity(session=session, client_ip=client_ip, now_utc=now_utc):
        return

    if background_tasks is not None:
        background_tasks.add_task(_update_user_activity_task, token_hash, client_ip)
    else:
        _update_user_activity_task(token_hash, client_ip)


def _delete_session_and_raise(
    db: Session,
    session: UserSession,
    *,
    detail: str,
    code: str,
) -> None:
    token_hash = session.token_hash
    db.delete(session)
    db.commit()
    _notify_session_revoked_sse(token_hash, reason=_resolve_sse_revoke_reason(code))
    raise _auth_exception(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        code=code,
        include_www_authenticate=True,
    )


def _load_current_session_from_db(
    db: Session,
    *,
    token_hash: str,
    user_id: int,
    client_ip: str,
    now_utc: datetime,
) -> tuple[User, UserSession]:
    loaded = _load_user_and_session_by_token_hash(db, token_hash)
    if loaded is None:
        _raise_session_revoked()

    user, session = loaded
    if user.id != user_id or session.user_id != user_id:
        _delete_session_and_raise(
            db,
            session,
            detail="Session has been revoked, please login again",
            code=AuthErrorCode.SESSION_REVOKED,
        )

    _ensure_active_user(user)

    if session.expires_at <= now_utc:
        _delete_session_and_raise(
            db,
            session,
            detail="Session expired",
            code=AuthErrorCode.SESSION_EXPIRED,
        )

    if settings.session_strict_ip and session.ip_address != client_ip:
        _delete_session_and_raise(
            db,
            session,
            detail="IP address changed",
            code=AuthErrorCode.SESSION_IP_CHANGED,
        )

    return user, session


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8")
        )
    except (ValueError, TypeError):
        return False


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(
        password.encode("utf-8"),
        bcrypt.gensalt()
    ).decode("utf-8")


def create_access_token(
    user_id: int,
    username: str,
    role: str,
    username_version: int = 1,
    *,
    client: str | None = None,
) -> str:
    expires_delta = timedelta(minutes=settings.access_token_expire_minutes)

    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "username_version": username_version,
        "type": "access",
        "exp": get_utc_now() + expires_delta,
        "iat": get_utc_now(),
    }
    # `client` 由服务端签发，仅标记 CLI/Web 来源，不授予额外权限。
    if client:
        payload["client"] = client

    # 生产环境必须使用 RS256；开发环境可用 HS256 兜底。
    if settings.algorithm == "RS256":
        token = jwt.encode(
            payload,
            _get_loaded_private_key(settings.get_private_key()),
            algorithm=settings.algorithm
        )
    else:
        # 开发环境下的 HS256 兜底
        token = jwt.encode(
            payload,
            settings.secret_key,
            algorithm=settings.algorithm
        )

    return token


def decode_token(token: str) -> dict:
    try:
        key, fingerprint = _current_verify_key_and_fingerprint()
        cache_key = (token, settings.algorithm, fingerprint)
        now_ts = time.time()
        cached = _get_cached_token_payload(cache_key, now_ts)
        if cached is not None:
            return cached

        payload = jwt.decode(
            token,
            key,
            algorithms=[settings.algorithm]
        )
        exp = payload.get("exp")
        if exp is not None and float(exp) > now_ts:
            with _token_cache_lock:
                _decoded_token_cache[cache_key] = payload
                _decoded_token_cache.move_to_end(cache_key)
                while len(_decoded_token_cache) > _TOKEN_CACHE_MAX:
                    _decoded_token_cache.popitem(last=False)
        return payload
    except PyJWTError as exc:
        raise _auth_exception(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            code=AuthErrorCode.INVALID_TOKEN,
            include_www_authenticate=True,
        ) from exc


def resolve_current_session(
    request: Request,
    background_tasks: BackgroundTasks | None,
    db: Session,
    *,
    update_activity: bool = True,
) -> tuple[User, UserSession]:
    # 所有受保护接口统一走这里，保证 token、user、session 的错误语义一致。
    token, payload, user_id = _resolve_access_identity(request)
    request.state.is_cli = payload.get("client") == "cli"

    token_hash = _compute_token_hash(token)
    now_utc = get_utc_now()
    client_ip = get_client_ip(request)

    # HTTP 鉴权直接以数据库中的用户和会话为唯一真值，避免热路径冗余 Redis 往返。
    user, session = _load_current_session_from_db(
        db,
        token_hash=token_hash,
        user_id=user_id,
        client_ip=client_ip,
        now_utc=now_utc,
    )
    _validate_token_username_version(payload, user)

    if update_activity:
        _schedule_activity_refresh(
            background_tasks=background_tasks,
            token_hash=token_hash,
            client_ip=client_ip,
            session=session,
            now_utc=now_utc,
        )

    return user, session


def get_current_session(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),  # noqa: B008
) -> tuple[User, UserSession]:
    return resolve_current_session(request=request, background_tasks=background_tasks, db=db)


def is_token_session_active(token_hash: str, *, client_ip: str | None = None) -> bool:
    # SSE 周期复检直接以数据库真值为准，与 HTTP 鉴权语义一致。
    now_utc = get_utc_now()

    with Session(engine) as db:
        loaded = _load_user_and_session_by_token_hash(db, token_hash)
        if loaded is None:
            return False

        user, session = loaded

        if session.expires_at <= now_utc:
            db.delete(session)
            db.commit()
            return False

        if settings.session_strict_ip and client_ip and session.ip_address != client_ip:
            db.delete(session)
            db.commit()
            return False

        if not user.is_active:
            # 与 HTTP _ensure_active_user 保持一致：禁用账号保留会话行，避免写锁和 403/401 语义漂移。
            return False

    return True


def get_current_user(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)  # noqa: B008
) -> User:
    user, _ = resolve_current_session(request=request, background_tasks=background_tasks, db=db)
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:  # noqa: B008
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required"
        )

    return current_user


def require_non_public(current_user: User = Depends(get_current_user)) -> User:  # noqa: B008
    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public account is read-only"
        )

    return current_user


# 常用依赖类型别名，避免在路由里重复写 Depends。
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
NonPublicUser = Annotated[User, Depends(require_non_public)]
CurrentSession = Annotated[tuple[User, UserSession], Depends(get_current_session)]
