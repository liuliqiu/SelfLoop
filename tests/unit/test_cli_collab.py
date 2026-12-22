"""U4 CLI helpers: agent create/list, request send/list, deliveries."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import init_project


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_path = init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    return config_path


def test_cli_agent_and_request_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, monkeypatch)
    runner = CliRunner()

    empty_agents = runner.invoke(cli.app, ["agent", "list"])
    assert empty_agents.exit_code == 0, empty_agents.output
    assert "还没有 AI 空间" in empty_agents.output

    alice = runner.invoke(cli.app, ["user", "create", "alice", "--password", "pw-one"])
    assert alice.exit_code == 0, alice.output
    created_agent = runner.invoke(cli.app, ["agent", "create", "cli-ai", "--owner", "alice"])
    assert created_agent.exit_code == 0, created_agent.output
    assert "已创建 AI 空间" in created_agent.output
    assert "task-center token create cli-ai" in created_agent.output

    listing = runner.invoke(cli.app, ["agent", "list", "--owner", "alice"])
    assert listing.exit_code == 0, listing.output
    assert "cli-ai" in listing.output
    # Default admin owns no agents.
    admin_listing = runner.invoke(cli.app, ["agent", "list"])
    assert admin_listing.exit_code == 0, admin_listing.output
    assert "还没有 AI 空间" in admin_listing.output

    duplicate = runner.invoke(cli.app, ["agent", "create", "cli-ai", "--owner", "alice"])
    assert duplicate.exit_code != 0

    empty_requests = runner.invoke(cli.app, ["request", "list", "--owner", "alice"])
    assert empty_requests.exit_code == 0, empty_requests.output
    assert "还没有请求" in empty_requests.output

    sent = runner.invoke(
        cli.app,
        [
            "request",
            "send",
            "cli-ai",
            "--instruction",
            "总结本周",
            "--owner",
            "alice",
        ],
    )
    assert sent.exit_code == 0, sent.output
    assert "已发送请求" in sent.output
    assert "status=pending" in sent.output

    requests_list = runner.invoke(cli.app, ["request", "list", "--owner", "alice"])
    assert requests_list.exit_code == 0, requests_list.output
    assert "总结本周" in requests_list.output

    # Admin cannot send to Alice's agent.
    denied = runner.invoke(cli.app, ["request", "send", "cli-ai", "--instruction", "steal"])
    assert denied.exit_code != 0

    deliveries = runner.invoke(cli.app, ["request", "deliveries", "--owner", "alice"])
    assert deliveries.exit_code == 0, deliveries.output
    assert "还没有收到的投递" in deliveries.output
