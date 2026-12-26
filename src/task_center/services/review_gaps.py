"""Review gap rules, normalization and legacy cleanup (issue #37).

Gaps are the small list of things a review period still needs from the user:
missing intent / next-period focus (merged into one brief question), genuine
decisions or blockers, and contradictions/anomalies that materials cannot
answer.  Missing external data sources are coverage notes only, never user
questions.  Past plan cards are trusted by default, ordinary successful-run
stderr line counts are ignored, and self-reflection is generated from data
instead of being asked as a gap.
"""

from __future__ import annotations

import re
from typing import Any

from task_center.timeutil import now_iso

GAP_KINDS = ("intent", "decision", "contradiction", "coverage")
GAP_KIND_LABELS = {
    "intent": "意图确认",
    "decision": "需要决策",
    "contradiction": "矛盾/异常",
    "coverage": "材料覆盖",
}
MAX_GAPS = 3
HARD_MAX_GAPS = 5
MAX_QUESTION_CHARS = 40
MAX_REASON_CHARS = 120
_PRIORITY_BY_KIND = {
    "contradiction": 1,
    "intent": 2,
    "decision": 2,
    "coverage": 4,
}
_KIND_ORDER = {kind: index for index, kind in enumerate(GAP_KINDS)}

_COVERAGE_PATTERNS = (
    re.compile(r"github.*(?:未配置|没配置|未连接|未接入|不可用|缺失|没接)", re.IGNORECASE),
    re.compile(r"(?:未配置|没配置|未连接|未接入).*github", re.IGNORECASE),
    re.compile(
        r"(?:健康数据|garmin).*(?:未抓取|未同步|未配置|缺失|没有数据|暂无数据)", re.IGNORECASE
    ),
    re.compile(r"外部数据源.*(?:缺失|未配置|未连接|不可用)"),
    re.compile(r"(?:材料)?覆盖提示"),
)
_RESULT_CONFIRM_PATTERNS = (
    re.compile(
        r"(?:是否|有没有)(?:已经?|已)(?:完成|上线|落地|做完|交付|实现|发布|部署|推进|执行|达成|产出)"
    ),
    re.compile(
        r"(?:是否|有没有)(?:完成|上线|落地|做完|交付|实现|发布|部署|推进|执行|达成|产出)"
        r"(?!.*(?:下周|下一周期|接下来|准备|打算))"
    ),
    re.compile(
        r"(?:完成|上线|落地|做完|交付|发布|部署|推进|执行|达成|产出)(?:了)?(?:吗|么|没有|没|嘛)"
    ),
    re.compile(
        r"实际完成|完成情况|完成度|进展如何|执行情况|结果如何|进度如何|有没有做|做了没|做完了吗|上线了吗"
    ),
    re.compile(r"(?:生活事项|生活安排|生活卡片|生活侧).*(?:核对|逐条|逐项|完成|是否|有没有|落地)"),
    re.compile(r"(?:逐条|逐项)核对"),
    re.compile(r"(?:实际|最终|到底).{0,8}(?:完成|关闭|上线|落地|做了|推进|交付|发布)"),
    re.compile(
        r"(?:完成|关闭|上线|落地|推进|交付|发布|做)(?:到|至)?(?:了)?"
        r"(?:哪一步|什么程度|哪里|怎么样|如何|哪些)"
    ),
    re.compile(r"(?:哪些|什么).{0,12}(?:还没动|没做|未完成|没完成|完成了|关闭了|落地了)"),
    re.compile(r"(?:是否|有没有).{0,12}(?:都)?(?:落地|完成|上线|关闭|做完|交付|实现)"),
    re.compile(r"走到哪一步|到哪一步|进展到哪|做到哪"),
    re.compile(r"(?:计划|卡片)(?:里|中)的.*(?:实现|完成|关闭|上线|落地|推进|交付|发布)"),
)
_NOT_FUTURE_MARKERS = ("下周", "下一周期", "接下来")
_STDERR_PATTERNS = (
    re.compile(r"错误输出|标准错误|报错输出|错误日志|stderr|error\s*output", re.IGNORECASE),
)
_RUN_ANOMALY_WORDS = (
    "失败",
    "未生成",
    "没有生成",
    "没有产出",
    "无产出",
    "未产出",
    "没有输出",
    "超时",
    "中断",
    "已取消",
    "产出异常",
    "预期产出",
)
_REFLECTION_PATTERNS = (
    re.compile(r"自身改变|自身变化|自我改变|自我反思|个人成长|心态变化|内在改变|认知改变"),
    re.compile(r"^(?:你|本周期|这周).*(?:反思|收获|成长)"),
    re.compile(r"(?:有哪些|有什么|哪些)(?:反思|收获|自身改变|自身变化)"),
    re.compile(r"反思与收获.*(?:什么|哪些|怎么写|如何)"),
    re.compile(r"(?:做法|认识|认知|心态|想法|观念|自己).{0,12}(?:改变|变化|反思|收获|成长)"),
    re.compile(r"(?:有什么|有哪些|什么).{0,10}(?:改变|变化|反思|收获|成长)"),
)
_ANSWERABLE_PATTERNS = (
    re.compile(r"(?:本周|本周期).*(?:运行|执行|记录).*(?:几次|多少次|哪些|什么时候)"),
    re.compile(r"(?:运行|执行)了?(?:几次|多少次)[？?]?$"),
)
_INTENT_MARKERS = ("意图", "最想推进", "本周期目标", "下一周期", "下周重点", "下周期重点")
_DECISION_MARKERS = ("决定", "决策", "选择", "取舍", "优先", "方向", "阻塞", "需要你", "要不要")
_CONTRADICTION_MARKERS = ("矛盾", "不一致", "异常", "冲突", "偏差", "失败", "未生成", "无产出")

