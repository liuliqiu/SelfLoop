"""Review materials by period level, collected from plugin-registered sources.

* Week review: query every registered ``MaterialSourceProvider`` with the week's
  time range.  The review service never hard-codes concrete categories; plugins
  declare their own metadata (description, tags, stage) and time-range query.
  Items are grouped by content tags and associated to week-plan cards (AI /
  heuristic auto-linking, user overrides allowed); unlinked items stay in an
  "未关联材料" group.
* Month / quarter / year / multi_year review: read ONLY the saved static
  summaries of direct child periods by default.  Raw materials from registered
  sources are only queried when explicitly requested for verification.

Every item carries time, source label, title/summary and a link back to the
original object.  Structured provenance stays on the material item; it is not
rendered into the summary Markdown.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from task_center.config import Config
from task_center.material_sources import (
    STAGE_SELF_OUTPUT,
    TAG_LABELS,
    MaterialItem,
    MaterialQuery,
    MaterialSpec,
    collect_material_sources,
    get_material_sources,
    stage_label,
    tag_label,
)
from task_center.services import periods
from task_center.storage.db import Database
from task_center.weekutil import parse_date

LONG_KINDS = ("month", "quarter", "year", "multi_year")
KIND_LABELS = {
    "week": "周",
    "month": "月",
    "quarter": "季",
    "year": "年",
    "multi_year": "多年块",
}
CATEGORY_LABELS = {
    "cards": "周计划卡片",
    "captures": "捕获",
    "files": "文件",
    "runs": "运行",
    "links": "读过的链接",
    "supplements": "对话补充",
    "health": "健康与运动（Garmin）",
    "github": "GitHub 开发动态",
    "context": "周期上下文",
    "metrics": "周指标",
    "children": "直接子周期已保存总结",
}
CHILD_KIND_LABELS = {"week": "周", "month": "月", "quarter": "季", "year": "年"}
GENERIC_TAGS = {
    "plan",
    "file",
    "run",
    "link",
    "capture",
    "supplement",
    "metrics",
    "context",
    "intent",
    "next_steps",
    "next_focus",
}
GROUP_ORDER = [
    "work",
    "dev",
    "life",
    "study",
    "health",
    "sport",
    "sleep",
    "metrics",
    "context",
    "run",
    "file",
    "link",
    "capture",
    "supplement",
    "other",
]
_STOP_WORDS = {
    "本周",
    "计划",
    "完成",
    "实现",
    "继续",
    "推进",
    "工作",
    "生活",
    "今天",
    "明天",
    "项目",
    "问题",
    "支持",
    "使用",
    "进行",
    "一个",
    "一些",
    "and",
    "the",
    "for",
    "with",
}


def _tz(config: Config | None) -> ZoneInfo:
    name = getattr(config, "timezone", None) or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - fallback
        return ZoneInfo("UTC")


def _format_local_time(stamp: str, config: Config | None) -> str:
    text = str(stamp or "").strip()
    if not text:
        return ""
    if len(text) == 10:
        return text
    from datetime import datetime
    from zoneinfo import ZoneInfo as _ZI

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:19]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_ZI("UTC"))
    return parsed.astimezone(_tz(config)).strftime("%Y-%m-%d %H:%M:%S")


def _excerpt(text: str, limit: int = 220) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _item_dict(spec: MaterialSpec, item: MaterialItem) -> dict[str, Any]:
    stage = item.stage or spec.stage
    tags = list(dict.fromkeys(item.tags or spec.tags or ("other",)))
    return {
        "source_id": item.source_id,
        "category": spec.id,
        "category_label": spec.title,
        "time": item.time,
        "source": item.source,
        "title": item.title,
        "summary": item.summary,
        "href": item.href,
        "object_id": item.object_id,
        "tags": tags,
        "tag_labels": [tag_label(tag) for tag in tags],
        "stage": stage,
        "stage_label": stage_label(stage),
        "detail": item.detail or item.summary,
        "metadata": dict(item.metadata),
    }


def _keyword_tokens(text: str) -> set[str]:
    tokens = set(re.findall(r"[A-Za-z0-9_#]{2,}|[\u4e00-\u9fff]{2,}", str(text or "")))
    cleaned: set[str] = set()
    for token in tokens:
        low = token.lower()
        if low in _STOP_WORDS:
            continue
        # Numeric tokens (19, 30, 12, 2026, ...) are never keywords: an output
        # line count "19" must not match a card time "19:30" (issue #37).
        if not re.search(r"[A-Za-z\u4e00-\u9fff]", low):
            continue
        if len(token) >= 2:
            cleaned.add(low)
    return cleaned


def _keyword_score(card_text: str, item_text: str) -> int:
    card_tokens = _keyword_tokens(card_text)
    item_tokens = _keyword_tokens(item_text)
    if not card_tokens or not item_tokens:
        return 0
    score = 0
    for token in card_tokens:
        if token in item_tokens or any(
            token in other or other in token for other in item_tokens if len(other) >= 3
        ):
            score += 1
        if score >= 3:
            break
    return min(score, 3) * 3


def _content_tags(item: dict[str, Any]) -> list[str]:
    tags = [str(tag) for tag in item.get("tags") or [] if str(tag)]
    return tags or ["other"]


def _primary_tag(item: dict[str, Any]) -> str:
    content = [tag for tag in _content_tags(item) if tag not in GENERIC_TAGS]
    if content:
        return content[0]
    tags = _content_tags(item)
    return tags[0] if tags else "other"


def _same_day(item: dict[str, Any], card: dict[str, Any]) -> bool:
    item_day = str(item.get("time") or "")[:10]
    card_day = str((card.get("metadata") or {}).get("entry_date") or card.get("time") or "")[:10]
    return bool(item_day and card_day and item_day == card_day)


_GH_ISSUE_URL_RE = re.compile(r"github\.com/[^/\s]+/[^/\s]+/issues/(\d+)", re.IGNORECASE)
_GH_ISSUE_REF_RE = re.compile(
    r"(?:^|[\s(（\[,，;；])#(\d{1,7})\b|(?:issue|issues)\s*#?(\d{1,7})\b", re.IGNORECASE
)


def _github_issue_refs(item: dict[str, Any]) -> set[str]:
    meta = item.get("metadata") or {}
    text = " ".join(
        str(value or "")
        for value in (
            item.get("title"),
            item.get("summary"),
            item.get("detail"),
            meta.get("url"),
            meta.get("link"),
            meta.get("issue_ref"),
        )
    )
    refs = {str(match.group(1)) for match in _GH_ISSUE_URL_RE.finditer(text)}
    for match in _GH_ISSUE_REF_RE.finditer(text):
        ref = match.group(1) or match.group(2)
        if ref:
            refs.add(str(ref))
    for ref in meta.get("github_issues") or []:
        if str(ref).strip().lstrip("#"):
            refs.add(str(ref).strip().lstrip("#"))
    return refs


def _garmin_run_dates(item: dict[str, Any]) -> set[str]:
    meta = item.get("metadata") or {}
    raw = meta.get("run_dates") or meta.get("dates") or []
    if isinstance(raw, str):
        raw = [raw]
    return {str(value)[:10] for value in raw if str(value).strip()}


def _topic_tags(item: dict[str, Any]) -> set[str]:
    return {tag for tag in _content_tags(item) if tag not in GENERIC_TAGS}


def _explicit_target(item: dict[str, Any], cards: list[dict[str, Any]]) -> str:
    meta = item.get("metadata") or {}
    explicit_card = str(meta.get("card_id") or "")
    if explicit_card:
        for card in cards:
            if card.get("object_id") == explicit_card:
                return str(card["source_id"])
    # Garmin run write-back: the provider marks the health_runs material with
    # run dates, and CardsMaterialProvider marks cards containing the machine
    # block.  Matching date is an explicit source reference.
    if meta.get("garmin_run") or str(meta.get("explicit_kind") or "") == "garmin_run":
        run_dates = _garmin_run_dates(item)
        matches = []
        for card in cards:
            card_meta = card.get("metadata") or {}
            if not card_meta.get("garmin_run"):
                continue
            card_day = str(card_meta.get("entry_date") or card.get("time") or "")[:10]
            if not run_dates or (card_day and card_day in run_dates):
                matches.append(str(card["source_id"]))
        if len(matches) == 1:
            return matches[0]
    # GitHub issue numbers are an explicit shared reference (e.g. capture link
    # and card both mention issue #37).
    issues = _github_issue_refs(item)
    if issues:
        matches = [str(card["source_id"]) for card in cards if issues & _github_issue_refs(card)]
        if len(matches) == 1:
            return matches[0]
    return ""


def _reference_matches(text: str, reference: str) -> bool:
    """Boundary-aware case-insensitive match for explicit material references.

    Supports ``#17`` style tokens and alias/owner-repo forms like
    ``SelfLoop#17`` or ``liuliqiu/SelfLoop#17``.  Avoids matching ``#17``
    inside ``#170`` or ``foo#17``.
    """

    ref = str(reference or "").strip().lower()
    if not ref:
        return False
    haystack = str(text or "").lower()
    start = 0
    while True:
        index = haystack.find(ref, start)
        if index < 0:
            return False
        before = haystack[index - 1] if index > 0 else ""
        after_index = index + len(ref)
        after = haystack[after_index] if after_index < len(haystack) else ""
        if ref.startswith("#"):
            before_ok = not before or not (
                before.isascii() and (before.isalnum() or before in "_#")
            )
            after_ok = not after or not (after.isascii() and (after.isalnum() or after == "_"))
        else:
            before_ok = not before or not (
                before.isascii() and (before.isalnum() or before in "_/")
            )
            after_ok = not after or not (after.isascii() and (after.isalnum() or after == "_"))
        if before_ok and after_ok:
            return True
        start = index + 1


def _item_references(item: dict[str, Any]) -> list[str]:
    metadata = item.get("metadata") or {}
    raw = metadata.get("references") if isinstance(metadata, dict) else None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(ref).strip() for ref in raw if str(ref or "").strip()]


def _link_materials(
    items: list[dict[str, Any]],
    overrides: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Associate non-card materials to cards; return (cards_with_links, unlinked)."""

    cards = [item for item in items if item.get("category") == "cards"]
    others = [item for item in items if item.get("category") != "cards"]
    by_source = {item["source_id"]: item for item in items}
    overrides = dict(overrides or {})
    for card in cards:
        card["materials"] = []
        card["material_count"] = 0
    for item in others:
        item["related_card_ids"] = []
        item["linked_by"] = ""
        target_id = ""
        override = overrides.get(item["source_id"])
        if override is not None:
            if override == "":
                item["linked_by"] = "manual"
                continue
            if override in by_source and by_source[override].get("category") == "cards":
                target_id = override
                item["linked_by"] = "manual"
        if not target_id and cards:
            references = _item_references(item)
            matched_cards: list[dict[str, Any]] = []
            matched_reference = ""
            for card in cards:
                card_text = (
                    f"{card.get('title', '')} {card.get('summary', '')} {card.get('detail', '')}"
                )
                for reference in references:
                    if _reference_matches(card_text, reference):
                        matched_cards.append(card)
                        if not matched_reference:
                            matched_reference = reference
                        break
            if matched_cards:
                item["linked_by"] = "reference"
                item["related_card_ids"] = [card["source_id"] for card in matched_cards]
                item["reference_matched"] = matched_reference
                for card in matched_cards:
                    card.setdefault("materials", []).append(item)
                    card["material_count"] = len(card["materials"])
                continue
        if not target_id:
            explicit_target = _explicit_target(item, cards)
            if explicit_target:
                target_id = explicit_target
                item["linked_by"] = "explicit"
        if not target_id and cards:
            best_score = 0
            best_ids: list[str] = []
            item_text = (
                f"{item.get('title', '')} {item.get('summary', '')} {item.get('detail', '')}"
            )
            item_tags = _topic_tags(item)
            for card in cards:
                score = 0
                card_text = (
                    f"{card.get('title', '')} {card.get('summary', '')} {card.get('detail', '')}"
                )
                score += _keyword_score(card_text, item_text)
                card_tags = _topic_tags(card)
                if item_tags & card_tags:
                    score += 3
                # Same-date is a weak tie-breaker only; it alone never links.
                if _same_day(item, card) and score > 0:
                    score += 1
                if score > best_score:
                    best_score = score
                    best_ids = [card["source_id"]]
                elif score == best_score and score > 0:
                    best_ids.append(card["source_id"])
            if best_score >= 3 and len(best_ids) == 1:
                target_id = best_ids[0]
                item["linked_by"] = "auto"
        if target_id and target_id in by_source:
            card = by_source[target_id]
            item["related_card_ids"] = [target_id]
            card.setdefault("materials", []).append(item)
            card["material_count"] = len(card["materials"])
    unlinked = [item for item in others if not item.get("related_card_ids")]
    return cards, unlinked


