"""Typer CLI for Task Center v0.4.0."""

from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import socket
import sys
import threading
import webbrowser
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn

from task_center import __version__
from task_center.api.app import create_app
from task_center.config import ConfigError, init_project, load_config
from task_center.errors import AppError
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import PluginRecord, set_plugin_enabled
from task_center.services import (
    access,
    auth,
    delivery,
    health_runs,
    planner_summaries,
    schedules,
)
from task_center.services import (
    requests as requests_service,
)
from task_center.services import (
    scripts as scripts_service,
)
from task_center.services import (
    tasks as tasks_service,
)
from task_center.storage.db import Database, DatabaseError
from task_center.timeutil import local_time

_PLUGIN_CLI_CACHE: dict[str, Any] = {"key": None, "commands": {}}


def _plugin_cli_cache_key(config: Any) -> tuple[Any, ...]:
    state = config.data_dir / "plugins-state.json"
    config_path = config.config_path
    return (
        str(config.project_root),
        str(config_path) if config_path is not None else "",
        state.stat().st_mtime_ns if state.exists() else 0,
        config_path.stat().st_mtime_ns if config_path is not None and config_path.exists() else 0,
    )


def _plugin_cli_commands() -> dict[str, Any]:
    """Lazily load enabled plugins and build their CLI commands (isolated)."""

    from typer.main import get_command_from_info
    from typer.models import CommandInfo

    try:
        config = load_config()
    except Exception:
        return {}
    key = _plugin_cli_cache_key(config)
    if _PLUGIN_CLI_CACHE["key"] == key:
        return dict(_PLUGIN_CLI_CACHE["commands"])
    commands: dict[str, Any] = {}
    try:
        runtime = PluginRuntime(config, register_globals=False)
        runtime.load_all()
    except Exception:  # plugin failures must never break the CLI
        logger.warning("加载插件 CLI 命令失败（已隔离）", exc_info=True)
        runtime = None
    if runtime is not None:
        from typer.main import get_group

        for name, entry in runtime.cli_commands().items():
            callback = entry.get("callback")
            if not callable(callback):
                continue
            try:
                if isinstance(callback, typer.Typer):
                    group = get_group(callback)
                    group.name = name
                    commands[name] = group
                    continue
                commands[name] = get_command_from_info(
                    CommandInfo(name=name, callback=callback, help=entry.get("help") or None),
                    pretty_exceptions_short=True,
                    rich_markup_mode=None,
                )
            except Exception:
                logger.warning("插件 CLI 命令 %s 构建失败（已隔离）", name, exc_info=True)
    _PLUGIN_CLI_CACHE["key"] = key
    _PLUGIN_CLI_CACHE["commands"] = commands
    return dict(commands)


def _invalidate_plugin_cli_cache() -> None:
    _PLUGIN_CLI_CACHE["key"] = None
    _PLUGIN_CLI_CACHE["commands"] = {}


def _plugin_aware_group() -> Any:
    from typer.core import TyperGroup

    class PluginAwareGroup(TyperGroup):
        def get_command(self, ctx: Any, cmd_name: str) -> Any:
            command = super().get_command(ctx, cmd_name)
            if command is not None:
                return command
            return _plugin_cli_commands().get(cmd_name)

        def list_commands(self, ctx: Any) -> list[str]:
            names = list(super().list_commands(ctx))
            for name in _plugin_cli_commands():
                if name not in names:
                    names.append(name)
            return sorted(names)

    return PluginAwareGroup


app = typer.Typer(
    name="task-center",
    help="Local-first script and task center.",
    no_args_is_help=True,
    add_completion=False,
    cls=_plugin_aware_group(),
)
logger = logging.getLogger(__name__)
health_app = typer.Typer(help="Garmin 健康数据与周总结。", no_args_is_help=True)
app.add_typer(health_app, name="health")
plugin_app = typer.Typer(help="查看/启停内核插件（最小骨架，不宣称沙箱）。", no_args_is_help=True)
app.add_typer(plugin_app, name="plugin")
user_app = typer.Typer(help="管理本地账号（人类/AI）。", no_args_is_help=True)
app.add_typer(user_app, name="user")
token_app = typer.Typer(help="管理 API token（明文只显示一次）。", no_args_is_help=True)
app.add_typer(token_app, name="token")
agent_app = typer.Typer(help="管理 AI 空间（type=agent 账号）。", no_args_is_help=True)
app.add_typer(agent_app, name="agent")
request_app = typer.Typer(help="向 AI 空间发请求 / 查看请求与投递。", no_args_is_help=True)
app.add_typer(request_app, name="request")
ai_app = typer.Typer(
    help="AI Gateway：查看状态/profiles/审计（不发起真实调用）。", no_args_is_help=True
)
app.add_typer(ai_app, name="ai")