_PUNCT_RE = re.compile(r"[\s，。,.!！?？:：;；、\"'“”‘’（）()\[\]【】]+")


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split())


def shorten_question(text: str, limit: int = MAX_QUESTION_CHARS) -> str:
    """Keep questions short: first sentence when possible, else ellipsis."""

    cleaned = _clean(text)
    if len(cleaned) <= limit:
        return cleaned
    first = re.split(r"(?<=[。！？?!])", cleaned)[0].strip()
    if 0 < len(first) <= limit:
        return first
    return cleaned[: limit - 1].rstrip() + "…"


def _shorten_reason(text: str, limit: int = MAX_REASON_CHARS) -> str:
    cleaned = _clean(text)
    if len(cleaned) <= limit:
        return cleaned
    first = re.split(r"(?<=[。！？?!])", cleaned)[0].strip()
    if 0 < len(first) <= limit:
        return first
    return cleaned[: limit - 1].rstrip() + "…"


def _external_missing(question: str) -> bool:
    return any(pattern.search(question) for pattern in _COVERAGE_PATTERNS)


def _is_result_confirmation(question: str) -> bool:
    if any(marker in question for marker in _NOT_FUTURE_MARKERS) and not re.search(
        r"(?:已经?|已).*(?:完成|上线|落地|做完|交付)|完成情况|实际完成", question
    ):
        return False
    return any(pattern.search(question) for pattern in _RESULT_CONFIRM_PATTERNS)


def _is_stderr_noise(question: str) -> bool:
    if not any(pattern.search(question) for pattern in _STDERR_PATTERNS):
        return False
    return not any(word in question for word in _RUN_ANOMALY_WORDS)


def _is_reflection_noise(question: str) -> bool:
    return any(pattern.search(question) for pattern in _REFLECTION_PATTERNS)


def _is_answerable_noise(question: str) -> bool:
    return any(pattern.search(question) for pattern in _ANSWERABLE_PATTERNS)


def is_noisy_gap(question: str, *, kind: str = "") -> bool:
    """True for questions the new gap rules never ask the user."""

    text = _clean(question)
    if not text:
        return True
    if kind == "coverage":
        return False
    if _is_result_confirmation(text):
        return True
    if _is_stderr_noise(text):
        return True
    if _is_reflection_noise(text):
        return True
    if _is_answerable_noise(text):
        return True
    return len(text) > 140 and text.count("？") + text.count("?") >= 2


def _infer_kind(raw_kind: Any, question: str) -> str:
    kind = _clean(raw_kind).lower()
    if kind in GAP_KINDS:
        return kind
    if _external_missing(question):
        return "coverage"
    if any(marker in question for marker in _INTENT_MARKERS):
        return "intent"
    if any(marker in question for marker in _DECISION_MARKERS):
        return "decision"
    if any(marker in question for marker in _CONTRADICTION_MARKERS):
        return "contradiction"
    return "decision"


def _coverage_question(text: str) -> str:
    cleaned = _clean(text).rstrip("？?")
    if cleaned.startswith("覆盖提示"):
        return shorten_question(cleaned)
    if "github" in cleaned.lower():
        label = "GitHub 未配置"
    elif "健康数据" in cleaned or "garmin" in cleaned.lower():
        label = "健康数据未抓取"
    elif "外部数据源" in cleaned:
        label = "外部数据源缺失"
    else:
        label = cleaned or "外部数据源缺失"
    return shorten_question(f"覆盖提示：{label}")


