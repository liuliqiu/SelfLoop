"""Clean historical dirty review statements and meta lines (issue #44).

Dry-run by default.  With ``--apply`` a SQLite backup is created before any
write.  Removes edit instructions / meta talk from ``draft.statements`` and
auto-concatenated ``- 用户明确说法：...`` lines from draft sections; messages
and ``draft_history`` are preserved for audit.  Saved static summary Markdown
is left untouched unless ``--include-summaries`` is passed.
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
from task_center.services import review_cleanup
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
        report = await review_cleanup.run_cleanup(
            db,
            apply=bool(args.apply),
            include_summaries=bool(args.include_summaries),
            owner_id=args.owner_id,
        )
    finally:
        await db.close()
    return {
        "database": str(database_path),
        "backup": str(backup_path) if backup_path else None,
        **report,
    }


def _print_human(result: dict[str, Any]) -> None:
    mode = "dry-run" if result["dry_run"] else "apply"
    print(f"数据库: {result['database']} ({mode})")
    if result.get("backup"):
        print(f"备份: {result['backup']}")
    print(
        f"扫描复盘过程 {result['processes_scanned']} 条，"
        f"需要清理 {result['processes_changed']} 条；"
        f"statements 移除 {result['statements_removed']} 条，"
        f"段落元话语行移除 {result['lines_removed']} 行"
    )
    for item in result.get("processes") or []:
        print(
            f"  [{item['id']}] period={item['period_id']} "
            f"statements={item['statements_removed']} lines={item['lines_removed']}"
        )
        for sample in item.get("removed_samples") or []:
            print(f"    - {sample}")
    if result.get("include_summaries"):
        print(
            f"静态总结扫描命中 {result['summaries_changed']} 条"
            + ("（已修改）" if not result["dry_run"] else "（dry-run 未修改）")
        )
    else:
        print("静态总结 Markdown 未修改（如需清理请加 --include-summaries）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "清理历史复盘 statements 中的编辑指令/元话语与段落里的用户明确说法行（默认 dry-run）"
        )
    )
    parser.add_argument("--config", help="self-loop.toml 配置文件路径")
    parser.add_argument("--owner-id", help="只清理指定 owner")
    parser.add_argument("--apply", action="store_true", help="真正写库（会先自动备份）")
    parser.add_argument(
        "--include-summaries",
        action="store_true",
        help="同时清理已保存静态总结 Markdown 中的「用户明确说法」行",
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
