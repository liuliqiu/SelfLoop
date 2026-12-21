"""Garmin weekly health data used by planner summaries."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

HEALTH_APPEND_HEADING = "## 本周健康（Garmin）"
_HEALTH_HEADING_RE = re.compile(r"^##\s+本周健康（Garmin）\s*$", re.MULTILINE)
_HEALTH_SECTION_RE = re.compile(
    r"\n*##\s+本周健康（Garmin）\s*\n.*?(?=\n##\s|\Z)",
    re.DOTALL,
)
_HEALTH_WEEK_DATA_LINE_RE = re.compile(
    r"^- (健康数据:|平均睡眠:|睡眠分段:|体电量:|训练负荷:|VO2max:|健康数据缺失项:"
    r"|跑步动态:|跑步步幅/垂直比率:).*$",
    re.MULTILINE,
)
MISSING_LABELS = {
    "sleep": "睡眠",
    "sleep_score": "睡眠分",
    "body_battery": "体电量",
    "training_status": "训练状态",
    "hrv": "HRV",
}


def load_week_health(weekly_dir: Path, week: str) -> dict[str, Any] | None:
    """Load ``weekly/<ISO week>.json``; missing or invalid files count as absent."""

    path = weekly_dir / f"{week}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("无法读取健康周数据 %s: %s", path, exc)
        return None
    if not isinstance(payload, dict):
        LOGGER.warning("健康周数据不是对象: %s", path)
        return None
    return payload


def has_health_append_section(content: str) -> bool:
    return _HEALTH_HEADING_RE.search(content) is not None


def strip_health_sections(content: str) -> str:
    """Remove Garmin health blocks before building parent summaries."""

    cleaned = _HEALTH_SECTION_RE.sub("", content)
    cleaned = _HEALTH_WEEK_DATA_LINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return f"{cleaned}\n" if cleaned else ""


def _section(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _int_text(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "未记录"
    return str(round(number))


def _vo2_text(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "未记录"
    return f"{number:.1f}"


def _minutes_text(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "未记录"
    total = max(0, round(number))
    return f"{total // 60}h{total % 60:02d}（{total} 分钟）"


def _segment_text(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "未记录"
    return f"{round(number)} 分"


def _segments_text(payload: dict[str, Any], *, suffix: str = "（周均）") -> str:
    sleep = _section(payload, "sleep")
    deep = _segment_text(sleep.get("avg_deep_minutes"))
    rem = _segment_text(sleep.get("avg_rem_minutes"))
    return f"深睡 {deep} / REM {rem}{suffix}"


def _sleep_append_text(payload: dict[str, Any]) -> str:
    sleep = _section(payload, "sleep")
    number = _number(sleep.get("avg_total_minutes"))
    if number is None:
        return "未记录"
    total = max(0, round(number))
    return f"{total // 60}h{total % 60:02d}（{total} 分钟，{_segments_text(payload, suffix='')}）"


def _body_battery_text(payload: dict[str, Any], *, short_min: bool = False) -> str:
    battery = _section(payload, "body_battery")
    high = _number(battery.get("avg_max"))
    low = _number(battery.get("avg_min"))
    week_min = _number(battery.get("week_min"))
    if high is None and low is None and week_min is None:
        return "未记录"
    low_label = "最低" if short_min else "日均最低"
    return (
        f"日均最高 {_int_text(high)} / {low_label} {_int_text(low)}，周内最低 {_int_text(week_min)}"
    )


def _training_text(payload: dict[str, Any], *, short_range: bool = False) -> str:
    training = _section(payload, "training_status")
    load = _number(training.get("weekly_load_total"))
    low = _number(training.get("load_tunnel_min"))
    high = _number(training.get("load_tunnel_max"))
    if load is None and low is None and high is None:
        return "未记录"
    range_text = "未记录" if low is None or high is None else f"{_int_text(low)}-{_int_text(high)}"
    label = "区间" if short_range else "合适区间"
    return f"{_int_text(load)}（{label} {range_text}）"


def _vo2_age_text(payload: dict[str, Any], *, parenthesized: bool = True) -> str:
    training = _section(payload, "training_status")
    vo2_value = training.get("vo2_max_latest")
    age_value = training.get("fitness_age_latest")
    if _number(vo2_value) is None and _number(age_value) is None:
        return "未记录"
    vo2 = _vo2_text(vo2_value)
    age = _int_text(age_value)
    if parenthesized:
        return f"{vo2}（体能年龄 {age}）"
    return f"{vo2}，体能年龄 {age}"


def _missing_labels(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("missing")
    if not isinstance(raw, list):
        return []
    labels: list[str] = []
    for item in raw:
        label = MISSING_LABELS.get(str(item))
        if label is not None and label not in labels:
            labels.append(label)
    return labels


def _missing_text(payload: dict[str, Any]) -> str:
    labels = _missing_labels(payload)
    return "、".join(labels) if labels else "无"


def render_week_data_health_lines(payload: dict[str, Any] | None) -> list[str]:
    """Render health lines appended at the end of ``## 本周数据``."""

    if payload is None:
        return ["- 健康数据: 未记录"]
    sleep = _section(payload, "sleep")
    return [
        f"- 平均睡眠: {_minutes_text(sleep.get('avg_total_minutes'))}",
        f"- 睡眠分段: {_segments_text(payload)}",
        f"- 体电量: {_body_battery_text(payload)}",
        f"- 训练负荷: {_training_text(payload)}",
        f"- VO2max: {_vo2_age_text(payload)}",
        f"- 健康数据缺失项: {_missing_text(payload)}",
    ]


