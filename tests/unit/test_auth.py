from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, text

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import auth
from task_center.storage.db import SCHEMA_VERSION, Database
from task_center.storage.models import ApiToken, Session, User
from task_center.timeutil import iso, utcnow


def test_password_hash_format_and_verify() -> None:
    stored = auth.hash_password("correct horse battery staple")
    parts = stored.split("$")
    assert parts[0] == "scrypt"
    assert len(parts) == 6
    assert "correct horse" not in stored
    assert auth.verify_password("correct horse battery staple", stored) is True
    assert auth.verify_password("wrong password", stored) is False
    assert auth.verify_password("", stored) is False
    assert auth.verify_password("anything", None) is False
    # Random salt means the same password hashes differently each time.
    assert auth.hash_password("same") != auth.hash_password("same")


def test_password_hash_rejects_malformed() -> None:
    assert auth.verify_password("x", "plaintext") is False
    assert auth.verify_password("x", "scrypt$bad") is False
    assert auth.verify_password("x", "md5$1$2$3$00$00") is False
    with pytest.raises(ValidationError):
        auth.hash_password("")


async def test_create_user_first_human_is_admin(config) -> None:
    db = await Database.open(config)
    try:
        first = await auth.create_user(db, name="alice", password="pw-one")
        assert first["role"] == "admin"
        assert first["type"] == "human"
        assert first["created_by"] is None
        assert first["id"].startswith("u_")
        second = await auth.create_user(db, name="bob", password="pw-two")
        assert second["role"] == "member"
        with pytest.raises(ConflictError):
            await auth.create_user(db, name="ALICE", password="pw-three")
        with pytest.raises(ValidationError):
            await auth.create_user(db, name="carol", password="")
        users = await auth.list_users(db)
        assert [u["name"] for u in users] == ["alice", "bob"]
        # Password is stored hashed only.
        async with db.session() as session:
            row = await session.scalar(select(User).where(User.name == "alice"))
            assert row is not None
            assert row.password_hash is not None
            assert row.password_hash.startswith("scrypt$")
            assert "pw-one" not in row.password_hash
    finally:
        await db.close()


async def test_agent_requires_human_creator(config) -> None:
    db = await Database.open(config)
    try:
        human = await auth.create_user(db, name="owner", password="pw-owner")
        agent = await auth.create_user(
            db,
            name="helper-ai",
            user_type="agent",
            created_by=human["id"],
        )
        assert agent["type"] == "agent"
        assert agent["role"] == "agent"
        assert agent["created_by"] == human["id"]
        async with db.session() as session:
            row = await session.get(User, agent["id"])
            assert row is not None
            assert row.password_hash is None
        with pytest.raises(ValidationError) as missing:
            await auth.create_user(db, name="orphan-ai", user_type="agent")
        assert missing.value.code == "agent_creator_required"
        with pytest.raises(ValidationError):
            await auth.create_user(
                db,
                name="ai-by-agent",
                user_type="agent",
                created_by=agent["id"],
            )
        with pytest.raises(ValidationError):
            await auth.create_user(
                db,
                name="ai-with-password",
                user_type="agent",
                created_by=human["id"],
                password="nope",
            )
        with pytest.raises(ValidationError):
            await auth.create_user(
                db,
                name="ai-admin",
                user_type="agent",
                created_by=human["id"],
                admin=True,
            )
        with pytest.raises(ValidationError):
            await auth.create_user(
                db,
                name="ghost-creator-ai",
                user_type="agent",
                created_by="u_missing",
            )
        with pytest.raises(ValidationError):
            await auth.create_user(
                db,
                name="bad-type",
                user_type="provider",
                password="pw",
            )
    finally:
        await db.close()


async def test_authenticate_and_set_password(config) -> None:
    db = await Database.open(config)
    try:
        user = await auth.create_user(db, name="alice", password="pw-one")
        ok = await auth.authenticate_user(db, "alice", "pw-one")
        assert ok is not None and ok.id == user["id"]
        assert await auth.authenticate_user(db, "alice", "wrong") is None
        assert await auth.authenticate_user(db, "nobody", "pw-one") is None
        agent = await auth.create_user(db, name="ai", user_type="agent", created_by=user["id"])
        assert await auth.authenticate_user(db, "ai", "anything") is None
        # Agent cannot get a password via CLI helper.
        with pytest.raises(ValidationError):
            await auth.set_password(db, "ai", "new-password")
        await auth.set_password(db, "alice", "pw-two")
        assert await auth.authenticate_user(db, "alice", "pw-one") is None
        assert await auth.authenticate_user(db, "alice", "pw-two") is not None
        assert agent["type"] == "agent"
    finally:
        await db.close()


