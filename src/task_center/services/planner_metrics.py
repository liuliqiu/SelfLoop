"""Deterministic weekly metrics for planner summaries.

The weekly summary is generated from planner cards only.  Values that cannot be
derived from cards (weight and commute) live in a small JSON document in
``planner_meta`` keyed by ISO week.  Existing hand-written summaries are still
accepted as a read-only fallback so historical weeks can be regenerated
without losing the numbers the owner already recorded there.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from task_center.errors import ValidationError
from task_center.services import access, health
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import PlannerEntry, PlannerMeta, PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import week_label

METRICS_KEY_PREFIX = "week_metrics:"

METRIC_WORK_NEW = "new_requirement"
METRIC_WORK_BUG = "bug_fix"
METRIC_WORK_ARCH = "architecture"
METRIC_WORK_OTHER = "other"

# metric key -> (label, unit, authoritative-source label)
METRIC_SPECS: dict[str, tuple[str, str, str]] = {
    "weight_kg": ("体重", "kg", "脚本"),
    "run_km": ("跑步里程", "km", "卡片"),
    "run_count": ("跑步次数", "次", "卡片"),
    "strength_count": ("力量锻炼次数", "次", "卡片"),
    "commute_km": ("上班行程", "km", "脚本"),
    "work_days": ("工作天数", "天", "卡片"),
}
_APPROX_RE = re.compile(r"约|≈|左右")
_TOTAL_WORDS_RE = re.compile(r"一共|共|合计|总计|总里程|总距离")
_STRENGTH_PART_RE = re.compile(r"(?:腿部|核心|上肢|下肢|全身|背部|胸部|手臂|腹部)\s*力量")

WORK_ITEM_LABELS: tuple[tuple[str, str], ...] = (
    (METRIC_WORK_NEW, "新需求"),
    (METRIC_WORK_BUG, "缺陷修复"),
    (METRIC_WORK_ARCH, "架构调整"),
    (METRIC_WORK_OTHER, "其他"),
)

_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_NUMBER = "零一二两三四五六七八九十百"
_DISTANCE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:公里|千米|km|KM)")
_TOTAL_DISTANCE_RE = re.compile(
    r"(?:一共|共|合计|总计|总里程)"
    r"[^。；;\n]{0,30}?([0-9]+(?:\.[0-9]+)?)\s*(?:公里|千米|km|KM)"
)
_RUN_COUNT_PREFIX_RE = re.compile(rf"(?:跑步|跑)[ \t]*([{_CN_NUMBER}\d]+)[ \t]*次")
_RUN_COUNT_SUFFIX_RE = re.compile(rf"([{_CN_NUMBER}\d]+)[ \t]*次[ \t]*(?:跑步|跑)")
_STRENGTH_COUNT_RE = re.compile(rf"([{_CN_NUMBER}\d]+)\s*次")
_ITEM_RE = re.compile(r"^(?:\d+[.、)]|[-*+])\s*(.+)$")
_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;\n、]")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SPORT_HEADING_RE = re.compile(r"^(?:运动|锻炼)(?:[（(].*)?$")
_RUN_BLOCK_RE = re.compile(
    r"<!--\s*garmin:run\s*-->(.*?)<!--\s*/garmin:run\s*-->",
    re.DOTALL,
)
_RUN_BLOCK_LINE_RE = re.compile(
    r"(?m)^\s*(?:\d{1,2}:\d{2}\s+)?跑步[^\n]*?(?:\d+(?:\.\d+)?)\s*(?:公里|千米|km|KM)"
)
_EXPLICIT_TOTAL_RE = re.compile(
    r"(?:一共|共|约|合计|总计|总里程)\s*[约]?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:公里|千米|km|KM)"
)
_HEADING_STRENGTH_TOTAL_RE = re.compile(rf"([{_CN_NUMBER}\d]+)\s*次\s*力量")

_BUG_KEYWORDS = ("修复", "bug", "缺陷", "错误", "失败", "报错", "异常", "问题")
_ARCH_KEYWORDS = (
    "架构",
    "重构",
    "部署",
    "设计",
    "方案",
    "协议",
    "接口定义",
    "docker",
    "数据库",
    "性能",
    "联调",
)
_NEW_KEYWORDS = (
    "新增",
    "实现",
    "开发",
    "添加",
    "增加",
    "支持",
    "接入",
    "完成",
    "搭建",
    "建设",
    "导入",
    "记忆",
    "梳理",
    "上线",
)


def _to_int(token: str) -> int:
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "十" in token:
        head, _, tail = token.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(token, 1)


def _entry_content(entry: PlannerEntry) -> str:
    return str(entry.content or "")


def _is_work_tag(tag: str) -> bool:
    return tag == "work" or tag.startswith("work/")


def _is_sport_tag(tag: str) -> bool:
    return tag == "life/运动"


def format_number(value: float) -> str:
    """Format a numeric metric without trailing zeros (``23.30 -> 23.3``)."""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _work_days(entries: list[PlannerEntry]) -> int:
    return len({entry.entry_date for entry in entries if _is_work_tag(entry.tag)})


def _sport_entries(entries: list[PlannerEntry]) -> list[PlannerEntry]:
    return [entry for entry in entries if _is_sport_tag(entry.tag)]


def _run_block_text(content: str) -> str | None:
    """Return only the Garmin machine block when the card has one."""

    matches = _RUN_BLOCK_RE.findall(content)
    return "\n".join(matches) if matches else None


def _run_block_count(content: str) -> int:
    """Count per-run lines inside a machine block (one line per run)."""

    return len(_RUN_BLOCK_LINE_RE.findall(content))


def _extract_run(sports: list[PlannerEntry]) -> tuple[float, int]:
    total_km = 0.0
    cards_with_run = 0
    block_run_count = 0
    explicit_counts: list[int] = []
    for entry in sports:
        original = _entry_content(entry)
        block = _run_block_text(original)
        content = block if block is not None else original
        explicit_counts.extend(_to_int(match) for match in _RUN_COUNT_PREFIX_RE.findall(content))
        explicit_counts.extend(_to_int(match) for match in _RUN_COUNT_SUFFIX_RE.findall(content))
        total_matches = _TOTAL_DISTANCE_RE.findall(content)
        if total_matches:
            total_km += sum(float(value) for value in total_matches)
        else:
            total_km += sum(float(value) for value in _DISTANCE_RE.findall(content))
        if block is not None:
            block_run_count += _run_block_count(block)
        elif "跑" in content and _DISTANCE_RE.search(content):
            cards_with_run += 1
    run_count = sum(explicit_counts) if explicit_counts else block_run_count + cards_with_run
    return round(total_km, 2), run_count


def _extract_strength(sports: list[PlannerEntry]) -> int:
    count = 0
    for entry in sports:
        for clause in _CLAUSE_SPLIT_RE.split(_entry_content(entry)):
            if "力量" not in clause:
                continue
            match = _STRENGTH_COUNT_RE.search(clause)
            count += _to_int(match.group(1)) if match else 1
    return count


def _sport_sections(content: str) -> list[tuple[str, str]]:
    """Return ``(heading, body)`` pairs for ``运动``/``锻炼`` sections."""
    sections: list[tuple[str, str]] = []
    heading: str | None = None
    body: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        match = _HEADING_RE.match(line)
        if match:
            if heading is not None:
                sections.append((heading, "\n".join(body).strip()))
            heading = None
            body = []
            title = match.group(2).strip()
            if _SPORT_HEADING_RE.match(title):
                heading = title
            continue
        if heading is None:
            continue
        if re.match(r"^---+\s*$", line):
            sections.append((heading, "\n".join(body).strip()))
            heading = None
            body = []
        else:
            body.append(raw_line)
    if heading is not None:
        sections.append((heading, "\n".join(body).strip()))
    return [(title, text) for title, text in sections if text]


def _legacy_run_metrics(sections: list[tuple[str, str]]) -> tuple[float | None, int | None]:
    totals: list[float] = []
    components: list[float] = []
    explicit_counts: list[int] = []
    for title, body in sections:
        text = f"{title}\n{body}"
        totals.extend(float(value) for value in _EXPLICIT_TOTAL_RE.findall(text))
        components.extend(float(value) for value in _DISTANCE_RE.findall(body))
        explicit_counts.extend(_to_int(value) for value in _RUN_COUNT_PREFIX_RE.findall(text))
        explicit_counts.extend(_to_int(value) for value in _RUN_COUNT_SUFFIX_RE.findall(text))
    distinct_totals = {round(value, 2) for value in totals}
    contradiction = False
    run_km: float | None
    if len(distinct_totals) > 1:
        run_km = None
        contradiction = True
    elif distinct_totals:
        run_km = next(iter(distinct_totals))
    elif components:
        run_km = round(sum(components), 2)
    else:
        run_km = None
    distinct_counts = set(explicit_counts)
    run_count: int | None
    if len(distinct_counts) > 1:
        run_count = None
        contradiction = True
    elif distinct_counts:
        run_count = next(iter(distinct_counts))
    else:
        run_count = 0
        for _title, body in sections:
            for clause in _CLAUSE_SPLIT_RE.split(body):
                if "跑" in clause and _DISTANCE_RE.search(clause):
                    run_count += 1
        run_count = run_count or None
    if contradiction:
        return None, None
    return run_km, run_count


def _legacy_strength_metrics(sections: list[tuple[str, str]]) -> int | None:
    heading_totals: list[int] = []
    computed = 0
    for title, body in sections:
        heading_totals.extend(_to_int(value) for value in _HEADING_STRENGTH_TOTAL_RE.findall(title))
        for clause in _CLAUSE_SPLIT_RE.split(body):
            if "力量" not in clause:
                continue
            match = _STRENGTH_COUNT_RE.search(clause)
            computed += _to_int(match.group(1)) if match else 1
    distinct_totals = set(heading_totals)
    if len(distinct_totals) > 1:
        return None
    if distinct_totals:
        total = next(iter(distinct_totals))
        if computed and computed != total:
            return None
        return total
    return computed or None


def parse_legacy_strength(content: str) -> int | None:
    """Read strength count from legacy ``运动``/``锻炼`` sections only.

    This deliberately ignores the fixed ``## 本周数据`` key line so a card that
    contains runs but no strength can still fall back to the owner's original
    hand-written strength entries.
    """

    sections = _sport_sections(content)
    if not sections:
        return None
    return _legacy_strength_metrics(sections)


_VERIFY_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;、|]")


def _is_approx(text: str) -> bool:
    return bool(_APPROX_RE.search(text))


def _iter_clauses(line: str) -> list[str]:
    return [part.strip() for part in _VERIFY_CLAUSE_SPLIT_RE.split(line) if part.strip()]


def _add_candidate(
    result: dict[str, list[tuple[float, bool]]], key: str, value: float, approximate: bool
) -> None:
    result[key].append((float(value), approximate))


def extract_body_metrics(content: str) -> dict[str, list[tuple[float, bool]]]:
    """Extract metric mentions from a summary body with an approximate flag.

    Only aggregate run/strength mentions are returned: individual workout
    distances (``5公里慢跑``) and per-part strength counts
    (``腿部力量2次``) are deliberately ignored so they do not look like
    weekly totals. Garmin ``garmin:run`` machine blocks are per-run source
    data, not weekly totals, so they are removed before extraction.
    """
    result: dict[str, list[tuple[float, bool]]] = {key: [] for key in METRIC_SPECS}
    content = _RUN_BLOCK_RE.sub("", content)
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_heading = line.startswith("#")
        line_distance_count = len(_DISTANCE_RE.findall(line))

        if "较上周" not in line:
            for match in re.finditer(
                r"体重[^\d\n]{0,12}?([0-9]+(?:\.[0-9]+)?)\s*(?:kg|公斤)", line
            ):
                _add_candidate(result, "weight_kg", float(match.group(1)), _is_approx(line))
        for match in re.finditer(
            r"(?:上班)?行程[^\d\n]{0,12}?([0-9]+(?:\.[0-9]+)?)\s*(?:公里|千米|km|KM)",
            line,
        ):
            _add_candidate(result, "commute_km", float(match.group(1)), _is_approx(line))
        for pattern in (
            rf"工作天数\s*[:：]\s*([{_CN_NUMBER}\d]+)\s*天",
            rf"(?:本周)?工作(?:了)?\s*([{_CN_NUMBER}\d]+)\s*天",
            rf"工作日[^\d\n]{{0,12}}?([{_CN_NUMBER}\d]+)\s*天",
        ):
            for match in re.finditer(pattern, line):
                _add_candidate(
                    result, "work_days", float(_to_int(match.group(1))), _is_approx(line)
                )

        for clause in _iter_clauses(line):
            approximate = _is_approx(clause)
            for pattern in (
                rf"跑步[ \t]*([{_CN_NUMBER}\d]+)[ \t]*次",
                rf"([{_CN_NUMBER}\d]+)[ \t]*次[ \t]*跑步",
                rf"跑步次数\s*[:：]\s*([{_CN_NUMBER}\d]+)\s*次",
            ):
                for match in re.finditer(pattern, clause):
                    _add_candidate(result, "run_count", float(_to_int(match.group(1))), approximate)
            if "跑步" in clause:
                distances = _DISTANCE_RE.findall(clause)
                if len(distances) == 1 and (
                    line_distance_count <= 1 or approximate or bool(_TOTAL_WORDS_RE.search(clause))
                ):
                    _add_candidate(result, "run_km", float(distances[0]), approximate)
            if (
                "力量" in clause
                and not _STRENGTH_PART_RE.search(clause)
                and (
                    is_heading
                    or "|" in line
                    or "力量锻炼次数" in line
                    or bool(_TOTAL_WORDS_RE.search(clause))
                )
            ):
                for pattern in (
                    rf"([{_CN_NUMBER}\d]+)[ \t]*次[ \t]*力量",
                    rf"力量[^\d\n]{{0,6}}?([{_CN_NUMBER}\d]+)[ \t]*次",
                    rf"力量锻炼次数\s*[:：]\s*([{_CN_NUMBER}\d]+)\s*次",
                ):
                    for match in re.finditer(pattern, clause):
                        _add_candidate(
                            result, "strength_count", float(_to_int(match.group(1))), approximate
                        )

        line_distances = _DISTANCE_RE.findall(line)
        if (
            "跑步" in line
            and len(line_distances) == 1
            and (_is_approx(line) or bool(_TOTAL_WORDS_RE.search(line)))
        ):
            _add_candidate(result, "run_km", float(line_distances[0]), _is_approx(line))

    for key, values in result.items():
        merged: dict[float, bool] = {}
        for value, approximate in values:
            rounded = round(value, 2)
            merged[rounded] = merged.get(rounded, True) and approximate
        result[key] = [(value, approximate) for value, approximate in merged.items()]
    return result


def _metric_tolerance(metric: str, script_value: float, approximate: bool) -> float:
    if not approximate:
        return 0.05 if metric in {"weight_kg", "run_km", "commute_km"} else 0.0
    if metric == "weight_kg":
        return 0.5
    if metric in {"run_km", "commute_km"}:
        return max(0.5, abs(script_value) * 0.05)
    return 1.0


def _conflict_line(item: dict[str, Any]) -> str:
    return (
        f"- 待核对: {item['label']} 正文 {format_number(float(item['body_value']))} "
        f"{item['unit']} vs {item['source']} {format_number(float(item['script_value']))} "
        f"{item['unit']}"
    )


def verify_metrics(metrics: dict[str, Any], content: str) -> list[dict[str, Any]]:
    """Compare summary-body metric mentions with the authoritative metrics."""
    if not content.strip():
        return []
    body = extract_body_metrics(content)
    conflicts: list[dict[str, Any]] = []
    for key, (label, unit, source) in METRIC_SPECS.items():
        script = metrics.get(key)
        if script is None:
            continue
        script_value = float(script)
        for body_value, approximate in body.get(key, []):
            tolerance = _metric_tolerance(key, script_value, approximate)
            if abs(body_value - script_value) <= tolerance:
                continue
            item: dict[str, Any] = {
                "metric": key,
                "label": label,
                "body_value": body_value,
                "script_value": script_value,
                "unit": unit,
                "source": source,
            }
            item["line"] = _conflict_line(item)
            conflicts.append(item)
    return conflicts


def collect_week_metrics_from_manual(
    entries: list[PlannerEntry], manual: dict[str, Any] | None = None
) -> dict[str, Any]:
    values = manual or {}
    return collect_week_metrics(
        entries,
        weight_kg=values.get("weight_kg"),
        previous_weight_kg=values.get("previous_weight_kg"),
        commute_km=values.get("commute_km"),
        legacy_work_days=values.get("legacy_work_days"),
        manual_work_days=values.get("manual_work_days"),
        fallback_run_km=values.get("fallback_run_km"),
        fallback_run_count=values.get("fallback_run_count"),
        fallback_strength_count=values.get("fallback_strength_count"),
        legacy_strength_count=values.get("legacy_strength_count"),
    )


def classify_work_item(text: str) -> str:
    """Classify one work item with a fixed, documented keyword order."""
    lowered = text.casefold()
    if any(keyword in lowered for keyword in _BUG_KEYWORDS):
        return METRIC_WORK_BUG
    if any(keyword in lowered for keyword in _ARCH_KEYWORDS):
        return METRIC_WORK_ARCH
    if any(keyword in lowered for keyword in _NEW_KEYWORDS):
        return METRIC_WORK_NEW
    return METRIC_WORK_OTHER


def _work_item_texts(entries: list[PlannerEntry]) -> list[str]:
    items: list[str] = []
    for entry in entries:
        for raw_line in _entry_content(entry).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "明日计划" in line:
                break
            match = _ITEM_RE.match(line)
            if match:
                text = match.group(1).strip()
                if text:
                    items.append(text)
    return items


def _work_item_counts(entries: list[PlannerEntry]) -> dict[str, int]:
    counts = {key: 0 for key, _label in WORK_ITEM_LABELS}
    for text in _work_item_texts(entries):
        counts[classify_work_item(text)] += 1
    return counts


def parse_summary_metrics(content: str) -> dict[str, Any]:
    """Read metrics from a fixed-format or legacy hand-written summary.

    Fixed format is preferred (``- 体重: 80.34 kg``); legacy prose and tables
    such as ``体重 80.44kg`` / ``上班行程 704 公里`` are accepted as a read-only
    fallback for weeks written before this feature existed.
    """
    result: dict[str, Any] = {}
    lines = content.splitlines()
    for line in lines:
        fixed_weight = re.match(r"^-\s*体重\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:kg|公斤)", line)
        if fixed_weight:
            result["weight_kg"] = float(fixed_weight.group(1))
        fixed_commute = re.match(
            r"^-\s*上班行程\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:km|公里|千米)", line
        )
        if fixed_commute:
            result["commute_km"] = float(fixed_commute.group(1))
        fixed_work_days = re.match(r"^-\s*工作天数\s*[:：]\s*([0-9]+)\s*天", line)
        if fixed_work_days:
            result["work_days"] = int(fixed_work_days.group(1))
        fixed_run_km = re.match(
            r"^-\s*跑步里程\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*(?:km|公里|千米)", line
        )
        if fixed_run_km:
            result["run_km"] = float(fixed_run_km.group(1))
        fixed_run_count = re.match(r"^-\s*跑步次数\s*[:：]\s*([0-9]+)\s*次", line)
        if fixed_run_count:
            result["run_count"] = int(fixed_run_count.group(1))
        fixed_strength = re.match(r"^-\s*力量锻炼次数\s*[:：]\s*([0-9]+)\s*次", line)
        if fixed_strength:
            result["strength_count"] = int(fixed_strength.group(1))

    sections = _sport_sections(content)
    if sections:
        legacy_run_km, legacy_run_count = _legacy_run_metrics(sections)
        legacy_strength = _legacy_strength_metrics(sections)
        result.setdefault("run_km", legacy_run_km)
        result.setdefault("run_count", legacy_run_count)
        result.setdefault("strength_count", legacy_strength)

    if "weight_kg" not in result:
        for line in lines:
            if "较上周" in line:
                continue
            legacy_weight = re.search(
                r"体重[^\d\n]{0,12}?([0-9]+(?:\.[0-9]+)?)\s*(?:kg|公斤)", line
            )
            if legacy_weight:
                result["weight_kg"] = float(legacy_weight.group(1))
                break
    if "commute_km" not in result:
        for line in lines:
            legacy_commute = re.search(
                r"(?:上班)?行程[^\d\n]{0,12}?([0-9]+(?:\.[0-9]+)?)\s*(?:公里|千米|km)", line
            )
            if legacy_commute:
                result["commute_km"] = float(legacy_commute.group(1))
                break
    if "work_days" not in result:
        for line in lines:
            legacy_days = re.search(rf"(?:本周)?工作(?:了)?\s*([{_CN_NUMBER}\d]+)\s*天", line)
            if legacy_days:
                result["work_days"] = _to_int(legacy_days.group(1))
                break
        else:
            for line in lines:
                legacy_table_days = re.search(
                    rf"工作日[^\d\n]{{0,12}}?([{_CN_NUMBER}\d]+)\s*天", line
                )
                if legacy_table_days:
                    result["work_days"] = _to_int(legacy_table_days.group(1))
                    break
    return result


def collect_week_metrics(
    entries: list[PlannerEntry],
    *,
    weight_kg: float | None = None,
    previous_weight_kg: float | None = None,
    commute_km: float | None = None,
    legacy_work_days: int | None = None,
    manual_work_days: int | None = None,
    fallback_run_km: float | None = None,
    fallback_run_count: int | None = None,
    fallback_strength_count: int | None = None,
    legacy_strength_count: int | None = None,
) -> dict[str, Any]:
    """Collect all fixed weekly metrics from cards plus manual values."""
    sports = _sport_entries(entries)
    work_entries = [entry for entry in entries if _is_work_tag(entry.tag)]
    run_km: float | None
    run_count: int | None
    strength_count: int | None
    if sports:
        run_km, run_count = _extract_run(sports)
        strength_count = _extract_strength(sports)
        if strength_count == 0:
            # Run-only cards must not hide the owner's earlier strength notes.
            # Prefer the legacy sport section, then the parsed key line; never
            # add both on top of a card that already mentions strength.
            if legacy_strength_count is not None:
                strength_count = legacy_strength_count
            elif fallback_strength_count is not None:
                strength_count = fallback_strength_count
    else:
        run_km = fallback_run_km
        run_count = fallback_run_count
        strength_count = fallback_strength_count
    if work_entries:
        work_days: int | None = _work_days(entries)
        work_items: dict[str, int] | None = _work_item_counts(work_entries)
    else:
        work_days = legacy_work_days
        work_items = None
    if manual_work_days is not None:
        work_days = manual_work_days
    weight_delta: float | None = None
    if weight_kg is not None and previous_weight_kg is not None:
        weight_delta = round(weight_kg - previous_weight_kg, 2)
    return {
        "weight_kg": weight_kg,
        "previous_weight_kg": previous_weight_kg,
        "weight_delta_kg": weight_delta,
        "run_km": run_km,
        "run_count": run_count,
        "strength_count": strength_count,
        "commute_km": commute_km,
        "work_days": work_days,
        "work_items": work_items,
    }


def _value_or_missing(value: float | int | None, unit: str = "") -> str:
    if value is None:
        return "未记录"
    suffix = f" {unit}" if unit else ""
    if isinstance(value, int):
        return f"{value}{suffix}"
    return f"{format_number(value)}{suffix}"


def _delta_text(value: float | None) -> str:
    if value is None:
        return "未记录"
    if value == 0:
        return "0 kg"
    sign = "+" if value > 0 else ""
    return f"{sign}{format_number(value)} kg"


def render_week_data_section(
    metrics: dict[str, Any],
    conflicts: list[dict[str, Any]] | None = None,
    *,
    health_data: dict[str, Any] | None = None,
    include_health: bool = True,
) -> list[str]:
    """Render the fixed, machine-readable ``## 本周数据`` block."""
    lines = [
        "## 本周数据",
        "",
        f"- 体重: {_value_or_missing(metrics.get('weight_kg'), 'kg')}",
        f"- 体重较上周: {_delta_text(metrics.get('weight_delta_kg'))}",
        f"- 跑步里程: {_value_or_missing(metrics.get('run_km'), 'km')}",
        f"- 跑步次数: {_value_or_missing(metrics.get('run_count'), '次')}",
        f"- 力量锻炼次数: {_value_or_missing(metrics.get('strength_count'), '次')}",
        f"- 上班行程: {_value_or_missing(metrics.get('commute_km'), 'km')}",
        f"- 工作天数: {_value_or_missing(metrics.get('work_days'), '天')}",
    ]
    work_items = metrics.get("work_items")
    for key, label in WORK_ITEM_LABELS:
        if work_items is None:
            value: int | None = None
        else:
            value = int(work_items.get(key, 0))
        lines.append(f"- 工作项-{label}: {_value_or_missing(value, '项')}")
    for conflict in conflicts or []:
        line = str(conflict.get("line") or "")
        if line:
            lines.append(line)
    if include_health:
        lines.extend(health.render_week_data_health_lines(health_data))
        lines.extend(health.render_week_data_run_lines(health_data))
    lines.append("")
    return lines


