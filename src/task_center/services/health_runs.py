"""Garmin run FIT parsing, weekly running dynamics and planner card write-back."""

from __future__ import annotations

import io
import json
import math
import os
import re
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

from task_center.services import planner
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import PlannerEntry
from task_center.weekutil import week_label, week_start

TOKEN_ENV = "TASK_CENTER_GARMIN_TOKEN"
TOKEN_ENV_ALIAS = "SELF_LOOP_GARMIN_TOKEN"
DEFAULT_TOKEN_PATH = "~/.config/garmin/token"
ACTIVITY_LIST_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity/{activity_id}"
PAGE_SIZE = 100
MAX_PAGES = 50

RUN_TAG = "life/运动"
RUN_BLOCK_START = "<!-- garmin:run -->"
RUN_BLOCK_END = "<!-- /garmin:run -->"
_RUN_BLOCK_RE = re.compile(
    re.escape(RUN_BLOCK_START) + r".*?" + re.escape(RUN_BLOCK_END),
    re.DOTALL,
)
_RUN_WORDS = ("跑步", "慢跑", "公里", "km")

SUMMARY_FIELDS = (
    "distance_km",
    "duration_seconds",
    "avg_pace_seconds_per_km",
    "avg_heart_rate",
    "max_heart_rate",
    "avg_cadence_spm",
    "calories",
    "elevation_gain_m",
)
DYNAMICS_FIELDS = (
    "gct_balance_percent",
    "gct_balance_left_percent",
    "gct_balance_right_percent",
    "gct_time_ms",
    "vertical_oscillation_mm",
    "vertical_ratio_percent",
    "step_length_mm",
)
SPLIT_FIELDS = (
    "distance_km",
    "duration_seconds",
    "avg_heart_rate",
    "avg_cadence_spm",
    "gct_balance_percent",
    "gct_time_ms",
    "vertical_oscillation_mm",
)

TREND_THRESHOLDS = {
    "gct_time": 0.3,
    "vertical_oscillation": 0.1,
    "gct_balance_deviation": 0.02,
}


class GarminRunsError(RuntimeError):
    """Base error for the Garmin run fetch tool."""


class RunTokenError(GarminRunsError):
    """Token is missing, unreadable, or invalid."""


class RunSourceError(GarminRunsError):
    """A Garmin activity list or FIT download could not be used."""


class RunFixtureError(GarminRunsError):
    """A local fixture is missing or malformed."""


def default_token_path() -> Path:
    return Path(DEFAULT_TOKEN_PATH).expanduser()


def load_garmin_token() -> str:
    """Load the same token used by the health fetch script."""

    env_value = (os.environ.get(TOKEN_ENV_ALIAS) or os.environ.get(TOKEN_ENV) or "").strip()
    if env_value:
        return env_value

    path = default_token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise RunTokenError(
            f"未找到 Garmin token：{path}。请先运行 scripts/health/fetch_garmin.py --login，"
            f"或设置 {TOKEN_ENV}。"
        ) from exc
    except OSError as exc:
        raise RunTokenError(f"无法读取 Garmin token：{path}（{exc}）") from exc
    if not token:
        raise RunTokenError(f"Garmin token 文件为空：{path}")
    return token


