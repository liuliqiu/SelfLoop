"""Local user accounts, password hashing, sessions, and API tokens (stdlib only)."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services.common import ensure_nonempty
from task_center.storage.db import Database
from task_center.storage.models import ApiToken, Session, User
from task_center.timeutil import iso, parse_iso, utcnow

USER_TYPES = {"human", "agent"}
HUMAN_ROLES = {"admin", "member"}
SESSION_COOKIE = "tc_session"
CSRF_COOKIE = "tc_csrf"
CSRF_HEADER = "X-CSRF-Token"

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
MAX_NAME_LENGTH = 128
MAX_GIT_EMAILS = 20
MAX_EMAIL_LENGTH = 254
GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


@dataclass(frozen=True)
class AuthUser:
    id: str
    name: str
    type: str
    role: str
    created_by: str | None
    status: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "role": self.role,
            "created_by": self.created_by,
            "status": self.status,
        }


# ---------------------------------------------------------------------------
# Passwords


def hash_password(password: str) -> str:
    if not password:
        raise ValidationError("密码不能为空", code="invalid_password")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not password or not stored:
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Users


def user_dict(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "name": user.name,
        "type": user.type,
        "role": user.role,
        "status": user.status,
        "created_by": user.created_by,
        "github_username": str(user.github_username or ""),
        "git_emails": _stored_git_emails(user.git_emails),
        "created_at": user.created_at,
        "updated_at": user.updated_at,
    }


def _stored_git_emails(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item or "").strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            import json

            parsed = json.loads(raw)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item or "").strip()]
    return []


def validate_github_username(raw: str) -> str:
    """Validate/normalize a GitHub username; empty string means unset."""

    text = str(raw or "").strip()
    if text.startswith("@"):
        text = text[1:].strip()
    if not text:
        return ""
    if len(text) > 39 or GITHUB_USERNAME_RE.fullmatch(text) is None or "--" in text:
        raise ValidationError(
            "GitHub 用户名格式无效（1-39 位字母/数字/连字符，不能以连字符开头或结尾，"
            "不能连续连字符）",
            code="invalid_github_username",
        )
    return text


def parse_git_emails(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse/normalize a list or form text of Git commit emails."""

    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        text = str(raw)
        if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
            raise ValidationError("Git 提交邮箱不能包含控制字符", code="invalid_git_emails")
        parts = re.split(r"[\s,;]+", text)
    emails: list[str] = []
    seen: set[str] = set()
    for part in parts:
        email = part.strip()
        if not email:
            continue
        lowered = email.lower()
        if len(email) > MAX_EMAIL_LENGTH:
            raise ValidationError(
                f"Git 提交邮箱过长（最多 {MAX_EMAIL_LENGTH} 字符）: {email[:64]}",
                code="invalid_git_emails",
            )
        local = lowered.split("@", 1)[0]
        if (
            EMAIL_RE.fullmatch(lowered) is None
            or local.startswith(".")
            or local.endswith(".")
            or ".." in local
        ):
            raise ValidationError(f"Git 提交邮箱格式无效: {email}", code="invalid_git_emails")
        if lowered in seen:
            continue
        seen.add(lowered)
        emails.append(lowered)
        if len(emails) > MAX_GIT_EMAILS:
            raise ValidationError(
                f"Git 提交邮箱最多 {MAX_GIT_EMAILS} 个", code="invalid_git_emails"
            )
    return emails


def user_profile_dict(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "name": user.name,
        "type": user.type,
        "role": user.role,
        "github_username": str(user.github_username or ""),
        "git_emails": _stored_git_emails(user.git_emails),
    }


async def get_user_profile(db: Database, user_id: str) -> dict[str, Any] | None:
    async with db.session() as session:
        user = await session.get(User, user_id)
        if user is None:
            return None
        return user_profile_dict(user)


async def update_user_profile(
    db: Database,
    user_id: str,
    *,
    github_username: str = "",
    git_emails: str | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Update one account's owner-level basics (name unchanged)."""

    user = await get_user(db, user_id)
    username = validate_github_username(github_username)
    emails = parse_git_emails(git_emails)
    stamp = iso(utcnow()) or ""
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(User)
            .where(User.id == user.id)
            .values(
                github_username=username,
                git_emails=emails,
                updated_at=stamp,
            )
        )
        await session.commit()
    updated = await get_user(db, user.id)
    return user_profile_dict(updated)


def auth_user(user: User) -> AuthUser:
    return AuthUser(
        id=user.id,
        name=user.name,
        type=user.type,
        role=user.role,
        created_by=user.created_by,
        status=user.status,
    )


async def has_any_user(db: Database) -> bool:
    async with db.session() as session:
        count = await session.scalar(select(func.count()).select_from(User))
    return bool(count)


async def list_users(db: Database) -> list[dict[str, Any]]:
    async with db.session() as session:
        result = await session.execute(select(User).order_by(User.created_at, User.name))
        return [user_dict(user) for user in result.scalars().all()]


async def get_user(db: Database, user_id: str) -> User:
    async with db.session() as session:
        user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError(f"用户不存在: {user_id}", code="user_not_found")
    return user