def _run_section(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload.get("runs")
    return value if isinstance(value, dict) else {}


def _one_decimal(value: Any) -> str:
    number = _number(value)
    return "未记录" if number is None else f"{number:.1f}"


def _int_number(value: Any) -> str:
    number = _number(value)
    return "未记录" if number is None else str(round(number))


def _run_balance_text(runs: dict[str, Any]) -> str:
    left = _number(runs.get("avg_gct_balance_left_percent"))
    right = _number(runs.get("avg_gct_balance_right_percent"))
    total = _number(runs.get("avg_gct_balance_percent"))
    if left is None or right is None:
        return f"触地平衡 {_one_decimal(total)}%" if total is not None else "触地平衡 未记录"
    center = total if total is not None else left
    return f"触地平衡 {center:.1f}%（左 {left:.1f} / 右 {right:.1f}）"


def render_week_data_run_lines(payload: dict[str, Any] | None) -> list[str]:
    """Render running-dynamics lines after the Garmin health lines."""

    if payload is None:
        return ["- 跑步动态: 未记录"]
    runs = _run_section(payload)
    count = runs.get("count")
    if not runs or (isinstance(count, int | float) and not isinstance(count, bool) and count <= 0):
        return ["- 跑步动态: 未记录"]

    dynamics_values = [
        runs.get("avg_gct_balance_left_percent"),
        runs.get("avg_gct_balance_right_percent"),
        runs.get("avg_gct_time_ms"),
        runs.get("avg_vertical_oscillation_mm"),
        runs.get("avg_step_length_mm"),
        runs.get("avg_vertical_ratio_percent"),
    ]
    if all(_number(value) is None for value in dynamics_values):
        return ["- 跑步动态: 未记录"]

    return [
        f"- 跑步动态: {_run_balance_text(runs)}"
        f"· 触地时间 {_int_number(runs.get('avg_gct_time_ms'))} ms"
        f" · 垂直振幅 {_one_decimal(runs.get('avg_vertical_oscillation_mm'))} mm",
        f"- 跑步步幅/垂直比率: 步幅 {_int_number(runs.get('avg_step_length_mm'))} mm"
        f" · 垂直比率 {_one_decimal(runs.get('avg_vertical_ratio_percent'))}%（周均）",
    ]


def render_append_section(payload: dict[str, Any] | None) -> str:
    """Render the historical append section used by ``task-center health append``."""

    if payload is None:
        body = ["- 未记录: 全部"]
    else:
        body = [
            f"- 平均睡眠: {_sleep_append_text(payload)}",
            f"- 体电量: {_body_battery_text(payload, short_min=True)}",
            f"- 训练负荷: {_training_text(payload, short_range=True)}",
            f"- VO2max: {_vo2_age_text(payload, parenthesized=False)}",
            f"- 未记录: {_missing_text(payload)}",
        ]
    body.extend(render_week_data_run_lines(payload))
    return "\n".join([HEALTH_APPEND_HEADING, "", *body]).rstrip() + "\n"


def replace_health_append_section(content: str, section: str) -> str:
    """Replace only ``## 本周健康（Garmin）`` up to the next H2 heading."""

    heading = _HEALTH_HEADING_RE.search(content)
    if heading is None:
        return content
    next_heading = re.compile(r"^##\s+", re.MULTILINE).search(content, heading.end())
    end = next_heading.start() if next_heading is not None else len(content)
    old_section = content[heading.start() : end]
    trailing = old_section[len(old_section.rstrip("\n")) :]
    replacement = section.rstrip("\n") + (trailing or "\n")
    return content[: heading.start()] + replacement + content[end:]
