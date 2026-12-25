"""Multi-turn period review conversation + single draft state (issue #29).

One in-progress conversation/draft per period, stored under
``review.ai_meta['review_chat']``.  Both the card view and the Markdown view
render from this same state; the authoritative confirmed result is
``review.markdown`` (a single Markdown document, no separate "generate/adopt"
tracks).

All AI calls go through :class:`~task_center.ai_gateway.AIGateway` using the
built-in ``review.chat`` prompt.  When AI is disabled/unavailable/failing, a
deterministic rule draft keeps the conversation usable without blocking.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import date, timedelta
from typing import Any

from task_center.ai_gateway import AIGateway, AIResult
from task_center.config import Config
from task_center.context_builder import TRUST_FACTS, TRUST_UNTRUSTED, ContextSource
from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, periods, planner, review_materials, reviews
from task_center.services.auth import AuthUser
from task_center.services.review_philosophy import (
    default_philosophy,
    normalize_philosophy,
    read_philosophy,
)
from task_center.storage.db import Database
from task_center.storage.models import (
    Period,
    PlannerEntry,
    Review,
)
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, parse_week_label, week_end, week_label, week_start

STATE_KEY = "review_chat"
UNTRUSTED_CATEGORIES = {"captures", "files", "links"}


# ---------------------------------------------------------------------------
# Markdown rendering / legacy compatibility


def render_draft_markdown(draft: dict[str, Any]) -> str:
    """Render the single draft state into Markdown (canonical text)."""
    sections = [section for section in (draft.get("sections") or []) if isinstance(section, dict)]
    lines: list[str] = []
    for section in sections:
        title = str(section.get("title") or "").strip()
        if not title:
            continue
        content = str(section.get("content") or "").strip()
        lines.append(f"## {title}")
        lines.append("")
        if content:
            lines.append(content)
            lines.append("")
        sources = [str(item) for item in (section.get("sources") or []) if str(item)]
        if sources:
            lines.append("来源：" + "、".join(sources))
            lines.append("")
    return "\n".join(lines).strip() + ("\n" if lines else "")


def legacy_fields_markdown(review: dict[str, Any]) -> str:
    """Derive Markdown for old reviews that only have the six human fields."""
    mapping = (
        ("intent", "意图"),
        ("input_summary", "输入"),
        ("output_text", "输出"),
        ("change_did", "做成了什么"),
        ("change_self", "自身改变"),
        ("next_steps", "下一步"),
    )
    lines: list[str] = []
    for key, title in mapping:
        value = str(review.get(key) or "").strip()
        if not value:
            continue
        lines.append(f"## {title}")
        lines.append("")
        lines.append(value)
        lines.append("")
    if lines:
        return "\n".join(lines).strip() + "\n"
    meta = dict(review.get("ai_meta") or {})
    legacy = meta.get("legacy")
    if isinstance(legacy, dict) and legacy.get("legacy_content"):
        return str(legacy["legacy_content"]).strip() + "\n"
    draft = meta.get("ai_draft")
    if isinstance(draft, dict) and isinstance(draft.get("fields"), dict):
        fields = draft["fields"]
        lines = []
        for key, title in mapping:
            value = str(fields.get(key) or "").strip()
            if not value:
                continue
            lines.append(f"## {title}")
            lines.append("")
            lines.append(value)
            lines.append("")
        if lines:
            return "\n".join(lines).strip() + "\n"
    return ""


def effective_review_markdown(review: dict[str, Any]) -> str:
    """Return the authoritative Markdown for a review (new or legacy)."""
    markdown = str(review.get("markdown") or "").strip()
    if markdown:
        return markdown + "\n"
    chat = dict((review.get("ai_meta") or {}).get(STATE_KEY) or {})
    draft = chat.get("draft") if isinstance(chat.get("draft"), dict) else None
    if draft:
        rendered = render_draft_markdown(draft)
        if rendered.strip():
            return rendered
    return legacy_fields_markdown(review)


# ---------------------------------------------------------------------------
# State helpers


def _empty_draft(philosophy: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "sections": [{"title": item["title"], "content": "", "sources": []} for item in philosophy],
        "gaps": [],
        "next_steps": [],
        "strengthen": [],
        "statements": [],
        "updated_at": now_iso(),
    }


def _initial_state(philosophy: list[dict[str, str]]) -> dict[str, Any]:
    now = now_iso()
    return {
        "version": 1,
        "philosophy": philosophy,
        "messages": [],
        "draft": _empty_draft(philosophy),
        "supplements": [],
        "ended": False,
        "ended_at": None,
        "next_candidates": [],
        "created_candidates": {},
        "created_at": now,
        "updated_at": now,
    }


def chat_state(review: dict[str, Any] | None) -> dict[str, Any] | None:
    if not review:
        return None
    raw = (review.get("ai_meta") or {}).get(STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else None


def _parse_missing_titles(state: dict[str, Any]) -> list[dict[str, str]]:
    philosophy = state.get("philosophy")
    if isinstance(philosophy, list) and philosophy:
        return normalize_philosophy(philosophy)
    return default_philosophy()


async def _save_state(
    db: Database,
    *,
    review_id: str,
    state: dict[str, Any],
    markdown: str | None = None,
    actor: AuthUser,
    owner_id: str,
) -> dict[str, Any]:
    now = now_iso()
    state["updated_at"] = now
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != owner_id:
            raise NotFoundError("复盘不存在", code="review_not_found")
        meta = dict(review.ai_meta or {})
        meta[STATE_KEY] = state
        review.ai_meta = meta
        if markdown is not None:
            review.markdown = markdown
        review.actor_id = actor.id
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return reviews.review_dict(review, period=period)


# ---------------------------------------------------------------------------
# Draft normalization


_INTERROGATIVE = ("为什么", "怎么", "如何", "是否", "依据", "证据", "帮我", "请问", "吗")


def _is_statement(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 3:
        return False
    if stripped.endswith(("?", "？")):
        return False
    return not any(stripped.startswith(prefix) for prefix in _INTERROGATIVE)


def _dedupe(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        text = str(line or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        output.append(text)
    return output


def _normalize_sections(
    philosophy: list[dict[str, str]],
    previous: dict[str, Any],
    ai_sections: list[dict[str, Any]] | None,
    *,
    notes: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Return (sections, next_steps, strengthen) normalized against philosophy."""
    prev_by_title = {
        str(section.get("title") or ""): dict(section)
        for section in (previous.get("sections") or [])
        if isinstance(section, dict)
    }
    ai_by_title: dict[str, dict[str, Any]] = {}
    for section in ai_sections or []:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "").strip()
        if not title:
            continue
        ai_by_title[title] = section

    next_steps = _dedupe(
        [str(item) for item in (previous.get("next_steps") or []) if str(item).strip()]
    )
    strengthen = _dedupe(
        [str(item) for item in (previous.get("strengthen") or []) if str(item).strip()]
    )

    ordered: list[dict[str, Any]] = []
    titles = [item["title"] for item in philosophy]
    for title in titles:
        if title in ai_by_title:
            source = ai_by_title[title]
            content = str(source.get("content") or "").strip()
            sources = [str(item) for item in (source.get("sources") or []) if str(item)]
        elif title in prev_by_title:
            source = prev_by_title[title]
            content = str(source.get("content") or "").strip()
            sources = [str(item) for item in (source.get("sources") or []) if str(item)]
        else:
            content = ""
            sources = []
        ordered.append({"title": title, "content": content, "sources": sources})
    # Keep AI extra custom sections (not in philosophy) after the ordered ones.
    for title, source in ai_by_title.items():
        if title in titles:
            continue
        ordered.append(
            {
                "title": title,
                "content": str(source.get("content") or "").strip(),
                "sources": [str(item) for item in (source.get("sources") or []) if str(item)],
            }
        )
    if notes:
        for note in notes:
            if not any(note in str(section.get("content") or "") for section in ordered):
                target = next(
                    (s for s in ordered if "改变" in str(s.get("title") or "")),
                    ordered[-1] if ordered else None,
                )
                if target is None:
                    target = {"title": "补充", "content": "", "sources": []}
                    ordered.append(target)
                existing = str(target.get("content") or "")
                line = f"- 用户明确说法：{note}"
                target["content"] = (existing + "\n" + line).strip() if existing else line
    return ordered, next_steps, strengthen