def _priority(raw: Any, kind: str) -> int:
    try:
        if isinstance(raw, bool):
            raise ValueError
        if raw is not None:
            value = int(raw)
            if value > 0:
                return max(1, min(5, value))
    except (TypeError, ValueError):
        pass
    return _PRIORITY_BY_KIND.get(kind, 3)


def _merge_key(text: str) -> str:
    return _PUNCT_RE.sub("", _clean(text).lower())


def _resolution(raw_gap: dict[str, Any], resolutions: dict[str, str], *keys: str) -> str:
    raw_resolution = _clean(raw_gap.get("resolution")).lower()
    if raw_resolution in {"now", "next_cycle"}:
        return raw_resolution
    for key in keys:
        value = resolutions.get(key)
        if value:
            return value
    return ""


def _merge_intent_question(first: dict[str, Any], second: dict[str, Any]) -> None:
    combined = f"{first.get('question', '')} {second.get('question', '')}"
    has_intent = any(marker in combined for marker in ("本周期", "意图", "目标"))
    has_next = any(marker in combined for marker in ("下一周期", "下周", "下周期", "重点"))
    if has_intent and has_next:
        first["question"] = "本周期意图和下一周期重点是什么？"
        if not first.get("reason"):
            first["reason"] = "材料里还没有本周期意图和下一周期重点。"
    elif len(str(second.get("question") or "")) > len(str(first.get("question") or "")):
        first["question"] = second["question"]
    if second.get("reason") and not first.get("reason"):
        first["reason"] = second["reason"]
    first["priority"] = min(int(first.get("priority") or 3), int(second.get("priority") or 3))
    sources = [*(first.get("sources") or []), *(second.get("sources") or [])]
    first["sources"] = list(dict.fromkeys(str(item) for item in sources if str(item)))
    if not first.get("resolution") and second.get("resolution"):
        first["resolution"] = second["resolution"]


