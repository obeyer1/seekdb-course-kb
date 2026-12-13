import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints

from app.db import Database, transaction

Role = Literal["teacher", "student"]
Username = Annotated[
    str, StringConstraints(min_length=3, max_length=64, pattern=r"^[a-z0-9_.-]+$")
]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
TOKEN_LIFETIME = timedelta(hours=8)
TOKEN_ISSUER = "seekdb-course-kb"
UNKNOWN_USER_HASH = f"{'00' * 16}:{'00' * 32}"

router = APIRouter(prefix="/auth", tags=["账号"], max_body_size=8 * 1024)
bearer = HTTPBearer(auto_error=False)


class LoginRequest(BaseModel):
    username: Username
    password: SecretStr = Field(min_length=1, max_length=128)


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: DisplayName


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: SecretStr = Field(min_length=1, max_length=128)
    new_password: SecretStr = Field(min_length=8, max_length=128)


class User(BaseModel):
    id: int
    username: str
    display_name: str
    role: Role


class SessionUser(User):
    auth_version: int


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: User


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1,
        maxmem=64 * 1024 * 1024, dklen=32,
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}:{password_digest(password, salt).hex()}"


def verify_password(password: str, saved_hash: str) -> bool:
    salt, digest = saved_hash.split(":")
    return hmac.compare_digest(password_digest(password, bytes.fromhex(salt)), bytes.fromhex(digest))


def jwt_secret() -> str:
    secret = os.getenv("COURSE_KB_JWT_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("请设置至少 32 字节的 COURSE_KB_JWT_SECRET")
    return secret


def unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


@router.post("/login", response_model=LoginResponse)
def login(credentials: LoginRequest, db: Database, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT id, username, display_name, role, password_hash, auth_version FROM users WHERE username = %s",
            (credentials.username,),
        )
        row = cursor.fetchone()

    stored_hash = row["password_hash"] if row else UNKNOWN_USER_HASH
    if not verify_password(credentials.password.get_secret_value(), stored_hash) or not row:
        raise unauthorized("用户名或密码错误")

    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {"sub": str(row["id"]), "iss": TOKEN_ISSUER, "iat": now, "exp": now + TOKEN_LIFETIME,
         "ver": row["auth_version"]},
        jwt_secret(),
        algorithm="HS256",
    )
    return LoginResponse(access_token=token, user=User.model_validate(row))


def current_user(
    db: Database, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> SessionUser:
    if credentials is None:
        raise unauthorized("请先登录")
    try:
        claims = jwt.decode(
            credentials.credentials, jwt_secret(), algorithms=["HS256"], issuer=TOKEN_ISSUER,
            options={"require": ["sub", "iss", "iat", "exp"]},
        )
        user_id = int(claims["sub"])
        # Pre-upgrade tokens remain valid only until the first password change.
        version = claims.get("ver", 0)
        if not 0 < user_id <= 2**63 - 1 or type(version) is not int or not 0 <= version <= 2**63 - 1:
            raise ValueError("invalid session")
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise unauthorized("登录凭证无效或已过期") from exc

    with db.cursor() as cursor:
        cursor.execute("SELECT id, username, display_name, role, auth_version FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
    if row is None:
        raise unauthorized("账号已不可用")
    if row["auth_version"] != version:
        raise unauthorized("密码已修改，请重新登录")
    return SessionUser.model_validate(row)


CurrentUser = Annotated[SessionUser, Depends(current_user)]


def require_teacher(user: CurrentUser) -> User:
    if user.role != "teacher":
        raise HTTPException(status_code=403, detail="此操作仅允许教师")
    return user


def require_student(user: CurrentUser) -> User:
    if user.role != "student":
        raise HTTPException(status_code=403, detail="此操作仅允许学生")
    return user


Teacher = Annotated[User, Depends(require_teacher)]
Student = Annotated[User, Depends(require_student)]


@router.get("/me", response_model=User)
def get_me(user: CurrentUser, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return user


@router.patch("/me", response_model=User)
def update_me(body: ProfileUpdate, db: Database, user: CurrentUser, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    with transaction(db) as cursor:
        cursor.execute(
            "UPDATE users SET display_name = %s WHERE id = %s AND auth_version = %s",
            (body.display_name, user.id, user.auth_version),
        )
        # A no-op rename may report zero affected rows.
        cursor.execute(
            "SELECT id, username, display_name, role FROM users WHERE id = %s AND auth_version = %s",
            (user.id, user.auth_version),
        )
        row = cursor.fetchone()
        if row is None:
            raise unauthorized("登录凭证已失效，请重新登录")
    return row


@router.put("/me/password", status_code=204)
def change_password(body: PasswordChange, db: Database, user: CurrentUser):
    with db.cursor() as cursor:
        cursor.execute(
            "SELECT password_hash FROM users WHERE id = %s AND auth_version = %s",
            (user.id, user.auth_version),
        )
        row = cursor.fetchone()
    if row is None:
        raise unauthorized("登录凭证已失效，请重新登录")
    current = body.current_password.get_secret_value()
    new = body.new_password.get_secret_value()
    if not verify_password(current, row["password_hash"]):
        raise HTTPException(status_code=400, detail="原密码不正确")
    if current == new:
        raise HTTPException(status_code=422, detail="新密码不能与原密码相同")

    # Compute scrypt outside locks. A concurrent change invalidates this version.
    digest = hash_password(new)
    with db.cursor() as cursor:
        cursor.execute(
            """UPDATE users SET password_hash = %s, auth_version = auth_version + 1
               WHERE id = %s AND auth_version = %s""",
            (digest, user.id, user.auth_version),
        )
        if cursor.rowcount != 1:
            raise unauthorized("登录凭证已失效，请重新登录")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
