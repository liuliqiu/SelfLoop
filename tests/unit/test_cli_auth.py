from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import init_project
from task_center.storage.db import Database
from task_center.storage.models import ApiToken, User


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_path = init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    return config_path


def test_cli_user_create_list_and_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch)
    runner = CliRunner()

    empty = runner.invoke(cli.app, ["user", "list"])
    assert empty.exit_code == 0, empty.output
    assert "还没有用户" in empty.output

    first = runner.invoke(cli.app, ["user", "create", "alice", "--password", "pw-one"])
    assert first.exit_code == 0, first.output
    assert "role=admin" in first.output
    assert "id=u_" in first.output

    second = runner.invoke(cli.app, ["user", "create", "bob", "--password", "pw-two"])
    assert second.exit_code == 0, second.output
    assert "role=member" in second.output

    admin = runner.invoke(cli.app, ["user", "create", "carol", "--password", "pw-three", "--admin"])
    assert admin.exit_code == 0, admin.output
    assert "role=admin" in admin.output

    duplicate = runner.invoke(cli.app, ["user", "create", "alice", "--password", "pw"])
    assert duplicate.exit_code != 0
    assert "已存在" in duplicate.output

    missing_pw = runner.invoke(cli.app, ["user", "create", "dave"])
    assert missing_pw.exit_code != 0

    listing = runner.invoke(cli.app, ["user", "list"])
    assert listing.exit_code == 0, listing.output
    for name in ("alice", "bob", "carol"):
        assert name in listing.output

    set_pw = runner.invoke(cli.app, ["user", "set-password", "alice", "--password", "new-pw"])
    assert set_pw.exit_code == 0, set_pw.output
    assert "已更新密码" in set_pw.output
    missing = runner.invoke(cli.app, ["user", "set-password", "nobody", "--password", "x"])
    assert missing.exit_code != 0


def test_cli_agent_creation_validates_created_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)
    runner = CliRunner()

    human = runner.invoke(cli.app, ["user", "create", "alice", "--password", "pw-one"])
    assert human.exit_code == 0, human.output
    user_id = next(
        token.split("=", 1)[1] for token in human.output.split() if token.startswith("id=")
    )

    missing_creator = runner.invoke(cli.app, ["user", "create", "ai-1", "--type", "agent"])
    assert missing_creator.exit_code != 0
    assert "created-by" in missing_creator.output

    agent = runner.invoke(
        cli.app,
        ["user", "create", "ai-1", "--type", "agent", "--created-by", user_id],
    )
    assert agent.exit_code == 0, agent.output
    assert "role=agent" in agent.output

    bad_type = runner.invoke(
        cli.app,
        ["user", "create", "prov", "--type", "provider", "--password", "pw"],
    )
    assert bad_type.exit_code != 0

    by_agent = runner.invoke(
        cli.app,
        ["user", "create", "ai-2", "--type", "agent", "--created-by", "ai-1"],
    )
    assert by_agent.exit_code != 0

    agent_password = runner.invoke(
        cli.app,
        [
            "user",
            "create",
            "ai-3",
            "--type",
            "agent",
            "--created-by",
            user_id,
            "--password",
            "nope",
        ],
    )
    assert agent_password.exit_code != 0

    listing = runner.invoke(cli.app, ["user", "list"])
    assert listing.exit_code == 0
    assert "ai-1" in listing.output
    assert "agent" in listing.output


def test_cli_token_create_list_revoke_and_hash_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, monkeypatch)
    runner = CliRunner()
    created_user = runner.invoke(cli.app, ["user", "create", "alice", "--password", "pw-one"])
    assert created_user.exit_code == 0, created_user.output

    created = runner.invoke(cli.app, ["token", "create", "alice", "--name", "automation"])
    assert created.exit_code == 0, created.output
    assert "仅显示一次" in created.output
    plaintext = next(
        token.split(": ", 1)[1] for token in created.output.splitlines() if "tc_" in token
    )
    assert plaintext.startswith("tc_")
    token_id = next(
        token.split("=", 1)[1]
        for token in created.output.replace("\n", " ").split()
        if token.startswith("id=")
    )

    listing = runner.invoke(cli.app, ["token", "list", "alice"])
    assert listing.exit_code == 0, listing.output
    assert token_id in listing.output
    assert "automation" in listing.output
    assert plaintext not in listing.output

    revoked = runner.invoke(cli.app, ["token", "revoke", token_id])
    assert revoked.exit_code == 0, revoked.output
    assert "已撤销" in revoked.output
    assert "revoked_at=" in revoked.output

    listing_after = runner.invoke(cli.app, ["token", "list", "alice"])
    assert "False" in listing_after.output

    missing = runner.invoke(cli.app, ["token", "revoke", "tok_missing"])
    assert missing.exit_code != 0
    unknown_user = runner.invoke(cli.app, ["token", "create", "nobody", "--name", "x"])
    assert unknown_user.exit_code != 0

    async def inspect() -> tuple[User, ApiToken]:
        from task_center.config import load_config

        database = await Database.open(load_config(tmp_path / "task-center.toml"))
        try:
            async with database.session() as session:
                user = await session.scalar(select(User).where(User.name == "alice"))
                token = await session.scalar(select(ApiToken).where(ApiToken.id == token_id))
                assert user is not None
                assert token is not None
                return user, token
        finally:
            await database.close()

    import asyncio

    _user, token_row = asyncio.run(inspect())
    assert token_row.token_hash != plaintext
    assert plaintext not in token_row.token_hash
    assert len(token_row.token_hash) == 64


def test_cli_help_includes_user_and_token_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert "user" in result.output
    assert "token" in result.output
    assert "serve" in result.output