async def get_user_by_name(db: Database, name: str) -> User | None:
    async with db.session() as session:
        return await session.scalar(
            select(User).where(func.lower(User.name) == name.strip().lower())
        )


async def _resolve_user_ref(db: Database, ref: str) -> User | None:
    async with db.session() as session:
        user = await session.get(User, ref)
        if user is not None:
            return user
        return await session.scalar(select(User).where(User.name == ref.strip()))


async def create_user(
    db: Database,
    *,
    name: str,
    user_type: str = "human",
    password: str | None = None,
    admin: bool = False,
    created_by: str | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    clean_name = ensure_nonempty(name, "用户名", max_length=MAX_NAME_LENGTH)
    if any(ord(ch) < 32 for ch in clean_name):
        raise ValidationError("用户名不能包含控制字符", code="invalid_name")
    kind = (user_type or "human").strip().lower()
    if kind not in USER_TYPES:
        raise ValidationError("用户类型必须是 human 或 agent", code="invalid_user_type")

    creator: User | None = None
    if created_by:
        creator = await _resolve_user_ref(db, created_by)
        if creator is None:
            raise ValidationError(f"创建者不存在: {created_by}", code="invalid_created_by")
        if creator.type != "human":
            raise ValidationError("创建者必须是人类账号", code="invalid_created_by")

    if kind == "agent":
        if admin:
            raise ValidationError("AI 账号不能设为 admin", code="invalid_role")
        if role is not None and role != "agent":
            raise ValidationError("AI 账号角色只能是 agent", code="invalid_role")
        if password:
            raise ValidationError("AI 账号不能设置密码", code="invalid_password")
        if creator is None:
            raise ValidationError(
                "AI 账号必须通过 --created-by 指定人类创建者",
                code="agent_creator_required",
            )
        final_role = "agent"
        password_hash: str | None = None
    else:
        if role is not None and role not in HUMAN_ROLES:
            raise ValidationError("人类账号角色必须是 admin 或 member", code="invalid_role")
        if not password:
            raise ValidationError("人类账号必须设置密码", code="invalid_password")
        if role is not None:
            final_role = role
        elif admin:
            final_role = "admin"
        else:
            existing_humans = await _count_humans(db)
            final_role = "admin" if existing_humans == 0 else "member"
        password_hash = hash_password(password)

    now = utcnow()
    stamp = iso(now) or ""
    user = User(
        id=f"u_{secrets.token_hex(8)}",
        name=clean_name,
        type=kind,
        role=final_role,
        status="active",
        created_by=creator.id if creator is not None else None,
        password_hash=password_hash,
        github_username="",
        git_emails=[],
        created_at=stamp,
        updated_at=stamp,
    )
    async with db.write_lock, db.session() as session:
        existing = await session.scalar(
            select(User).where(func.lower(User.name) == clean_name.lower())
        )
        if existing is not None:
            raise ConflictError(f"用户名已存在: {clean_name}", code="user_exists")
        session.add(user)
        try:
            await session.commit()
        except IntegrityError as exc:
            raise ConflictError(f"用户名已存在: {clean_name}", code="user_exists") from exc
    return user_dict(user)


async def _count_humans(db: Database) -> int:
    async with db.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(User).where(User.type == "human")
        )
    return int(count or 0)


async def set_password(db: Database, name: str, password: str) -> dict[str, Any]:
    if not password:
        raise ValidationError("密码不能为空", code="invalid_password")
    user = await get_user_by_name(db, name)
    if user is None:
        raise NotFoundError(f"用户不存在: {name}", code="user_not_found")
    if user.type != "human":
        raise ValidationError("只有人类账号可以设置密码", code="invalid_user_type")
    digest = hash_password(password)
    stamp = iso(utcnow()) or ""
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(User).where(User.id == user.id).values(password_hash=digest, updated_at=stamp)
        )
        # Changing the password invalidates existing browser sessions.
        await session.execute(delete(Session).where(Session.user_id == user.id))
        await session.commit()
    updated = await get_user(db, user.id)
    return user_dict(updated)


async def authenticate_user(db: Database, name: str, password: str) -> AuthUser | None:
    user = await get_user_by_name(db, name)
    if user is None:
        # Burn comparable work to avoid a trivial timing oracle for unknown names.
        verify_password(password, "scrypt$16384$8$1$00$00")
        return None
    if user.type != "human" or user.status != "active":
        return None
    if not verify_password(password, user.password_hash):
        return None
    return auth_user(user)


# ---------------------------------------------------------------------------
# Sessions


async def create_session(
    db: Database,
    user_id: str,
    *,
    ttl_seconds: int = 7 * 24 * 3600,
    csrf_token: str | None = None,
) -> tuple[str, str]:
    """Create a server-side session; returns ``(session_token, csrf_token)``."""
    token = secrets.token_urlsafe(32)
    csrf = csrf_token or secrets.token_urlsafe(32)
    now = utcnow()
    session = Session(
        id=f"sess_{secrets.token_hex(8)}",
        user_id=user_id,
        token_hash=_token_hash(token),
        csrf_token=csrf,
        created_at=iso(now) or "",
        expires_at=iso(now + timedelta(seconds=ttl_seconds)) or "",
        last_seen_at=iso(now) or "",
    )
    async with db.write_lock, db.session() as session_ctx:
        session_ctx.add(session)
        await session_ctx.commit()
    return token, csrf


