from __future__ import annotations

import argparse
import getpass
import json
import math
import sys
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.health.garmin_client import (
    CATEGORIES,
    NORMALIZERS,
    FixtureSource,
    GarminHealthClient,
    HealthError,
    HealthSource,
    body_battery_windows,
    category_has_data,
    format_error,
    login_and_save,
    missing_fields,
    normalize_body_battery,
)

MISSING_ORDER = ("sleep", "sleep_score", "body_battery", "training_status", "hrv")
ALL_EMPTY_REASON = "接口有响应但数值为空"
ALL_FAILED_REASON = "所有类别请求失败"
PARTIAL_FAILURE_REASON = "部分类别失败"


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days(start: date, end: date) -> Iterator[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _resolve_range(date_from: str | None, date_to: str | None) -> tuple[date, date]:
    today = date.today()
    try:
        start = date.fromisoformat(date_from) if date_from else today - timedelta(days=6)
        end = date.fromisoformat(date_to) if date_to else today
    except ValueError as exc:
        raise ValueError("日期格式必须为 YYYY-MM-DD") from exc
    if start > end:
        raise ValueError("--from 不能晚于 --to")
    return start, end


def _resolve_week(value: str) -> tuple[date, date]:
    parts = value.split("-W")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise ValueError("--week 格式必须为 YYYY-Www")
    year_text, week_text = parts
    if not year_text.isdigit() or not week_text.isdigit():
        raise ValueError("--week 格式必须为 YYYY-Www")
    try:
        start = date.fromisocalendar(int(year_text), int(week_text), 1)
        end = date.fromisocalendar(int(year_text), int(week_text), 7)
    except ValueError as exc:
        raise ValueError(f"无效的 ISO 周：{value}") from exc
    return start, end


def _week_key(day: date) -> str:
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _sorted_missing(values: set[str]) -> list[str]:
    return [item for item in MISSING_ORDER if item in values]


def _record_has_data(record: dict[str, Any]) -> bool:
    return any(record.get(category) is not None for category in CATEGORIES)


def _values(records: list[dict[str, Any]], category: str, field: str) -> list[int | float]:
    values: list[int | float] = []
    for record in records:
        block = record.get(category)
        if not isinstance(block, dict):
            continue
        value = block.get(field)
        if isinstance(value, bool):
            continue
        if isinstance(value, int | float):
            values.append(value)
    return values


def _mean(values: list[int | float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _total(values: list[int | float]) -> int | float | None:
    if not values:
        return None
    return sum(values)


def _clock_values(records: list[dict[str, Any]], category: str, field: str) -> list[str]:
    values: list[str] = []
    for record in records:
        block = record.get(category)
        if not isinstance(block, dict):
            continue
        value = block.get(field)
        if isinstance(value, str) and value:
            values.append(value)
    return values


def _clock_seconds(value: str) -> int | None:
    clock = value.split("T", 1)[1] if "T" in value else value
    parts = clock.split(":")
    if len(parts) != 3:
        return None
    try:
        hour, minute, second = (int(part) for part in parts)
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
        return None
    return hour * 3600 + minute * 60 + second


def _average_time(values: list[str]) -> str | None:
    seconds = [parsed for value in values if (parsed := _clock_seconds(value)) is not None]
    if not seconds:
        return None
    angles = [value / 86400 * 2 * math.pi for value in seconds]
    x = sum(math.cos(angle) for angle in angles)
    y = sum(math.sin(angle) for angle in angles)
    if abs(x) < 1e-12 and abs(y) < 1e-12:
        return None
    angle = math.atan2(y, x)
    if angle < 0:
        angle += 2 * math.pi
    total = round(angle / (2 * math.pi) * 86400) % 86400
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _last_non_null(records: list[dict[str, Any]], category: str, field: str) -> Any | None:
    for record in reversed(records):
        block = record.get(category)
        if not isinstance(block, dict):
            continue
        value = block.get(field)
        if value is not None:
            return value
    return None


def _weekly_sleep(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "avg_total_minutes": _mean(_values(records, "sleep", "total_minutes")),
        "total_minutes": _total(_values(records, "sleep", "total_minutes")),
        "avg_start": _average_time(_clock_values(records, "sleep", "start")),
        "avg_end": _average_time(_clock_values(records, "sleep", "end")),
        "avg_deep_minutes": _mean(_values(records, "sleep", "deep_minutes")),
        "avg_light_minutes": _mean(_values(records, "sleep", "light_minutes")),
        "avg_rem_minutes": _mean(_values(records, "sleep", "rem_minutes")),
        "avg_score": _mean(_values(records, "sleep", "score")),
    }


def _weekly_body_battery(records: list[dict[str, Any]]) -> dict[str, Any]:
    mins = _values(records, "body_battery", "min")
    return {
        "avg_max": _mean(_values(records, "body_battery", "max")),
        "avg_min": _mean(mins),
        "week_min": min(mins) if mins else None,
        "charged_total": _total(_values(records, "body_battery", "charged")),
        "drained_total": _total(_values(records, "body_battery", "drained")),
    }


def _weekly_training_status(records: list[dict[str, Any]]) -> dict[str, Any]:
    loads = _values(records, "training_status", "weekly_load")
    return {
        "weekly_load_total": _total(loads),
        "weekly_load_avg": _mean(loads),
        "load_tunnel_min": _last_non_null(records, "training_status", "load_tunnel_min"),
        "load_tunnel_max": _last_non_null(records, "training_status", "load_tunnel_max"),
        "vo2_max_latest": _last_non_null(records, "training_status", "vo2_max"),
        "fitness_age_latest": _last_non_null(records, "training_status", "fitness_age"),
    }


def _weekly_hrv(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"avg_night": _mean(_values(records, "hrv", "night_avg"))}


def build_weekly(
    records: list[dict[str, Any]], *, mode: str, generated_at: str
) -> list[tuple[str, dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        grouped.setdefault(_week_key(date.fromisoformat(record["date"])), []).append(record)

    weekly: list[tuple[str, dict[str, Any]]] = []
    for week_key in sorted(grouped):
        week_records = grouped[week_key]
        missing: set[str] = set()
        for record in week_records:
            for item in record.get("missing", []):
                if isinstance(item, str):
                    missing.add(item)
        weekly.append(
            (
                week_key,
                {
                    "week": week_key,
                    "generated_at": generated_at,
                    "mode": mode,
                    "from": week_records[0]["date"],
                    "to": week_records[-1]["date"],
                    "covered_days": len(week_records),
                    "days_with_data": sum(1 for record in week_records if _record_has_data(record)),
                    "dates": [record["date"] for record in week_records],
                    "missing": _sorted_missing(missing),
                    "sleep": _weekly_sleep(week_records),
                    "body_battery": _weekly_body_battery(week_records),
                    "training_status": _weekly_training_status(week_records),
                    "hrv": _weekly_hrv(week_records),
                },
            )
        )
    return weekly


def run_fetch(
    source: HealthSource,
    start: date,
    end: date,
    out: Path,
    *,
    save_raw: bool = False,
) -> dict[str, Any]:
    """Fetch and normalize all four categories, then write daily, weekly and index files."""

    if start > end:
        raise ValueError("起始日期不能晚于结束日期")

    daily_dir = out / "daily"
    raw_dir = out / "raw"
    generated_at = _utc_now()

    body_battery_raw_by_day: dict[date, Any] = {}
    body_battery_errors_by_day: dict[date, str] = {}
    for window_start, window_end in body_battery_windows(start, end):
        try:
            raw = source.body_battery(window_start, window_end)
        except Exception as exc:
            message = format_error(exc)
            for day in _days(window_start, window_end):
                body_battery_errors_by_day[day] = message
            continue
        if save_raw:
            _write_json(
                raw_dir
                / "body_battery"
                / f"{window_start.isoformat()}_{window_end.isoformat()}.json",
                raw,
            )
        for day in _days(window_start, window_end):
            body_battery_raw_by_day[day] = raw

    raw_values: dict[str, Any] = {}

    records: list[dict[str, Any]] = []
    day_entries: list[dict[str, Any]] = []
    dates: list[str] = []
    categories_ok = 0
    categories_failed = 0

    current = start
    while current <= end:
        day_key = current.isoformat()
        dates.append(day_key)
        record: dict[str, Any] = {
            "date": day_key,
            "fetched_at": generated_at,
            "sleep": None,
            "body_battery": None,
            "training_status": None,
            "hrv": None,
            "missing": [],
            "errors": {},
        }
        errors: dict[str, str] = {}
        if current in body_battery_errors_by_day:
            errors["body_battery"] = body_battery_errors_by_day[current]
        elif current not in body_battery_raw_by_day:
            errors["body_battery"] = "body_battery 窗口缺失"
        fetched: list[str] = []
        missing: set[str] = set()

        for category in ("sleep", "training_status", "hrv"):
            try:
                raw_values[category] = getattr(source, category)(current)
            except Exception as exc:
                errors[category] = format_error(exc)

        for category in CATEGORIES:
            if category in errors:
                record[category] = None
                continue
            try:
                if category == "body_battery":
                    normalized = normalize_body_battery(body_battery_raw_by_day[current], current)
                else:
                    normalized = NORMALIZERS[category](raw_values[category])
                if save_raw and category != "body_battery":
                    _write_json(raw_dir / day_key / f"{category}.json", raw_values[category])
            except Exception as exc:
                errors[category] = format_error(exc)
                record[category] = None
                continue

            if category_has_data(category, normalized):
                record[category] = normalized
                fetched.append(category)
                missing.update(missing_fields(category, normalized))
            else:
                record[category] = None
                missing.add(category)

        missing_list = _sorted_missing(missing)
        record["missing"] = missing_list
        record["errors"] = errors
        _write_json(daily_dir / f"{day_key}.json", record)
        records.append(record)

        has_data = _record_has_data(record)
        any_response = any(category not in errors for category in CATEGORIES)
        if not has_data:
            reason = ALL_EMPTY_REASON if any_response else ALL_FAILED_REASON
        elif errors:
            reason = PARTIAL_FAILURE_REASON
        else:
            reason = None

        categories_ok += len(fetched)
        categories_failed += len(errors)
        day_entry: dict[str, Any] = {
            "date": day_key,
            "ok": has_data and not errors,
            "fetched": fetched,
            "failed": errors,
            "missing": missing_list,
            "file": f"daily/{day_key}.json",
        }
        if reason is not None:
            day_entry["reason"] = reason
        day_entries.append(day_entry)
        current += timedelta(days=1)

    weekly_files: list[str] = []
    for week_key, payload in build_weekly(records, mode=source.mode, generated_at=generated_at):
        relative = f"weekly/{week_key}.json"
        _write_json(out / relative, payload)
        weekly_files.append(relative)

    index: dict[str, Any] = {
        "generated_at": generated_at,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "mode": source.mode,
        "dates": dates,
        "days": day_entries,
        "weekly": weekly_files,
        "totals": {
            "days": len(dates),
            "categories_ok": categories_ok,
            "categories_failed": categories_failed,
        },
    }
    _write_json(out / "index.json", index)
    return index


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fetch_garmin",
        description="抓取 Garmin 睡眠、身体电量、训练状态和 HRV，写成按天 JSON。",
    )
    parser.add_argument(
        "--from",
        dest="date_from",
        metavar="YYYY-MM-DD",
        help="起始日期（含），默认今天往前 6 天",
    )
    parser.add_argument(
        "--to",
        dest="date_to",
        metavar="YYYY-MM-DD",
        help="结束日期（含），默认今天",
    )
    parser.add_argument(
        "--week",
        metavar="YYYY-Www",
        help="只抓取该 ISO 周并输出周聚合",
    )
    parser.add_argument(
        "--out",
        default="var/health",
        metavar="DIR",
        help="输出目录，默认 var/health",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="交互登录并保存 token（登录后继续抓取）",
    )
    parser.add_argument(
        "--fixture",
        metavar="DIR",
        help="使用本地样例响应；不读取 token、不发网络请求",
    )
    parser.add_argument(
        "--save-raw",
        action="store_true",
        help="额外保存原始响应到 <out>/raw/",
    )
    parser.add_argument(
        "--cn",
        action="store_true",
        help="使用 Garmin 中国区域名（garmin.cn）",
    )
    return parser


def _login(cn: bool) -> tuple[str, Path] | int:
    try:
        email = input("Garmin email: ").strip()
        password = getpass.getpass("Garmin password: ")
    except (EOFError, KeyboardInterrupt):
        print("登录已取消。", file=sys.stderr)
        return 2
    if not email or not password:
        print("邮箱和密码不能为空。", file=sys.stderr)
        return 2
    try:
        return login_and_save(email, password, cn=cn)
    except HealthError as exc:
        print(f"登录失败：{exc}", file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.week and (args.date_from or args.date_to):
        parser.error("--week 不能与 --from/--to 同时使用")

    try:
        if args.week:
            start, end = _resolve_week(args.week)
        else:
            start, end = _resolve_range(args.date_from, args.date_to)
    except ValueError as exc:
        parser.error(str(exc))

    if args.login and args.fixture:
        parser.error("--login 与 --fixture 不能同时使用")

    source: HealthSource
    if args.fixture:
        fixture_root = Path(args.fixture).expanduser()
        if not fixture_root.is_dir():
            print(f"fixture 目录不存在：{fixture_root}", file=sys.stderr)
            return 2
        source = FixtureSource(fixture_root)
    else:
        token: str | None = None
        if args.login:
            login_result = _login(args.cn)
            if isinstance(login_result, int):
                return login_result
            token, saved_path = login_result
            print(f"token 已保存到 {saved_path}", file=sys.stderr)
        try:
            source = GarminHealthClient.from_token(token, cn=args.cn)
        except HealthError as exc:
            print(f"无法初始化 Garmin 客户端：{exc}", file=sys.stderr)
            return 2

    out = Path(args.out).expanduser()
    try:
        index = run_fetch(source, start, end, out, save_raw=args.save_raw)
    except (HealthError, OSError, ValueError) as exc:
        print(f"抓取失败：{format_error(exc)}", file=sys.stderr)
        return 2

    totals = index["totals"]
    print(
        f"Garmin 健康数据：{start.isoformat()} ~ {end.isoformat()}，"
        f"{totals['days']} 天，成功 {totals['categories_ok']} 项，"
        f"失败 {totals['categories_failed']} 项"
    )
    print(f"输出目录：{out.resolve()}")
    print(f"汇总文件：{(out / 'index.json').resolve()}")
    for relative in index.get("weekly", []):
        print(f"周聚合：{(out / relative).resolve()}")
    if totals["categories_ok"] == 0:
        print("没有取得任何健康数据，请检查 token、网络或 fixture。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
