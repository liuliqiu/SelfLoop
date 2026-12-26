"""Review plugin CLI contributions: ``metrics set``, ``verify-week`` and ``review``.

Command names, arguments and behavior match the legacy kernel CLI; they are
now mounted only while the ``review`` plugin is enabled.  ``review`` provides
the review rhythm commands (``prepare`` / ``status`` / ``save`` / ``skip``).
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Annotated, Any

import typer

from task_center.config import ConfigError
from task_center.services import planner_metrics, planner_summaries, review_cadence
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
    """Build the ``metrics`` Typer group (``self-loop metrics set ...``)."""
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


def _run_db(fn: Any) -> Any:
    """Run an async DB function under the loaded config, closing the DB."""
    try:
        config = _load_config()
    except ConfigError as exc:
        typer.echo(f"错误: {exc}", err=True)
        raise typer.Exit(2) from exc

    async def run() -> Any:
        db = await Database.open(config)
        try:
            return await fn(db, config)
        finally:
            await db.close()

    try:
        return asyncio.run(run())
    except (DatabaseError, OSError) as exc:
        typer.echo(f"错误: 数据库: {exc}", err=True)
        raise typer.Exit(2) from exc


def _week_list(week: str | None, weeks: list[str] | None, count: int) -> list[str]:
    keys: list[str] = []
    if week:
        try:
            keys.append(week_label(parse_week_label(week)))
        except ValueError as exc:
            typer.echo(f"错误: {exc}", err=True)
            raise typer.Exit(2) from exc
    if weeks:
        for raw in weeks:
            for piece in raw.split(","):
                text = piece.strip()
                if not text:
                    continue
                try:
                    label = week_label(parse_week_label(text))
                except ValueError as exc:
                    typer.echo(f"错误: {exc}", err=True)
                    raise typer.Exit(2) from exc
                if label not in keys:
                    keys.append(label)
    if not keys:
        keys = review_cadence.recent_week_keys(date.today(), count)
    return keys


def build_review_cli() -> typer.Typer:
    """Build the ``review`` Typer group (``self-loop review ...``)."""
    review_app = typer.Typer(help="周期复盘周节奏：预备/补课/跳过/确认。", no_args_is_help=True)

    @review_app.command("prepare")
    def review_prepare(
        week: Annotated[str | None, typer.Option("--week", help="ISO 周，例如 2026-W49")] = None,
        weeks: Annotated[
            list[str] | None,
            typer.Option("--weeks", help="多个周（可重复或逗号分隔）"),
        ] = None,
        recent: Annotated[
            int, typer.Option("--recent", help="未指定周时预备最近 N 周（含本周）")
        ] = 1,
    ) -> None:
        """Create/prepare review drafts (AI draft when available, else rules)."""
        keys = _week_list(week, weeks, recent)

        async def run(db: Any, config: Any) -> list[dict[str, Any]]:
            from task_center.ai_gateway import AIGateway
            from task_center.services import access, ai_workflows

            actor = await access.ensure_default_admin(db)
            gateway = AIGateway(config.ai, db=db)
            results: list[dict[str, Any]] = []
            for key in keys:
                item = await ai_workflows.prepare_weekly_review(
                    db, key, gateway, actor=actor, owner_id=actor.id
                )
                results.append(item)
            return results

        results = _run_db(run)
        for item in results:
            status = item.get("status") or "ok"
            extra = "fallback=rules" if item.get("fallback") else f"ai={status}"
            typer.echo(f"{item['week']}: {item['action']} rhythm={item['rhythm']['stage']} {extra}")

    @review_app.command("status")
    def review_status(
        week: Annotated[str | None, typer.Option("--week", help="ISO 周，默认本周")] = None,
        recent: Annotated[int, typer.Option("--recent", help="最近 N 周")] = 6,
    ) -> None:
        """Show rhythm stage and review status for recent weeks."""
        today = date.today()
        keys = _week_list(week, None, recent)

        async def run(db: Any, _config: Any) -> list[dict[str, Any]]:
            entries = await review_cadence.week_catchup_entries(db, today=today, weeks=recent)
            by_week = {entry["week"]: entry for entry in entries}
            out: list[dict[str, Any]] = []
            for key in keys:
                entry = by_week.get(key)
                out.append(
                    {
                        "week": key,
                        "rhythm": review_cadence.week_rhythm(key, today),
                        "status": entry["status"] if entry else "missing",
                    }
                )
            return out

        rows = _run_db(run)
        for row in rows:
            typer.echo(
                f"{row['week']}: {row['status']} rhythm={row['rhythm']['stage']} "
                f"due={row['rhythm']['due_date']} grace_until={row['rhythm']['grace_until']}"
            )

    @review_app.command("save")
    def review_save(
        week: Annotated[str | None, typer.Option("--week", help="ISO 周")] = None,
        weeks: Annotated[
            list[str] | None, typer.Option("--weeks", help="多个周（可重复或逗号分隔）")
        ] = None,
    ) -> None:
        """Save current process draft as static summary for one or more weeks."""
        if not week and not weeks:
            typer.echo("错误: 请提供 --week 或 --weeks", err=True)
            raise typer.Exit(2)
        keys = _week_list(week, weeks, 1)

        async def run(db: Any, _config: Any) -> list[dict[str, Any]]:
            from task_center.services import access, periods, review_chat

            actor = await access.ensure_default_admin(db)
            results: list[dict[str, Any]] = []
            for key in keys:
                period = await periods.ensure_period(db, "week", key, actor=actor)
                result = await review_chat.save_process_as_summary(
                    db, str(period["id"]), selected_keys=[], actor=actor, owner_id=actor.id
                )
                results.append({"week": key, **result})
            return results

        for item in _run_db(run):
            typer.echo(f"{item['week']}: saved summary={item['summary']['id']}")

    @review_app.command("regenerate-summary")
    def review_regenerate_summary(
        week: Annotated[str | None, typer.Option("--week", help="ISO 周，例如 2026-W52")] = None,
        weeks: Annotated[
            list[str] | None,
            typer.Option("--weeks", help="多个周（可重复或逗号分隔）"),
        ] = None,
        owner_id: Annotated[
            str | None,
            typer.Option("--owner-id", help="空间 owner（默认默认管理员；需有写权限）"),
        ] = None,
        dry_run: Annotated[
            bool,
            typer.Option("--dry-run", help="只检查材料/版本，不调用 AI、不写库"),
        ] = False,
    ) -> None:
        """Regenerate the AI material summary only (preserve chat history and draft)."""
        if not week and not weeks:
            typer.echo("错误: 请提供 --week 或 --weeks", err=True)
            raise typer.Exit(2)
        keys = _week_list(week, weeks, 1)

        async def run(db: Any, config: Any) -> list[dict[str, Any]]:
            from task_center.ai_gateway import AIGateway
            from task_center.material_sources import get_material_sources
            from task_center.plugin_runtime import PluginRuntime
            from task_center.services import access, periods, review_chat

            # Plugin CLI discovery loads plugins with register_globals=False (no
            # material sources).  Load the runtime against this DB so the
            # summary sees the same registered sources as the web workbench.
            runtime: Any = None
            if not get_material_sources():
                runtime = PluginRuntime(config, database=db)
                runtime.load_all()
            try:
                actor = await access.ensure_default_admin(db)
                target = owner_id or actor.id
                results: list[dict[str, Any]] = []
                for key in keys:
                    period_row = await periods.get_period_by_key(
                        db, "week", key, actor=actor, owner_id=target
                    )
                    if period_row is None:
                        if dry_run:
                            results.append({"week": key, "error": "period_not_found"})
                            continue
                        period_dict = await periods.ensure_period(
                            db, "week", key, actor=actor, owner_id=target
                        )
                    else:
                        period_dict = periods.period_dict(period_row)
                    gateway = None if dry_run else AIGateway(config.ai, db=db)
                    result = await review_chat.regenerate_material_summary(
                        db,
                        str(period_dict["id"]),
                        gateway=gateway,
                        config=config,
                        actor=actor,
                        owner_id=target,
                        dry_run=dry_run,
                    )
                    results.append({"week": key, **result})
                return results
            finally:
                if runtime is not None:
                    runtime.unload_all()

        from task_center.errors import AppError

        try:
            results = _run_db(run)
        except AppError as exc:
            typer.echo(f"错误: {exc.message}", err=True)
            raise typer.Exit(2) from exc
        for item in results:
            if item.get("error") == "period_not_found":
                typer.echo(f"{item['week']}: 周期不存在，未重新汇总", err=True)
                continue
            if dry_run:
                current = item.get("current_summary") or {}
                typer.echo(
                    f"{item['week']}: dry-run revision={item['material_revision']} "
                    f"latest={item.get('latest_revision') or '-'} "
                    f"material_changed={item.get('material_changed')} "
                    f"source_count={item.get('source_count')} "
                    f"summary_generated_by={current.get('generated_by') or '-'} "
                    f"summary_stale={current.get('is_stale')}"
                )
                continue
            revision = item.get("material_revision") or {}
            typer.echo(
                f"{item['week']}: generated_by={item.get('generated_by')} "
                f"status={item.get('status')} revision={revision.get('id')} "
                f"archived={item.get('archived')}"
            )
            if item.get("fallback"):
                typer.echo(
                    f"  提示: {item.get('error') or 'AI 不可用'}；已用最简规则汇总，可稍后重试"
                )

    @review_app.command("skip")
    def review_skip(
        week: Annotated[str | None, typer.Option("--week", help="ISO 周")] = None,
        weeks: Annotated[
            list[str] | None, typer.Option("--weeks", help="多个周（可重复或逗号分隔）")
        ] = None,
    ) -> None:
        """Explicitly skip one or more weeks (no penalty, no red dot)."""
        if not week and not weeks:
            typer.echo("错误: 请提供 --week 或 --weeks", err=True)
            raise typer.Exit(2)
        keys = _week_list(week, weeks, 1)

        async def run(db: Any, _config: Any) -> list[dict[str, Any]]:
            return await review_cadence.skip_weeks(db, keys)

        for item in _run_db(run):
            typer.echo(f"{item['week']}: skipped")

    return review_app


__all__ = ["build_metrics_app", "build_review_cli", "verify_week"]