async def resolve_session(db: Database, token: str) -> tuple[AuthUser, str] | None:
    """Return ``(user, csrf_token)`` for a valid, unexpired session."""
    if not token:
        return None
    token_hash = _token_hash(token)
    async with db.session() as session:
        record = await session.scalar(select(Session).where(Session.token_hash == token_hash))
        if record is None:
            return None
        expires = parse_iso(record.expires_at)
        if expires is None or expires <= utcnow():
            return None
        user = await session.get(User, record.user_id)
        if user is None or user.status != "active":
            return None
        csrf = record.csrf_token
        session_id = record.id
    now_stamp = iso(utcnow()) or ""
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(Session).where(Session.id == session_id).values(last_seen_at=now_stamp)
        )
        await session.commit()
    return auth_user(user), csrf


async def delete_session(db: Database, token: str) -> None:
    if not token:
        return
    async with db.write_lock, db.session() as session:
        await session.execute(delete(Session).where(Session.token_hash == _token_hash(token)))
        await session.commit()


async def cleanup_expired_sessions(db: Database) -> int:
    now_stamp = iso(utcnow()) or ""
    async with db.write_lock, db.session() as session:
        expired = await session.scalar(
            select(func.count()).select_from(Session).where(Session.expires_at <= now_stamp)
        )
        await session.execute(delete(Session).where(Session.expires_at <= now_stamp))
        await session.commit()
    return int(expired or 0)


# ---------------------------------------------------------------------------
# API tokens


def api_token_dict(token: ApiToken) -> dict[str, Any]:
    return {
        "id": token.id,
        "user_id": token.user_id,
        "name": token.name,
        "scopes": list(token.scopes or []),
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "expires_at": token.expires_at,
        "revoked_at": token.revoked_at,
        "active": token.revoked_at is None
        and (token.expires_at is None or (parse_iso(token.expires_at) or utcnow()) > utcnow()),
    }


async def create_api_token(
    db: Database,
    *,
    user: str,
    name: str,
    scopes: list[str] | None = None,
    expires_at: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Create an API token; plaintext is returned only once."""
    target = await _resolve_user_ref(db, user)
    if target is None:
        raise NotFoundError(f"用户不存在: {user}", code="user_not_found")
    label = ensure_nonempty(name, "token 名称", max_length=128)
    if expires_at:
        parsed = parse_iso(expires_at)
        if parsed is None:
            raise ValidationError("expires_at 必须是 ISO 时间", code="invalid_expires_at")
    token_plain = f"tc_{secrets.token_urlsafe(32)}"
    record = ApiToken(
        id=f"tok_{secrets.token_hex(8)}",
        user_id=target.id,
        name=label,
        token_hash=_token_hash(token_plain),
        scopes=list(scopes or []),
        created_at=iso(utcnow()) or "",
        last_used_at=None,
        expires_at=expires_at,
        revoked_at=None,
    )
    async with db.write_lock, db.session() as session:
        session.add(record)
        await session.commit()
    return api_token_dict(record), token_plain


async def list_api_tokens(db: Database, user: str) -> list[dict[str, Any]]:
    target = await _resolve_user_ref(db, user)
    if target is None:
        raise NotFoundError(f"用户不存在: {user}", code="user_not_found")
    async with db.session() as session:
        result = await session.execute(
            select(ApiToken)
            .where(ApiToken.user_id == target.id)
            .order_by(ApiToken.created_at, ApiToken.id)
        )
        return [api_token_dict(item) for item in result.scalars().all()]


async def revoke_api_token(db: Database, token_id: str) -> dict[str, Any]:
    async with db.write_lock, db.session() as session:
        record = await session.get(ApiToken, token_id)
        if record is None:
            raise NotFoundError(f"token 不存在: {token_id}", code="token_not_found")
        if record.revoked_at is None:
            record.revoked_at = iso(utcnow()) or ""
            await session.commit()
        return api_token_dict(record)


async def resolve_api_token(db: Database, token: str) -> AuthUser | None:
    if not token:
        return None
    token_hash = _token_hash(token)
    async with db.session() as session:
        record = await session.scalar(select(ApiToken).where(ApiToken.token_hash == token_hash))
        if record is None or record.revoked_at is not None:
            return None
        if record.expires_at is not None:
            expires = parse_iso(record.expires_at)
            if expires is None or expires <= utcnow():
                return None
        user = await session.get(User, record.user_id)
        if user is None or user.status != "active":
            return None
        record_id = record.id
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(ApiToken)
            .where(ApiToken.id == record_id)
            .values(last_used_at=iso(utcnow()) or "")
        )
        await session.commit()
    return auth_user(user)