@ai_app.command("status")
def ai_status_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Show enabled state, profiles, provider/model and key availability."""

    from task_center import ai_gateway

    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, Any]:
        db = await Database.open(config) if config.database_path.exists() else None
        try:
            return await ai_gateway.ai_status(db, config=config)
        finally:
            if db is not None:
                await db.close()

    data = asyncio.run(run())
    if json_output:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return
    state_label = {
        "disabled": "已关闭（ai.enabled=false）",
        "unconfigured": "未配置模型（设置 [ai].model 或 [ai.profiles.*]）",
        "missing_key": "缺少 API key（设置环境变量）",
        "ready": "就绪",
    }.get(str(data.get("state")), str(data.get("state")))
    typer.echo(f"AI: {state_label}")
    typer.echo(f"默认 profile: {data.get('default_profile')}  预算: ${data.get('budget_usd')}")
    typer.echo(f"限流: 每分钟 {data.get('rate_limit_per_minute')} 次")
    for profile in data.get("profiles") or []:
        key_text = "key 可用" if profile.get("key_available") else "缺 key"
        model = profile.get("model") or "(未设置)"
        typer.echo(
            f"  - {profile.get('name')}: provider={profile.get('provider')} "
            f"model={model} {key_text} api_key_env={profile.get('api_key_env') or '-'}"
        )
    recent = data.get("recent_invocations") or []
    if recent:
        typer.echo("最近调用:")
        for item in recent:
            typer.echo(
                f"  - {item.get('created_at')} {item.get('prompt_id')} "
                f"{item.get('status')} cost=${float(item.get('cost_usd') or 0):.6f}"
            )
    if data.get("state") != "ready":
        typer.echo("提示: 参见 README 的 AI 配置章节（密钥只从环境变量读取）。")


@ai_app.command("invocations")
def ai_invocations_cmd(
    limit: Annotated[int, typer.Option("--limit", help="条数上限")] = 20,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Show recent AI invocation audit rows for the default admin space."""

    from task_center import ai_gateway
    from task_center.services import access

    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        if not config.database_path.exists():
            return []
        db = await Database.open(config)
        try:
            actor = await access.ensure_default_admin(db)
            return await ai_gateway.list_ai_invocations(db, actor=actor, limit=limit)
        finally:
            await db.close()

    rows = asyncio.run(run())
    if json_output:
        typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        typer.echo("暂无 AI 调用审计记录。")
        return
    for row in rows:
        typer.echo(
            f"{row['created_at']} {row['prompt_id']} v{row['prompt_version']} "
            f"{row['status']} provider={row['provider']} model={row['model']} "
            f"tokens={row['input_tokens']}/{row['output_tokens']} "
            f"cost=${row['cost_usd']:.6f} {row['latency_ms']}ms"
        )


@ai_app.command("purge")
def ai_purge_cmd(
    yes: Annotated[bool, typer.Option("--yes", help="确认删除")] = False,
) -> None:
    """Delete all AI invocation audit rows for the default admin space."""

    from task_center import ai_gateway
    from task_center.services import access

    if not yes:
        typer.echo("加 --yes 确认删除 AI 调用审计记录。")
        raise typer.Exit(2)
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> int:
        if not config.database_path.exists():
            return 0
        db = await Database.open(config)
        try:
            actor = await access.ensure_default_admin(db)
            return await ai_gateway.delete_ai_invocations(db, actor=actor)
        finally:
            await db.close()

    deleted = asyncio.run(run())
    typer.echo(f"已删除 {deleted} 条 AI 调用审计记录。")


@ai_app.command("prompts")
def ai_prompts_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """List prompts in the PromptRegistry (built-in + plugins)."""

    from task_center.prompt_registry import get_prompt_registry

    items = get_prompt_registry().list()
    if json_output:
        typer.echo(json.dumps(items, ensure_ascii=False, indent=2))
        return
    for item in items:
        typer.echo(
            f"{item['id']} v{item['version']} ({item.get('description') or '-'}) "
            f"vars={','.join(item.get('variables') or [])}"
        )


@ai_app.command("tools")
def ai_tools_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """List tools in the ToolRegistry with permissions."""

    from task_center.tool_registry import get_tool_registry

    tools = [tool.to_schema_dict() for tool in get_tool_registry().list()]
    if json_output:
        typer.echo(json.dumps(tools, ensure_ascii=False, indent=2))
        return
    for tool in tools:
        confirm = "需确认" if tool["requires_confirmation"] else "免确认"
        typer.echo(f"{tool['name']} [{tool['permission']}/{confirm}] {tool['description']}")


@user_app.command("create")
def user_create(
    name: Annotated[str, typer.Argument(help="用户名（唯一，<=128）")],
    password: Annotated[
        str | None,
        typer.Option("--password", help="人类账号密码（AI 账号不要设置）"),
    ] = None,
    admin: Annotated[bool, typer.Option("--admin", help="人类账号设为 admin")] = False,
    user_type: Annotated[
        str,
        typer.Option("--type", help="账号类型：human 或 agent"),
    ] = "human",
    created_by: Annotated[
        str | None,
        typer.Option("--created-by", help="创建者（AI 账号必填，必须是人类账号 id 或用户名）"),
    ] = None,
) -> None:
    """Create a local user; the first human user defaults to admin."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    effective_password = password
    if effective_password is None and user_type.strip().lower() == "human":
        effective_password = os.environ.get("TASK_CENTER_USER_PASSWORD") or None
        if effective_password is None and sys.stdin.isatty():
            first = getpass.getpass("密码: ")
            second = getpass.getpass("确认密码: ")
            if first != second:
                typer.echo("错误: 两次输入的密码不一致", err=True)
                raise typer.Exit(2)
            effective_password = first or None
    if effective_password is None and user_type.strip().lower() == "human":
        typer.echo(
            "错误: 人类账号需要 --password（或 TASK_CENTER_USER_PASSWORD / 交互输入）",
            err=True,
        )
        raise typer.Exit(2)

    async def run() -> dict[str, Any]:
        db = await Database.open(config)
        try:
            return await auth.create_user(
                db,
                name=name,
                user_type=user_type,
                password=effective_password,
                admin=admin,
                created_by=created_by,
            )
        finally:
            await db.close()

    try:
        created = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(
        f"已创建用户: id={created['id']} name={created['name']} "
        f"type={created['type']} role={created['role']}"
    )


@user_app.command("list")
def user_list() -> None:
    """List local users."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        db = await Database.open(config)
        try:
            return await auth.list_users(db)
        finally:
            await db.close()

    try:
        rows = asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if not rows:
        typer.echo(
            "还没有用户。可用 task-center user create <name> --password <pw> 创建首个 admin。"
        )
        return
    typer.echo(f"{'ID':<22} {'NAME':<24} {'TYPE':<6} {'ROLE':<8} {'STATUS':<8} CREATED_BY")
    for row in rows:
        typer.echo(
            f"{row['id']:<22} {row['name']:<24} {row['type']:<6} {row['role']:<8} "
            f"{row['status']:<8} {row['created_by'] or '-'}"
        )


