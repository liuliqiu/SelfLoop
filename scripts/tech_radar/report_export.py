"""Backfill portable report inputs from the SQLite store."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import ConfigError, load_settings
from .dotenv import load_dotenv
from .models import RawItem
from .report_input import InputItem, write_input_file
from .report_types import RunTrace
from .storage import RadarStore, StorageError
from .timeutil import from_utc_iso


def export_inputs(
    *,
    home: str | Path | None = None,
    config_path: str | Path | None = None,
    weeks: Sequence[str] | None = None,
    overwrite: bool = True,
) -> list[Path]:
    settings = load_settings(config_path, home_override=home)
    selected = set(weeks or ())
    paths: list[Path] = []
    with RadarStore(settings.database_path) as store:
        for run_row in store.all_runs():
            week = str(run_row.get("week") or "")
            if selected and week not in selected:
                continue
            run_id = str(run_row.get("id") or "")
            if not run_id:
                continue
            target = settings.inputs_dir / week / f"{run_id}.json"
            if target.exists() and not overwrite:
                continue
            run = RunTrace(
                run_id=run_id,
                source=str(run_row.get("source") or ""),
                status=str(run_row.get("status") or ""),
                started_at=from_utc_iso(str(run_row["started_at"])),
                finished_at=(
                    from_utc_iso(str(run_row["finished_at"]))
                    if run_row.get("finished_at")
                    else None
                ),
                item_count=int(run_row.get("item_count") or 0),
                error=str(run_row.get("error") or ""),
                raw_paths=tuple(str(path) for path in run_row.get("raw_paths") or []),
                markdown_path=(
                    str(run_row["markdown_path"]) if run_row.get("markdown_path") else None
                ),
            )
            items: list[InputItem] = []
            for index, row in enumerate(store.items_for_run(run_id), start=1):
                published = row.get("published_at")
                extra_value = row.get("extra")
                extra = extra_value if isinstance(extra_value, dict) else {}
                item = RawItem(
                    source=str(row.get("source") or ""),
                    external_id=str(row.get("external_id") or ""),
                    title=str(row.get("title") or ""),
                    url=str(row.get("url") or ""),
                    summary=str(row.get("summary") or ""),
                    author=str(row["author"]) if row.get("author") else None,
                    language=str(row["language"]) if row.get("language") else None,
                    tags=tuple(str(tag) for tag in row.get("tags") or []),
                    score=_int_or_none(row.get("observation_score")),
                    score_label=str(row.get("score_label") or ""),
                    published_at=from_utc_iso(str(published)) if published else None,
                    extra=extra,
                )
                items.append(
                    InputItem(
                        item=item,
                        rank=int(row.get("rank") or index),
                        fetched_at=from_utc_iso(str(row["fetched_at"])),
                        fetch_category=str(row.get("category") or ""),
                        confidence=float(row.get("confidence") or 0.0),
                        reason=str(row.get("reason") or ""),
                    )
                )
            paths.append(
                write_input_file(
                    settings=settings,
                    week=week,
                    run=run,
                    items=items,
                    taxonomy_sha256=str(run_row.get("taxonomy_sha256") or ""),
                )
            )
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        prog="export_inputs",
        description="把技术雷达 SQLite 回填为便携 inputs/ JSON",
    )
    parser.add_argument("--config", help="tech-radar.toml 路径")
    parser.add_argument("--home", help="技术雷达数据根目录")
    parser.add_argument(
        "--week",
        action="append",
        help="只导出指定周，可重复；默认全部",
    )
    parser.add_argument(
        "--no-overwrite",
        action="store_true",
        help="已存在的 inputs 文件不覆盖",
    )
    args = parser.parse_args(argv)
    try:
        paths = export_inputs(
            home=args.home,
            config_path=args.config,
            weeks=args.week,
            overwrite=not args.no_overwrite,
        )
    except (ConfigError, StorageError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"导出 {len(paths)} 个 inputs 文件")
    for path in paths:
        print(path)
    return 0


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