def _metrics_key(week: str) -> str:
    return f"{METRICS_KEY_PREFIX}{week}"


async def get_week_metrics(
    db: Database,
    week: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, float]:
    if owner_id is None:
        acting = await access.resolve_actor(db, actor)
        owner_id = acting.id
    async with db.session() as session:
        row = await session.get(PlannerMeta, (owner_id, _metrics_key(week)))
        if row is None or not row.value:
            return {}
        try:
            payload = json.loads(row.value)
        except ValueError:
            return {}
    if not isinstance(payload, dict):
        return {}
    result: dict[str, float] = {}
    for key in ("weight_kg", "commute_km", "workdays"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            result[key] = float(value)
    return result


async def save_week_metrics(
    db: Database,
    week: str,
    *,
    weight_kg: float | None,
    commute_km: float | None,
    workdays: int | None = None,
    actor: AuthUser | None = None,
) -> dict[str, float]:
    acting = await access.resolve_actor(db, actor)
    payload: dict[str, float] = {}
    if weight_kg is not None:
        payload["weight_kg"] = weight_kg
    if commute_km is not None:
        payload["commute_km"] = commute_km
    if workdays is not None:
        payload["workdays"] = float(workdays)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    async with db.write_lock, db.session() as session:
        row = await session.get(PlannerMeta, (acting.id, _metrics_key(week)))
        if row is None:
            session.add(
                PlannerMeta(
                    owner_id=acting.id,
                    key=_metrics_key(week),
                    actor_id=acting.id,
                    value=encoded,
                    updated_at=now_iso(),
                )
            )
        else:
            row.value = encoded
            row.actor_id = acting.id
            row.updated_at = now_iso()
        await session.commit()
    return payload


async def _summary_content_for_week(db: Database, start: date, owner_id: str) -> str:
    end = start + timedelta(days=6)
    async with db.session() as session:
        content = await session.scalar(
            select(PlannerSummary.content).where(
                PlannerSummary.owner_id == owner_id,
                PlannerSummary.period_start == start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )
    return str(content or "")


def _first_present(*values: float | None) -> float | None:
    for value in values:
        if value is not None:
            return value
    return None


async def resolve_week_metrics(
    db: Database,
    start: date,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Resolve manual metrics for ``start`` plus the previous weight."""
    if owner_id is None:
        acting = await access.resolve_actor(db, actor)
        owner_id = acting.id
    week = week_label(start)
    stored = await get_week_metrics(db, week, owner_id=owner_id)
    content = await _summary_content_for_week(db, start, owner_id)
    parsed = parse_summary_metrics(content)
    legacy_strength = parse_legacy_strength(content)
    weight = _first_present(stored.get("weight_kg"), parsed.get("weight_kg"))
    commute = _first_present(stored.get("commute_km"), parsed.get("commute_km"))
    manual_work_days = stored.get("workdays")
    legacy_work_days = parsed.get("work_days")

    previous_start = start - timedelta(days=7)
    previous_week = week_label(previous_start)
    previous_stored = await get_week_metrics(db, previous_week, owner_id=owner_id)
    previous_parsed = parse_summary_metrics(
        await _summary_content_for_week(db, previous_start, owner_id)
    )
    previous_weight = _first_present(
        previous_stored.get("weight_kg"), previous_parsed.get("weight_kg")
    )
    return {
        "weight_kg": weight,
        "previous_weight_kg": previous_weight,
        "commute_km": commute,
        "legacy_work_days": legacy_work_days,
        "manual_work_days": int(manual_work_days) if manual_work_days is not None else None,
        "fallback_run_km": parsed.get("run_km"),
        "fallback_run_count": parsed.get("run_count"),
        "fallback_strength_count": parsed.get("strength_count"),
        "legacy_strength_count": legacy_strength,
    }


def parse_optional_metric(raw: str, *, field: str, maximum: float) -> float | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError as exc:
        raise ValidationError(f"{field}必须是数字", code="invalid_week_metrics") from exc
    if value < 0 or value > maximum:
        raise ValidationError(
            f"{field}必须在 0 到 {format_number(maximum)} 之间", code="invalid_week_metrics"
        )
    return round(value, 2)


def parse_optional_int_metric(raw: str, *, field: str, minimum: int, maximum: int) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise ValidationError(f"{field}必须是整数", code="invalid_week_metrics") from exc
    if value < minimum or value > maximum:
        raise ValidationError(
            f"{field}必须在 {minimum} 到 {maximum} 之间", code="invalid_week_metrics"
        )
    return value
