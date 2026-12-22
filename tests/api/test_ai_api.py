"""AI Gateway API + plugin contribution tests (no real network calls)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.ai_gateway import AIGateway
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.prompt_registry import get_prompt_registry
from task_center.tool_registry import get_tool_registry


async def test_ai_status_api_requires_auth_and_returns_status(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/ai/status")
    assert response.status_code == 200
    data = response.json()
    assert "enabled" in data
    assert "profiles" in data
    assert data["default_profile"]
    profile_names = {item["name"] for item in data["profiles"]}
    assert "default" in profile_names
    assert data["state"] in {"ready", "missing_key", "unconfigured", "disabled"}
    # Profiles never expose secrets.
    serialized = json.dumps(data)
    assert 'api_key"' not in serialized
    assert "secret" not in serialized.lower()


async def test_ai_status_requires_login(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as anon:
        response = await anon.get("/api/v1/ai/status")
        assert response.status_code == 401


async def test_ai_invocations_api_owner_scoped(client: httpx.AsyncClient, app) -> None:
    from task_center.services import access

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    gateway = AIGateway(state.config.ai, db=state.database, mock_responses=["x"])
    await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id, actor_id=admin.id)

    listed = await client.get("/api/v1/ai/invocations")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) >= 1
    assert items[0]["owner_id"] == admin.id

    deleted = await client.delete("/api/v1/ai/invocations")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] >= 1
    after = await client.get("/api/v1/ai/invocations")
    assert after.json()["items"] == []


async def test_ai_profiles_api(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/ai/profiles")
    assert response.status_code == 200
    assert "profiles" in response.json()


async def test_plugin_can_contribute_ai_tool_and_prompt(tmp_path: Path) -> None:
    from plugin_helpers import copy_bundled_plugin

    copy_bundled_plugin(tmp_path, "assistant")
    plugin_dir = tmp_path / "plugins" / "ai-demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.toml").write_text(
        "[plugin]\n"
        'id = "ai-demo"\n'
        'name = "AI Demo"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        'entrypoint = "plugin.py:Plugin"\n'
        "enabled = true\n",
        encoding="utf-8",
    )
    (plugin_dir / "plugin.py").write_text(
        "from __future__ import annotations\n"
        "from task_center.prompt_registry import PromptTemplate\n"
        "from task_center.tool_registry import ToolDefinition\n"
        "\n"
        "def echo_tool(text: str) -> dict:\n"
        "    return {'echo': text}\n"
        "\n"
        "class Plugin:\n"
        "    def register(self, ctx):\n"
        "        ctx.register_ai_tool(ToolDefinition(\n"
        "            name='demo.echo',\n"
        "            description='echo text',\n"
        "            schema={'type': 'object', 'properties': {'text': {'type': 'string'}}},\n"
        "            handler=echo_tool,\n"
        "            permission='read',\n"
        "        ))\n"
        "        ctx.register_prompt(PromptTemplate(\n"
        "            id='demo.prompt', version=1, system='s', user='u {x}'\n"
        "        ))\n",
        encoding="utf-8",
    )
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    runtime = PluginRuntime(config, register_globals=True)
    runtime.load_all()
    try:
        assert runtime.is_loaded("ai-demo"), runtime.errors()
        assert "demo.echo" in get_tool_registry().names()
        assert get_prompt_registry().get("demo.prompt") is not None
        assert "ai_tools" in runtime.contributions()
        assert "demo.echo" in runtime.contributions()["ai_tools"]
    finally:
        runtime.unload_plugin("ai-demo")
    assert "demo.echo" not in get_tool_registry().names()
    assert get_prompt_registry().get("demo.prompt") is None


async def test_plugin_ai_tool_conflict_is_isolated(tmp_path: Path) -> None:
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    registry = get_tool_registry()
    runtime = PluginRuntime(config, register_globals=True)
    plugin_dir = tmp_path / "plugins" / "conflict"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.toml").write_text(
        "[plugin]\n"
        'id = "conflict"\n'
        'name = "Conflict"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        'entrypoint = "plugin.py:Plugin"\n'
        "enabled = true\n",
        encoding="utf-8",
    )
    (plugin_dir / "plugin.py").write_text(
        "class Plugin:\n"
        "    def register(self, ctx):\n"
        "        ctx.register_ai_tool({\n"
        "            'name': 'list_periods',\n"
        "            'description': 'conflict',\n"
        "            'schema': {'type': 'object'},\n"
        "            'handler': lambda: None,\n"
        "            'permission': 'read',\n"
        "        })\n",
        encoding="utf-8",
    )
    runtime.load_all()
    try:
        # Builtin wins and plugin conflict is recorded rather than crashing.
        assert registry.get("list_periods") is not None
        assert registry.get("list_periods").source == "kernel"  # type: ignore[union-attr]
        assert any("冲突" in msg for msg in runtime.errors().values())
    finally:
        runtime.unload_all()


def test_cli_ai_status_and_prompts_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = init_project(tmp_path)
    monkeypatch.setenv("TASK_CENTER_CONFIG", str(config_path))
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    runner = CliRunner()

    status = runner.invoke(cli.app, ["ai", "status", "--json"])
    assert status.exit_code == 0, status.output
    payload: Any = json.loads(status.output)
    assert payload["enabled"] is True
    assert payload["profiles"]

    status_plain = runner.invoke(cli.app, ["ai", "status"])
    assert status_plain.exit_code == 0
    assert "AI" in status_plain.output

    prompts = runner.invoke(cli.app, ["ai", "prompts", "--json"])
    assert prompts.exit_code == 0
    ids = {item["id"] for item in json.loads(prompts.output)}
    assert "review.draft" in ids

    tools = runner.invoke(cli.app, ["ai", "tools", "--json"])
    assert tools.exit_code == 0
    names = {item["name"] for item in json.loads(tools.output)}
    assert "list_periods" in names

    invocations = runner.invoke(cli.app, ["ai", "invocations", "--json"])
    assert invocations.exit_code == 0
    assert json.loads(invocations.output) == []
