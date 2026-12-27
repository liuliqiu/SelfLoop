"""Typer CLI for SelfLoop (task-center compatible)."""

from __future__ import annotations

import asyncio
import getpass
import json
import logging
import socket
import sys
import threading
import webbrowser
from typing import Annotated, Any

import typer
import uvicorn

from task_center import __version__
from task_center.api.app import create_app
from task_center.config import (
    ConfigError,
    canonical_plugin_id,
    get_env,
    init_project,
    load_config,
)
from task_center.errors import AppError
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import PluginRecord, format_relationship_graph, set_plugin_enabled
from task_center.services import (
    access,
    auth,
    delivery,
)
from task_center.services import (
    requests as requests_service,
)
from task_center.storage.db import Database, DatabaseError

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
    name="self-loop",
    help="SelfLoop: local-first periodic review, automation and AI workspace (alias: task-center).",
    no_args_is_help=True,
    add_completion=False,
    cls=_plugin_aware_group(),
)
logger = logging.getLogger(__name__)
plugin_app = typer.Typer(help="查看/启停内核插件（最小骨架，不宣称沙箱）。", no_args_is_help=True)
app.add_typer(plugin_app, name="plugin")
user_app = typer.Typer(help="管理本地账号（人类/AI）。", no_args_is_help=True)
app.add_typer(user_app, name="user")
token_app = typer.Typer(help="管理 API token（明文只显示一次）。", no_args_is_help=True)
app.add_typer(token_app, name="token")
agent_app = typer.Typer(help="管理智能体（AI 账号，type=agent）。", no_args_is_help=True)
app.add_typer(agent_app, name="agent")
request_app = typer.Typer(help="向智能体发请求 / 查看请求与投递。", no_args_is_help=True)
app.add_typer(request_app, name="request")
ai_app = typer.Typer(
    help="AI Gateway：查看状态/profiles/审计（不发起真实调用）。", no_args_is_help=True
)
app.add_typer(ai_app, name="ai")
backup_app = typer.Typer(
    help="备份与恢复：创建/列表/校验/恢复快照与每日定时备份。", no_args_is_help=True
)
app.add_typer(backup_app, name="backup")


def _backup_config() -> Any:
    from task_center.config import ConfigError

    try:
        return load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc


@backup_app.command("create")
def backup_create_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Create a consistent snapshot and prune old snapshots by [backup].keep."""

    from task_center.services import backup as backup_service

    config = _backup_config()
    try:
        result = backup_service.create_backup_sync(config)
    except AppError as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"ok": False, "error": exc.message, "code": exc.code},
                    ensure_ascii=False,
                )
            )
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    if json_output:
        payload = {key: value for key, value in result.items() if key != "manifest"}
        payload["manifest"] = result["manifest"]
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    typer.echo(f"已创建备份快照: {result['snapshot_id']}")
    typer.echo(f"路径: {result['path']}")
    typer.echo(
        f"大小: {result['size_bytes']} bytes  耗时: {result['duration_ms']} ms  "
        f"app={result['app_version']} schema={result['schema_version'] or '-'}"
    )
    typer.echo(f"数据库完整性: {result['manifest'].get('db_integrity')}  文件数: {result['files']}")
    removed = result.get("pruned") or []
    if removed:
        typer.echo(f"清理旧快照: {', '.join(str(item) for item in removed)}")
    else:
        typer.echo("清理旧快照: 无")
    for warning in result.get("warnings") or []:
        typer.echo(f"提示: {warning}")


@backup_app.command("list")
def backup_list_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """List valid backup snapshots."""

    from task_center.services import backup as backup_service

    config = _backup_config()
    snapshots = backup_service.list_snapshots_sync(config)
    if json_output:
        typer.echo(
            json.dumps(
                {"snapshots": snapshots, "backup_dir": str(config.backup_dir)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if not snapshots:
        typer.echo(f"还没有备份快照（目录: {config.backup_dir}）。")
        return
    for item in snapshots:
        typer.echo(
            f"{item['id']}  {item.get('created_at') or '-'}  "
            f"size={item.get('size_bytes')}  app={item.get('app_version') or '-'}  "
            f"schema={item.get('schema_version') or '-'}  path={item['path']}"
        )


@backup_app.command("verify")
def backup_verify_cmd(
    snapshot: Annotated[str, typer.Argument(help="快照 id 或路径")],
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Verify a snapshot's manifest, file hashes/sizes and DB integrity."""

    from task_center.services import backup as backup_service

    config = _backup_config()
    result = backup_service.verify_backup_sync(config, snapshot)
    if json_output:
        payload = {key: value for key, value in result.items() if key != "manifest"}
        manifest = result.get("manifest")
        if isinstance(manifest, dict):
            payload["manifest"] = {
                key: manifest.get(key)
                for key in (
                    "format_version",
                    "snapshot_id",
                    "kind",
                    "created_at",
                    "app_version",
                    "schema_version",
                    "db_integrity",
                )
            }
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    elif result["ok"]:
        typer.echo(f"校验通过: {result['snapshot_id']}")
    else:
        typer.echo(f"校验失败: {result['snapshot_id']}", err=True)
        for error in result.get("errors") or []:
            typer.echo(f"  - {error}", err=True)
    if not result["ok"]:
        if not json_output:
            typer.echo(f"原因: {result.get('reason')}", err=True)
        raise typer.Exit(1)


