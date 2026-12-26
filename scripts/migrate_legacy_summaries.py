"""Migrate legacy planner summaries to static period summaries.

Dry-run by default.  With ``--apply`` a SQLite backup is created before any
write, then old ``planner_summaries`` rows are copied verbatim into
``reviews.markdown`` (static summaries) with metadata under ``ai_meta.legacy``.
Legacy tables are never modified or deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from task_center.config import ConfigError, load_config
from task_center.services import period_migration
from task_center.storage.db import Database, DatabaseError


def _backup_database(source: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"task-center-{stamp}.db"
    counter = 1
    while target.exists():
        target = backup_dir / f"task-center-{stamp}-{counter}.db"
        counter += 1
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    target_conn = sqlite3.connect(str(target))
    try:
        source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()
    return target


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise SystemExit(f"错误: {exc}") from exc
    database_path = Path(config.database_path)
    if not database_path.exists():
        raise SystemExit(f"错误: 数据库不存在: {database_path}")
    backup_path: Path | None = None
    if args.apply:
        backup_dir = (
            Path(args.backup_dir).expanduser() if args.backup_dir else config.data_dir / "backups"
        )
        backup_path = _backup_database(database_path, backup_dir)
    db = await Database.open(config)
    try:
        if args.owner_id:
            owner_ids = [args.owner_id]
        else:
            owner_ids = await period_migration.list_legacy_owner_ids(db)
        reports: list[dict[str, Any]] = []
        for owner_id in owner_ids:
            report = await period_migration.migrate_legacy_summaries(
                db,
                owner_id=owner_id,
                apply=bool(args.apply),
                include_entries=bool(args.with_entries),
            )
            reports.append(report)
    finally:
        await db.close()
    return {
        "database": str(database_path),
        "dry_run": not args.apply,
        "backup": str(backup_path) if backup_path else None,
        "owners": reports,
    }


def _print_human(result: dict[str, Any]) -> None:
    mode = "dry-run" if result["dry_run"] else "apply"
    print(f"数据库: {result['database']} ({mode})")
    if result.get("backup"):
        print(f"备份: {result['backup']}")
    owners = result.get("owners") or []
    if not owners:
        print("没有发现旧 planner_summaries 数据。")
        return
    for report in owners:
        owner_id = report.get("owner_id")
        if report.get("dry_run"):
            skipped_count = len(report.get("summaries_skipped") or [])
            print(
                f"[{owner_id}] 旧总结 {report['summaries_total']}，可迁移 "
                f"{report['summaries_mappable']}，跳过 {skipped_count}；"
                f"旧周计划卡片 {report['entries_total']}"
            )
            for item in report.get("planned") or []:
                print(
                    f"  映射 {item.get('id')}: {item.get('start')} ~ {item.get('end')} -> "
                    f"{item.get('kind')} {item.get('key')} "
                    f"({item.get('mapping_reason', 'exact_calendar')})"
                )
            for item in report.get("summaries_skipped") or []:
                print(
                    f"  跳过 {item.get('id')}: {item.get('reason')} "
                    f"({item.get('period_start')} ~ {item.get('period_end')})"
                )
        else:
            print(
                f"[{owner_id}] 创建静态总结 {report.get('summaries_created', 0)}，"
                f"已存在 {report.get('summaries_existing', 0)}，"
                f"冲突 {len(report.get('conflicts') or [])}，"
                f"跳过 {len(report.get('skipped') or [])}；"
                f"创建计划项 {report.get('plan_items_created', 0)}，"
                f"已存在计划项 {report.get('plan_items_existing', 0)}"
            )
            for item in report.get("conflicts") or []:
                print(
                    f"  冲突 {item.get('id')}: 周期 {item.get('period_kind')} "
                    f"{item.get('period_key')} 已有总结 {item.get('existing_summary_id')}"
                )
            for item in report.get("mapped") or []:
                print(
                    f"  映射 {item.get('id')}: {item.get('period_start')} ~ "
                    f"{item.get('period_end')} -> {item.get('kind')} {item.get('key')} "
                    f"({item.get('mapping_reason', 'exact_calendar')})"
                )
            for item in report.get("skipped") or []:
                print(f"  跳过 {item.get('id')}: {item.get('reason')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把旧 planner_summaries 迁移为周期静态总结（默认 dry-run）"
    )
    parser.add_argument("--config", help="self-loop.toml 配置文件路径")
    parser.add_argument("--owner-id", help="只迁移指定 owner")
    parser.add_argument("--apply", action="store_true", help="真正写库（会先自动备份）")
    parser.add_argument(
        "--with-entries",
        action="store_true",
        help="同时把旧 planner_entries 迁移为 plan_items",
    )
    parser.add_argument("--backup-dir", help="备份目录（默认 <data_dir>/backups）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = asyncio.run(_run(args))
    except (DatabaseError, OSError) as exc:
        print(f"错误: 数据库: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