@user_app.command("set-password")
def user_set_password(
    name: Annotated[str, typer.Argument(help="用户名")],
    password: Annotated[str | None, typer.Option("--password", help="新密码")] = None,
) -> None:
    """Set a human user's password and invalidate their sessions."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    if password is None:
        typer.echo("错误: 必须通过 --password 提供新密码", err=True)
        raise typer.Exit(2)

    async def run() -> dict[str, Any]:
        db = await Database.open(config)
        try:
            return await auth.set_password(db, name, password)
        finally:
            await db.close()

    try:
        updated = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"已更新密码: {updated['name']} ({updated['id']})")


@token_app.command("create")
def token_create(
    user: Annotated[str, typer.Argument(help="用户名或用户 id")],
    name: Annotated[str, typer.Option("--name", help="token 标签")],
    expires_at: Annotated[
        str | None,
        typer.Option("--expires-at", help="可选过期时间（ISO 8601）"),
    ] = None,
) -> None:
    """Create an API token; plaintext is printed only once."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> tuple[dict[str, Any], str]:
        db = await Database.open(config)
        try:
            return await auth.create_api_token(db, user=user, name=name, expires_at=expires_at)
        finally:
            await db.close()

    try:
        record, plaintext = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"已创建 token: id={record['id']} name={record['name']} user={record['user_id']}")
    typer.echo(f"token（仅显示一次，请立即保存）: {plaintext}")


@token_app.command("list")
def token_list(user: Annotated[str, typer.Argument(help="用户名或用户 id")]) -> None:
    """List API tokens for a user (never prints plaintext)."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        db = await Database.open(config)
        try:
            return await auth.list_api_tokens(db, user)
        finally:
            await db.close()

    try:
        rows = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if not rows:
        typer.echo("该用户还没有 API token。")
        return
    typer.echo(
        f"{'ID':<22} {'NAME':<24} {'ACTIVE':<7} {'CREATED_AT':<19} {'LAST_USED_AT':<19} REVOKED_AT"
    )
    for row in rows:
        typer.echo(
            f"{row['id']:<22} {row['name']:<24} {row['active']!s:<7} "
            f"{row['created_at'][:19]:<19} {(row['last_used_at'] or '-')[:19]:<19} "
            f"{row['revoked_at'] or '-'}"
        )


@token_app.command("revoke")
def token_revoke(token_id: Annotated[str, typer.Argument(help="token id")]) -> None:
    """Revoke an API token."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, Any]:
        db = await Database.open(config)
        try:
            return await auth.revoke_api_token(db, token_id)
        finally:
            await db.close()

    try:
        record = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"已撤销 token: id={record['id']} revoked_at={record['revoked_at']}")


@agent_app.command("create")
def agent_create(
    name: Annotated[str, typer.Argument(help="AI 账号名（唯一）")],
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="创建者人类用户名或 id（默认当前 admin）"),
    ] = None,
) -> None:
    """Create an AI agent space owned by a human creator."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, Any]:
        db = await Database.open(config)
        try:
            human = (
                await auth.get_user_by_name(db, owner)
                if owner
                else await access.ensure_default_admin(db)
            )
            if human is None:
                typer.echo(f"错误: 创建者不存在: {owner}", err=True)
                raise typer.Exit(1)
            actor = human if isinstance(human, auth.AuthUser) else auth.auth_user(human)
            return await requests_service.create_agent(db, actor=actor, name=name)
        finally:
            await db.close()

    try:
        agent = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(
        f"已创建 AI 空间: id={agent['id']} name={agent['name']} created_by={agent['created_by']}"
    )
    typer.echo(f"下一步生成 token: task-center token create {agent['name']} --name default")


@agent_app.command("list")
def agent_list(
    owner: Annotated[str | None, typer.Option("--owner", help="只列出该人类创建的 AI 空间")] = None,
) -> None:
    """List AI agent spaces."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        db = await Database.open(config)
        try:
            human = (
                await auth.get_user_by_name(db, owner)
                if owner
                else await access.ensure_default_admin(db)
            )
            if human is None:
                return []
            actor = human if isinstance(human, auth.AuthUser) else auth.auth_user(human)
            return await requests_service.list_agents(db, actor=actor)
        finally:
            await db.close()

    try:
        rows = asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if not rows:
        typer.echo("还没有 AI 空间。可用 task-center agent create <name> --owner <human> 创建。")
        return
    typer.echo(f"{'ID':<22} {'NAME':<24} {'CREATED_BY':<22} STATUS")
    for row in rows:
        typer.echo(
            f"{row['id']:<22} {row['name']:<24} {row['created_by'] or '-':<22} {row['status']}"
        )


