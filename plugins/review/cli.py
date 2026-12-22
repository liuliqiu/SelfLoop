"""Review plugin CLI contributions: ``metrics set`` and ``verify-week``.

Command names, arguments and behavior match the legacy kernel CLI; they are
now mounted only while the ``review`` plugin is enabled.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import typer

from task_center.config import ConfigError
from task_center.services import planner_metrics, planner_summaries
from task_center.storage.db import Database, DatabaseError
from task_center.weekutil import parse_week_label, week_label


def _load_config() -> Any:
    # Resolve through the CLI module so tests can monkeypatch
    # ``task_center.cli.main.load_config`` for plugin-provided commands too.
    from task_center.cli import main as cli_main

    return cli_main.load_config()


def verify_week(
    weeks: Annotated[list[str], typer.Argument(help="要核验的周，例如 2026-W45；可传多个")],
) -> None:
    """Verify weekly-summary numbers without generating or editing them."""
    try:
        config = _load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> int:
        db = await Database.open(config)
        has_conflict = False
        try:
            for raw in weeks:
                try:
                    start = parse_week_label(raw)
                except ValueError as exc:
                    typer.echo(f"错误: {raw}: {exc}", err=True)
                    return 2
                report = await planner_summaries.verify_weekly_summary(db, start)
                week = str(report["week"])
                if not report["has_summary"]:
                    typer.echo(f"{week}: 无周总结，跳过")
                    continue
                conflicts = report["conflicts"]
                if not conflicts:
                    typer.echo(f"{week}: 无冲突")
                    continue
                has_conflict = True
                typer.echo(f"{week}: {len(conflicts)} 个待核对")
                for conflict in conflicts:
                    typer.echo(f"  {conflict['line']}")
        finally:
            await db.close()
        return 1 if has_conflict else 0

    try:
        code = asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc
    if code:
        raise typer.Exit(code)


def build_metrics_app() -> typer.Typer:
    """Build the ``metrics`` Typer group (``task-center metrics set ...``)."""
    metrics_app = typer.Typer(help="管理周指标覆盖值。", no_args_is_help=True)

    @metrics_app.command("set")
    def metrics_set(
        week: Annotated[str, typer.Option("--week", help="ISO 周，例如 2026-W45")],
        workdays: Annotated[int | None, typer.Option("--workdays", help="工作天数，0-7")] = None,
        weight_kg: Annotated[float | None, typer.Option("--weight-kg", help="体重 kg")] = None,
        commute_km: Annotated[
            float | None, typer.Option("--commute-km", help="上班行程 km")
        ] = None,
    ) -> None:
        """Backfill weekly metric overrides in planner_meta."""
        if workdays is None and weight_kg is None and commute_km is None:
            typer.echo("错误: 至少提供 --workdays、--weight-kg 或 --commute-km 之一", err=True)
            raise typer.Exit(2)
        if workdays is not None and not 0 <= workdays <= 7:
            typer.echo("错误: --workdays 必须在 0 到 7 之间", err=True)
            raise typer.Exit(2)
        if weight_kg is not None and not 0 <= weight_kg <= 500:
            typer.echo("错误: --weight-kg 必须在 0 到 500 之间", err=True)
            raise typer.Exit(2)
        if commute_km is not None and not 0 <= commute_km <= 100000:
            typer.echo("错误: --commute-km 必须在 0 到 100000 之间", err=True)
            raise typer.Exit(2)
        try:
            start = parse_week_label(week)
            config = _load_config()
        except (ValueError, ConfigError) as exc:
            typer.echo(f"错误: {exc}", err=True)
            raise typer.Exit(2) from exc
        label = week_label(start)

        async def run() -> dict[str, float]:
            db = await Database.open(config)
            try:
                current = await planner_metrics.get_week_metrics(db, label)
                effective_workdays: int | None = workdays
                if effective_workdays is None and "workdays" in current:
                    effective_workdays = int(current["workdays"])
                return await planner_metrics.save_week_metrics(
                    db,
                    label,
                    weight_kg=weight_kg if weight_kg is not None else current.get("weight_kg"),
                    commute_km=commute_km if commute_km is not None else current.get("commute_km"),
                    workdays=effective_workdays,
                )
            finally:
                await db.close()

        try:
            saved = asyncio.run(run())
        except (DatabaseError, OSError) as exc:
            typer.echo(f"错误: 数据库: {exc}", err=True)
            raise typer.Exit(2) from exc

        def show(value: float | None) -> str:
            return "-" if value is None else f"{value:g}"

        typer.echo(
            f"{label}: workdays={show(saved.get('workdays'))} "
            f"weight_kg={show(saved.get('weight_kg'))} "
            f"commute_km={show(saved.get('commute_km'))}"
        )

    return metrics_app


__all__ = ["build_metrics_app", "verify_week"]