def _apply_next_and_strengthen(
    sections: list[dict[str, Any]],
    next_steps: list[str],
    strengthen: list[str],
) -> list[dict[str, Any]]:
    def _replace_bullets(section: dict[str, Any], items: list[str], fallback_title: str) -> None:
        if not items:
            return
        existing = str(section.get("content") or "").strip()
        lines = [line for line in existing.splitlines() if line.strip()]
        bullets = [f"- {item}" for item in items]
        kept = [line for line in lines if line not in bullets]
        merged = "\n".join([*kept, *bullets]).strip()
        section["content"] = merged

    next_section = next((s for s in sections if str(s.get("title")) == "下一步"), None)
    if next_steps:
        if next_section is None:
            next_section = {"title": "下一步", "content": "", "sources": []}
            sections.append(next_section)
        _replace_bullets(next_section, next_steps, "下一步")
    strengthen_section = next((s for s in sections if str(s.get("title")) == "下周期加强"), None)
    if strengthen:
        if strengthen_section is None:
            strengthen_section = {"title": "下周期加强", "content": "", "sources": []}
            sections.append(strengthen_section)
        _replace_bullets(strengthen_section, strengthen, "下周期加强")
    elif (
        strengthen_section is not None and not str(strengthen_section.get("content") or "").strip()
    ):
        sections.remove(strengthen_section)
    return sections


