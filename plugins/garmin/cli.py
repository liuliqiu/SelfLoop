"""Garmin health CLI contributions (``self-loop health ...``).

Migrated out of the kernel CLI: the command group is registered by the
bundled ``garmin`` plugin through the plugin runtime.  When the plugin is
disabled the ``health`` command group disappears; when enabled the command
names, arguments and behavior match the legacy kernel CLI.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer

from task_center.config import ConfigError
from task_center.errors import AppError
from task_center.parsing import content_hash
from task_center.services import access, auth, health_runs, planner_summaries, schedules
from task_center.services import scripts as scripts_service
from task_center.services import tasks as tasks_service
from task_center.storage.db import Database, DatabaseError
from task_center.storage.models import Script
from task_center.timeutil import local_time, now_iso


def load_config() -> Any:
    # Resolve through the CLI module so tests can monkeypatch
    # ``task_center.cli.main.load_config`` for plugin-provided commands too.
    from task_center.cli import main as cli_main

    return cli_main.load_config()


GARMIN_FETCH_CRON = "0 6 * * 1"

health_app = typer.Typer(help="Garmin 健康数据与周总结。", no_args_is_help=True)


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
    """Register the Monday 06:00 latest-complete-week Garmin fetch task."""
    try:
        config = load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc
    if config.timezone != "Asia/Shanghai":
        typer.echo(
            f"错误: 该定时任务要求 SelfLoop 时区为 Asia/Shanghai，当前是 {config.timezone}。",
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
            argv_template = [
                {"kind": "literal", "value": "-m"},
                {"kind": "literal", "value": "scripts.health.fetch_prev_week"},
                {"kind": "literal", "value": "--out"},
                {"kind": "literal", "value": str(config.health.data_dir)},
            ]
            source_command = (
                f"{sys.executable} -m scripts.health.fetch_prev_week --out {config.health.data_dir}"
            )
            if script is None:
                created_script = await scripts_service.create_script(
                    db,
                    name=script_name,
                    description="每周一 06:00 抓取最近一个完整 ISO 周的 Garmin 健康数据。",
                    executable=sys.executable,
                    argv_template=argv_template,
                    params=[],
                    cwd=str(config.project_root),
                    timeout_seconds=3600,
                    source_command=source_command,
                    warnings=[],
                    project_root=config.project_root,
                    actor=actor,
                )
                script_id = created_script.id
            else:
                script_id = str(script["id"])
                # Keep an existing task pointing at the current runtime/project
                # root (server deployments may have moved from an older repo).
                await scripts_service.update_script(
                    db,
                    script_id,
                    description="每周一 06:00 抓取最近一个完整 ISO 周的 Garmin 健康数据。",
                    cwd=str(config.project_root),
                    project_root=config.project_root,
                    actor=actor,
                )
                async with db.write_lock, db.session() as session:
                    row = await session.get(Script, script_id)
                    if row is not None:
                        row.executable = sys.executable
                        row.argv_template = argv_template
                        row.source_command = source_command
                        row.content_hash = content_hash(
                            row.executable,
                            argv_template,
                            list(row.params or []),
                            str(row.cwd),
                            int(row.timeout_seconds),
                        )
                        row.actor_id = actor.id
                        row.updated_at = now_iso()
                        await session.commit()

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
                    description="每周一 06:00 抓取最近一个完整 ISO 周的 Garmin 健康数据。",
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
                cron=GARMIN_FETCH_CRON,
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
        f"定时: {GARMIN_FETCH_CRON}（{config.timezone}），"
        f"下次运行: {local_time(schedule.get('next_run_at'), config.timezone)}"
    )
    typer.echo(
        f"执行记录: /tasks/{result['task_id']} 或 GET /api/v1/runs?task_id={result['task_id']}"
    )


def build_health_app() -> typer.Typer:
    """Return the ``health`` Typer group for plugin CLI registration."""
    return health_app