@request_app.command("list")
def request_list(
    owner: Annotated[
        str | None, typer.Option("--owner", help="人类用户名（默认当前 admin）")
    ] = None,
) -> None:
    """List requests sent by a human."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        db = await Database.open(config)
        try:
            human = (
                await auth.get_user_by_name(db, owner)
                if owner
                else await access.ensure_default_admin(db)
            )
            if human is None:
                return []
            actor = human if isinstance(human, auth.AuthUser) else auth.auth_user(human)
            return await requests_service.list_requests(db, actor=actor, box="sent")
        finally:
            await db.close()

    try:
        rows = asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if not rows:
        typer.echo("还没有请求。")
        return
    typer.echo(f"{'ID':<28} {'TO':<24} {'STATUS':<9} {'CREATED_AT':<19} INSTRUCTION")
    for row in rows:
        typer.echo(
            f"{row['id']:<28} {row['to_name'] or row['to_user_id']:<24} "
            f"{row['status']:<9} {row['created_at'][:19]:<19} {row['instruction'][:40]}"
        )


@request_app.command("send")
def request_send(
    target: Annotated[str, typer.Argument(help="AI 账号名或 id")],
    instruction: Annotated[str, typer.Option("--instruction", help="请求说明")],
    owner: Annotated[str | None, typer.Option("--owner", help="发起人（默认当前 admin）")] = None,
) -> None:
    """Send a request from a human to their own AI agent space."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, Any]:
        db = await Database.open(config)
        try:
            human = (
                await auth.get_user_by_name(db, owner)
                if owner
                else await access.ensure_default_admin(db)
            )
            if human is None:
                typer.echo(f"错误: 发起人不存在: {owner}", err=True)
                raise typer.Exit(1)
            actor = human if isinstance(human, auth.AuthUser) else auth.auth_user(human)
            agent = await auth.get_user_by_name(db, target)
            agent_id = agent.id if agent is not None else target
            return await requests_service.create_request(
                db,
                config,
                actor=actor,
                target_agent_id=agent_id,
                instruction=instruction,
            )
        finally:
            await db.close()

    try:
        item = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(
        f"已发送请求: id={item['id']} to={item['to_name'] or item['to_user_id']} "
        f"status={item['status']}"
    )


@request_app.command("deliveries")
def request_deliveries(
    owner: Annotated[
        str | None, typer.Option("--owner", help="人类用户名（默认当前 admin）")
    ] = None,
) -> None:
    """List delivery records received by a human's spaces."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> list[dict[str, Any]]:
        db = await Database.open(config)
        try:
            human = (
                await auth.get_user_by_name(db, owner)
                if owner
                else await access.ensure_default_admin(db)
            )
            if human is None:
                return []
            actor = human if isinstance(human, auth.AuthUser) else auth.auth_user(human)
            return await delivery.list_deliveries(db, actor, box="received")
        finally:
            await db.close()

    try:
        rows = asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if not rows:
        typer.echo("还没有收到的投递。")
        return
    typer.echo(f"{'ID':<28} {'KIND':<15} {'SOURCE':<22} {'CREATED_AT':<19} COPY")
    for row in rows:
        copy_id = row.get("copy", {}).get("id", "-")
        typer.echo(
            f"{row['id']:<28} {row['kind']:<15} {row['source_owner']:<22} "
            f"{row['created_at'][:19]:<19} {copy_id}"
        )


@app.callback()
def main() -> None:
    """Task Center command group."""


@app.command()
def version() -> None:
    """Print the Task Center version."""
    typer.echo(f"task-center {__version__}")


@health_app.command("append")
def health_append(
    week: Annotated[str, typer.Argument(help="ISO 周，例如 2026-W49")],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="只打印会追加或替换的内容，不写库"),
    ] = False,
    update: Annotated[
        bool,
        typer.Option("--update", help="已存在小节时用最新内容整节替换"),
    ] = False,
) -> None:
    """Append or update a Garmin health section in an existing weekly summary."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, object]:
        db = await Database.open(config)
        try:
            return await planner_summaries.append_health_section(
                db, config, week, dry_run=dry_run, update=update
            )
        finally:
            await db.close()

    try:
        result = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc

    status = str(result["status"])
    if status == "exists":
        typer.echo(f"{result['week']}: 已存在本周健康（Garmin）小节，跳过（可用 --update 替换）")
    elif status == "dry_run":
        prefix = "将替换为：" if result.get("replaced") else "将追加："
        typer.echo(prefix)
        typer.echo(str(result["section"]).rstrip())
    else:
        summary = result["summary"]
        title = summary.get("title") if isinstance(summary, dict) else ""
        action = "已更新" if status == "updated" else "已追加到"
        typer.echo(f"{result['week']}: {action}《{title}》")