def _normalize_gaps(
    previous: dict[str, Any], ai_gaps: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    resolutions: dict[str, str] = {}
    for gap in previous.get("gaps") or []:
        if isinstance(gap, dict) and gap.get("question") and gap.get("resolution"):
            resolutions[str(gap["question"])] = str(gap["resolution"])
    gaps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for gap in ai_gaps or []:
        if not isinstance(gap, dict):
            continue
        question = str(gap.get("question") or "").strip()
        if not question or question in seen:
            continue
        seen.add(question)
        gaps.append(
            {
                "question": question,
                "sources": [str(item) for item in (gap.get("sources") or []) if str(item)],
                "resolution": resolutions.get(question, ""),
            }
        )
    return gaps


def _supplement_source_id(supplement: dict[str, Any]) -> str:
    return f"supp_{supplement.get('id')}"


def _ensure_supplements_in_sections(
    sections: list[dict[str, Any]],
    supplements: list[dict[str, Any]],
    philosophy: list[dict[str, str]],
) -> None:
    """Keep conversation-supplied supplements visible in the current draft."""
    for supplement in supplements:
        if not isinstance(supplement, dict):
            continue
        source_id = _supplement_source_id(supplement)
        already = any(
            source_id in [str(item) for item in (section.get("sources") or [])]
            or source_id in str(section.get("content") or "")
            for section in sections
        )
        if already:
            continue
        title = str(supplement.get("title") or "补充材料").strip()
        text = str(supplement.get("text") or "").strip()
        line = f"- 对话补充：{title}：{text} [{source_id}]".strip()
        target = next(
            (
                s
                for s in sections
                if str(s.get("title") or "") in ("输入", "输入区")
                or "输入" in str(s.get("title") or "")
            ),
            None,
        )
        if target is None:
            target = next(
                (s for s in sections if str(s.get("title") or "") == "意图"),
                sections[-1] if sections else None,
            )
        if target is None:
            target = {
                "title": philosophy[0]["title"] if philosophy else "补充",
                "content": "",
                "sources": [],
            }
            sections.append(target)
        existing = str(target.get("content") or "").strip()
        target["content"] = f"{existing}\n{line}".strip() if existing else line
        sources = [str(item) for item in (target.get("sources") or []) if str(item)]
        if source_id not in sources:
            sources.append(source_id)
        target["sources"] = sources


# ---------------------------------------------------------------------------
# Prompt context


def _materials_text(materials: dict[str, Any]) -> str:
    lines: list[str] = []
    for category in materials.get("categories") or []:
        lines.append(f"### {category['label']}（{category['count']}）")
        for item in category.get("items") or []:
            lines.append(
                f"- [{item['source_id']}] {item.get('time', '')} · {item.get('source', '')} · "
                f"{item.get('title', '')}：{item.get('summary', '')} ({item.get('href', '')})"
            )
    if materials.get("gaps"):
        lines.append("### 缺口（未确认/缺失子周期）")
        for gap in materials["gaps"]:
            lines.append(
                f"- [{gap.get('kind')} {gap.get('key')}] {gap.get('reason_label', '')} "
                f"({gap.get('href', '')})"
            )
    if not lines:
        return "(本周没有可用材料)"
    return "\n".join(lines)


def _context_sources(materials: dict[str, Any]) -> tuple[list[ContextSource], list[ContextSource]]:
    sources: list[ContextSource] = []
    untrusted: list[ContextSource] = []
    for category in materials.get("categories") or []:
        category_key = str(category.get("key") or "")
        for item in category.get("items") or []:
            trust = TRUST_UNTRUSTED if category_key in UNTRUSTED_CATEGORIES else TRUST_FACTS
            source = ContextSource(
                source_id=str(item["source_id"]),
                source_type=category_key,
                snippet=f"{item.get('time', '')} {item.get('source', '')} {item.get('title', '')}\n"
                f"{item.get('summary', '')}",
                trust=trust,
                title=str(item.get("title") or ""),
            )
            if trust == TRUST_UNTRUSTED:
                untrusted.append(source)
            else:
                sources.append(source)
    return sources, untrusted


def _philosophy_text(philosophy: list[dict[str, str]]) -> str:
    return "\n".join(f"{index + 1}. {item['title']}" for index, item in enumerate(philosophy))


def _history_text(messages: list[dict[str, Any]], limit: int = 20) -> str:
    lines: list[str] = []
    for message in messages[-limit:]:
        role = "用户" if message.get("role") == "user" else "AI"
        lines.append(f"{role}：{str(message.get('content') or '')[:500]}")
    return "\n".join(lines) or "(无)"


def _as_draft(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _draft_text(state: dict[str, Any]) -> str:
    draft = _as_draft(state.get("draft")) or {}
    markdown = render_draft_markdown(draft)
    return markdown.strip() or "(空草稿)"


def _rule_draft(
    philosophy: list[dict[str, str]],
    materials: dict[str, Any],
    previous: dict[str, Any],
    *,
    fallback_reason: str = "",
) -> dict[str, Any]:
    """Deterministic rule-based draft used when AI is unavailable."""
    by_category: dict[str, list[dict[str, Any]]] = {
        str(category.get("key")): list(category.get("items") or [])
        for category in materials.get("categories") or []
    }
    lines_by_root: dict[str, list[str]] = {}
    cards = by_category.get("cards", [])
    captures_items = by_category.get("captures", [])
    files_items = by_category.get("files", [])
    runs_items = by_category.get("runs", [])
    links_items = by_category.get("links", [])
    children_items = by_category.get("children", [])
    supplements = by_category.get("supplements", [])

    def _entry_lines(items: list[dict[str, Any]]) -> list[str]:
        return [
            f"- {item.get('title', '')}：{item.get('summary', '')} [{item.get('source_id')}]"
            for item in items
        ]

    if cards:
        lines_by_root["input"] = _entry_lines(cards)
        lines_by_root["output"] = _entry_lines(cards)
        lines_by_root["done"] = _entry_lines(cards)
    if captures_items:
        lines_by_root.setdefault("input", []).extend(_entry_lines(captures_items))
    if files_items:
        lines_by_root.setdefault("input", []).extend(_entry_lines(files_items))
    if runs_items:
        lines_by_root.setdefault("output", []).extend(_entry_lines(runs_items))
    if links_items:
        lines_by_root.setdefault("input", []).extend(_entry_lines(links_items))
    if supplements:
        lines_by_root.setdefault("input", []).extend(_entry_lines(supplements))
    if children_items:
        lines_by_root["input"] = _entry_lines(children_items)
        lines_by_root["output"] = _entry_lines(children_items)
        lines_by_root["done"] = _entry_lines(children_items)

    sources_by_root: dict[str, list[str]] = {}
    for key, lines in lines_by_root.items():
        ids = re.findall(r"\[([A-Za-z0-9_:\-]+)\]", "\n".join(lines))
        sources_by_root[key] = _dedupe(ids)

    sections: list[dict[str, Any]] = []
    for item in philosophy:
        section_id = str(item.get("id") or "")
        content = "\n".join(lines_by_root.get(section_id, [])).strip()
        sections.append(
            {
                "title": item["title"],
                "content": content,
                "sources": sources_by_root.get(section_id, []),
            }
        )
    gaps: list[dict[str, Any]] = []
    if materials.get("total", 0) == 0:
        gaps.append(
            {
                "question": "当前周期还没有可用材料，能补充具体做了什么、产出了什么吗？",
                "sources": [],
            }
        )
    reply = (
        "AI 暂不可用，已按当前材料和理念生成规则草稿；你可以继续补充事实或材料。"
        if fallback_reason
        else "已按当前材料更新草稿。"
    )
    return {
        "reply": reply,
        "sections": sections,
        "gaps": gaps,
        "next_steps": list(previous.get("next_steps") or []),
        "strengthen": list(previous.get("strengthen") or []),
    }


def _parse_ai_payload(result: AIResult) -> dict[str, Any] | None:
    if isinstance(result.data, dict):
        return result.data
    text = str(result.text or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return None


# ---------------------------------------------------------------------------
# Conversation


async def _invoke_update(
    db: Database,
    *,
    config: Config | None,
    gateway: AIGateway | None,
    actor: AuthUser,
    owner_id: str,
    period: dict[str, Any],
    review: dict[str, Any],
    state: dict[str, Any],
    message: str,
    first_turn: bool = False,
) -> dict[str, Any]:
    philosophy = _parse_missing_titles(state)
    draft_previous = _as_draft(state.get("draft")) or _empty_draft(philosophy)
    supplements = list(state.get("supplements") or [])
    materials = await review_materials.collect_materials(
        db,
        owner_id=owner_id,
        period=period,
        config=config,
        extras=[item for item in supplements if isinstance(item, dict)],
    )
    period_label = (
        f"{period.get('kind')} {period.get('key')} "
        f"({period.get('start_date')}~{period.get('end_date')})"
    )
    variables = {
        "period": period_label,
        "philosophy": _philosophy_text(philosophy),
        "materials": _materials_text(materials),
        "draft": _draft_text(state),
        "history": _history_text(list(state.get("messages") or [])),
        "message": message or "(开始复盘)",
    }
    sources, untrusted = _context_sources(materials)
    context = {
        "sources": sources,
        "untrusted": untrusted,
        "user_text": message or None,
        "facts": {
            "period": period_label,
            "philosophy": _philosophy_text(philosophy),
            "material_count": materials.get("total", 0),
        },
    }
    result: AIResult | None = None
    if gateway is not None:
        try:
            result = await gateway.invoke(
                "review.chat",
                variables,
                context=context,
                owner_id=owner_id,
                actor_id=actor.id,
            )
        except Exception as exc:  # pragma: no cover - gateway should not raise
            result = None
            ai_error = str(exc)
        else:
            ai_error = ""
    else:
        ai_error = "未配置 AI Gateway"
    now = now_iso()
    messages = [dict(item) for item in (state.get("messages") or []) if isinstance(item, dict)]
    statements = [
        str(item) for item in (draft_previous.get("statements") or []) if str(item).strip()
    ]
    if message and not first_turn:
        messages.append(
            {
                "role": "user",
                "content": message,
                "created_at": now,
                "ai_generated": False,
            }
        )
        if _is_statement(message):
            statements = _dedupe([*statements, message])
    payload: dict[str, Any] | None = None
    if result is not None and result.ok:
        payload = _parse_ai_payload(result)
        if payload is None and result.text.strip():
            payload = {
                "reply": result.text.strip(),
                "sections": [],
                "gaps": None,
                "next_steps": None,
                "strengthen": None,
            }
    if payload is None:
        reason = ai_error or (
            str(result.error or result.status) if result is not None else "AI 不可用"
        )
        rule = _rule_draft(philosophy, materials, draft_previous, fallback_reason=reason)
        # Preserve explicit user statements on top of the rule draft.
        ai_sections = rule["sections"]
        next_steps = rule.get("next_steps") or []
        strengthen = rule.get("strengthen") or []
        gaps_payload = rule.get("gaps") or []
        reply = str(rule.get("reply") or "")
        ai_meta = {
            "fallback": True,
            "ai_status": result.status if result is not None else "disabled",
        }
        source_ids: list[str] = []
    else:
        ai_sections = [
            dict(item) for item in (payload.get("sections") or []) if isinstance(item, dict)
        ]
        next_steps = (
            _dedupe([str(item) for item in (payload.get("next_steps") or []) if str(item).strip()])
            if isinstance(payload.get("next_steps"), list)
            else list(draft_previous.get("next_steps") or [])
        )
        strengthen = (
            _dedupe([str(item) for item in (payload.get("strengthen") or []) if str(item).strip()])
            if isinstance(payload.get("strengthen"), list)
            else list(draft_previous.get("strengthen") or [])
        )
        gaps_payload = payload.get("gaps") if isinstance(payload.get("gaps"), list) else []
        reply = str(payload.get("reply") or "").strip() or "已更新当前草稿。"
        ai_meta = dict(result.ai_generated or {}) if result is not None else {}
        if result is not None and result.audit_id:
            ai_meta["invocation_id"] = result.audit_id
        source_ids = list(result.source_ids) if result is not None else []
        ai_meta["source_ids"] = source_ids

    notes = [statement for statement in statements if _is_statement(statement)]
    sections, _prev_next, _prev_strengthen = _normalize_sections(
        philosophy, draft_previous, ai_sections, notes=notes
    )
    normalized_next = _dedupe([*next_steps])
    normalized_strengthen = _dedupe([*strengthen])
    sections = _apply_next_and_strengthen(sections, normalized_next, normalized_strengthen)
    _ensure_supplements_in_sections(
        sections,
        [item for item in (state.get("supplements") or []) if isinstance(item, dict)],
        philosophy,
    )
    gaps = _normalize_gaps(draft_previous, gaps_payload if isinstance(gaps_payload, list) else [])
    draft = {
        "sections": sections,
        "gaps": gaps,
        "next_steps": normalized_next,
        "strengthen": normalized_strengthen,
        "statements": statements,
        "updated_at": now,
    }
    messages.append(
        {
            "role": "assistant",
            "content": reply,
            "created_at": now,
            "ai_generated": ai_meta,
            "source_ids": source_ids,
        }
    )
    state["philosophy"] = philosophy
    state["messages"] = messages[-60:]
    state["draft"] = draft
    markdown = render_draft_markdown(draft)
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=markdown,
        actor=actor,
        owner_id=owner_id,
    )
    return {
        "ok": payload is not None,
        "fallback": payload is None,
        "status": "ok" if payload is not None else "fallback",
        "error": "" if payload is not None else ai_error,
        "reply": reply,
        "review": updated,
        "state": state,
        "materials": materials,
    }


async def _period_dict(
    db: Database, period_id: str, *, actor: AuthUser, owner_id: str
) -> dict[str, Any]:
    period = await periods.get_period(db, period_id, actor=actor, owner_id=owner_id)
    return periods.period_dict(period)


async def load_review_or_none(
    db: Database, period_id: str, *, actor: AuthUser | None, owner_id: str
) -> dict[str, Any] | None:
    return await reviews.get_review_for_period(db, period_id, actor=actor, owner_id=owner_id)


async def start_or_resume(
    db: Database,
    period_id: str,
    *,
    gateway: AIGateway | None,
    config: Config | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Return the in-progress review conversation state; start it on first entry."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    review = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if review is not None and review["status"] in ("confirmed", "skipped"):
        return {"review": review, "state": chat_state(review), "started": False}
    review = review or await reviews.get_or_create_review(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(review)
    if state is not None and isinstance(state.get("draft"), dict):
        return {"review": review, "state": state, "started": False}
    philosophy = read_philosophy(config)
    state = _initial_state(philosophy)
    # Persist the initial snapshot first so concurrent reads see it; then call AI.
    review = await _save_state(
        db, review_id=str(review["id"]), state=state, actor=acting, owner_id=target
    )
    result = await _invoke_update(
        db,
        config=config,
        gateway=gateway,
        actor=acting,
        owner_id=target,
        period=period,
        review=review,
        state=state,
        message="",
        first_turn=True,
    )
    return {"review": result["review"], "state": result["state"], "started": True}


async def send_message(
    db: Database,
    period_id: str,
    message: str,
    *,
    gateway: AIGateway | None,
    config: Config | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """One user turn: AI replies with full context and updates the same draft."""
    clean = str(message or "").strip()
    if not clean:
        raise ValidationError("发言不能为空", code="invalid_review_message")
    if len(clean) > 4000:
        raise ValidationError("发言过长（最多 4000 字）", code="invalid_review_message")
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    started = await start_or_resume(
        db, period_id, gateway=gateway, config=config, actor=acting, owner_id=target
    )
    review = started["review"]
    if review["status"] in ("confirmed", "skipped"):
        raise ValidationError("复盘已确认/跳过，不能继续写入草稿", code="review_finalized")
    state = started["state"] or _initial_state(read_philosophy(config))
    if state.get("ended"):
        state["ended"] = False
    return await _invoke_update(
        db,
        config=config,
        gateway=gateway,
        actor=acting,
        owner_id=target,
        period=period,
        review=review,
        state=state,
        message=clean,
    )


async def add_supplement(
    db: Database,
    period_id: str,
    *,
    title: str = "",
    text: str = "",
    config: Config | None = None,
    gateway: AIGateway | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Add a conversation-supplied material; it enters materials + AI context."""
    clean_text = str(text or "").strip()
    clean_title = str(title or "").strip()
    if not clean_text and not clean_title:
        raise ValidationError("补充材料需要标题或内容", code="invalid_review_supplement")
    acting, target = await _owner_write(db, actor, owner_id)
    started = await start_or_resume(
        db, period_id, gateway=gateway, config=config, actor=acting, owner_id=target
    )
    review = started["review"]
    if review["status"] in ("confirmed", "skipped"):
        raise ValidationError("复盘已确认/跳过，不能继续修改", code="review_finalized")
    state = started["state"] or _initial_state(read_philosophy(config))
    now = now_iso()
    supplement = {
        "id": f"rs_{secrets.token_hex(6)}",
        "title": clean_title or "补充材料",
        "text": clean_text,
        "added_at": now,
    }
    state.setdefault("supplements", []).append(supplement)
    state.setdefault("messages", []).append(
        {
            "role": "user",
            "content": f"补充材料：{supplement['title']}\n{clean_text}".strip(),
            "created_at": now,
            "ai_generated": False,
            "supplement": True,
        }
    )
    if state.get("ended"):
        state["ended"] = False
    philosophy = _parse_missing_titles(state)
    draft = _as_draft(state.get("draft")) or _empty_draft(philosophy)
    sections = list(draft.get("sections") or [])
    _ensure_supplements_in_sections(
        sections,
        [item for item in (state.get("supplements") or []) if isinstance(item, dict)],
        philosophy,
    )
    draft["sections"] = sections
    draft["updated_at"] = now
    state["draft"] = draft
    markdown = render_draft_markdown(draft)
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=markdown,
        actor=acting,
        owner_id=target,
    )
    return {"review": updated, "state": state, "supplement": supplement}


async def append_to_draft(
    db: Database,
    period_id: str,
    *,
    content: str,
    section_title: str = "",
    config: Config | None = None,
    gateway: AIGateway | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Add the user's own content to the current draft (same state)."""
    clean = str(content or "").strip()
    if not clean:
        raise ValidationError("草稿内容不能为空", code="invalid_review_draft")
    acting, target = await _owner_write(db, actor, owner_id)
    started = await start_or_resume(
        db, period_id, gateway=gateway, config=config, actor=acting, owner_id=target
    )
    review = started["review"]
    if review["status"] in ("confirmed", "skipped"):
        raise ValidationError("复盘已确认/跳过，不能继续修改", code="review_finalized")
    state = started["state"] or _initial_state(read_philosophy(config))
    draft = state.setdefault("draft", _empty_draft(_parse_missing_titles(state)))
    sections = draft.setdefault("sections", [])
    target_section: dict[str, Any] | None = None
    if section_title:
        target_section = next((s for s in sections if str(s.get("title")) == section_title), None)
    if target_section is None and sections:
        target_section = sections[0]
    if target_section is None:
        target_section = {"title": section_title or "补充", "content": "", "sources": []}
        sections.append(target_section)
    existing = str(target_section.get("content") or "").strip()
    target_section["content"] = f"{existing}\n{clean}".strip() if existing else clean
    draft["updated_at"] = now_iso()
    state.setdefault("messages", []).append(
        {
            "role": "user",
            "content": f"草稿补充：{clean}",
            "created_at": now_iso(),
            "ai_generated": False,
            "draft_edit": True,
        }
    )
    if state.get("ended"):
        state["ended"] = False
    markdown = render_draft_markdown(draft)
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=markdown,
        actor=acting,
        owner_id=target,
    )
    return {"review": updated, "state": state}


async def resolve_gap(
    db: Database,
    period_id: str,
    *,
    index: int,
    action: str,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Persist a gap decision: ``now`` (补充) or ``next_cycle`` (下周期加强)."""
    if action not in ("now", "next_cycle"):
        raise ValidationError("无效缺口处理方式", code="invalid_review_gap")
    acting, target = await _owner_write(db, actor, owner_id)
    review = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    state = chat_state(review)
    if review is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    draft = state.setdefault("draft", _empty_draft(_parse_missing_titles(state)))
    gaps = draft.get("gaps") or []
    if index < 0 or index >= len(gaps):
        raise ValidationError("缺口不存在", code="invalid_review_gap")
    gap = gaps[index]
    gap["resolution"] = action
    if action == "next_cycle":
        strengthen = _dedupe([*(draft.get("strengthen") or []), str(gap.get("question") or "")])
        draft["strengthen"] = strengthen
        draft["sections"] = _apply_next_and_strengthen(
            list(draft.get("sections") or []),
            list(draft.get("next_steps") or []),
            strengthen,
        )
    draft["updated_at"] = now_iso()
    markdown = render_draft_markdown(draft)
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=markdown,
        actor=acting,
        owner_id=target,
    )
    return {"review": updated, "state": state, "draft": draft, "gap": gap}


# ---------------------------------------------------------------------------
# End / candidates / confirm


def _candidate_key(review_id: str, kind: str, text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{review_id}:{kind}:{digest}"


def build_candidates(review_id: str, draft: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    strengthen_items = [
        str(gap.get("question") or "")
        for gap in (draft.get("gaps") or [])
        if isinstance(gap, dict) and gap.get("resolution") == "next_cycle"
    ]
    next_items = list(draft.get("next_steps") or [])
    # Also derive candidates from the rendered 下一步 section so manual edits in
    # the current draft flow into end-of-review candidates.
    for section in draft.get("sections") or []:
        if not isinstance(section, dict) or str(section.get("title") or "") != "下一步":
            continue
        for raw_line in str(section.get("content") or "").splitlines():
            line = raw_line.strip()
            if line.startswith(("- ", "* ")):
                line = line[2:].strip()
            if line and not line.endswith(("?", "？")):
                next_items.append(line)
    for kind, items in (
        ("next", next_items),
        ("strengthen", strengthen_items),
    ):
        for raw in items:
            text = str(raw or "").strip().lstrip("- ").strip()
            if not text:
                continue
            key = _candidate_key(review_id, kind, text)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                {
                    "key": key,
                    "kind": kind,
                    "text": text,
                    "label": "下一步" if kind == "next" else "下周期加强",
                }
            )
    return candidates


def next_week_for_period(period: dict[str, Any]) -> tuple[str, date]:
    kind = str(period.get("kind") or "")
    key = str(period.get("key") or "")
    if kind == "week":
        start = parse_week_label(key) + timedelta(days=7)
    else:
        end = parse_date(str(period.get("end_date") or ""))
        start = week_start(end + timedelta(days=1))
    return week_label(start), start


async def end_review(
    db: Database,
    period_id: str,
    *,
    config: Config | None = None,
    gateway: AIGateway | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """End the conversation: keep only the Markdown final copy + candidates."""
    acting, target = await _owner_write(db, actor, owner_id)
    started = await start_or_resume(
        db, period_id, gateway=gateway, config=config, actor=acting, owner_id=target
    )
    review = started["review"]
    if review["status"] == "confirmed":
        return {
            "review": review,
            "state": started["state"],
            "markdown": effective_review_markdown(review),
        }
    state = started["state"] or _initial_state(read_philosophy(config))
    draft = _as_draft(state.get("draft")) or {}
    markdown = render_draft_markdown(draft)
    state["ended"] = True
    state["ended_at"] = now_iso()
    state["next_candidates"] = build_candidates(str(review["id"]), draft)
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=markdown,
        actor=acting,
        owner_id=target,
    )
    return {"review": updated, "state": state, "markdown": markdown}


async def continue_review(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    review = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    state = chat_state(review)
    if review is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    if review["status"] == "confirmed":
        raise ValidationError("复盘已确认，不能回到草稿", code="review_finalized")
    state["ended"] = False
    updated = await _save_state(
        db,
        review_id=str(review["id"]),
        state=state,
        markdown=render_draft_markdown(state.get("draft") or {}),
        actor=acting,
        owner_id=target,
    )
    return {"review": updated, "state": state}


async def confirm_review_with_candidates(
    db: Database,
    period_id: str,
    *,
    selected_keys: list[str],
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Confirm the review; idempotently create selected next-step planner cards."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    review = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    state = chat_state(review)
    created_entries: list[dict[str, Any]] = []
    skipped_entries: list[dict[str, Any]] = []
    if review is not None and state is not None and review["status"] != "confirmed":
        draft = _as_draft(state.get("draft")) or {}
        markdown = render_draft_markdown(draft)
        candidates = build_candidates(str(review["id"]), draft)
        if not state.get("next_candidates"):
            state["next_candidates"] = candidates
        by_key = {item["key"]: item for item in state["next_candidates"]}
        for item in candidates:
            by_key.setdefault(item["key"], item)
        chosen = [by_key[key] for key in selected_keys if key in by_key]
        if chosen:
            created_entries, skipped_entries = await _create_candidate_entries(
                db,
                period=period,
                review=review,
                state=state,
                chosen=chosen,
                actor=acting,
                owner_id=target,
            )
        state["ended"] = True
        review = await _save_state(
            db,
            review_id=str(review["id"]),
            state=state,
            markdown=markdown,
            actor=acting,
            owner_id=target,
        )
    elif review is not None and state is None and review["status"] != "confirmed":
        # Legacy review without conversation state: keep plain confirm flow.
        review = review
    if review is None:
        raise NotFoundError("复盘不存在", code="review_not_found")
    confirmed = await reviews.confirm_review(db, str(review["id"]), actor=acting, owner_id=target)
    return {
        "review": confirmed,
        "state": state,
        "created_entries": created_entries,
        "skipped_entries": skipped_entries,
    }


async def _existing_candidate_entries(
    db: Database, *, owner_id: str, start_date: date, end_date: date
) -> dict[str, dict[str, Any]]:
    entries = await planner.list_entries_between(
        db, owner_id=owner_id, start_date=start_date, end_date=end_date
    )
    mapping: dict[str, dict[str, Any]] = {}
    for entry in entries:
        source = entry.get("source")
        source_map = source if isinstance(source, dict) else {}
        candidate_key = str(source_map.get("candidate_key") or "")
        if candidate_key:
            mapping[candidate_key] = entry
    return mapping


async def _create_candidate_entries(
    db: Database,
    *,
    period: dict[str, Any],
    review: dict[str, Any],
    state: dict[str, Any],
    chosen: list[dict[str, Any]],
    actor: AuthUser,
    owner_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    next_week, next_start = next_week_for_period(period)
    next_end = week_end(next_start)
    existing = await _existing_candidate_entries(
        db, owner_id=owner_id, start_date=next_start, end_date=next_end
    )
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    created_map = dict(state.get("created_candidates") or {})
    for candidate in chosen:
        key = str(candidate["key"])
        if key in existing:
            created_map[key] = str(existing[key]["id"])
            skipped.append({**candidate, "entry_id": existing[key]["id"]})
            continue
        if key in created_map and not existing:
            # Entry may have been edited/moved to another week; still idempotent.
            prior_id = str(created_map[key])
            found = await _find_entry_by_source(
                db, owner_id=owner_id, candidate_key=key, entry_id=prior_id
            )
            if found is not None:
                existing[key] = found
                skipped.append({**candidate, "entry_id": found["id"]})
                continue
        source = {
            "type": "review",
            "review_id": str(review["id"]),
            "review_kind": str(period.get("kind") or ""),
            "review_key": str(period.get("key") or ""),
            "candidate_key": key,
            "candidate_kind": str(candidate.get("kind") or "next"),
            "section": "下一步",
            "text": str(candidate.get("text") or ""),
        }
        entry = await planner.create_entry(
            db,
            entry_date=next_start.isoformat(),
            tag="work",
            start_time=None,
            end_time=None,
            content=str(candidate.get("text") or ""),
            source=source,
            actor=actor,
        )
        existing[key] = entry
        created_map[key] = str(entry["id"])
        created.append({**candidate, "entry_id": entry["id"], "week": next_week})
    state["created_candidates"] = created_map
    return created, skipped


async def _find_entry_by_source(
    db: Database, *, owner_id: str, candidate_key: str, entry_id: str
) -> dict[str, Any] | None:
    async with db.session() as session:
        entry = await session.get(PlannerEntry, entry_id)
    if entry is not None and entry.owner_id == owner_id:
        source = dict(entry.source or {})
        if source.get("candidate_key") == candidate_key:
            return planner.entry_dict(entry)
    return None


# ---------------------------------------------------------------------------
# Owner helpers


async def _owner_write(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return acting, target


async def _owner_read(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target


async def build_review_view(
    db: Database,
    *,
    period: dict[str, Any],
    owner_id: str,
    config: Config | None,
    can_write: bool,
    gateway: AIGateway | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    """Assemble all data for the review workbench (read-only for AI spaces)."""
    review = await reviews.get_review_for_period(
        db, str(period["id"]), actor=actor, owner_id=owner_id
    )
    state = chat_state(review)
    if can_write and review is not None and review["status"] not in ("confirmed", "skipped"):
        started = await start_or_resume(
            db, str(period["id"]), gateway=gateway, config=config, actor=actor, owner_id=owner_id
        )
        review = started["review"]
        state = started["state"]
    if can_write and review is None:
        started = await start_or_resume(
            db, str(period["id"]), gateway=gateway, config=config, actor=actor, owner_id=owner_id
        )
        review = started["review"]
        state = started["state"]
    philosophy = (
        normalize_philosophy(state.get("philosophy"))
        if state is not None
        else read_philosophy(config)
    )
    draft = _as_draft(state.get("draft")) if state else None
    supplements = list(state.get("supplements") or []) if state else []
    materials = await review_materials.collect_materials(
        db,
        owner_id=owner_id,
        period=period,
        config=config,
        extras=[item for item in supplements if isinstance(item, dict)],
    )
    source_map: dict[str, dict[str, Any]] = {}
    for category in materials.get("categories") or []:
        for item in category.get("items") or []:
            source_map[str(item["source_id"])] = {
                **item,
                "category_label": category.get("label", ""),
            }
    markdown = ""
    if draft is not None:
        markdown = render_draft_markdown(draft)
    elif review is not None:
        markdown = effective_review_markdown(review)
    messages = list(state.get("messages") or []) if state else []
    ended = bool(state.get("ended")) if state else False
    candidates = list(state.get("next_candidates") or []) if state else []
    if draft is not None and not candidates:
        candidates = build_candidates(str(review["id"]), draft) if review else []
    created_map = dict(state.get("created_candidates") or {}) if state else {}
    for candidate in candidates:
        candidate["created"] = bool(created_map.get(candidate["key"]))
    return {
        "review": review,
        "state": state,
        "philosophy": philosophy,
        "draft": draft,
        "draft_markdown": markdown,
        "markdown_html": None,
        "messages": messages,
        "materials": materials,
        "source_map": source_map,
        "supplements": supplements,
        "ended": ended,
        "candidates": candidates,
        "created_candidates": created_map,
    }


__all__ = [
    "STATE_KEY",
    "add_supplement",
    "append_to_draft",
    "build_candidates",
    "build_review_view",
    "chat_state",
    "confirm_review_with_candidates",
    "continue_review",
    "effective_review_markdown",
    "end_review",
    "legacy_fields_markdown",
    "load_review_or_none",
    "next_week_for_period",
    "render_draft_markdown",
    "resolve_gap",
    "send_message",
    "start_or_resume",
]