def normalize_gaps(
    raw_gaps: list[Any] | None,
    *,
    previous: dict[str, Any] | None = None,
    limit: int = MAX_GAPS,
    report: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Validate, filter, dedupe/merge, sort and cap review gaps."""

    cap = max(1, min(int(limit), HARD_MAX_GAPS))
    previous = previous or {}
    resolutions: dict[str, str] = {}
    for old in previous.get("gaps") or []:
        if isinstance(old, dict) and old.get("question") and old.get("resolution"):
            resolutions[str(old["question"]).strip()] = str(old["resolution"])
            resolutions[_merge_key(str(old["question"]))] = str(old["resolution"])
    dropped: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    intent_index: int | None = None
    for raw in raw_gaps or []:
        if not isinstance(raw, dict):
            continue
        original_question = _clean(raw.get("question"))
        if not original_question:
            continue
        raw_kind = _clean(raw.get("kind")).lower()
        if _external_missing(original_question) and raw_kind != "coverage":
            raw_kind = "coverage"
        if is_noisy_gap(original_question, kind=raw_kind):
            dropped.append(
                {
                    "question": original_question,
                    "kind": raw_kind or "decision",
                    "reason": _clean(raw.get("reason")),
                    "resolution": _resolution(
                        raw, resolutions, original_question, _merge_key(original_question)
                    ),
                }
            )
            continue
        kind = _infer_kind(raw_kind, original_question)
        question = (
            _coverage_question(original_question)
            if kind == "coverage"
            else shorten_question(original_question)
        )
        if not question:
            continue
        reason = _shorten_reason(str(raw.get("reason") or ""))
        if kind == "coverage" and not reason:
            reason = "外部数据源缺失只作材料覆盖提示，不算用户问题。"
        sources = [str(item) for item in (raw.get("sources") or []) if str(item)]
        resolution = _resolution(
            raw,
            resolutions,
            original_question,
            question,
            _merge_key(original_question),
            _merge_key(question),
        )
        gap: dict[str, Any] = {
            "kind": kind,
            "question": question,
            "reason": reason,
            "priority": _priority(raw.get("priority"), kind),
            "sources": list(dict.fromkeys(sources)),
            "resolution": resolution,
        }
        key = _merge_key(question)
        if kind == "intent":
            if intent_index is not None:
                _merge_intent_question(normalized[intent_index], gap)
                continue
            intent_index = len(normalized)
        existing = by_key.get(key)
        if existing is not None:
            if gap["priority"] < existing["priority"]:
                existing["priority"] = gap["priority"]
            if gap["reason"] and not existing["reason"]:
                existing["reason"] = gap["reason"]
            if not existing["resolution"] and gap["resolution"]:
                existing["resolution"] = gap["resolution"]
            existing_sources = [str(item) for item in (existing.get("sources") or [])]
            gap_sources = [str(item) for item in (gap.get("sources") or [])]
            existing["sources"] = list(dict.fromkeys([*existing_sources, *gap_sources]))
            continue
        by_key[key] = gap
        normalized.append(gap)
    # Merge duplicate intent questions that appeared after normalization.
    for gap in normalized:
        if gap["kind"] == "intent" and gap["question"] == "本周期意图和下一周期重点是什么？":
            gap["reason"] = gap["reason"] or "材料里还没有本周期意图和下一周期重点。"
    ordered = sorted(
        enumerate(normalized),
        key=lambda pair: (
            int(pair[1]["priority"]),
            _KIND_ORDER.get(str(pair[1]["kind"]), len(_KIND_ORDER)),
            pair[0],
        ),
    )
    result = [gap for _index, gap in ordered][:cap]
    if report is not None:
        report["dropped"] = dropped
        report["truncated"] = max(0, len(normalized) - len(result))
    return result


def _section_has_next_focus(sections: list[Any]) -> bool:
    for section in sections:
        if not isinstance(section, dict):
            continue
        if str(section.get("title") or "") not in ("下周期重点", "下一步", "下一周期重点"):
            continue
        if str(section.get("content") or "").strip():
            return True
    return False


def _context_has_intent(materials: dict[str, Any]) -> bool:
    for category in materials.get("categories") or []:
        if str(category.get("key") or "") != "context":
            continue
        for item in category.get("items") or []:
            if (
                "意图" in str(item.get("title") or "")
                or "intent" in [str(tag) for tag in (item.get("tags") or [])]
                or str(item.get("source_id") or "") == "ctx_intent"
            ):
                return True
    return False


def _run_anomalies(materials: dict[str, Any]) -> tuple[list[str], list[str]]:
    details: list[str] = []
    sources: list[str] = []
    for category in materials.get("categories") or []:
        if str(category.get("key") or "") != "runs":
            continue
        for item in category.get("items") or []:
            meta = item.get("metadata") or {}
            failed = int(meta.get("failed_count") or 0)
            no_output = int(meta.get("no_output_count") or 0)
            status = str(meta.get("status") or "").lower()
            if failed <= 0 and no_output <= 0 and status not in {"failed", "mixed"}:
                continue
            name = str(item.get("title") or "运行").strip()
            parts: list[str] = []
            if failed:
                parts.append(f"失败 {failed} 次")
            if no_output:
                parts.append(f"无输出 {no_output} 次")
            if not parts and status in {"failed", "mixed"}:
                parts.append("运行失败")
            details.append(f"{name} {'、'.join(parts)}")
            source_id = str(item.get("source_id") or "")
            if source_id:
                sources.append(source_id)
    return details, sources


def rule_gaps(
    materials: dict[str, Any] | None,
    previous: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Deterministic rule gaps used when AI is unavailable or cleaned legacy state."""

    materials = materials or {}
    previous = previous or {}
    gaps: list[dict[str, Any]] = []
    has_intent = _context_has_intent(materials)
    has_next_focus = bool(
        list(previous.get("next_steps") or [])
        or list(previous.get("strengthen") or [])
        or _section_has_next_focus(list(previous.get("sections") or []))
    )
    if not has_intent and not has_next_focus:
        gaps.append(
            {
                "kind": "intent",
                "question": "本周期意图和下一周期重点是什么？",
                "reason": "材料里还没有本周期意图和下一周期重点。",
                "priority": 3,
                "sources": [],
            }
        )
    elif not has_intent:
        gaps.append(
            {
                "kind": "intent",
                "question": "本周期最想推进什么？",
                "reason": "材料里还没有本周期意图。",
                "priority": 3,
                "sources": [],
            }
        )
    elif not has_next_focus:
        gaps.append(
            {
                "kind": "intent",
                "question": "下一周期（下周）重点是什么？",
                "reason": "复盘需要确认下一周期重点。",
                "priority": 3,
                "sources": [],
            }
        )
    details, run_sources = _run_anomalies(materials)
    if details:
        first = details[0]
        name = first.split(" ", 1)[0] if " " in first else ""
        if len(details) == 1 and name and len(name) <= 12:
            question = shorten_question(f"{name} 运行异常，需要确认吗？")
        else:
            question = "有运行失败或无产出，需要确认吗？"
        gaps.append(
            {
                "kind": "contradiction",
                "question": question,
                "reason": _shorten_reason("；".join(details)),
                "priority": 1,
                "sources": list(dict.fromkeys(run_sources)),
            }
        )
    coverage_notes = list(materials.get("coverage_notes") or [])
    for note_text in materials.get("notes") or []:
        text = str(note_text or "").strip()
        if text and any(
            word in text for word in ("失败", "跳过", "缺失", "未配置", "未抓取", "不可用")
        ):
            coverage_notes.append({"label": text, "reason": "数据源覆盖提示。"})
    for note in coverage_notes:
        if isinstance(note, dict):
            label = str(note.get("label") or note.get("title") or "外部数据源缺失")
            source_id = str(note.get("source_id") or "")
            reason = str(note.get("reason") or "")
        else:
            label = str(note or "外部数据源缺失")
            source_id = ""
            reason = ""
        gaps.append(
            {
                "kind": "coverage",
                "question": _coverage_question(label),
                "reason": _shorten_reason(
                    reason or "外部数据源缺失只作材料覆盖提示，不算用户问题。"
                ),
                "priority": 4,
                "sources": [source_id] if source_id else [],
            }
        )
    return normalize_gaps(gaps, previous=previous)


def _is_structured_gap(gap: Any) -> bool:
    return (
        isinstance(gap, dict)
        and str(gap.get("kind") or "") in GAP_KINDS
        and bool(str(gap.get("question") or "").strip())
        and "reason" in gap
        and "priority" in gap
        and "sources" in gap
        and "resolution" in gap
    )


def legacy_gaps_need_cleanup(state: dict[str, Any]) -> bool:
    draft = state.get("draft")
    if not isinstance(draft, dict):
        return False
    gaps = draft.get("gaps")
    if not isinstance(gaps, list) or not gaps:
        return False
    marker = state.get("gaps_normalized")
    if isinstance(marker, dict) and marker.get("version") == 2:
        return any(
            not _is_structured_gap(gap)
            or is_noisy_gap(str(gap.get("question") or ""), kind=str(gap.get("kind") or ""))
            for gap in gaps
        )
    return True


def cleanup_legacy_gaps(state: dict[str, Any], materials: dict[str, Any] | None = None) -> bool:
    """Safely normalize old noisy gaps in place.

    Messages/sections/supplements/candidates and other history are untouched.
    Dropped gaps that carried an explicit user resolution are archived in
    ``state['gap_cleanup']`` instead of being silently lost.  When noise leaves
    no usable gap, deterministic rule gaps are regenerated for missing intent /
    next focus and run/coverage hints.  Idempotent after ``gaps_normalized``.
    """

    if not legacy_gaps_need_cleanup(state):
        return False
    draft = state.get("draft")
    if not isinstance(draft, dict):
        return False
    old_gaps = [gap for gap in (draft.get("gaps") or []) if isinstance(gap, dict)]
    report: dict[str, Any] = {}
    new_gaps = normalize_gaps(old_gaps, previous=draft, report=report)
    dropped = list(report.get("dropped") or [])
    if materials is not None:
        regenerated = rule_gaps(materials, draft)
        if regenerated:
            merged_report: dict[str, Any] = {}
            new_gaps = normalize_gaps(
                [*new_gaps, *regenerated],
                previous=draft,
                report=merged_report,
            )
            dropped = [*dropped, *(merged_report.get("dropped") or [])]
    resolved_dropped = [gap for gap in dropped if str(gap.get("resolution") or "")]
    if dropped and resolved_dropped:
        archive = list(state.get("gap_cleanup") or [])
        archive.append(
            {
                "at": now_iso(),
                "version": 2,
                "dropped": resolved_dropped,
            }
        )
        state["gap_cleanup"] = archive
    draft["gaps"] = new_gaps
    state["draft"] = draft
    state["gaps_normalized"] = {
        "version": 2,
        "dropped": len(dropped),
        "kept": len(new_gaps),
    }
    return True


__all__ = [
    "GAP_KINDS",
    "GAP_KIND_LABELS",
    "HARD_MAX_GAPS",
    "MAX_GAPS",
    "cleanup_legacy_gaps",
    "is_noisy_gap",
    "legacy_gaps_need_cleanup",
    "normalize_gaps",
    "rule_gaps",
    "shorten_question",
]
