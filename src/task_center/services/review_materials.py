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

import hashlib
import json
import re
import secrets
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
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date

DIGEST_SCHEMA = "material_digest.v1"
DIGEST_SUMMARY_LIMIT = 160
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
_SOURCE_REF_RE = re.compile(
    r"\b(?:card|cap|file|run|link|child|supp|ctx|health|metrics)_[A-Za-z0-9_\-]+\b"
)
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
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
        "content_hash": "",
        "snapshot_revision": "",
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
    """Minimal deterministic fallback used only when AI is unavailable.

    Keeps category counts and a one-line overview only: no card title list and
    no questions (questions belong to the review gap set, not the summary).
    """

    categories = materials.get("categories") or []
    total = int(materials.get("total") or 0)
    if total == 0:
        return "本周材料汇总：当前周期还没有可用材料。"
    cat_parts = [
        f"{category.get('label', '')} {category.get('count', 0)} 条" for category in categories
    ]
    cards = materials.get("cards") or []
    unlinked = materials.get("unlinked") or []
    linked_count = sum(int(card.get("material_count") or 0) for card in cards)
    counts = "、".join(cat_parts)
    head = f"本周材料汇总：共 {total} 条材料"
    if counts:
        head += f"（{counts}）"
    if cards:
        overview = (
            f"周计划卡片 {len(cards)} 张，已关联 {linked_count} 条材料，"
            f"未关联材料 {len(unlinked)} 条。"
        )
    else:
        overview = f"未关联材料 {len(unlinked)} 条。"
    return f"{head}。{overview}"


def _digest_text(text: Any, limit: int = DIGEST_SUMMARY_LIMIT) -> str:
    """Collapse and truncate digest text, stripping source IDs and URLs."""

    cleaned = " ".join(str(text or "").split())
    cleaned = _SOURCE_REF_RE.sub("", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)] + "…"