@health_app.command("clean-markers")
def health_clean_markers(
    week: Annotated[str, typer.Argument(help="ISO 周，例如 2026-W50")],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="只打印会删除的标记行数，不写库"),
    ] = False,
) -> None:
    """Remove standalone Garmin run marker lines from an existing weekly summary."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, object]:
        db = await Database.open(config)
        try:
            return await planner_summaries.clean_run_markers(db, week, dry_run=dry_run)
        finally:
            await db.close()

    try:
        result = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc

    status = str(result["status"])
    removed = result["removed"]
    assert isinstance(removed, int)
    if status == "dry_run":
        typer.echo(f"{result['week']}: 将删除 {removed} 行 Garmin 机器块标记")
    elif status == "noop":
        typer.echo(f"{result['week']}: 没有 Garmin 机器块标记，未修改")
    else:
        typer.echo(f"{result['week']}: 已删除 {removed} 行 Garmin 机器块标记")


@health_app.command("runs")
def health_runs_cmd(
    date_from: Annotated[
        str | None,
        typer.Option("--from", metavar="YYYY-MM-DD", help="起始日期（含），默认今天往前 6 天"),
    ] = None,
    date_to: Annotated[
        str | None,
        typer.Option("--to", metavar="YYYY-MM-DD", help="结束日期（含），默认今天"),
    ] = None,
    out: Annotated[
        str | None,
        typer.Option("--out", metavar="DIR", help="输出目录，默认取配置 health.data_dir"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="只打印会写入的卡片内容，不写周计划数据库"),
    ] = False,
    no_cards: Annotated[
        bool,
        typer.Option("--no-cards", help="不查找、更新或新建周计划卡片"),
    ] = False,
    cn: Annotated[bool, typer.Option("--cn", help="使用 Garmin 中国区域名")] = False,
    fixture: Annotated[
        str | None,
        typer.Option("--fixture", metavar="DIR", help="使用本地活动/FIT 样例；不读取 token"),
    ] = None,
) -> None:
    """Fetch Garmin runs, parse FIT dynamics and write weekly planner cards."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    today = date.today()
    try:
        start = date.fromisoformat(date_from) if date_from else today - timedelta(days=6)
        end = date.fromisoformat(date_to) if date_to else today
    except ValueError as exc:
        typer.echo("错误: 日期格式必须为 YYYY-MM-DD", err=True)
        raise typer.Exit(2) from exc
    if start > end:
        typer.echo("错误: --from 不能晚于 --to", err=True)
        raise typer.Exit(2)

    source: health_runs.RunSource
    if fixture:
        root = Path(fixture).expanduser()
        if not root.is_dir():
            typer.echo(f"错误: fixture 目录不存在：{root}", err=True)
            raise typer.Exit(2)
        source = health_runs.FixtureRunSource(root)
    else:
        try:
            source = health_runs.GarminRunClient.from_token(cn=cn)
        except health_runs.GarminRunsError as exc:
            typer.echo(f"错误: {exc}", err=True)
            raise typer.Exit(2) from exc

    output = Path(out).expanduser() if out else config.health.data_dir
    try:
        index = health_runs.run_fetch(source, start, end, output)
    except (health_runs.GarminRunsError, OSError, ValueError) as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    errors = index.get("errors") or []
    typer.echo(
        f"Garmin 跑步：{start.isoformat()} ~ {end.isoformat()}，"
        f"活动 {index['activity_count']}，跑步 {index['run_count']}，失败 {len(errors)}"
    )
    typer.echo(f"输出目录：{output.resolve()}")

    for item in index.get("runs") or []:
        summary = item.get("summary") if isinstance(item.get("summary"), dict) else {}
        dynamics = item.get("dynamics") if isinstance(item.get("dynamics"), dict) else {}
        start_text = str(item.get("start_time") or "")
        clock = start_text.split("T", 1)[1][:5] if "T" in start_text else "--:--"
        parts = [str(item.get("date") or "?"), clock]
        distance = summary.get("distance_km")
        if isinstance(distance, int | float):
            parts.append(f"{float(distance):.2f} km")
        duration = summary.get("duration_text")
        if isinstance(duration, str):
            parts.append(duration)
        pace = summary.get("avg_pace")
        if isinstance(pace, str):
            parts.append(f"配速 {pace}")
        heart = summary.get("avg_heart_rate")
        maximum = summary.get("max_heart_rate")
        if isinstance(heart, int | float):
            heart_text = f"心率 {round(float(heart))}"
            if isinstance(maximum, int | float):
                heart_text += f"/{round(float(maximum))}"
            parts.append(heart_text)
        cadence = summary.get("avg_cadence_spm")
        if isinstance(cadence, int | float):
            parts.append(f"步频 {round(float(cadence))}")
        typer.echo(" · ".join(parts))

        dynamic_parts: list[str] = []
        left = dynamics.get("gct_balance_left_percent")
        right = dynamics.get("gct_balance_right_percent")
        total = dynamics.get("gct_balance_percent")
        if isinstance(left, int | float) and isinstance(right, int | float):
            dynamic_parts.append(
                f"触地平衡 {float(total):.1f}%（左 {float(left):.1f} / 右 {float(right):.1f}）"
                if isinstance(total, int | float)
                else f"触地平衡（左 {float(left):.1f} / 右 {float(right):.1f}）"
            )
        gct = dynamics.get("gct_time_ms")
        if isinstance(gct, int | float):
            dynamic_parts.append(f"触地时间 {round(float(gct))}ms")
        vertical = dynamics.get("vertical_oscillation_mm")
        if isinstance(vertical, int | float):
            dynamic_parts.append(f"垂直振幅 {float(vertical):.1f}mm")
        ratio = dynamics.get("vertical_ratio_percent")
        if isinstance(ratio, int | float):
            dynamic_parts.append(f"垂直比率 {float(ratio):.2f}%")
        step = dynamics.get("step_length_mm")
        if isinstance(step, int | float):
            dynamic_parts.append(f"步幅 {round(float(step))}mm")
        typer.echo(" · ".join(dynamic_parts) if dynamic_parts else "跑步动态未记录")
        if item.get("missing"):
            typer.echo(f"  缺失: {', '.join(str(value) for value in item['missing'])}")

    for error in errors:
        typer.echo(
            f"警告: 活动 {error.get('activity_id') or '?'} 失败：{error.get('error')}", err=True
        )

    if no_cards:
        typer.echo("卡片: 已跳过（--no-cards）")
    else:
        runs = index.get("runs") or []

        async def run_cards() -> list[dict[str, object]]:
            entries: list[Any] = []
            if not (dry_run and not config.database_path.exists()):
                db = await Database.open(config)
                try:
                    days = [
                        date.fromisoformat(str(item["date"]))
                        for item in runs
                        if isinstance(item, dict) and item.get("date")
                    ]
                    entries = list(await health_runs.load_card_entries(db, days))
                    plans = health_runs.plan_card_updates(runs, entries)
                    if dry_run:
                        return plans
                    return await health_runs.apply_card_updates(db, plans)
                finally:
                    await db.close()
            return health_runs.plan_card_updates(runs, entries)

        try:
            plans = asyncio.run(run_cards())
        except (AppError, DatabaseError, OSError) as exc:
            typer.echo(f"错误: 卡片写入失败：{exc}", err=True)
            raise typer.Exit(1) from exc

        labels = {"create": "新建", "update": "更新", "unchanged": "无需更新"}
        for plan in plans:
            action = str(plan.get("action"))
            label = labels.get(action, action)
            entry_id = f" {plan['entry_id']}" if plan.get("entry_id") else ""
            prefix = "[dry-run] " if dry_run else ""
            typer.echo(f"{prefix}{plan.get('date')} {label}卡片{entry_id}")
            if dry_run:
                typer.echo(str(plan.get("content") or ""))
                typer.echo("")