def _format_error(exc: BaseException) -> str:
    if isinstance(exc, GarminRunsError):
        return str(exc)
    response = getattr(getattr(exc, "error", None), "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return f"HTTP {status}"
    message = str(exc).strip() or exc.__class__.__name__
    message = re.sub(r"https?://\S+", "<url>", message)
    return message[:500]


class RunSource(Protocol):
    """The activity list and FIT download reads needed by the fetch loop."""

    mode: str

    def activity_page(
        self, start: date, end: date, offset: int, limit: int
    ) -> list[dict[str, Any]]: ...

    def download_fit(self, activity_id: str) -> bytes: ...


@dataclass(repr=False)
class GarminRunClient:
    client: Any
    mode: str = "live"

    @classmethod
    def from_token(cls, token: str | None = None, *, cn: bool = False) -> GarminRunClient:
        import garth

        resolved = token if token is not None else load_garmin_token()
        client = garth.Client()
        if cn:
            client.configure(domain="garmin.cn")
        try:
            client.loads(resolved)
        except Exception as exc:
            raise RunTokenError(f"无法加载 Garmin token：{_format_error(exc)}") from exc
        if cn:
            client.configure(domain="garmin.cn")
        return cls(client=client)

    def activity_page(
        self, start: date, end: date, offset: int, limit: int
    ) -> list[dict[str, Any]]:
        payload = self.client.connectapi(
            ACTIVITY_LIST_PATH,
            params={
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "start": offset,
                "limit": limit,
            },
        )
        if not isinstance(payload, list):
            raise RunSourceError("活动列表响应不是数组")
        return [item for item in payload if isinstance(item, dict)]

    def download_fit(self, activity_id: str) -> bytes:
        data = self.client.download(DOWNLOAD_PATH.format(activity_id=activity_id))
        if not isinstance(data, bytes):
            raise RunSourceError(f"活动 {activity_id} 的 FIT 下载响应不是二进制")
        return data


@dataclass
class FixtureRunSource:
    root: Path
    mode: str = "fixture"
    _activities: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        path = self.root / "activities.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise RunFixtureError(f"fixture file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise RunFixtureError(f"fixture JSON 无效：{path}（{exc}）") from exc
        if not isinstance(payload, list):
            raise RunFixtureError(f"fixture activities.json 必须是数组：{path}")
        self._activities = [item for item in payload if isinstance(item, dict)]

    def activity_page(
        self, start: date, end: date, offset: int, limit: int
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for activity in self._activities:
            day = activity_date(activity)
            if day is not None and start <= day <= end:
                matched.append(activity)
        matched.sort(key=lambda item: str(item.get("startTimeLocal") or ""))
        return matched[offset : offset + limit]

    def download_fit(self, activity_id: str) -> bytes:
        for suffix in (".fit", ".zip"):
            path = self.root / "fit" / f"{activity_id}{suffix}"
            if path.is_file():
                return path.read_bytes()
        raise RunFixtureError(f"fixture FIT 不存在：{activity_id}.fit/.zip")


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) and math.isfinite(float(value)):
        return float(value)
    return None


def _as_int(value: Any) -> int | None:
    number = _as_float(value)
    if number is None:
        return None
    return round(number)


def _as_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _first(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _mean(values: Iterable[float | None], *, digits: int | None = None) -> float | None:
    valid = [value for value in values if value is not None]
    if not valid:
        return None
    result = sum(valid) / len(valid)
    return round(result, digits) if digits is not None else result


def _mean_int(values: Iterable[int | None]) -> int | None:
    result = _mean([float(value) for value in values if value is not None])
    return round(result) if result is not None else None


def format_pace(seconds_per_km: float | None) -> str | None:
    if seconds_per_km is None or seconds_per_km <= 0:
        return None
    total = round(seconds_per_km)
    return f"{total // 60}'{total % 60:02d}\""


def format_duration(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0:
        return None
    total = round(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _parse_local_datetime(value: Any) -> datetime | None:
    text = _as_str(value)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return None


def _utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    text = _as_str(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso_local(value: datetime | None) -> str | None:
    return value.strftime("%Y-%m-%dT%H:%M:%S") if value is not None else None


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def activity_date(activity: dict[str, Any]) -> date | None:
    local = _parse_local_datetime(activity.get("startTimeLocal"))
    if local is not None:
        return local.date()
    gmt = _utc_datetime(activity.get("startTimeGMT"))
    return gmt.date() if gmt is not None else None


def activity_type_key(activity: dict[str, Any]) -> str:
    activity_type = activity.get("activityType")
    if isinstance(activity_type, dict):
        return str(activity_type.get("typeKey") or "")
    return ""


def is_running_activity(activity: dict[str, Any]) -> bool:
    key = activity_type_key(activity)
    return key == "running" or key.startswith("running") or key.endswith("_running")


def fetch_activities(source: RunSource, start: date, end: date) -> list[dict[str, Any]]:
    """Page through the activity search endpoint and filter running activities."""

    activities: list[dict[str, Any]] = []
    offset = 0
    for _ in range(MAX_PAGES):
        page = source.activity_page(start, end, offset, PAGE_SIZE)
        activities.extend(page)
        if len(page) < PAGE_SIZE:
            break
        offset += PAGE_SIZE

    running = [
        activity
        for activity in activities
        if is_running_activity(activity)
        and (day := activity_date(activity)) is not None
        and start <= day <= end
    ]
    running.sort(key=lambda item: str(item.get("startTimeLocal") or ""))
    return running


def _unzip_fit(data: bytes) -> bytes:
    if not data.startswith(b"PK"):
        return data
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [name for name in archive.namelist() if name.lower().endswith(".fit")]
            if not names:
                raise RunSourceError("FIT zip 内没有 .fit 文件")
            return archive.read(names[0])
    except zipfile.BadZipFile as exc:
        raise RunSourceError("FIT zip 无法解压") from exc


def parse_fit_bytes(data: bytes) -> dict[str, list[dict[str, Any]]]:
    """Decode a FIT zip/raw file into message-name keyed lists."""

    from garmin_fit_sdk import Decoder, Stream

    raw = _unzip_fit(data)
    try:
        messages, errors = Decoder(Stream.from_byte_array(bytearray(raw))).read()
    except Exception as exc:
        raise RunSourceError(f"FIT 解析失败：{_format_error(exc)}") from exc
    if not isinstance(messages, dict):
        raise RunSourceError("FIT 解析结果不是消息字典")
    typed: dict[str, list[dict[str, Any]]] = {}
    for key, value in messages.items():
        if isinstance(value, list):
            typed[str(key)] = [item for item in value if isinstance(item, dict)]
    if errors and not typed.get("session_mesgs") and not typed.get("record_mesgs"):
        raise RunSourceError(f"FIT 解析有错误：{'; '.join(str(item) for item in errors[:3])}")
    return typed


def _first_message(messages: dict[str, list[dict[str, Any]]], key: str) -> dict[str, Any]:
    values = messages.get(key) or []
    return values[0] if values else {}


def _cadence_spm(value: Any) -> int | None:
    number = _as_float(value)
    if number is None:
        return None
    if number <= 120:
        number *= 2
    return round(number)


def _balance(value: Any) -> tuple[float | None, float | None, float | None]:
    left = _as_float(value)
    if left is None:
        return None, None, None
    right = round(100.0 - left, 2)
    return round(left, 2), round(left, 2), right


def _timestamp(value: Any) -> datetime | None:
    return _utc_datetime(value)


def _missing(mapping: dict[str, Any], fields: Sequence[str]) -> list[str]:
    return [field for field in fields if mapping.get(field) is None]


def _split_payload(
    index: int,
    distance_m: float,
    duration_s: float | None,
    values: dict[str, Any],
) -> dict[str, Any]:
    distance_km = round(distance_m / 1000, 2)
    pace = duration_s / distance_km if duration_s is not None and distance_km > 0 else None
    payload: dict[str, Any] = {
        "index": index,
        "distance_km": distance_km,
        "duration_seconds": round(duration_s) if duration_s is not None else None,
        "pace_seconds_per_km": round(pace) if pace is not None else None,
        "pace": format_pace(pace),
        "avg_heart_rate": _mean_int(values.get("heart_rate", [])),
        "avg_cadence_spm": _mean_int(values.get("cadence", [])),
        "gct_balance_percent": _mean(values.get("stance_time_balance", []), digits=2),
        "gct_time_ms": _mean(values.get("stance_time", []), digits=1),
        "vertical_oscillation_mm": _mean(values.get("vertical_oscillation", []), digits=1),
    }
    payload["missing"] = _missing(payload, SPLIT_FIELDS)
    return payload


def _splits_from_records(
    records: Sequence[dict[str, Any]], total_distance: float | None
) -> list[dict[str, Any]]:
    points: list[tuple[datetime, float, dict[str, Any]]] = []
    for record in records:
        moment = _timestamp(record.get("timestamp"))
        distance = _as_float(record.get("distance"))
        if moment is not None and distance is not None and distance >= 0:
            points.append((moment, distance, record))
    if not points:
        return []
    points.sort(key=lambda item: item[0])

    last_distance = points[-1][1]
    total = total_distance if total_distance is not None and total_distance > 0 else last_distance
    if total <= 0:
        return []

    split_count = max(1, math.ceil(total / 1000))
    splits: list[dict[str, Any]] = []
    for index in range(split_count):
        low = index * 1000.0
        high = min((index + 1) * 1000.0, total)
        if index == split_count - 1:
            members = [point for point in points if low <= point[1] <= high]
        else:
            members = [point for point in points if low <= point[1] < high]
        if not members:
            continue
        start = members[0][0]
        if index < split_count - 1:
            later = [point for point in points if point[1] >= high]
            end = later[0][0] if later else members[-1][0]
        else:
            end = members[-1][0]
        duration = (end - start).total_seconds() if end > start else None
        values: dict[str, list[Any]] = {
            "heart_rate": [_as_int(record.get("heart_rate")) for _, _, record in members],
            "cadence": [_cadence_spm(record.get("cadence")) for _, _, record in members],
            "stance_time_balance": [
                _as_float(record.get("stance_time_balance")) for _, _, record in members
            ],
            "stance_time": [_as_float(record.get("stance_time")) for _, _, record in members],
            "vertical_oscillation": [
                _as_float(record.get("vertical_oscillation")) for _, _, record in members
            ],
        }
        splits.append(_split_payload(index + 1, high - low, duration, values))
    return splits


def _splits_from_laps(laps: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    splits: list[dict[str, Any]] = []
    for index, lap in enumerate(laps, start=1):
        distance = _as_float(lap.get("total_distance"))
        duration = _as_float(lap.get("total_timer_time"))
        if distance is None or distance <= 0:
            continue
        values: dict[str, list[Any]] = {
            "heart_rate": [_as_int(lap.get("avg_heart_rate"))],
            "cadence": [_cadence_spm(lap.get("avg_cadence"))],
            "stance_time_balance": [_as_float(lap.get("avg_stance_time_balance"))],
            "stance_time": [_as_float(lap.get("avg_stance_time"))],
            "vertical_oscillation": [_as_float(lap.get("avg_vertical_oscillation"))],
        }
        splits.append(_split_payload(index, distance, duration, values))
    return splits


def normalize_run(
    activity: dict[str, Any], messages: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """Turn one activity and its decoded FIT messages into the run JSON shape."""

    session = _first_message(messages, "session_mesgs")
    laps = messages.get("lap_mesgs") or []
    records = messages.get("record_mesgs") or []

    local_start = _parse_local_datetime(activity.get("startTimeLocal"))
    utc_start = _utc_datetime(_first(session.get("start_time"), activity.get("startTimeGMT")))
    if local_start is None and utc_start is not None:
        local_start = utc_start

    distance_m = _as_float(_first(session.get("total_distance"), activity.get("distance")))
    duration_s = _as_float(_first(session.get("total_timer_time"), activity.get("duration")))
    distance_km = round(distance_m / 1000, 2) if distance_m is not None else None
    pace = duration_s / distance_km if duration_s is not None and distance_km else None

    cadence = _cadence_spm(
        _first(
            session.get("avg_running_cadence"),
            session.get("avg_cadence"),
            activity.get("averageRunningCadenceInStepsPerMinute"),
        )
    )
    if cadence is None:
        # The activity list's cadence field is already steps per minute.
        cadence = _as_int(activity.get("averageRunningCadenceInStepsPerMinute"))

    balance_left, balance_left_copy, balance_right = _balance(
        session.get("avg_stance_time_balance")
    )
    dynamics = {
        "gct_balance_percent": balance_left,
        "gct_balance_left_percent": balance_left_copy,
        "gct_balance_right_percent": balance_right,
        "gct_time_ms": _as_float(session.get("avg_stance_time")),
        "vertical_oscillation_mm": _as_float(session.get("avg_vertical_oscillation")),
        "vertical_ratio_percent": _as_float(session.get("avg_vertical_ratio")),
        "step_length_mm": _as_float(session.get("avg_step_length")),
    }
    summary = {
        "distance_km": distance_km,
        "duration_seconds": round(duration_s) if duration_s is not None else None,
        "duration_text": format_duration(duration_s),
        "avg_pace_seconds_per_km": round(pace) if pace is not None else None,
        "avg_pace": format_pace(pace),
        "avg_heart_rate": _as_int(_first(session.get("avg_heart_rate"), activity.get("averageHR"))),
        "max_heart_rate": _as_int(_first(session.get("max_heart_rate"), activity.get("maxHR"))),
        "avg_cadence_spm": cadence,
        "calories": _as_int(_first(session.get("total_calories"), activity.get("calories"))),
        "elevation_gain_m": _as_int(
            _first(session.get("total_ascent"), activity.get("elevationGain"))
        ),
        "start_time": _iso_local(local_start),
    }

    splits = _splits_from_records(records, distance_m)
    basis: str | None = "km"
    if not splits and laps:
        splits = _splits_from_laps(laps)
        basis = "lap"
    if not splits:
        basis = None

    missing = _missing(summary, SUMMARY_FIELDS)
    missing.extend(_missing(dynamics, DYNAMICS_FIELDS))
    run_day = local_start.date() if local_start is not None else activity_date(activity)
    return {
        "activity_id": str(activity.get("activityId") or ""),
        "date": run_day.isoformat() if run_day is not None else None,
        "activity_type": activity_type_key(activity),
        "name": _as_str(activity.get("activityName")),
        "start_time": _iso_local(local_start),
        "start_time_utc": _iso_utc(utc_start),
        "summary": summary,
        "dynamics": dynamics,
        "splits": splits,
        "splits_basis": basis,
        "missing": missing,
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _valid(values: Iterable[float | None]) -> list[float]:
    return [value for value in values if value is not None]


def _weighted_mean(values: Sequence[Any], weights: Sequence[float], *, digits: int) -> float | None:
    pairs: list[tuple[float, float]] = []
    for value, weight in zip(values, weights, strict=False):
        number = _as_float(value)
        if number is None:
            continue
        pairs.append((number, weight if weight > 0 else 1.0))
    if not pairs:
        return None
    total_weight = sum(weight for _, weight in pairs)
    return round(sum(value * weight for value, weight in pairs) / total_weight, digits)


def _average_weights(runs: Sequence[dict[str, Any]]) -> tuple[list[float], str]:
    """Distance weights when every run has a distance; otherwise equal weights."""

    distances = [_as_float(run.get("summary", {}).get("distance_km")) for run in runs]
    if distances and all(distance is not None and distance > 0 for distance in distances):
        return [float(distance) for distance in distances if distance is not None], "distance"
    return [1.0 for _ in runs], "count"


def _trend(values: Iterable[float | None], threshold: float) -> tuple[str | None, float | None]:
    valid = _valid(values)
    if len(valid) < 2:
        return None, None
    slope = (valid[-1] - valid[0]) / (len(valid) - 1)
    if slope < -threshold:
        direction = "down"
    elif slope > threshold:
        direction = "up"
    else:
        direction = "flat"
    return direction, round(slope, 2)


def _run_balance_deviation(run: dict[str, Any]) -> float | None:
    left = _as_float(run.get("dynamics", {}).get("gct_balance_left_percent"))
    right = _as_float(run.get("dynamics", {}).get("gct_balance_right_percent"))
    if left is None or right is None:
        return None
    return abs(left - right)


def build_weekly_runs(runs: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        day_text = run.get("date")
        if not isinstance(day_text, str):
            continue
        try:
            day = date.fromisoformat(day_text)
        except ValueError:
            continue
        grouped.setdefault(week_label(day), []).append(run)

    weekly: dict[str, dict[str, Any]] = {}
    for week, week_runs in grouped.items():
        ordered = sorted(week_runs, key=lambda item: str(item.get("start_time") or ""))
        dynamics = [run.get("dynamics", {}) for run in ordered]
        weights, weighting = _average_weights(ordered)
        balances = [_as_float(item.get("gct_balance_left_percent")) for item in dynamics]
        right_balances = [_as_float(item.get("gct_balance_right_percent")) for item in dynamics]
        deviations = [_run_balance_deviation(run) for run in ordered]
        gct_direction, gct_slope = _trend(
            [_as_float(item.get("gct_time_ms")) for item in dynamics],
            TREND_THRESHOLDS["gct_time"],
        )
        vo_direction, vo_slope = _trend(
            [_as_float(item.get("vertical_oscillation_mm")) for item in dynamics],
            TREND_THRESHOLDS["vertical_oscillation"],
        )
        balance_direction, balance_slope = _trend(
            deviations, TREND_THRESHOLDS["gct_balance_deviation"]
        )
        distances = [_as_float(run.get("summary", {}).get("distance_km")) for run in ordered]
        weekly[week] = {
            "count": len(ordered),
            "total_distance_km": round(sum(_valid(distances)), 2) if _valid(distances) else None,
            "average_weighting": weighting,
            "avg_gct_balance_percent": _weighted_mean(balances, weights, digits=2),
            "avg_gct_balance_left_percent": _weighted_mean(balances, weights, digits=2),
            "avg_gct_balance_right_percent": _weighted_mean(right_balances, weights, digits=2),
            "avg_gct_balance_deviation_percent": _weighted_mean(deviations, weights, digits=2),
            "avg_gct_time_ms": _weighted_mean(
                [_as_float(item.get("gct_time_ms")) for item in dynamics],
                weights,
                digits=1,
            ),
            "avg_vertical_oscillation_mm": _weighted_mean(
                [_as_float(item.get("vertical_oscillation_mm")) for item in dynamics],
                weights,
                digits=1,
            ),
            "avg_vertical_ratio_percent": _weighted_mean(
                [_as_float(item.get("vertical_ratio_percent")) for item in dynamics],
                weights,
                digits=2,
            ),
            "avg_step_length_mm": _weighted_mean(
                [_as_float(item.get("step_length_mm")) for item in dynamics],
                weights,
                digits=1,
            ),
            "gct_time_trend": gct_direction,
            "gct_time_trend_per_run_ms": gct_slope,
            "vertical_oscillation_trend": vo_direction,
            "vertical_oscillation_trend_per_run_mm": vo_slope,
            "gct_balance_deviation_trend": balance_direction,
            "gct_balance_deviation_trend_per_run_percent": balance_slope,
            "activities": [
                {
                    "date": run.get("date"),
                    "activity_id": run.get("activity_id"),
                    "distance_km": run.get("summary", {}).get("distance_km"),
                }
                for run in ordered
            ],
        }
    return weekly


def merge_weekly_runs(out: Path, weekly_runs: dict[str, dict[str, Any]]) -> list[str]:
    """Add ``runs`` to existing weekly health files without touching other fields."""

    written: list[str] = []
    for week, runs in sorted(weekly_runs.items()):
        path = out / "weekly" / f"{week}.json"
        payload: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = {}
            if isinstance(loaded, dict):
                payload = loaded
        payload.setdefault("week", week)
        payload["runs"] = runs
        _write_json(path, payload)
        written.append(f"weekly/{week}.json")
    return written


def run_fetch(source: RunSource, start: date, end: date, out: Path) -> dict[str, Any]:
    """Fetch running activities, decode FIT files and write run/weekly JSON."""

    if start > end:
        raise ValueError("起始日期不能晚于结束日期")

    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    activity_count = 0
    try:
        activities = fetch_activities(source, start, end)
    except Exception as exc:
        raise RunSourceError(f"活动列表获取失败：{_format_error(exc)}") from exc
    activity_count = len(activities)

    for activity in activities:
        activity_id = str(activity.get("activityId") or "")
        if not activity_id:
            errors.append({"activity_id": None, "error": "活动缺少 activityId"})
            continue
        try:
            fit = source.download_fit(activity_id)
            messages = parse_fit_bytes(fit)
            run = normalize_run(activity, messages)
        except Exception as exc:
            errors.append({"activity_id": activity_id, "error": _format_error(exc)})
            continue
        if run.get("date") is None:
            fallback_day = activity_date(activity)
            if fallback_day is not None:
                run["date"] = fallback_day.isoformat()
        runs.append(run)

    runs.sort(key=lambda item: str(item.get("start_time") or ""))
    for run in runs:
        day = run.get("date") or "unknown"
        relative = f"runs/{day}-{run['activity_id']}.json"
        _write_json(out / relative, run)

    weekly = build_weekly_runs(runs)
    weekly_files = merge_weekly_runs(out, weekly)

    index = {
        "generated_at": generated_at,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "mode": source.mode,
        "activity_count": activity_count,
        "run_count": len(runs),
        "runs": [
            {
                "date": run.get("date"),
                "activity_id": run.get("activity_id"),
                "start_time": run.get("start_time"),
                "file": f"runs/{run.get('date') or 'unknown'}-{run['activity_id']}.json",
                "distance_km": run.get("summary", {}).get("distance_km"),
                "summary": run.get("summary"),
                "dynamics": run.get("dynamics"),
                "missing": run.get("missing", []),
            }
            for run in runs
        ],
        "weekly": weekly_files,
        "errors": errors,
    }
    _write_json(out / "runs" / "index.json", index)
    return index


def _number_text(value: Any, digits: int) -> str | None:
    number = _as_float(value)
    if number is None:
        return None
    if digits == 0:
        return str(round(number))
    return f"{number:.{digits}f}"


def _run_lines(run: dict[str, Any], *, with_time: bool) -> list[str]:
    summary = run.get("summary", {})
    dynamics = run.get("dynamics", {})
    prefix = ""
    if with_time:
        start = run.get("start_time")
        if isinstance(start, str) and "T" in start:
            prefix = f"{start.split('T', 1)[1][:5]} "

    first = ["跑步"]
    distance = _number_text(summary.get("distance_km"), 2)
    if distance is not None:
        first = [f"跑步 {distance} km"]
    pace = summary.get("avg_pace")
    if isinstance(pace, str):
        first.append(f"配速 {pace}")
    heart = _number_text(summary.get("avg_heart_rate"), 0)
    if heart is not None:
        first.append(f"心率 {heart}")

    second: list[str] = []
    left = _number_text(dynamics.get("gct_balance_left_percent"), 1)
    right = _number_text(dynamics.get("gct_balance_right_percent"), 1)
    total = _number_text(dynamics.get("gct_balance_percent"), 1)
    if total is not None and left is not None and right is not None:
        second.append(f"触地平衡 {total}%（左 {left} / 右 {right}）")
    gct = _number_text(dynamics.get("gct_time_ms"), 0)
    if gct is not None:
        second.append(f"触地时间 {gct}ms")
    vertical = _number_text(dynamics.get("vertical_oscillation_mm"), 1)
    if vertical is not None:
        second.append(f"垂直振幅 {vertical}mm")
    step = _number_text(dynamics.get("step_length_mm"), 0)
    if step is not None:
        second.append(f"步幅 {step}mm")
    cadence = _number_text(summary.get("avg_cadence_spm"), 0)
    if cadence is not None:
        second.append(f"步频 {cadence}")
    if not second:
        second.append("跑步动态未记录")

    return [f"{prefix}{' · '.join(first)}", " · ".join(second)]


def render_run_block(runs: Sequence[dict[str, Any]]) -> str:
    ordered = sorted(runs, key=lambda item: str(item.get("start_time") or ""))
    with_time = len(ordered) > 1
    lines = [RUN_BLOCK_START]
    for run in ordered:
        lines.extend(_run_lines(run, with_time=with_time))
    lines.append(RUN_BLOCK_END)
    return "\n".join(lines)


def replace_run_block(content: str, block: str) -> str:
    """Replace the machine block and leave every other character untouched."""

    matches = list(_RUN_BLOCK_RE.finditer(content))
    if matches:
        return content[: matches[0].start()] + block + content[matches[-1].end() :]
    stripped = content.rstrip()
    if not stripped:
        return block
    return f"{stripped}\n\n{block}"


def is_run_card(entry: PlannerEntry) -> bool:
    if entry.tag != RUN_TAG:
        return False
    lower = entry.content.lower()
    return RUN_BLOCK_START in entry.content or any(word in lower for word in _RUN_WORDS)


def _select_card(entries: Sequence[PlannerEntry]) -> PlannerEntry | None:
    candidates = [entry for entry in entries if is_run_card(entry)]
    if not candidates:
        return None
    with_marker = [entry for entry in candidates if RUN_BLOCK_START in entry.content]
    return (with_marker or candidates)[0]


def plan_card_updates(
    runs: Sequence[dict[str, Any]], entries: Sequence[PlannerEntry]
) -> list[dict[str, Any]]:
    """Compute card updates without touching the database."""

    by_day: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        day = run.get("date")
        if isinstance(day, str):
            by_day.setdefault(day, []).append(run)

    entries_by_day: dict[str, list[PlannerEntry]] = {}
    for entry in entries:
        entries_by_day.setdefault(entry.entry_date, []).append(entry)

    plans: list[dict[str, Any]] = []
    for day in sorted(by_day):
        card = _select_card(entries_by_day.get(day, []))
        block = render_run_block(by_day[day])
        original = card.content if card is not None else ""
        content = replace_run_block(original, block)
        if card is None:
            action = "create"
        elif content == original:
            action = "unchanged"
        else:
            action = "update"
        plans.append(
            {
                "date": day,
                "action": action,
                "entry_id": card.id if card is not None else None,
                "entry_date": card.entry_date if card is not None else day,
                "start_time": card.start_time if card is not None else None,
                "end_time": card.end_time if card is not None else None,
                "content": content,
                "activity_ids": [str(run.get("activity_id") or "") for run in by_day[day]],
            }
        )
    return plans


async def apply_card_updates(
    db: Database,
    plans: Sequence[dict[str, Any]],
    *,
    actor: AuthUser | None = None,
) -> list[dict[str, Any]]:
    """Apply planned card updates through the planner service."""

    results: list[dict[str, Any]] = []
    for plan in plans:
        action = str(plan["action"])
        if action == "unchanged":
            results.append(plan)
            continue
        if action == "update" and plan.get("entry_id"):
            await planner.update_entry(
                db,
                str(plan["entry_id"]),
                entry_date=str(plan["entry_date"]),
                tag=RUN_TAG,
                start_time=plan.get("start_time"),
                end_time=plan.get("end_time"),
                content=str(plan["content"]),
                actor=actor,
            )
        elif action == "create":
            await planner.create_entry(
                db,
                entry_date=str(plan["entry_date"]),
                tag=RUN_TAG,
                start_time=None,
                end_time=None,
                content=str(plan["content"]),
                actor=actor,
            )
        results.append(plan)
    return results


async def load_card_entries(
    db: Database,
    days: Sequence[date],
    *,
    actor: AuthUser | None = None,
) -> list[PlannerEntry]:
    """Load planner entries for the ISO weeks covering the given run days."""

    entries: list[PlannerEntry] = []
    seen: set[str] = set()
    for start in sorted({week_start(day) for day in days}):
        for entry in await planner.list_week_entries(db, start, actor=actor):
            if entry.id not in seen:
                seen.add(entry.id)
                entries.append(entry)
    return entries


def run_days(runs: Sequence[dict[str, Any]]) -> list[date]:
    days: list[date] = []
    for run in runs:
        text = run.get("date")
        if isinstance(text, str):
            try:
                days.append(date.fromisoformat(text))
            except ValueError:
                continue
    return days