@backup_app.command("restore")
def backup_restore_cmd(
    snapshot: Annotated[str, typer.Argument(help="快照 id 或路径")],
    yes: Annotated[bool, typer.Option("--yes", help="确认覆盖当前数据")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="只打印将恢复内容，不修改文件")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Verify and restore a snapshot into the current project/data directory."""

    from task_center.services import backup as backup_service

    if not yes:
        message = "恢复会覆盖当前数据，请加 --yes 确认（可先用 --dry-run 预览）"
        if json_output:
            typer.echo(
                json.dumps(
                    {"ok": False, "error": message, "code": "confirmation_required"},
                    ensure_ascii=False,
                )
            )
        typer.echo(f"错误: {message}", err=True)
        raise typer.Exit(2)
    config = _backup_config()
    try:
        result = backup_service.restore_backup_sync(config, snapshot, yes=yes, dry_run=dry_run)
    except AppError as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "ok": False,
                        "error": exc.message,
                        "code": exc.code,
                        "details": exc.details,
                    },
                    ensure_ascii=False,
                )
            )
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if dry_run:
        typer.echo(f"[dry-run] 将恢复快照 {result['snapshot_id']}，不修改任何文件：")
        for item in result.get("files") or []:
            typer.echo(f"  - {item['kind']}: {item['path']} -> {item['target']}")
        return
    typer.echo(f"已恢复快照: {result['snapshot_id']}")
    typer.echo(f"恢复文件数: {result['count']}")
    pre = result.get("pre_restore")
    if isinstance(pre, dict):
        typer.echo(f"恢复前安全快照: {pre.get('snapshot_id')} ({pre.get('path')})")
    typer.echo("提示: 如服务正在运行，请重启以加载恢复后的配置/数据库。")


@backup_app.command("register-schedule")
def backup_register_schedule_cmd(
    cron: Annotated[
        str, typer.Option("--cron", help="cron 表达式（默认每天 04:15）")
    ] = "15 4 * * *",
    user: Annotated[
        str | None,
        typer.Option("--user", help="归属账号（默认使用默认 admin 空间）"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Idempotently register the daily ``backup create`` script/task/cron schedule."""

    from task_center.services import backup as backup_service

    config = _backup_config()
    try:
        result = asyncio.run(backup_service.register_schedule(config, cron=cron, user=user))
    except AppError as exc:
        if json_output:
            typer.echo(
                json.dumps(
                    {"ok": False, "error": exc.message, "code": exc.code},
                    ensure_ascii=False,
                )
            )
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(1) from exc
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    typer.echo(f"脚本: {result['script_id']}（{'新建' if result['script_created'] else '更新'}）")
    typer.echo(f"任务: {result['task_id']}（{'新建' if result['task_created'] else '更新'}）")
    schedule = result.get("schedule") or {}
    next_run = schedule.get("next_run_at") or "-"
    policy = schedule.get("success_policy")
    typer.echo(
        f"定时: {result['cron']}（{result['timezone']}），"
        f"下次运行: {next_run}，success_policy={policy}"
    )
    typer.echo(f"执行命令: {' '.join(result['argv'])}  (cwd={result['project_root']})")
    for warning in result.get("warnings") or []:
        typer.echo(f"提示: {warning}")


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


@ai_app.command("usage")
def ai_usage_cmd(
    month: Annotated[str | None, typer.Option("--month", help="月份 YYYY-MM（默认本月）")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON")] = False,
) -> None:
    """Show monthly AI usage/cost for the default admin space (read-only)."""

    from task_center.services import ai_usage as ai_usage_service

    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> dict[str, Any]:
        if not config.database_path.exists():
            return ai_usage_service.aggregate_usage(
                [],
                month=ai_usage_service.normalize_month(month, tz_name=config.timezone),
                budget_usd=config.ai.budget_usd,
                tz_name=config.timezone,
            )
        db = await Database.open(config)
        try:
            actor = await access.ensure_default_admin(db)
            return await ai_usage_service.ai_usage(db, actor=actor, month=month, config=config)
        finally:
            await db.close()

    try:
        data = asyncio.run(run())
    except AppError as exc:
        typer.echo(f"错误: {exc.message}", err=True)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return
    status_label = {
        "ok": "正常",
        "warning": "接近预算",
        "over": "超预算",
        "unlimited": "不限制",
    }.get(str(data.get("status")), str(data.get("status")))
    tokens = data.get("tokens") or {}
    typer.echo(
        f"AI 用量 {data.get('month')}: 调用 {data.get('calls')} 次"
        f"（成功 {data.get('succeeded')} / 回退 {data.get('fallback')}"
        f" / 失败 {data.get('failed')}）"
    )
    typer.echo(
        f"Tokens: 输入 {tokens.get('input', 0)} / 输出 {tokens.get('output', 0)}"
        f" / 合计 {tokens.get('total', 0)}"
    )
    budget = float(data.get("budget_usd") or 0.0)
    remaining = data.get("remaining_usd")
    budget_text = f"${budget:.2f}" if budget > 0 else "不限制"
    remaining_text = "不限制" if remaining is None else f"${float(remaining):.6f}"
    percent = data.get("percent")
    percent_text = "不限制" if percent is None else f"{float(percent):.1f}%"
    typer.echo(
        f"花费: ${float(data.get('cost_usd') or 0.0):.6f}  预算: {budget_text}  "
        f"剩余: {remaining_text}  使用率: {percent_text}  状态: {status_label}"
    )
    if data.get("warning"):
        typer.echo(f"告警: {data.get('warning')}")
    profiles = data.get("by_profile") or []
    if profiles:
        typer.echo("按 profile:")
        for item in profiles:
            typer.echo(
                f"  - {item['profile']}: {item['calls']} 次 "
                f"tokens={item['input_tokens']}/{item['output_tokens']} "
                f"cost=${float(item['cost_usd']):.6f}"
            )
    models = data.get("by_model") or []
    if models:
        typer.echo("按模型:")
        for item in models:
            typer.echo(
                f"  - {item['model']}: {item['calls']} 次 "
                f"tokens={item['input_tokens']}/{item['output_tokens']} "
                f"cost=${float(item['cost_usd']):.6f}"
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
            from task_center.services import ai_tool_audit

            actor = await access.ensure_default_admin(db)
            await ai_tool_audit.delete_tool_invocations(db, actor=actor)
            return await ai_gateway.delete_ai_invocations(db, actor=actor)
        finally:
            await db.close()

    deleted = asyncio.run(run())
    typer.echo(f"已删除 {deleted} 条 AI 调用审计记录及对应工具调用审计。")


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
    """List tools in the ToolRegistry (kernel + enabled plugin read tools)."""

    from task_center.tool_registry import get_tool_registry

    runtime: PluginRuntime | None = None
    try:
        config = load_config()
    except ConfigError:
        config = None
    if config is not None:
        try:
            runtime = PluginRuntime(config, register_globals=True)
            runtime.load_all()
        except Exception:  # plugin failures must never break the CLI
            logger.warning("加载插件 AI 工具失败（已隔离）", exc_info=True)
            if runtime is not None:
                runtime.unload_all()
            runtime = None
    try:
        tools = [tool.to_schema_dict() for tool in get_tool_registry().list()]
    finally:
        if runtime is not None:
            runtime.unload_all()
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
        effective_password = get_env("TASK_CENTER_USER_PASSWORD") or None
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
        typer.echo("还没有用户。可用 self-loop user create <name> --password <pw> 创建首个 admin。")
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
    name: Annotated[str, typer.Argument(help="智能体名（AI 账号名，唯一）")],
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="创建者人类用户名或 id（默认当前 admin）"),
    ] = None,
) -> None:
    """Create an agent (AI account) space owned by a human creator."""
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
        f"已创建智能体: id={agent['id']} name={agent['name']} created_by={agent['created_by']}"
    )
    typer.echo(f"下一步生成 token: self-loop token create {agent['name']} --name default")


