"""Garmin health data client and normalization helpers.

This module is intentionally independent from the SelfLoop runtime: it is
used by `scripts/health/fetch_garmin.py` and only reads/writes JSON files.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

TOKEN_ENV = "TASK_CENTER_GARMIN_TOKEN"
TOKEN_ENV_ALIAS = "SELF_LOOP_GARMIN_TOKEN"
DEFAULT_TOKEN_PATH = "~/.config/garmin/token"
SOCIAL_PROFILE_PATH = "/userprofile-service/socialProfile"
BODY_BATTERY_WINDOW_DAYS = 7

CATEGORIES = ("sleep", "body_battery", "training_status", "hrv")


class HealthError(RuntimeError):
    """Base error for the health fetch tool."""


class TokenError(HealthError):
    """Token is missing, unreadable, or invalid."""


class FixtureError(HealthError):
    """A local fixture is missing or malformed."""


class GarminRequestError(HealthError):
    """A Garmin request or response could not be used."""


def default_token_path() -> Path:
    """Return the default token path without creating it."""

    return Path(DEFAULT_TOKEN_PATH).expanduser()


def load_token() -> str:
    """Load a token from the environment or the default token file."""

    env_value = (os.environ.get(TOKEN_ENV_ALIAS) or os.environ.get(TOKEN_ENV) or "").strip()
    if env_value:
        return env_value

    path = default_token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise TokenError(
            f"未找到 Garmin token：{path}。请先运行 --login，或设置 {TOKEN_ENV}。"
        ) from exc
    except OSError as exc:
        raise TokenError(f"无法读取 Garmin token：{path}（{exc}）") from exc

    if not token:
        raise TokenError(f"Garmin token 文件为空：{path}")
    return token


def save_token(token: str, path: Path | None = None) -> Path:
    """Write a token atomically with owner-only permissions."""

    target = path or default_token_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        temporary.write_text(f"{token.strip()}\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(target)
        target.chmod(0o600)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise TokenError(f"无法写入 Garmin token：{target}（{exc}）") from exc
    return target


def login_and_save(
    email: str,
    password: str,
    *,
    cn: bool = False,
    path: Path | None = None,
) -> tuple[str, Path]:
    """Run an interactive Garmin login and persist the resulting token."""

    import garth

    client = garth.Client()
    if cn:
        client.configure(domain="garmin.cn")
    try:
        client.login(email, password)
    except Exception as exc:
        raise TokenError(f"Garmin 登录失败：{format_error(exc)}") from exc

    token = client.dumps()
    saved_path = save_token(token, path)
    return token, saved_path


def format_error(exc: BaseException) -> str:
    """Return a short, token-free error description for output files."""

    if isinstance(exc, HealthError):
        return str(exc)

    response = getattr(getattr(exc, "error", None), "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return f"HTTP {status}"

    message = str(exc).strip() or exc.__class__.__name__
    message = re.sub(r"https?://\S+", "<url>", message)
    return message[:500]


def _username_from_token(token: str) -> str | None:
    """Best-effort username extraction for garth token payloads."""

    try:
        decoded: Any = json.loads(base64.b64decode(token))
    except (TypeError, ValueError):
        return None

    items = decoded if isinstance(decoded, list) else [decoded]
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("userName", "displayName", "username"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def create_garth_client(*, cn: bool = False) -> Any:
    """Create an isolated garth client (imported lazily for fixture mode)."""

    import garth

    client = garth.Client()
    if cn:
        client.configure(domain="garmin.cn")
    return client


def sleep_path(display_name: str, day: date) -> str:
    encoded = quote(display_name, safe="")
    return f"/wellness-service/wellness/dailySleepData/{encoded}"


def sleep_params(day: date) -> dict[str, str | int]:
    return {"date": day.isoformat(), "nonSleepBufferMinutes": 60}


def body_battery_path() -> str:
    return "/wellness-service/wellness/bodyBattery/reports/daily"


def body_battery_params(start: date, end: date) -> dict[str, str]:
    return {"startDate": start.isoformat(), "endDate": end.isoformat()}


def body_battery_windows(
    start: date, end: date, *, window_days: int = BODY_BATTERY_WINDOW_DAYS
) -> list[tuple[date, date]]:
    """Split a date range into body battery request windows.

    Garmin rejects long body battery date ranges (a 35-day request returns HTTP
    400), so requests are capped at BODY_BATTERY_WINDOW_DAYS days.
    """

    if window_days < 1:
        raise ValueError("window_days 必须大于 0")
    if start > end:
        return []
    windows: list[tuple[date, date]] = []
    current = start
    while current <= end:
        window_end = min(current + timedelta(days=window_days - 1), end)
        windows.append((current, window_end))
        current = window_end + timedelta(days=1)
    return windows


def training_status_path(day: date) -> str:
    return f"/metrics-service/metrics/trainingstatus/aggregated/{day.isoformat()}"


def hrv_path(day: date) -> str:
    return f"/hrv-service/hrv/{day.isoformat()}"


class HealthSource(Protocol):
    """The four data reads needed by the fetch loop."""

    mode: str

    def sleep(self, day: date) -> Any: ...

    def body_battery(self, start: date, end: date) -> Any: ...

    def training_status(self, day: date) -> Any: ...

    def hrv(self, day: date) -> Any: ...


@dataclass(repr=False)
class GarminHealthClient:
    client: Any
    token: str | None = None
    mode: str = "live"
    _display_name: str | None = None
    _display_name_error: str | None = None

    @classmethod
    def from_token(cls, token: str | None = None, *, cn: bool = False) -> GarminHealthClient:
        resolved = token if token is not None else load_token()
        client = create_garth_client(cn=cn)
        try:
            client.loads(resolved)
        except Exception as exc:
            raise TokenError(f"无法加载 Garmin token：{format_error(exc)}") from exc
        if cn:
            client.configure(domain="garmin.cn")
        return cls(client=client, token=resolved)

    def display_name(self) -> str:
        if self._display_name is not None:
            return self._display_name
        if self._display_name_error is not None:
            raise GarminRequestError(self._display_name_error)

        try:
            profile = self.client.connectapi(SOCIAL_PROFILE_PATH)
        except Exception as exc:
            fallback = self._fallback_username()
            if fallback:
                self._display_name = fallback
                return fallback
            self._display_name_error = f"无法获取 displayName（socialProfile）：{format_error(exc)}"
            raise GarminRequestError(self._display_name_error) from exc

        if not isinstance(profile, dict):
            fallback = self._fallback_username()
            if fallback:
                self._display_name = fallback
                return fallback
            self._display_name_error = "socialProfile 响应不是对象，无法获取 displayName"
            raise GarminRequestError(self._display_name_error)

        display_name = profile.get("displayName") or profile.get("userName")
        if not isinstance(display_name, str) or not display_name.strip():
            fallback = self._fallback_username()
            if fallback:
                self._display_name = fallback
                return fallback
            self._display_name_error = "socialProfile 缺少 displayName"
            raise GarminRequestError(self._display_name_error)

        self._display_name = display_name.strip()
        return self._display_name

    def _fallback_username(self) -> str | None:
        return _username_from_token(self.token or "") or self._client_username()

    def _client_username(self) -> str | None:
        try:
            value = self.client.username
        except Exception:
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None

    def sleep(self, day: date) -> Any:
        return self.client.connectapi(
            sleep_path(self.display_name(), day), params=sleep_params(day)
        )

    def body_battery(self, start: date, end: date) -> Any:
        return self.client.connectapi(body_battery_path(), params=body_battery_params(start, end))

    def training_status(self, day: date) -> Any:
        return self.client.connectapi(training_status_path(day))

    def hrv(self, day: date) -> Any:
        return self.client.connectapi(hrv_path(day))


@dataclass
class FixtureSource:
    root: Path
    mode: str = "fixture"
    display_name: str | None = None

    def __post_init__(self) -> None:
        profile_path = self.root / "profile.json"
        if not profile_path.exists():
            return
        profile = self._read_json(profile_path)
        if isinstance(profile, dict):
            value = profile.get("displayName") or profile.get("userName")
            if isinstance(value, str) and value.strip():
                self.display_name = value.strip()

    def _read_json(self, path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise FixtureError(f"fixture file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise FixtureError(f"fixture JSON 无效：{path}（{exc}）") from exc

    def sleep(self, day: date) -> Any:
        return self._read_json(self.root / "sleep" / f"{day.isoformat()}.json")

    def body_battery(self, start: date, end: date) -> Any:
        combined = self.root / "body_battery.json"
        if combined.exists():
            value = self._read_json(combined)
            combined_entries = value if isinstance(value, list) else [value]
            filtered: list[Any] = []
            for entry in combined_entries:
                candidate = _as_dict(entry)
                entry_date = _get(candidate, "date", "calendarDate", "calendar_date")
                if isinstance(entry_date, str):
                    try:
                        parsed = date.fromisoformat(entry_date)
                    except ValueError:
                        continue
                    if not start <= parsed <= end:
                        continue
                filtered.append(entry)
            return filtered

        entries: list[Any] = []
        current = start
        while current <= end:
            path = self.root / "body_battery" / f"{current.isoformat()}.json"
            if path.exists():
                value = self._read_json(path)
                if isinstance(value, list):
                    entries.extend(value)
                else:
                    entries.append(value)
            current += timedelta(days=1)
        if not entries:
            raise FixtureError(
                f"fixture file not found: {combined} 或 body_battery/YYYY-MM-DD.json"
            )
        return entries

    def training_status(self, day: date) -> Any:
        return self._read_json(self.root / "training_status" / f"{day.isoformat()}.json")

    def hrv(self, day: date) -> Any:
        return self._read_json(self.root / "hrv" / f"{day.isoformat()}.json")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _get(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def _nested(mapping: Any, *keys: str) -> Any:
    current: Any = mapping
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value)
    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _as_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _minutes(seconds: Any) -> int | None:
    value = _as_int(seconds)
    if value is None:
        return None
    return round(value / 60)


def _wallclock_from_epoch_ms(value: Any) -> str | None:
    milliseconds = _as_int(value)
    if milliseconds is None:
        return None
    try:
        moment = datetime.fromtimestamp(milliseconds / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _utc_from_epoch_ms(value: Any) -> str | None:
    wallclock = _wallclock_from_epoch_ms(value)
    return f"{wallclock}Z" if wallclock else None


def _humanize_feedback(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"_\d+$", "", value.strip())
    if not cleaned:
        return None
    words = cleaned.replace("_", " ").replace("-", " ").split()
    return " ".join(
        word if len(word) <= 3 and word.isupper() else word.capitalize() for word in words
    )


def normalize_sleep(payload: Any) -> dict[str, Any]:
    dto = _as_dict(_get(_as_dict(payload), "dailySleepDTO", "daily_sleep_dto"))
    score = _nested(dto, "sleepScores", "overall", "value")
    if score is None:
        overall = _nested(dto, "sleepScores", "overall")
        score = _as_int(overall)
    if score is None:
        score = _get(dto, "sleepScore", "sleep_score")

    return {
        "total_minutes": _minutes(_get(dto, "sleepTimeSeconds", "sleep_time_seconds")),
        "score": _as_int(score),
        "deep_minutes": _minutes(_get(dto, "deepSleepSeconds", "deep_sleep_seconds")),
        "light_minutes": _minutes(_get(dto, "lightSleepSeconds", "light_sleep_seconds")),
        "rem_minutes": _minutes(_get(dto, "remSleepSeconds", "rem_sleep_seconds")),
        "awake_minutes": _minutes(_get(dto, "awakeSleepSeconds", "awake_sleep_seconds")),
        "start": _wallclock_from_epoch_ms(
            _get(dto, "sleepStartTimestampLocal", "sleep_start_timestamp_local")
        ),
        "end": _wallclock_from_epoch_ms(
            _get(dto, "sleepEndTimestampLocal", "sleep_end_timestamp_local")
        ),
        "start_utc": _utc_from_epoch_ms(
            _get(dto, "sleepStartTimestampGMT", "sleep_start_timestamp_gmt")
        ),
        "end_utc": _utc_from_epoch_ms(_get(dto, "sleepEndTimestampGMT", "sleep_end_timestamp_gmt")),
    }


def _battery_level(value: Any) -> int | None:
    if isinstance(value, dict):
        return _as_int(_get(value, "bodyBatteryLevel", "level", "value"))
    if isinstance(value, list) and len(value) >= 2:
        return _as_int(value[1])
    return None


def normalize_body_battery(payload: Any, day: date) -> dict[str, Any]:
    entries = payload if isinstance(payload, list) else [payload]
    day_key = day.isoformat()
    entry: dict[str, Any] | None = None
    for item in entries:
        candidate = _as_dict(item)
        if _get(candidate, "date", "calendarDate", "calendar_date") == day_key:
            entry = candidate
            break

    if entry is None:
        return {"max": None, "min": None, "charged": None, "drained": None}

    levels = [
        level
        for level in (
            _battery_level(item)
            for item in _as_list(_get(entry, "bodyBatteryValuesArray", "bodyBatteryValues"))
        )
        if level is not None
    ]
    measured_max = max(levels) if levels else None
    measured_min = min(levels) if levels else None

    return {
        "max": _as_int(
            _first_not_none(
                _get(entry, "bodyBatteryHighestValue", "highest", "max"),
                measured_max,
            )
        ),
        "min": _as_int(
            _first_not_none(
                _get(entry, "bodyBatteryLowestValue", "lowest", "min"),
                measured_min,
            )
        ),
        "charged": _as_int(_get(entry, "charged", "bodyBatteryChargedValue", "chargedValue")),
        "drained": _as_int(_get(entry, "drained", "bodyBatteryDrainedValue", "drainedValue")),
    }


def _training_entries(payload: Any) -> list[dict[str, Any]]:
    latest = _nested(payload, "mostRecentTrainingStatus", "latestTrainingStatusData")
    if not isinstance(latest, dict):
        latest = _nested(
            payload,
            "mostRecentTrainingStatus",
            "payload",
            "latestTrainingStatusData",
        )
    if not isinstance(latest, dict):
        latest = _nested(payload, "latestTrainingStatusData")

    entries: list[dict[str, Any]] = []
    if isinstance(latest, dict):
        for key, entry in latest.items():
            if not isinstance(entry, dict):
                continue
            candidate = dict(entry)
            if candidate.get("deviceId") is None:
                candidate["deviceId"] = key
            entries.append(candidate)
    elif isinstance(latest, list):
        entries = [entry for entry in latest if isinstance(entry, dict)]

    if entries:
        return entries

    if isinstance(payload, dict) and any(
        key in payload
        for key in (
            "trainingStatus",
            "trainingStatusFeedbackPhrase",
            "trainingStatusPhrase",
            "weeklyTrainingLoad",
        )
    ):
        return [payload]

    found = _search_training_entry(payload)
    return [found] if found is not None else []


def _search_training_entry(node: Any) -> dict[str, Any] | None:
    if isinstance(node, dict):
        if any(
            key in node
            for key in ("trainingStatus", "trainingStatusFeedbackPhrase", "weeklyTrainingLoad")
        ):
            return node
        for value in node.values():
            found = _search_training_entry(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _search_training_entry(value)
            if found is not None:
                return found
    return None


def _device_id(entry: dict[str, Any]) -> int:
    value = entry.get("deviceId")
    if isinstance(value, str) and value.isdigit():
        return int(value)
    parsed = _as_int(value)
    return parsed if parsed is not None else -1


def select_training_entry(payload: Any) -> dict[str, Any]:
    """Pick the primary training device, otherwise the largest device id."""

    entries = _training_entries(payload)
    if not entries:
        return {}
    for entry in entries:
        if entry.get("primaryTrainingDevice") is True:
            return entry
    return max(entries, key=_device_id)


def _load_band(
    weekly_load: int | None, tunnel_min: int | None, tunnel_max: int | None
) -> str | None:
    if weekly_load is None or tunnel_min is None or tunnel_max is None:
        return None
    if weekly_load < tunnel_min:
        return "below"
    if weekly_load > tunnel_max:
        return "above"
    return "in_range"


def normalize_training_status(payload: Any) -> dict[str, Any]:
    entry = select_training_entry(payload)
    weekly_load = _as_int(_get(entry, "weeklyTrainingLoad", "weekly_training_load"))
    tunnel_min = _as_int(_get(entry, "loadTunnelMin", "load_tunnel_min"))
    tunnel_max = _as_int(_get(entry, "loadTunnelMax", "load_tunnel_max"))

    vo2_root = _first_not_none(
        _get(_as_dict(payload), "mostRecentVO2Max"),
        _get(_as_dict(payload), "most_recent_vo2_max"),
    )
    vo2_data = _as_dict(vo2_root)
    generic = _as_dict(_get(vo2_data, "generic"))
    vo2_max = _as_float(
        _first_not_none(
            _get(generic, "vo2MaxPreciseValue", "vo2MaxValue"),
            _get(vo2_data, "vo2MaxPreciseValue", "vo2MaxValue"),
            _get(entry, "vo2MaxPreciseValue", "vo2MaxValue"),
        )
    )
    fitness_age = _as_int(
        _first_not_none(
            _get(generic, "fitnessAge", "fitness_age"),
            _get(vo2_data, "fitnessAge", "fitness_age"),
            _get(entry, "fitnessAge", "fitness_age"),
        )
    )

    return {
        "weekly_load": weekly_load,
        "load_tunnel_min": tunnel_min,
        "load_tunnel_max": tunnel_max,
        "load_level_trend": _as_int(_get(entry, "loadLevelTrend", "load_level_trend")),
        "fitness_trend": _as_int(_get(entry, "fitnessTrend", "fitness_trend")),
        "training_status_code": _as_int(_get(entry, "trainingStatus", "training_status")),
        "feedback_phrase": _as_str(
            _get(entry, "trainingStatusFeedbackPhrase", "training_status_feedback_phrase")
        ),
        "load_band": _load_band(weekly_load, tunnel_min, tunnel_max),
        "vo2_max": vo2_max,
        "fitness_age": fitness_age,
    }


def normalize_hrv(payload: Any) -> dict[str, Any]:
    root = _as_dict(payload)
    data = _as_dict(_get(root, "hrvData", "hrv_data")) or root
    summary = _as_dict(_get(data, "hrvSummary", "hrv_summary"))
    chunk = summary or data
    status = _as_str(_get(chunk, "status"))
    if status is None:
        status = _humanize_feedback(_as_str(_get(chunk, "feedbackPhrase", "feedback_phrase")))
    return {
        "night_avg": _as_int(
            _first_not_none(
                _get(chunk, "lastNightAvg", "last_night_avg"),
                _get(data, "lastNightAvg", "last_night_avg"),
            )
        ),
        "weekly_avg": _as_int(
            _first_not_none(
                _get(chunk, "weeklyAvg", "weekly_avg"),
                _get(data, "weeklyAvg", "weekly_avg"),
            )
        ),
        "status": status,
    }


NORMALIZERS: dict[str, Callable[..., dict[str, Any]]] = {
    "sleep": normalize_sleep,
    "body_battery": normalize_body_battery,
    "training_status": normalize_training_status,
    "hrv": normalize_hrv,
}

CATEGORY_VALUE_KEYS: dict[str, tuple[str, ...]] = {
    "sleep": (
        "total_minutes",
        "score",
        "deep_minutes",
        "light_minutes",
        "rem_minutes",
        "awake_minutes",
    ),
    "body_battery": ("max", "min", "charged", "drained"),
    "training_status": (
        "weekly_load",
        "load_tunnel_min",
        "load_tunnel_max",
        "load_level_trend",
        "fitness_trend",
        "training_status_code",
        "feedback_phrase",
        "load_band",
        "vo2_max",
        "fitness_age",
    ),
    "hrv": ("night_avg", "weekly_avg", "status"),
}


def category_has_data(category: str, value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return any(value.get(key) is not None for key in CATEGORY_VALUE_KEYS[category])


def missing_fields(category: str, value: Any) -> list[str]:
    if category == "sleep" and isinstance(value, dict) and value.get("score") is None:
        return ["sleep_score"]
    return []
