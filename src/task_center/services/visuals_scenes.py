"""Pure converters from weekly planner metrics to imagekit scene JSON.

The visuals page is deliberately independent from weekly summary generation:
this module only maps already-collected metrics to the ``combo``, ``counts``
and ``trend`` templates documented in imagekit's ``docs/SCHEMA.md``.  Missing
values stay ``None`` so imagekit can draw its explicit "未记录" placeholders.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Any

DEFAULT_WEEKS = 5
MIN_WEEKS = 3
MAX_WEEKS = 12

CANVAS_WINDOW = {"width": 1200, "height": 840, "background": "paper"}
CANVAS_COUNTS = {"width": 1200, "height": 800, "background": "paper"}


@dataclass(frozen=True)
class WeekMetrics:
    """One ISO week's deterministic metrics, all values already formatted as data."""

    week: str
    start: date
    end: date
    weight_kg: float | None = None
    previous_weight_kg: float | None = None
    weight_delta_kg: float | None = None
    run_km: float | None = None
    run_count: int | None = None
    strength_count: int | None = None
    commute_km: float | None = None
    work_days: int | None = None
    work_items: dict[str, int] | None = None

    def fingerprint(self) -> dict[str, Any]:
        """Return the canonical payload used for cache invalidation."""
        return {
            "week": self.week,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "weight_kg": self.weight_kg,
            "previous_weight_kg": self.previous_weight_kg,
            "weight_delta_kg": self.weight_delta_kg,
            "run_km": self.run_km,
            "run_count": self.run_count,
            "strength_count": self.strength_count,
            "commute_km": self.commute_km,
            "work_days": self.work_days,
            "work_items": self.work_items,
        }

    def missing_labels(self) -> list[str]:
        missing: list[str] = []
        if self.weight_kg is None:
            missing.append("体重")
        if self.run_km is None:
            missing.append("跑步里程")
        if self.run_count is None:
            missing.append("跑步次数")
        if self.strength_count is None:
            missing.append("力量次数")
        if self.commute_km is None:
            missing.append("上班行程")
        if self.work_days is None:
            missing.append("工作天数")
        return missing


@dataclass(frozen=True)
class VisualSpec:
    """One scene to render plus its cache key and target directory."""

    key: str
    directory: str
    image_id: str
    scene: dict[str, Any]
    cache_key: str

    @property
    def image_relpath(self) -> str:
        return f"{self.directory}/{self.image_id}.png"

    @property
    def title(self) -> str:
        meta = self.scene.get("meta", {})
        if isinstance(meta, dict):
            return str(meta.get("title") or self.image_id)
        return self.image_id


@dataclass(frozen=True)
class VisualPlan:
    """The two window scenes for one page request."""

    weeks: tuple[WeekMetrics, ...]
    window_specs: tuple[VisualSpec, ...]

    @property
    def specs(self) -> tuple[VisualSpec, ...]:
        return self.window_specs

    @property
    def window(self) -> str:
        return self.weeks[-1].week