def _group_materials(
    cards: list[dict[str, Any]], unlinked: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}

    def _group(key: str) -> dict[str, Any]:
        if key not in groups:
            groups[key] = {
                "key": key,
                "label": tag_label(key),
                "cards": [],
                "materials": [],
            }
        return groups[key]

    for card in cards:
        _group(_primary_tag(card))["cards"].append(card)
    for item in unlinked:
        _group(_primary_tag(item))["materials"].append(item)
    order = {key: index for index, key in enumerate(GROUP_ORDER)}
    return sorted(
        groups.values(),
        key=lambda group: (order.get(str(group["key"]), len(order)), str(group["key"])),
    )


def material_summary_text(materials: dict[str, Any]) -> str:
    """Deterministic plain-language material summary used as first AI message."""

    categories = materials.get("categories") or []
    total = int(materials.get("total") or 0)
    notes = [str(note).strip() for note in (materials.get("notes") or []) if str(note).strip()]
    if total == 0:
        lines = ["本周材料汇总：当前周期还没有可用材料。"]
        empty_coverage = materials.get("coverage_notes") or []
        if empty_coverage:
            lines.append(
                "- 覆盖提示："
                + "；".join(
                    str(note.get("label") or note.get("title") or "外部数据源缺失")
                    if isinstance(note, dict)
                    else str(note)
                    for note in empty_coverage[:5]
                )
            )
        if notes:
            lines.append("- 数据源覆盖说明：" + "；".join(notes[:5]))
        if materials.get("gaps"):
            lines.append(
                "缺口："
                + "；".join(
                    str(gap.get("label") or gap.get("key") or "") for gap in materials["gaps"][:5]
                )
            )
        return "\n".join(lines)
    lines = ["本周材料汇总（先做简单整理，可在对话中继续补充）："]
    cat_parts = [
        f"{category.get('label', '')} {category.get('count', 0)} 条" for category in categories
    ]
    if cat_parts:
        lines.append("- 材料：" + "、".join(cat_parts))
    cards = materials.get("cards") or []
    unlinked = materials.get("unlinked") or []
    linked_count = sum(int(card.get("material_count") or 0) for card in cards)
    if cards:
        lines.append(
            f"- 周计划卡片 {len(cards)} 张，已自动关联材料 {linked_count} 条；"
            f"未关联材料 {len(unlinked)} 条。"
        )
        for card in cards[:8]:
            rel = card.get("materials") or []
            suffix = f"（关联 {len(rel)} 条）" if rel else "（暂无关联材料）"
            lines.append(f"  · {card.get('title', '')}{suffix}")
        if len(cards) > 8:
            lines.append(f"  · 其余 {len(cards) - 8} 张卡片见材料区。")
    if unlinked:
        lines.append(
            "- 未关联到卡片的材料："
            + "、".join(f"{item.get('title', '')}" for item in unlinked[:8])
            + ("等" if len(unlinked) > 8 else "")
        )
    groups = materials.get("groups") or []
    if groups:
        group_parts = [
            f"{group['label']} {len(group['cards']) + len(group['materials'])} 项"
            for group in groups
        ]
        lines.append("- 按标签分组：" + "、".join(group_parts))
    context_items = [
        item
        for category in categories
        if category.get("key") == "context"
        for item in category.get("items") or []
    ]
    if context_items:
        lines.append(
            "- 周期上下文："
            + "；".join(
                f"{item.get('title', '')}：{item.get('summary', '')}" for item in context_items[:3]
            )
        )
    else:
        lines.append("- 周期上下文：未找到本周期意图。")
    coverage_notes = materials.get("coverage_notes") or []
    if coverage_notes:
        lines.append(
            "- 覆盖提示："
            + "；".join(
                str(note.get("label") or note.get("title") or "外部数据源缺失")
                if isinstance(note, dict)
                else str(note)
                for note in coverage_notes[:5]
            )
        )
    if notes:
        lines.append("- 数据源覆盖说明：" + "；".join(notes[:5]))
    if materials.get("gaps"):
        lines.append(
            "- 缺口："
            + "；".join(
                str(gap.get("label") or gap.get("key") or "") for gap in materials["gaps"][:5]
            )
        )
    return "\n".join(lines)