def material_content_hash(item: dict[str, Any]) -> str:
    """Stable content hash for one material item (includes card association)."""

    payload = {
        "source_id": str(item.get("source_id") or ""),
        "category": str(item.get("category") or ""),
        "time": str(item.get("time") or ""),
        "source": str(item.get("source") or ""),
        "title": str(item.get("title") or ""),
        "summary": str(item.get("summary") or ""),
        "detail": str(item.get("detail") or ""),
        "tags": list(item.get("tags") or []),
        "stage": str(item.get("stage") or ""),
        "related_card_ids": list(item.get("related_card_ids") or []),
        "linked_by": str(item.get("linked_by") or ""),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def _annotate_materials(result: dict[str, Any]) -> dict[str, Any]:
    for category in result.get("categories") or []:
        for item in category.get("items") or []:
            if not isinstance(item, dict):
                continue
            item["content_hash"] = material_content_hash(item)
            item["snapshot_revision"] = str(item.get("snapshot_revision") or "")
    for card in result.get("cards") or []:
        if isinstance(card, dict):
            card["content_hash"] = material_content_hash(card)
            card["snapshot_revision"] = str(card.get("snapshot_revision") or "")
            for linked in card.get("materials") or []:
                if isinstance(linked, dict):
                    linked["content_hash"] = material_content_hash(linked)
                    linked["snapshot_revision"] = str(linked.get("snapshot_revision") or "")
    for item in result.get("unlinked") or []:
        if isinstance(item, dict):
            item["content_hash"] = material_content_hash(item)
            item["snapshot_revision"] = str(item.get("snapshot_revision") or "")
    return result


def material_markers(materials: dict[str, Any]) -> list[dict[str, Any]]:
    """Return versioned markers for every material item in ``materials``."""

    markers: list[dict[str, Any]] = []
    for category in materials.get("categories") or []:
        category_key = str(category.get("key") or "")
        for item in category.get("items") or []:
            if not isinstance(item, dict):
                continue
            content_hash = str(item.get("content_hash") or "") or material_content_hash(item)
            markers.append(
                {
                    "source_id": str(item.get("source_id") or ""),
                    "title": str(item.get("title") or ""),
                    "source": str(item.get("source") or ""),
                    "category": str(item.get("category") or category_key),
                    "tags": list(item.get("tags") or []),
                    "stage": str(item.get("stage") or ""),
                    "time": str(item.get("time") or ""),
                    "related_card_ids": list(item.get("related_card_ids") or []),
                    "content_hash": content_hash,
                }
            )
    markers.sort(key=lambda marker: (marker["source_id"], marker["content_hash"]))
    return markers


def _markers_fingerprint(markers: list[dict[str, Any]]) -> list[list[str]]:
    return [[str(m.get("source_id") or ""), str(m.get("content_hash") or "")] for m in markers]


def _markers_digest(markers: list[dict[str, Any]]) -> str:
    encoded = json.dumps(_markers_fingerprint(markers), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def _attach_snapshot_revision(materials: dict[str, Any], revision_id: str) -> None:
    for category in materials.get("categories") or []:
        for item in category.get("items") or []:
            if isinstance(item, dict):
                item["snapshot_revision"] = revision_id
                item.setdefault("content_hash", material_content_hash(item))
    for card in materials.get("cards") or []:
        if not isinstance(card, dict):
            continue
        card["snapshot_revision"] = revision_id
        card.setdefault("content_hash", material_content_hash(card))
        for linked in card.get("materials") or []:
            if isinstance(linked, dict):
                linked["snapshot_revision"] = revision_id
                linked.setdefault("content_hash", material_content_hash(linked))
    for item in materials.get("unlinked") or []:
        if isinstance(item, dict):
            item["snapshot_revision"] = revision_id
            item.setdefault("content_hash", material_content_hash(item))
    materials["material_revision"] = revision_id


def _diff_item(marker: dict[str, Any], **extra: Any) -> dict[str, Any]:
    row = {
        "source_id": str(marker.get("source_id") or ""),
        "title": str(marker.get("title") or ""),
        "source": str(marker.get("source") or ""),
        "category": str(marker.get("category") or ""),
        "tags": list(marker.get("tags") or []),
        "stage": str(marker.get("stage") or ""),
        "time": str(marker.get("time") or ""),
        "content_hash": str(marker.get("content_hash") or ""),
    }
    row.update(extra)
    return row


def _diff_side(items: list[dict[str, Any]]) -> dict[str, Any]:
    sources = sorted({str(item.get("source") or item.get("source_id") or "") for item in items})
    return {
        "count": len(items),
        "sources": [source for source in sources if source],
        "items": items,
    }


def _empty_diff() -> dict[str, Any]:
    return {
        "added": {"count": 0, "sources": [], "items": []},
        "changed": {"count": 0, "sources": [], "items": []},
        "removed": {"count": 0, "sources": [], "items": []},
        "counts": {"added": 0, "changed": 0, "removed": 0},
        "has_changes": False,
    }


def _diff_markers(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> dict[str, Any]:
    prev_map = {str(marker.get("source_id") or ""): marker for marker in previous}
    curr_map = {str(marker.get("source_id") or ""): marker for marker in current}
    added = [
        _diff_item(marker)
        for source_id, marker in sorted(curr_map.items())
        if source_id not in prev_map
    ]
    removed = [
        _diff_item(marker)
        for source_id, marker in sorted(prev_map.items())
        if source_id not in curr_map
    ]
    changed: list[dict[str, Any]] = []
    compare_fields = ("title", "source", "stage", "time", "tags", "related_card_ids")
    for source_id in sorted(set(prev_map) & set(curr_map)):
        old = prev_map[source_id]
        new = curr_map[source_id]
        if str(old.get("content_hash") or "") == str(new.get("content_hash") or ""):
            continue
        fields = [field for field in compare_fields if old.get(field) != new.get(field)]
        if not fields:
            fields = ["content"]
        changed.append(
            _diff_item(
                new,
                changed_fields=fields,
                previous=_diff_item(old),
            )
        )
    diff: dict[str, Any] = {
        "added": _diff_side(added),
        "changed": _diff_side(changed),
        "removed": _diff_side(removed),
        "counts": {
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
        },
        "has_changes": bool(added or changed or removed),
    }
    return diff


def _state_has_outputs(state: dict[str, Any]) -> bool:
    for message in state.get("messages") or []:
        if (
            isinstance(message, dict)
            and message.get("role") == "assistant"
            and str(message.get("content") or "").strip()
        ):
            return True
    draft = state.get("draft")
    if isinstance(draft, dict):
        if draft.get("generated_by") or draft.get("based_on_revision") or draft.get("gaps"):
            return True
        for section in draft.get("sections") or []:
            if isinstance(section, dict) and str(section.get("content") or "").strip():
                return True
    return False


def mark_outputs_stale(state: dict[str, Any], revision_id: str, *, force: bool = False) -> None:
    """Mark existing AI/rule outputs stale when the material revision changes."""

    revision_id = str(revision_id or "")
    messages = state.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            has_meta = bool(
                message.get("kind")
                or message.get("generated_by")
                or message.get("based_on_revision")
            )
            if not has_meta:
                if "材料汇总" in str(message.get("content") or ""):
                    message["is_stale"] = True
                continue
            if force or str(message.get("based_on_revision") or "") != revision_id:
                message["is_stale"] = True
    draft = state.get("draft")
    if isinstance(draft, dict):
        has_draft_output = bool(
            draft.get("generated_by") or draft.get("based_on_revision") or draft.get("gaps")
        )
        if not has_draft_output:
            for section in draft.get("sections") or []:
                if isinstance(section, dict) and str(section.get("content") or "").strip():
                    has_draft_output = True
                    break
        if has_draft_output and (force or str(draft.get("based_on_revision") or "") != revision_id):
            draft["is_stale"] = True
        gaps_meta = draft.get("gaps_meta")
        if isinstance(gaps_meta, dict) and (
            force or str(gaps_meta.get("based_on_revision") or "") != revision_id
        ):
            gaps_meta["is_stale"] = True


def latest_material_revision(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if not state:
        return None
    revisions = state.get("material_revisions")
    if isinstance(revisions, list) and revisions:
        latest = revisions[-1]
        if isinstance(latest, dict):
            return latest
    return None


def sync_material_revision(
    state: dict[str, Any], materials: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Persist a new material snapshot revision when materials changed.

    Returns ``(revision, changed)``.  Unchanged materials reuse the latest
    revision; a change appends a new revision with ``material_diff`` and marks
    existing summary/gap/draft outputs stale without overwriting history.
    """

    markers = material_markers(materials)
    revisions = state.get("material_revisions")
    history: list[dict[str, Any]] = (
        [dict(item) for item in revisions if isinstance(item, dict)]
        if isinstance(revisions, list)
        else []
    )
    latest = history[-1] if history else None
    if latest is not None and _markers_fingerprint(
        latest.get("snapshot") or []
    ) == _markers_fingerprint(markers):
        revision_id = str(latest.get("id") or "")
        _attach_snapshot_revision(materials, revision_id)
        state["material_revisions"] = history
        state["material_revision"] = revision_id
        return latest, False
    revision_id = f"mrev_{secrets.token_hex(6)}"
    diff = _diff_markers(latest.get("snapshot") or [] if latest else [], markers)
    snapshot = [{**marker, "snapshot_revision": revision_id} for marker in markers]
    revision = {
        "id": revision_id,
        "created_at": now_iso(),
        "material_diff": diff,
        "source_count": len(markers),
        "snapshot": snapshot,
    }
    history.append(revision)
    state["material_revisions"] = history
    state["material_revision"] = revision_id
    mark_outputs_stale(state, revision_id)
    _attach_snapshot_revision(materials, revision_id)
    return revision, True


def material_state_status(
    state: dict[str, Any] | None, materials: dict[str, Any]
) -> dict[str, Any]:
    """Compare live materials against the persisted revision (read-only)."""

    markers = material_markers(materials)
    latest = latest_material_revision(state)
    pending_id = f"mrev_pending_{_markers_digest(markers)}"
    if latest is not None:
        changed = _markers_fingerprint(latest.get("snapshot") or []) != _markers_fingerprint(
            markers
        )
        revision_id = pending_id if changed else str(latest.get("id") or "")
        pending_diff = _diff_markers(latest.get("snapshot") or [], markers) if changed else None
    else:
        changed = True
        revision_id = pending_id
        pending_diff = _diff_markers([], markers)
    _attach_snapshot_revision(materials, revision_id)
    return {
        "revision": latest,
        "latest_revision_id": str(latest.get("id") or "") if latest else "",
        "revision_id": revision_id,
        "changed": changed,
        "pending_diff": pending_diff,
        "markers": markers,
        "has_outputs": _state_has_outputs(state or {}),
    }


def _digest_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_id": str(item.get("source_id") or ""),
        "title": _digest_text(item.get("title"), 100),
        "source": str(item.get("source") or ""),
        "summary": _digest_text(item.get("summary"), DIGEST_SUMMARY_LIMIT),
        "tags": [str(tag) for tag in (item.get("tags") or []) if str(tag)],
        "stage": str(item.get("stage") or ""),
        "time": str(item.get("time") or ""),
        "href": str(item.get("href") or ""),
    }


def build_material_digest(
    materials: dict[str, Any],
    *,
    period: dict[str, Any] | None = None,
    revision: dict[str, Any] | str | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the structured ``material_digest.v1`` passed to the review AI."""

    period_source = period if isinstance(period, dict) else (materials.get("period") or {})
    start_value = (
        period_source.get("start_date")
        or period_source.get("start")
        or period_source.get("startDate")
        or ""
    )
    end_value = (
        period_source.get("end_date")
        or period_source.get("end")
        or period_source.get("endDate")
        or ""
    )
    period_info = {
        "kind": str(period_source.get("kind") or "week"),
        "key": str(period_source.get("key") or ""),
        "start": str(start_value),
        "end": str(end_value),
    }
    if isinstance(revision, dict):
        revision_id = str(revision.get("id") or "")
        generated_at = str(revision.get("created_at") or now_iso())
    elif isinstance(revision, str):
        revision_id = revision
        generated_at = now_iso()
    else:
        revision_id = str(materials.get("material_revision") or "")
        generated_at = now_iso()

    cards: list[dict[str, Any]] = []
    for card in materials.get("cards") or []:
        if not isinstance(card, dict):
            continue
        raw_metadata = card.get("metadata")
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        raw_date = str(metadata.get("entry_date") or card.get("time") or "")
        cards.append(
            {
                "card_id": str(card.get("source_id") or card.get("object_id") or ""),
                "title": _digest_text(card.get("title"), 100),
                "date": raw_date[:10],
                "tags": [str(tag) for tag in (card.get("tags") or []) if str(tag)],
                "stage": str(card.get("stage") or ""),
                "summary": _digest_text(card.get("summary"), DIGEST_SUMMARY_LIMIT),
                "linked_materials": [
                    _digest_item(item)
                    for item in (card.get("materials") or [])
                    if isinstance(item, dict)
                ],
            }
        )
    unlinked = [
        _digest_item(item) for item in (materials.get("unlinked") or []) if isinstance(item, dict)
    ]

    categories: dict[str, list[dict[str, Any]]] = {}
    for category in materials.get("categories") or []:
        key = str(category.get("key") or "")
        categories[key] = [item for item in (category.get("items") or []) if isinstance(item, dict)]

    runs_items = categories.get("runs", [])
    run_success = 0
    for item in runs_items:
        source = str(item.get("source") or "")
        status = source.rsplit("·", 1)[-1].strip() if "·" in source else source
        if status == "success":
            run_success += 1
    if runs_items:
        run_summary = f"共 {len(runs_items)} 次运行，成功 {run_success} 次"
        if run_success < len(runs_items):
            run_summary += f"，其他 {len(runs_items) - run_success} 次"
        runs_point: dict[str, Any] = {
            "count": len(runs_items),
            "success": run_success,
            "summary": run_summary,
        }
    else:
        runs_point = {"count": 0, "success": 0, "summary": "无运行记录"}

    health_items = categories.get("health", [])
    if health_items:
        health_parts = [
            f"{_digest_text(item.get('title'), 40)}：{_digest_text(item.get('summary'), 120)}"
            for item in health_items
        ]
        health_point: dict[str, Any] = {
            "status": "已采集",
            "count": len(health_items),
            "summary": _digest_text("；".join(health_parts), 320),
        }
    else:
        health_point = {
            "status": "未采集",
            "reason": "本周期没有健康/运动数据（Garmin 未采集或未配置）",
        }

    metrics_point: dict[str, Any] = {}
    for item in categories.get("metrics", []):
        raw_metadata = item.get("metadata")
        metrics_meta: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        raw_metrics = metrics_meta.get("metrics")
        if isinstance(raw_metrics, dict):
            for key, value in raw_metrics.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    metrics_point[str(key)] = value
    if not metrics_point:
        for item in categories.get("metrics", []):
            summary = _digest_text(item.get("summary"), DIGEST_SUMMARY_LIMIT)
            if summary:
                metrics_point = {"summary": summary}
                break

    context_items = categories.get("context", [])
    intent_item: dict[str, Any] | None = None
    for item in context_items:
        tags = [str(tag) for tag in (item.get("tags") or [])]
        if "intent" in tags or "本周期意图" in str(item.get("title") or ""):
            intent_item = item
            break
    current_intent = (
        _digest_text(intent_item.get("summary"), DIGEST_SUMMARY_LIMIT) if intent_item else None
    )
    previous_next_focus = current_intent
    if isinstance(context, dict):
        if "current_intent" in context:
            current_intent = context.get("current_intent")
        if "previous_next_focus" in context:
            previous_next_focus = context.get("previous_next_focus")
    context_info = {
        "current_intent": current_intent or None,
        "previous_next_focus": previous_next_focus or None,
    }

    card_count = len(cards)
    linked_count = sum(
        len([item for item in (card.get("materials") or []) if isinstance(item, dict)])
        for card in (materials.get("cards") or [])
        if isinstance(card, dict)
    )
    gaps = [
        {
            "kind": str(gap.get("kind") or ""),
            "key": str(gap.get("key") or ""),
            "label": str(gap.get("label") or ""),
            "reason_label": str(gap.get("reason_label") or gap.get("reason") or ""),
        }
        for gap in (materials.get("gaps") or [])
        if isinstance(gap, dict)
    ]
    coverage = {
        "cards": card_count,
        "files": len(categories.get("files", [])),
        "runs": len(categories.get("runs", [])),
        "linked": linked_count,
        "unlinked": len(unlinked),
        "health": len(categories.get("health", [])),
        "captures": len(categories.get("captures", [])),
        "links": len(categories.get("links", [])),
        "supplements": len(categories.get("supplements", [])),
        "metrics": len(categories.get("metrics", [])),
        "context": len(categories.get("context", [])),
        "total": int(materials.get("total") or 0),
        "gaps": gaps,
    }
    return {
        "schema": DIGEST_SCHEMA,
        "period": period_info,
        "meta": {
            "revision_id": revision_id,
            "generated_at": generated_at,
            "source_count": int(materials.get("total") or 0),
        },
        "cards": cards,
        "unlinked": unlinked,
        "data_points": {
            "runs": runs_point,
            "health": health_point,
            "metrics": metrics_point,
        },
        "context": context_info,
        "coverage": coverage,
    }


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
        "period": {
            "kind": str(query.period.get("kind") or "week"),
            "key": str(query.period.get("key") or ""),
            "start": str(query.period.get("start_date") or ""),
            "end": str(query.period.get("end_date") or ""),
        },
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
    _annotate_materials(result)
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
            result["period"] = {
                "kind": str(period.get("kind") or ""),
                "key": str(period.get("key") or ""),
                "start": str(period.get("start_date") or ""),
                "end": str(period.get("end_date") or ""),
            }
            _annotate_materials(result)
            result["summary_text"] = material_summary_text(result)
            return result
    result = {
        "level": str(period.get("kind") or ""),
        "period": {
            "kind": str(period.get("kind") or ""),
            "key": str(period.get("key") or ""),
            "start": str(period.get("start_date") or ""),
            "end": str(period.get("end_date") or ""),
        },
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
    _annotate_materials(result)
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
        "period": {
            "kind": kind,
            "key": str(period.get("key") or ""),
            "start": str(period.get("start_date") or ""),
            "end": str(period.get("end_date") or ""),
        },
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
        "summary_text": "本周材料汇总：当前周期还没有可用材料。",
    }


def group_label(key: str) -> str:
    return TAG_LABELS.get(key, key)


__all__ = [
    "CATEGORY_LABELS",
    "CHILD_KIND_LABELS",
    "DIGEST_SCHEMA",
    "DIGEST_SUMMARY_LIMIT",
    "KIND_LABELS",
    "LONG_KINDS",
    "build_material_digest",
    "collect_materials",
    "group_label",
    "latest_material_revision",
    "long_period_materials",
    "mark_outputs_stale",
    "material_content_hash",
    "material_markers",
    "material_state_status",
    "material_summary_text",
    "sync_material_revision",
]