def metrics_hash(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def format_number(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def display_metric(value: float | int | None, unit: str = "") -> str:
    if value is None:
        return "未记录"
    text = str(value) if isinstance(value, int) else format_number(float(value))
    return f"{text} {unit}".rstrip() if unit else text


def display_delta(value: float | None) -> str:
    if value is None:
        return "未记录"
    if value == 0:
        return "0 kg"
    sign = "+" if value > 0 else ""
    return f"{sign}{format_number(value)} kg"


def _short_week(week: str) -> str:
    return week.rsplit("-", 1)[-1]


def _date_note(value: date) -> str:
    return value.strftime("%m-%d")


def _category(week: WeekMetrics) -> dict[str, str]:
    return {"label": _short_week(week.week), "note": _date_note(week.start)}


def _last_non_null(values: list[float | None]) -> tuple[int, float] | None:
    for index in range(len(values) - 1, -1, -1):
        value = values[index]
        if value is not None:
            return index, value
    return None


def _weight_stat(weeks: tuple[WeekMetrics, ...]) -> dict[str, Any] | None:
    values = [week.weight_kg for week in weeks]
    latest = _last_non_null(values)
    if latest is None:
        return None
    index, value = latest
    stat: dict[str, Any] = {
        "label": "最新体重",
        "value": format_number(value),
        "unit": "kg",
    }
    delta = weeks[index].weight_delta_kg
    if delta is not None:
        stat["delta"] = display_delta(delta)
        if delta < 0:
            stat["deltaTone"] = "positive"
        elif delta > 0:
            stat["deltaTone"] = "negative"
        else:
            stat["deltaTone"] = "muted"
    return stat


def _peak_annotation(values: list[float | None]) -> dict[str, Any] | None:
    valid = [(index, value) for index, value in enumerate(values) if value is not None]
    if len(valid) < 2:
        return None
    peak_index, peak_value = max(valid, key=lambda item: item[1])
    if peak_value <= min(value for _index, value in valid):
        return None
    return {
        "series": "line",
        "index": peak_index,
        "label": f"峰值 {format_number(peak_value)}",
    }


def build_combo_scene(weeks: tuple[WeekMetrics, ...]) -> dict[str, Any]:
    """Map body weight and run distance to imagekit's dual-axis ``combo``."""
    if not MIN_WEEKS <= len(weeks) <= MAX_WEEKS:
        raise ValueError(f"combo 场景需要 {MIN_WEEKS}-{MAX_WEEKS} 周，收到 {len(weeks)} 周")
    labels = [_short_week(week.week) for week in weeks]
    line_values = [week.weight_kg for week in weeks]
    bar_values = [week.run_km for week in weeks]
    subtitle = "体重取左轴，跑量取右轴；缺口表示未记录。"
    annotation = _peak_annotation(line_values)
    props: dict[str, Any] = {
        "kicker": f"WEEKLY · {labels[0]} → {labels[-1]}"[:40],
        "title": f"{len(weeks)} 周体重与跑量",
        "subtitle": subtitle,
        "weeks": [_category(week) for week in weeks],
        "line": {
            "label": "体重",
            "unit": "kg",
            "precision": 2,
            "values": line_values,
        },
        "bars": {
            "label": "跑量",
            "unit": "km",
            "precision": 1,
            "values": bar_values,
        },
        "meanBar": True,
        "annotations": [annotation] if annotation is not None else [],
        "footer": "来源：Task Center 周数据 · 未记录周留空",
    }
    stat = _weight_stat(weeks)
    if stat is not None:
        props["stat"] = stat
    weight_text = _series_text([week.weight_kg for week in weeks], "kg")
    run_text = _series_text([week.run_km for week in weeks], "km")
    return {
        "schemaVersion": "1",
        "id": "window-combo",
        "canvas": dict(CANVAS_WINDOW),
        "theme": {"preset": "ink"},
        "meta": {
            "title": f"{len(weeks)} 周体重与跑量",
            "alt": f"组合图：{labels[0]}–{labels[-1]} 体重 {weight_text}，跑量 {run_text}",
            "source": "Task Center 周数据",
        },
        "composition": {"use": "combo", "props": props},
    }


def _series_text(values: list[float | None], unit: str) -> str:
    parts = ["未记录" if value is None else format_number(value) for value in values]
    text = "、".join(parts) + f" {unit}"
    if len(text) > 180:
        return text[:177] + "…"
    return text


def _count_sequence(weeks: tuple[WeekMetrics, ...], attr: str) -> str:
    values: list[int | None] = [getattr(week, attr) for week in weeks]
    return "/".join("—" if value is None else str(value) for value in values)


def build_counts_scene(weeks: tuple[WeekMetrics, ...]) -> dict[str, Any]:
    """Map weekly run/strength counts to imagekit's grouped dot matrix."""
    run_total = sum(week.run_count for week in weeks if week.run_count is not None)
    strength_total = sum(week.strength_count for week in weeks if week.strength_count is not None)
    total = run_total + strength_total
    has_values = any(
        value is not None for week in weeks for value in (week.run_count, week.strength_count)
    )
    stat_value = str(total) if has_values else "未记录"
    first = _short_week(weeks[0].week)
    last = _short_week(weeks[-1].week)
    run_sequence = _count_sequence(weeks, "run_count")
    strength_sequence = _count_sequence(weeks, "strength_count")
    return {
        "schemaVersion": "1",
        "id": "window-counts",
        "canvas": dict(CANVAS_COUNTS),
        "theme": {"preset": "ink"},
        "meta": {
            "title": f"{len(weeks)} 周训练次数",
            "alt": (
                f"按周分组训练次数：{first}–{last} 跑步 {run_sequence} 次"
                f"（合计 {run_total}），力量 {strength_sequence} 次"
                f"（合计 {strength_total}）；— 表示未记录"
            ),
            "source": "Task Center 周数据",
        },
        "composition": {
            "use": "counts",
            "props": {
                "kicker": f"TRAINING · {first} → {last}"[:40],
                "title": f"{len(weeks)} 周训练次数",
                "subtitle": (
                    f"按周分组，跑步 {run_total} 次、力量 {strength_total} 次；缺口留白。"
                ),
                "unit": "次",
                "group": {
                    "series": [
                        {"label": "跑步"},
                        {"label": "力量", "tone": "accent"},
                    ],
                    "weeks": [
                        {
                            "label": _short_week(week.week),
                            "note": _date_note(week.start),
                            "values": [week.run_count, week.strength_count],
                        }
                        for week in weeks
                    ],
                    "maxWeeks": MAX_WEEKS,
                },
                "stat": {
                    "label": f"{first}–{last} 合计",
                    "value": stat_value,
                    "unit": "次",
                },
                "footer": "来源：Task Center 周数据",
            },
        },
    }


def build_visual_plan(weeks: list[WeekMetrics]) -> VisualPlan:
    """Build the combo and grouped-counts scenes with one cache key per window."""
    if not MIN_WEEKS <= len(weeks) <= MAX_WEEKS:
        raise ValueError(f"可视化窗口需要 {MIN_WEEKS}-{MAX_WEEKS} 周，收到 {len(weeks)} 周")
    ordered = tuple(weeks)
    window_hash = metrics_hash([week.fingerprint() for week in ordered])
    window_dir = ordered[-1].week
    window_specs = (
        VisualSpec(
            key="window-combo",
            directory=window_dir,
            image_id="window-combo",
            scene=build_combo_scene(ordered),
            cache_key=window_hash,
        ),
        VisualSpec(
            key="window-counts",
            directory=window_dir,
            image_id="window-counts",
            scene=build_counts_scene(ordered),
            cache_key=window_hash,
        ),
    )
    return VisualPlan(weeks=ordered, window_specs=window_specs)