async def test_session_lifecycle_expiry_and_cleanup(config) -> None:
    db = await Database.open(config)
    try:
        user = await auth.create_user(db, name="alice", password="pw-one")
        token, csrf = await auth.create_session(db, user["id"], ttl_seconds=3600)
        resolved = await auth.resolve_session(db, token)
        assert resolved is not None
        resolved_user, resolved_csrf = resolved
        assert resolved_user.id == user["id"]
        assert resolved_csrf == csrf
        assert await auth.resolve_session(db, "not-a-token") is None
        await auth.delete_session(db, token)
        assert await auth.resolve_session(db, token) is None

        expired_token, _ = await auth.create_session(db, user["id"], ttl_seconds=3600)
        async with db.write_lock, db.session() as session:
            row = await session.scalar(select(Session))
            assert row is not None
            row.expires_at = iso(utcnow() - timedelta(seconds=5)) or ""
            await session.commit()
        assert await auth.resolve_session(db, expired_token) is None
        assert await auth.cleanup_expired_sessions(db) == 1
        async with db.session() as session:
            remaining = await session.scalar(select(func.count()).select_from(Session))
            assert remaining == 0
    finally:
        await db.close()


async def test_session_invalidated_when_user_disabled(config) -> None:
    db = await Database.open(config)
    try:
        user = await auth.create_user(db, name="alice", password="pw-one")
        token, _ = await auth.create_session(db, user["id"])
        async with db.write_lock, db.session() as session:
            row = await session.get(User, user["id"])
            assert row is not None
            row.status = "disabled"
            await session.commit()
        assert await auth.resolve_session(db, token) is None
        assert await auth.authenticate_user(db, "alice", "pw-one") is None
    finally:
        await db.close()


async def test_api_token_create_resolve_expire_revoke(config) -> None:
    db = await Database.open(config)
    try:
        human = await auth.create_user(db, name="alice", password="pw-one")
        agent = await auth.create_user(db, name="ai", user_type="agent", created_by=human["id"])
        record, plaintext = await auth.create_api_token(db, user=agent["name"], name="worker")
        assert plaintext.startswith("tc_")
        assert record["user_id"] == agent["id"]
        async with db.session() as session:
            stored = await session.get(ApiToken, record["id"])
            assert stored is not None
            assert stored.token_hash != plaintext
            assert plaintext not in stored.token_hash
        resolved = await auth.resolve_api_token(db, plaintext)
        assert resolved is not None and resolved.id == agent["id"]
        listed = await auth.list_api_tokens(db, agent["id"])
        assert listed[0]["last_used_at"] is not None
        assert await auth.resolve_api_token(db, "tc_invalid") is None

        # Expired token is rejected.
        expired, expired_plain = await auth.create_api_token(
            db,
            user=human["id"],
            name="expired",
            expires_at=iso(utcnow() - timedelta(seconds=1)),
        )
        assert await auth.resolve_api_token(db, expired_plain) is None

        # Revoked token is rejected.
        revoked = await auth.revoke_api_token(db, record["id"])
        assert revoked["revoked_at"] is not None
        assert await auth.resolve_api_token(db, plaintext) is None
        with pytest.raises(NotFoundError):
            await auth.revoke_api_token(db, "tok_missing")
        assert expired["id"] != record["id"]
    finally:
        await db.close()


async def test_migrates_v5_database_to_current_schema_and_keeps_data(config) -> None:
    db = await Database.open(config)
    try:
        user = await auth.create_user(db, name="alice", password="pw-one")
        await db.execute(text("DROP TABLE sessions"))
        await db.execute(text("DROP TABLE api_tokens"))
        await db.execute(text("DROP TABLE users"))
        await db.execute(text("UPDATE schema_meta SET value='5' WHERE key='schema_version'"))
    finally:
        await db.close()

    migrated = await Database.open(config)
    try:
        async with migrated.session() as session:
            version = await session.scalar(
                text("SELECT value FROM schema_meta WHERE key='schema_version'")
            )
            assert version == SCHEMA_VERSION == "13"
            for table in ("users", "sessions", "api_tokens"):
                name = await session.scalar(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
                    {"name": table},
                )
                assert name == table
        # Old data tables remain untouched and new auth tables are usable.
        assert await auth.has_any_user(migrated) is False
        created = await auth.create_user(migrated, name="new-admin", password="pw")
        assert created["role"] == "admin"
        assert user["id"] != created["id"]
    finally:
        await migrated.close()
