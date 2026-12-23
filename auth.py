from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import secrets

import jwt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from db_models import UserRecord


load_dotenv()

JWT_SECRET_KEY = os.getenv(
    "JWT_SECRET_KEY",
    "after-sales-dev-secret-change-this-in-production",
)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "480"))
PBKDF2_ITERATIONS = 120_000

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    id: int
    username: str
    display_name: str
    role: str
    user_id: str | None


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt_value = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_value),
        PBKDF2_ITERATIONS,
    ).hex()
    return salt_value, digest


def verify_password(
    password: str,
    salt: str,
    expected_hash: str,
) -> bool:
    _, actual_hash = hash_password(password, salt)
    return hmac.compare_digest(actual_hash, expected_hash)


def authenticate_user(
    db: Session,
    username: str,
    password: str,
) -> UserRecord | None:
    user = db.scalar(
        select(UserRecord).where(UserRecord.username == username.strip())
    )
    if user is None or not user.is_active:
        return None
    if not verify_password(password, user.password_salt, user.password_hash):
        return None
    return user


def create_access_token(user: UserRecord) -> tuple[str, int]:
    now = datetime.now(timezone.utc)
    expires_in = JWT_EXPIRE_MINUTES * 60
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
    }
    return (
        jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM),
        expires_in,
    )


def _to_current_user(user: UserRecord) -> CurrentUser:
    return CurrentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        role=user.role,
        user_id=user.user_id,
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> CurrentUser:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="请先登录或 Token 已失效",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized

    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET_KEY,
            algorithms=[JWT_ALGORITHM],
        )
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise unauthorized

    user = db.get(UserRecord, user_id)
    if user is None or not user.is_active:
        raise unauthorized
    return _to_current_user(user)


def require_staff(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    if current_user.role not in {"staff", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有客服或管理员可以执行审批操作",
        )
    return current_user
