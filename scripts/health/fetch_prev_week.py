"""Fetch the latest complete ISO week of Garmin health data."""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.health import fetch_garmin

DEFAULT_TIMEZONE = "Asia/Shanghai"


class _Tee:
    def __init__(self, *streams: TextIO) -> None:
        self._streams = streams

    def write(self, data: str) -> int:
        for stream in self._streams:
            stream.write(data)
            stream.flush()
        return len(data)

    def flush(self) -> None:
        for stream in self._streams:
            stream.flush()


def previous_week(today: date) -> tuple[date, date]:
    """Return the Monday and Sunday of the last complete ISO week."""

    this_monday = today - timedelta(days=today.weekday())
    previous_monday = this_monday - timedelta(days=7)
    return previous_monday, previous_monday + timedelta(days=6)


def _parse_today(value: str | None) -> date:
    if value:
        return date.fromisoformat(value)
    return datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).date()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fetch_prev_week",
        description="抓取最近一个完整 ISO 周的 Garmin 健康数据，并把日志写入文件。",
    )
    parser.add_argument(
        "--out",
        default="var/health",
        metavar="DIR",
        help="健康数据目录，默认 var/health",
    )
    parser.add_argument(
        "--log",
        metavar="FILE",
        help="日志文件；默认 <out>/fetch-prev-week.log",
    )
    parser.add_argument(
        "--today",
        metavar="YYYY-MM-DD",
        help="覆盖今天（仅用于调试/回填）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        today = _parse_today(args.today)
    except ValueError as exc:
        print(f"错误: --today 必须为 YYYY-MM-DD: {exc}", file=sys.stderr)
        return 2
    start, end = previous_week(today)
    out = Path(args.out).expanduser()
    log_path = Path(args.log).expanduser() if args.log else out / "fetch-prev-week.log"
    out.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    command = [
        "--cn",
        "--from",
        start.isoformat(),
        "--to",
        end.isoformat(),
        "--out",
        str(out),
    ]
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with log_path.open("a", encoding="utf-8") as log:
        tee = _Tee(sys.stdout, log)
        with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
            print(f"[{stamp}] 抓取最近完整周 {start.isoformat()} ~ {end.isoformat()} -> {out}")
            try:
                code = fetch_garmin.main(command)
            except Exception as exc:
                print(f"[{stamp}] 异常: {type(exc).__name__}: {exc}")
                code = 2
            print(f"[{stamp}] 退出码: {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