async def _week_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    config: Config | None,
    extras: list[dict[str, Any]] | None,
    actor: Any = None,
    include_raw: bool = False,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    start = parse_date(str(period["start_date"]))
    end = parse_date(str(period["end_date"]))
    query = MaterialQuery(
        owner_id=owner_id,
        period=period,
        start_date=start,
        end_date=end,
        config=config,
        database=db,
        actor=actor,
        extras=tuple(item for item in (extras or []) if isinstance(item, dict)),
        include_raw=include_raw,
    )
    return await _collect_from_sources(query, overrides=overrides)


async def _collect_from_sources(
    query: MaterialQuery, *, overrides: dict[str, str] | None = None
) -> dict[str, Any]:
    results, notes = await collect_material_sources(query)
    categories: list[dict[str, Any]] = []
    all_items: list[dict[str, Any]] = []
    for spec, items in results:
        normalized = [_item_dict(spec, item) for item in items]
        if not normalized:
            continue
        all_items.extend(normalized)
        categories.append(
            {
                "key": spec.id,
                "label": spec.title,
                "description": spec.description,
                "tags": list(spec.tags),
                "stage": spec.stage,
                "items": normalized,
                "count": len(normalized),
            }
        )
    cards, unlinked = _link_materials(all_items, overrides)
    groups = _group_materials(cards, unlinked)
    collected_ids = {spec.id for spec, _items in results}
    coverage_notes: list[dict[str, Any]] = []
    for provider in get_material_sources():
        provider_spec = getattr(provider, "spec", None)
        if not isinstance(provider_spec, MaterialSpec):
            continue
        if not provider_spec.coverage_label or provider_spec.id in collected_ids:
            continue
        coverage_notes.append(
            {
                "source_id": f"coverage_{provider_spec.id}",
                "source": provider_spec.id,
                "label": provider_spec.coverage_label,
                "title": provider_spec.title,
                "reason": f"{provider_spec.title}在本周期没有可用数据，仅作材料覆盖提示。",
            }
        )
    result: dict[str, Any] = {
        "level": str(query.period.get("kind") or "week"),
        "categories": categories,
        "groups": groups,
        "cards": cards,
        "unlinked": unlinked,
        "gaps": [],
        "children": [],
        "notes": notes,
        "coverage_notes": coverage_notes,
        "total": len(all_items),
        "source_specs": [
            {
                "id": spec.id,
                "title": spec.title,
                "description": spec.description,
                "tags": list(spec.tags),
                "stage": spec.stage,
            }
            for spec, _items in results
        ],
    }
    result["summary_text"] = material_summary_text(result)
    return result