@health_app.command("register-fetch-task")
def health_register_fetch_task(
    user: Annotated[
        str | None,
        typer.Option("--user", help="归属账号（默认使用默认 admin 空间）"),
    ] = None,
) -> None:
    """Register the Sunday 22:00 Garmin previous-week fetch task."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    if config.timezone != "Asia/Shanghai":
        typer.echo(
            f"错误: 该定时任务要求 Task Center 时区为 Asia/Shanghai，当前是 {config.timezone}。",
            err=True,
        )
        raise typer.Exit(2)

    script_name = "Garmin 上周健康取数"
    task_name = "Garmin 上周健康取数"

    async def run() -> dict[str, object]:
        db = await Database.open(config)
        try:
            # Local CLI keeps working without a login: default to the default
            # admin space, or an explicit --user space.
            if user:
                resolved = await auth._resolve_user_ref(db, user)
                if resolved is None:
                    raise AppError(f"用户不存在: {user}", code="user_not_found")
                actor = auth.auth_user(resolved)
            else:
                actor = await access.ensure_default_admin(db)
            script = next(
                (
                    item
                    for item in await scripts_service.list_scripts(
                        db, include_archived=True, actor=actor
                    )
                    if item["name"] == script_name
                ),
                None,
            )
            if script is not None and script.get("archived_at"):
                raise AppError("同名脚本已归档，请先恢复或改名", code="script_archived")
            if script is None:
                created_script = await scripts_service.create_script(
                    db,
                    name=script_name,
                    description="每周日 22:00 抓取上一个完整 ISO 周的 Garmin 健康数据。",
                    executable=sys.executable,
                    argv_template=[
                        {"kind": "literal", "value": "-m"},
                        {"kind": "literal", "value": "scripts.health.fetch_prev_week"},
                        {"kind": "literal", "value": "--out"},
                        {"kind": "literal", "value": str(config.health.data_dir)},
                    ],
                    params=[],
                    cwd=str(config.project_root),
                    timeout_seconds=3600,
                    source_command=(
                        f"{sys.executable} -m scripts.health.fetch_prev_week "
                        f"--out {config.health.data_dir}"
                    ),
                    warnings=[],
                    project_root=config.project_root,
                    actor=actor,
                )
                script_id = created_script.id
            else:
                script_id = str(script["id"])

            task = next(
                (
                    item
                    for item in await tasks_service.list_tasks(
                        db, include_archived=True, actor=actor
                    )
                    if item["name"] == task_name
                ),
                None,
            )
            if task is not None and task.get("archived_at"):
                raise AppError("同名任务已归档，请先恢复或改名", code="task_archived")
            if task is None:
                created_task = await tasks_service.create_task(
                    db,
                    config,
                    name=task_name,
                    description="每周日 22:00 抓取上一个完整 ISO 周的 Garmin 健康数据。",
                    script_id=script_id,
                    params={},
                    actor=actor,
                )
                task_id = str(created_task["id"])
            else:
                task_id = str(task["id"])

            schedule = await schedules.upsert_schedule(
                db,
                config,
                task_id,
                actor=actor,
                cron="0 22 * * 0",
                enabled=True,
                allow_dangerous=False,
                success_policy=schedules.SUCCESS_KEEP,
            )
            return {
                "script_id": script_id,
                "task_id": task_id,
                "schedule": schedule,
            }
        finally:
            await db.close()

    try:
        result = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc

    schedule = result["schedule"]
    assert isinstance(schedule, dict)
    typer.echo(f"脚本: {result['script_id']}")
    typer.echo(f"任务: {result['task_id']}")
    typer.echo(f"健康目录: {config.health.data_dir}")
    typer.echo(
        f"定时: 0 22 * * 0（{config.timezone}），"
        f"下次运行: {local_time(schedule.get('next_run_at'), config.timezone)}"
    )
    typer.echo(
        f"执行记录: /tasks/{result['task_id']} 或 GET /api/v1/runs?task_id={result['task_id']}"
    )


@app.command()
def init(
    directory: str = typer.Argument(".", help="项目目录；默认当前目录"),
    force: bool = typer.Option(False, "--force", help="覆盖已有 task-center.toml"),
) -> None:
    """Create task-center.toml and the data directory."""
    try:
        path = init_project(directory, force=force)
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"已初始化配置: {path}")
    typer.echo("下一步: task-center user create <name> --password <密码>  （创建首个 admin 账号）")
    typer.echo("然后: task-center serve --open")


@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", help="覆盖监听地址"),
    port: int | None = typer.Option(None, "--port", help="覆盖监听端口"),
    open_browser: bool | None = typer.Option(None, "--open/--no-open", help="启动后是否打开浏览器"),
    full: bool = typer.Option(
        False,
        "--full",
        help="兼容旧参数；安全模式已退役，所有页面登录后均可用",
    ),
    verbose: bool = typer.Option(False, "-v", "--verbose", help="DEBUG 日志"),
) -> None:
    """Start the local Web UI and executor (login required)."""
    try:
        config = load_config(
            overrides={
                "host": host,
                "port": port,
                "open_browser": open_browser,
            }
        )
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    logging.basicConfig(
        level=logging.DEBUG if verbose else getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if config.host not in {"127.0.0.1", "localhost", "::1"}:
        typer.echo(
            "警告: 当前监听非回环地址。请确保已创建账号并登录；HTTPS 部署请设置 "
            "TASK_CENTER_COOKIE_SECURE=1 并使用反向代理。",
            err=True,
        )
    if full:
        typer.echo("提示: --full 已弃用；安全模式退役，所有页面登录后均可访问。", err=True)
    app_instance = create_app(config)
    url = f"http://{config.host}:{config.port}"
    typer.echo(f"Task Center v{__version__} 启动: {url}")
    typer.echo(f"数据目录: {config.data_dir}")
    typer.echo("界面模式: 需登录（首次请用 task-center user create 创建账号）")
    if config.open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        uvicorn.run(
            app_instance,
            host=config.host,
            port=config.port,
            log_level="debug" if verbose else "info",
        )
    except OSError as exc:
        typer.echo(f"启动失败: {exc}", err=True)
        raise typer.Exit(3) from exc


def _plugin_runtime_or_exit() -> tuple[PluginRuntime, Any]:
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    runtime = PluginRuntime(config, register_globals=False)
    runtime.load_all()
    return runtime, config


def _plugin_rows(runtime: PluginRuntime) -> list[dict[str, Any]]:
    return [record.to_dict() for record in runtime.list()]


@plugin_app.command("list")
def plugin_list(
    json_output: Annotated[bool, typer.Option("--json", help="以 JSON 输出")] = False,
) -> None:
    """List discovered plugins with version, api_version, status, source and error."""
    runtime, _config = _plugin_runtime_or_exit()
    rows = _plugin_rows(runtime)
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "plugins": rows,
                    "errors": runtime.errors(),
                    "loaded": runtime.loaded_ids(),
                    "contributions": runtime.contributions(),
                },
                ensure_ascii=False,
            )
        )
        return
    if not rows:
        typer.echo("未发现插件（plugins/ 目录或 task_center.plugins entry points 为空）")
        return
    header = f"{'ID':<24} {'VERSION':<10} {'API':<5} {'STATUS':<9} {'SOURCE':<12} ERROR"
    typer.echo(header)
    for row in rows:
        typer.echo(
            f"{row['id']:<24} {row['version']:<10} {row['api_version']:<5} "
            f"{row['status']:<9} {row['source']:<12} {row['error'] or ''}".rstrip()
        )


def _print_plugin_info(record: PluginRecord) -> None:
    manifest = record.manifest
    typer.echo(f"id: {record.id}")
    if manifest is not None:
        typer.echo(f"name: {manifest.name}")
        typer.echo(f"version: {manifest.version}")
        typer.echo(f"api_version: {manifest.api_version}")
        if manifest.description:
            typer.echo(f"description: {manifest.description}")
        if manifest.requires:
            typer.echo(f"requires: {', '.join(manifest.requires)}")
        capabilities = manifest.capabilities
        if capabilities:
            typer.echo(f"capabilities: {json.dumps(capabilities, ensure_ascii=False)}")
        contributions = manifest.contributions
        if contributions:
            typer.echo(f"contributions: {json.dumps(contributions, ensure_ascii=False)}")
    typer.echo(f"status: {record.status}")
    typer.echo(f"loaded: {'yes' if record.loaded else 'no'}")
    typer.echo(f"source: {record.source}")
    if record.path:
        typer.echo(f"path: {record.path}")
    if record.error:
        typer.echo(f"error: {record.error}")


@plugin_app.command("info")
def plugin_info(
    plugin_id: Annotated[str, typer.Argument(help="插件 id，例如 example")],
    json_output: Annotated[bool, typer.Option("--json", help="以 JSON 输出")] = False,
) -> None:
    """Show details for one discovered plugin."""
    runtime, _config = _plugin_runtime_or_exit()
    record = runtime.get(plugin_id)
    if record is None:
        typer.echo(f"错误: 未找到插件 {plugin_id}", err=True)
        raise typer.Exit(1)
    if json_output:
        data = record.to_dict()
        data["loaded"] = runtime.is_loaded(plugin_id)
        data["contributions_runtime"] = runtime.contributions()
        data["errors"] = runtime.errors()
        typer.echo(json.dumps(data, ensure_ascii=False))
        return
    _print_plugin_info(record)
    if runtime.is_loaded(plugin_id):
        cli_names = ", ".join(runtime.contributions().get("cli_commands", [])) or "no cli"
        typer.echo(f"runtime: loaded ({cli_names})")


@plugin_app.command("enable")
def plugin_enable(
    plugin_id: Annotated[str, typer.Argument(help="插件 id")],
) -> None:
    """Persistently enable a plugin (state in <data_dir>/plugins-state.json)."""
    runtime, config = _plugin_runtime_or_exit()
    record = runtime.get(plugin_id)
    if record is None:
        typer.echo(f"错误: 未找到插件 {plugin_id}", err=True)
        raise typer.Exit(1)
    if record.status == "error" and not record.loaded:
        # A plugin with a broken manifest/dependency/import cannot be enabled.
        typer.echo(f"错误: 插件 {plugin_id} 状态为 error: {record.error}", err=True)
        raise typer.Exit(1)
    path = set_plugin_enabled(config, plugin_id, True)
    _invalidate_plugin_cli_cache()
    typer.echo(f"{plugin_id}: enabled")
    typer.echo(f"提示: 已持久化到 {path}；重新启动服务/CLI 后生效")
    runtime2 = PluginRuntime(load_config(), register_globals=False)
    runtime2.load_all()
    updated = runtime2.get(plugin_id)
    if updated is not None:
        typer.echo(f"当前加载状态: {'loaded' if runtime2.is_loaded(plugin_id) else updated.status}")


@plugin_app.command("disable")
def plugin_disable(
    plugin_id: Annotated[str, typer.Argument(help="插件 id")],
) -> None:
    """Persistently disable a plugin (state in <data_dir>/plugins-state.json)."""
    runtime, config = _plugin_runtime_or_exit()
    record = runtime.get(plugin_id)
    if record is None:
        typer.echo(f"错误: 未找到插件 {plugin_id}", err=True)
        raise typer.Exit(1)
    if record.status == "error" and not record.loaded:
        typer.echo(f"错误: 插件 {plugin_id} 状态为 error: {record.error}", err=True)
        raise typer.Exit(1)
    path = set_plugin_enabled(config, plugin_id, False)
    _invalidate_plugin_cli_cache()
    typer.echo(f"{plugin_id}: disabled")
    typer.echo(f"提示: 已持久化到 {path}；重新启动服务/CLI 后生效")


@app.command()
def doctor() -> None:
    """Check configuration, directories, database, roots, and port."""
    failures = 0
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"[FAIL] 配置: {exc}", err=True)
        raise typer.Exit(2) from exc

    def check(ok: bool, label: str, detail: str = "") -> None:
        nonlocal failures
        if not ok:
            failures += 1
        typer.echo(f"[{'OK' if ok else 'FAIL'}] {label}{(': ' + detail) if detail else ''}")

    check(True, "配置文件", str(config.config_path) if config.config_path else "使用默认配置")
    check(True, "界面模式", "需要登录（安全模式已退役）")
    check(config.data_dir.exists(), "数据目录", str(config.data_dir))
    check(config.logs_dir.exists(), "日志目录", str(config.logs_dir))
    for root in config.allowed_roots:
        check(root.is_dir(), "允许根目录", str(root))

    async def check_db() -> None:
        db = await Database.open(config)
        try:
            check(await db.ping(), "数据库", str(config.database_path))
        finally:
            await db.close()

    try:
        asyncio.run(check_db())
    except (DatabaseError, OSError) as exc:
        check(False, "数据库", str(exc))

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((config.host, config.port))
            check(True, "监听端口", f"{config.host}:{config.port}")
        except OSError as exc:
            check(False, "监听端口", f"{config.host}:{config.port} ({exc})")

    try:
        runtime = PluginRuntime(config, register_globals=False)
        runtime.load_all()
    except Exception as exc:  # plugin discovery must never crash doctor
        check(False, "插件", f"插件发现失败: {exc}")
    else:
        records = runtime.list()
        errors = runtime.errors()
        if not records and not errors:
            check(True, "插件", "未发现插件")
        else:
            failed = [record for record in records if record.status == "error"]
            disabled = [record for record in records if record.status == "disabled"]
            loaded_count = sum(1 for record in records if record.loaded)
            check(
                not errors,
                "插件",
                f"{len(records)} 个（已加载 {loaded_count}，"
                f"启用 {sum(1 for r in records if r.status == 'enabled')}，"
                f"禁用 {len(disabled)}，错误 {len(failed)}）",
            )
            for record in records:
                if record.loaded:
                    version = record.manifest.version if record.manifest else ""
                    typer.echo(f"[OK] 插件 {record.id} v{version}: 已加载")
            for plugin_id, message in sorted(errors.items()):
                typer.echo(f"[WARN] 插件 {plugin_id}: {message}（已隔离，不影响服务启动）")
            for record in disabled:
                typer.echo(
                    f"[WARN] 插件 {record.id}: 已禁用"
                    f"（可用 task-center plugin enable {record.id} 启用）"
                )

    ai = config.ai
    if not ai.enabled:
        typer.echo("[OK] AI: 已关闭（ai.enabled=false 应急开关生效）")
    else:
        default_profile = ai.get_profile()
        if default_profile is None:
            check(False, "AI", f"未知默认 profile: {ai.default_profile}")
        elif default_profile.provider == "mock":
            check(True, "AI", "provider=mock（本地测试提供者，不访问网络）")
        elif not default_profile.model:
            typer.echo("[WARN] AI: 未配置模型（ai.model 或 [ai.profiles.<name>].model）")
        elif not default_profile.key_available():
            typer.echo(f"[WARN] AI: 缺少 API key（设置环境变量 {default_profile.api_key_env}）")
        else:
            typer.echo(
                f"[OK] AI: provider={default_profile.provider} model={default_profile.model} "
                f"profile={default_profile.name}"
            )

    if failures:
        raise typer.Exit(1)
    typer.echo("检查通过。")