@agent_app.command("list")
def agent_list(
    owner: Annotated[str | None, typer.Option("--owner", help="只列出该人类创建的智能体")] = None,
) -> None:
    """List agent (AI account) spaces."""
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
        typer.echo("还没有智能体。可用 self-loop agent create <name> --owner <human> 创建。")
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
    target: Annotated[str, typer.Argument(help="智能体名（AI 账号名）或 id")],
    instruction: Annotated[str, typer.Option("--instruction", help="请求说明")],
    owner: Annotated[str | None, typer.Option("--owner", help="发起人（默认当前 admin）")] = None,
) -> None:
    """Send a request from a human to their own agent (AI account) space."""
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
    """SelfLoop command group."""


@app.command()
def version() -> None:
    """Print the SelfLoop version."""
    typer.echo(f"self-loop {__version__}")


@app.command()
def init(
    directory: str = typer.Argument(".", help="项目目录；默认当前目录"),
    force: bool = typer.Option(False, "--force", help="覆盖已有 self-loop.toml"),
) -> None:
    """Create self-loop.toml and the data directory."""
    try:
        path = init_project(directory, force=force)
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"已初始化配置: {path}")
    typer.echo("下一步: self-loop user create <name> --password <密码>  （创建首个 admin 账号）")
    typer.echo("然后: self-loop serve --open")
    typer.echo(
        "提示: 所有内置插件默认禁用（enabled = false）；"
        "启动后以管理员登录打开 /welcome 首次运行引导，"
        "或在 设置 → 插件 启用，或运行 self-loop plugin enable <id>。"
    )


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
            "SELF_LOOP_COOKIE_SECURE=1（兼容旧 TASK_CENTER_COOKIE_SECURE=1）并使用反向代理。",
            err=True,
        )
    if full:
        typer.echo("提示: --full 已弃用；安全模式退役，所有页面登录后均可访问。", err=True)
    app_instance = create_app(config)
    url = f"http://{config.host}:{config.port}"
    typer.echo(f"SelfLoop v{__version__} 启动: {url}")
    typer.echo(f"数据目录: {config.data_dir}")
    typer.echo("界面模式: 需登录（首次请用 self-loop user create 创建账号）")
    typer.echo(
        "插件: 默认禁用；管理员登录后可打开 /welcome 首次运行引导，或在 /settings/plugins 启用。"
    )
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
                    "conflicts": runtime.conflicts(),
                    "artifact_owners": runtime.artifact_owners(),
                    "loaded": runtime.loaded_ids(),
                    "contributions": runtime.contributions(),
                    "default_disabled_policy": True,
                },
                ensure_ascii=False,
            )
        )
        return
    if not rows:
        typer.echo("未发现插件（plugins/ 目录或 task_center.plugins entry points 为空）")
        return
    header = (
        f"{'ID':<24} {'VERSION':<10} {'API':<5} {'STATUS':<9} {'SOURCE':<12} "
        f"{'PROVIDES':<32} ERROR/NOTE"
    )
    typer.echo(header)
    for row in rows:
        provides = ",".join(row.get("provides", [])) or "-"
        note = row.get("error") or row.get("conflict_reason") or ""
        typer.echo(
            f"{row['id']:<24} {row['version']:<10} {row['api_version']:<5} "
            f"{row['status']:<9} {row['source']:<12} {provides:<32} {note}".rstrip()
        )
    conflicts = runtime.conflicts()
    if conflicts:
        typer.echo("冲突/让位诊断:")
        for item in conflicts:
            typer.echo(f"  - {item.get('message', '')}")
    else:
        typer.echo("冲突/让位诊断: 无")
    typer.echo(
        "默认禁用策略: 所有插件需显式启用（manifest 默认 enabled=false）；"
        "首次使用可打开 /welcome 引导，服务中可在 设置 → 插件 热启停，"
        "或 self-loop plugin enable <id>。"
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
        typer.echo(f"provides: {', '.join(manifest.provides) or '-'}")
        typer.echo(f"consumes: {', '.join(manifest.consumes) or '-'}")
        typer.echo(f"conflicts_with: {', '.join(manifest.conflicts_with) or '-'}")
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
    if record.conflict_reason:
        typer.echo(f"conflict_reason: {record.conflict_reason}")
    if record.error:
        typer.echo(f"error: {record.error}")


@plugin_app.command("info")
def plugin_info(
    plugin_id: Annotated[str, typer.Argument(help="插件 id，例如 example")],
    json_output: Annotated[bool, typer.Option("--json", help="以 JSON 输出")] = False,
    graph: Annotated[
        bool,
        typer.Option("--graph", "--tree", help="输出依赖/被依赖/提供/消费关系图"),
    ] = False,
) -> None:
    """Show details for one discovered plugin (optionally its relationship graph)."""
    runtime, _config = _plugin_runtime_or_exit()
    plugin_id = canonical_plugin_id(plugin_id)
    record = runtime.get(plugin_id)
    if record is None:
        typer.echo(f"错误: 未找到插件 {plugin_id}", err=True)
        raise typer.Exit(1)
    relationships = runtime.relationships(plugin_id)
    if json_output:
        data = record.to_dict()
        data["loaded"] = runtime.is_loaded(plugin_id)
        data["relationships"] = relationships
        data["contributions_runtime"] = runtime.contributions()
        data["errors"] = runtime.errors()
        data["conflicts"] = runtime.conflicts()
        typer.echo(json.dumps(data, ensure_ascii=False))
        return
    _print_plugin_info(record)
    if runtime.is_loaded(plugin_id):
        cli_names = ", ".join(runtime.contributions().get("cli_commands", [])) or "no cli"
        typer.echo(f"runtime: loaded ({cli_names})")
    if graph:
        typer.echo("")
        typer.echo(format_relationship_graph(relationships))


@plugin_app.command("enable")
def plugin_enable(
    plugin_id: Annotated[str, typer.Argument(help="插件 id")],
) -> None:
    """Persistently enable a plugin (state in <data_dir>/plugins-state.json)."""
    runtime, config = _plugin_runtime_or_exit()
    plugin_id = canonical_plugin_id(plugin_id)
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
    typer.echo(
        f"提示: 已持久化到 {path}；服务运行中可在 设置 → 插件 热启停；"
        "CLI 新进程/服务重启按 plugins-state.json 生效"
    )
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
    plugin_id = canonical_plugin_id(plugin_id)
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
    typer.echo(
        f"提示: 已持久化到 {path}；服务运行中可在 设置 → 插件 热启停；"
        "CLI 新进程/服务重启按 plugins-state.json 生效"
    )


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
            typer.echo(
                "插件策略: 默认全部禁用（manifest 默认 enabled=false）；"
                "首次使用可打开 /welcome 引导，可在 设置 → 插件 热启用/禁用，"
                "或 self-loop plugin enable <id>。"
            )
            for record in records:
                if record.loaded:
                    version = record.manifest.version if record.manifest else ""
                    typer.echo(f"[OK] 插件 {record.id} v{version}: 已加载")
            for plugin_id, message in sorted(errors.items()):
                typer.echo(f"[WARN] 插件 {plugin_id}: {message}（已隔离，不影响服务启动）")
            for conflict in runtime.conflicts():
                typer.echo(f"[WARN] 插件关系: {conflict.get('message', '')}")
            for record in records:
                if record.status != "enabled":
                    continue
                if record.manifest is not None and (
                    record.manifest.provides or record.manifest.consumes
                ):
                    provides = ", ".join(record.manifest.provides) or "-"
                    consumes = ", ".join(record.manifest.consumes) or "-"
                    typer.echo(
                        f"[INFO] 插件关系 {record.id}: provides=[{provides}] consumes=[{consumes}]"
                    )
            for record in disabled:
                reason = f"，让位原因: {record.conflict_reason}" if record.conflict_reason else ""
                typer.echo(
                    f"[WARN] 插件 {record.id}: 已禁用{reason}"
                    f"（在 设置 → 插件 或 self-loop plugin enable {record.id} 启用）"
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