async def long_period_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    actor: Any = None,
    include_raw: bool = False,
    config: Config | None = None,
    extras: list[dict[str, Any]] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Materials for month/quarter/year/multi_year: saved child summaries only."""
    from task_center.services import review_chat, reviews, rollup

    plan = await rollup.rollup_plan(db, str(period["id"]), actor=actor, owner_id=owner_id)
    categories_items: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    children_summary: list[dict[str, Any]] = []
    summary_rows: dict[str, dict[str, Any]] = {}
    summary_ids = [
        str(child["review_id"])
        for child in plan["children"]
        if child.get("has_summary") and child.get("review_id")
    ]
    if summary_ids:
        async with db.session() as session:
            from sqlalchemy import select

            from task_center.storage.models import Review

            rows = (
                (
                    await session.execute(
                        select(Review).where(
                            Review.owner_id == owner_id, Review.id.in_(summary_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
        summary_rows = {row.id: reviews.review_dict(row) for row in rows}

    for child in plan["children"]:
        kind = str(child.get("kind") or "")
        key = str(child.get("key") or "")
        label = f"{CHILD_KIND_LABELS.get(kind, kind)} {key}"
        summary_id = child.get("review_id")
        saved = bool(child.get("has_summary") and summary_rows.get(str(summary_id)))
        review_data = summary_rows.get(str(summary_id)) if saved else None
        if saved and review_data is not None:
            markdown = review_chat.effective_review_markdown(review_data)
            excerpt = _excerpt(markdown.replace("#", " "), 240)
            categories_items.append(
                {
                    "source_id": f"child_{kind}_{key}",
                    "category": "children",
                    "time": _format_local_time(
                        str(review_data.get("updated_at") or review_data.get("created_at") or ""),
                        config,
                    ),
                    "source": f"{label} 已保存总结",
                    "title": f"{label} 总结",
                    "summary": excerpt,
                    "href": f"/periods/summaries?kind={quote(kind)}&key={quote(key)}"
                    + (
                        f"&owner_id={quote(str(review_data.get('owner_id') or ''))}"
                        if review_data.get("owner_id")
                        else ""
                    ),
                    "object_id": str(summary_id or ""),
                    "tags": ["context"],
                    "stage": STAGE_SELF_OUTPUT,
                    "detail": markdown,
                    "metadata": {"kind": kind, "key": key},
                }
            )
            children_summary.append(
                {
                    "kind": kind,
                    "key": key,
                    "label": label,
                    "status": "saved",
                    "markdown": markdown,
                    "review_id": summary_id,
                }
            )
            continue
        if not child.get("exists"):
            reason = "missing_period"
        elif child.get("skipped"):
            reason = "skipped"
        else:
            reason = "missing_review"
        gaps.append(
            {
                "kind": kind,
                "key": key,
                "label": label,
                "reason": reason,
                "reason_label": {
                    "missing_period": "缺这一期",
                    "missing_review": "尚未保存总结",
                    "skipped": "已跳过",
                }.get(reason, "尚未保存总结"),
                "href": f"/periods/{quote(kind)}/{quote(key)}",
            }
        )
    categories: list[dict[str, Any]] = []
    if categories_items:
        categories.append(
            {
                "key": "children",
                "label": "直接子周期已保存总结",
                "description": "默认只汇总直接子周期已保存总结；不直接读取原始材料。",
                "tags": ["context"],
                "stage": STAGE_SELF_OUTPUT,
                "items": categories_items,
                "count": len(categories_items),
            }
        )
    notes = (
        [f"仅读取直接子周期已保存总结（{len(categories_items)} 份）；未保存/缺期见下。"]
        if plan["children"]
        else []
    )
    if include_raw:
        start, end = _long_bounds(period, config)
        if start is not None and end is not None:
            query = MaterialQuery(
                owner_id=owner_id,
                period=period,
                start_date=start,
                end_date=end,
                config=config,
                database=db,
                actor=actor,
                extras=tuple(item for item in (extras or []) if isinstance(item, dict)),
                include_raw=True,
            )
            raw = await _collect_from_sources(query, overrides=overrides)
            for category in raw["categories"]:
                category["raw"] = True
                categories.append(category)
            notes.append("已按需核对原始材料（长周期默认不直接读取）。")
            result = raw
            result["categories"] = categories
            result["gaps"] = gaps
            result["children"] = children_summary
            result["notes"] = notes
            result["total"] = sum(cat["count"] for cat in categories)
            result["summary_text"] = material_summary_text(result)
            return result
    result = {
        "level": str(period.get("kind") or ""),
        "categories": categories,
        "groups": _group_materials(
            [],
            [item for category in categories for item in category.get("items") or []],
        ),
        "cards": [],
        "unlinked": [item for category in categories for item in category.get("items") or []],
        "gaps": gaps,
        "children": children_summary,
        "notes": notes,
        "coverage_notes": [],
        "total": len(categories_items),
        "source_specs": [
            {
                "id": "children",
                "title": "直接子周期已保存总结",
                "description": "默认只汇总直接子周期已保存总结",
                "tags": ["context"],
                "stage": STAGE_SELF_OUTPUT,
            }
        ],
    }
    result["summary_text"] = material_summary_text(result)
    return result


def _long_bounds(period: dict[str, Any], config: Config | None) -> tuple[date | None, date | None]:
    try:
        if period.get("start_date") and period.get("end_date"):
            return parse_date(str(period["start_date"])), parse_date(str(period["end_date"]))
        raw_config = period.get("config")
        bounds = periods.container_bounds(
            str(period.get("kind") or ""),
            str(period.get("key") or ""),
            raw_config if isinstance(raw_config, dict) else {},
        )
        return bounds
    except Exception:
        return None, None


async def collect_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    config: Config | None = None,
    extras: list[dict[str, Any]] | None = None,
    actor: Any = None,
    include_raw: bool = False,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    kind = str(period.get("kind") or "")
    if kind == "week":
        return await _week_materials(
            db,
            owner_id=owner_id,
            period=period,
            config=config,
            extras=extras,
            actor=actor,
            include_raw=include_raw,
            overrides=overrides,
        )
    if kind in LONG_KINDS:
        return await long_period_materials(
            db,
            owner_id=owner_id,
            period=period,
            actor=actor,
            include_raw=include_raw,
            config=config,
            extras=extras,
            overrides=overrides,
        )
    return {
        "level": kind,
        "categories": [],
        "groups": [],
        "cards": [],
        "unlinked": [],
        "gaps": [],
        "children": [],
        "notes": [],
        "coverage_notes": [],
        "total": 0,
        "source_specs": [],
        "summary_text": "当前周期还没有可用材料。",
    }


def group_label(key: str) -> str:
    return TAG_LABELS.get(key, key)


__all__ = [
    "CATEGORY_LABELS",
    "CHILD_KIND_LABELS",
    "KIND_LABELS",
    "LONG_KINDS",
    "collect_materials",
    "group_label",
    "long_period_materials",
    "material_summary_text",
]
