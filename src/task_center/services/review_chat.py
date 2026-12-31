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

import copy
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
from task_center.services import (
    access,
    periods,
    planner,
    review_gaps,
    review_materials,
    review_process,
    review_quality,
    reviews,
)
from task_center.services.auth import AuthUser
from task_center.services.redaction import redact_text
from task_center.services.review_philosophy import (
    EXTRA_SECTION_TITLE,
    default_philosophy,
    normalize_philosophy,
    read_philosophy,
)
from task_center.storage.db import Database
from task_center.storage.models import (
    PlannerEntry,
)
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, parse_week_label, week_end, week_label, week_start

STATE_KEY = "review_chat"
UNTRUSTED_CATEGORIES = {"captures", "files", "links"}


# ---------------------------------------------------------------------------
# Markdown rendering / legacy compatibility


def render_draft_markdown(draft: dict[str, Any]) -> str:
    """Render the single draft state into human-readable Markdown only.

    Structured provenance (``sources``) stays in draft state/DB and is never
    rendered into the Markdown.  The reserved ``其他`` section is hidden when
    empty; all other sections keep their headings.
    """
    sections = [section for section in (draft.get("sections") or []) if isinstance(section, dict)]
    lines: list[str] = []
    for section in sections:
        title = str(section.get("title") or "").strip()
        if not title:
            continue
        content = _sanitize_content(str(section.get("content") or "").strip())
        if title == EXTRA_SECTION_TITLE and not content:
            continue
        lines.append(f"## {title}")
        lines.append("")
        if content:
            lines.append(content)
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
    """Return the stored static summary Markdown (no field/AI fallback)."""
    markdown = str(review.get("markdown") or "").strip()
    return markdown + "\n" if markdown else ""


# ---------------------------------------------------------------------------
# State helpers


def _draft_section_titles(philosophy: list[dict[str, str]]) -> list[str]:
    titles = [item["title"] for item in philosophy]
    if EXTRA_SECTION_TITLE not in titles:
        titles.append(EXTRA_SECTION_TITLE)
    return titles


def _empty_draft(philosophy: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "sections": [
            {"title": title, "content": "", "sources": []}
            for title in _draft_section_titles(philosophy)
        ],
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


def chat_state(process: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return process state from a process dict (accepts legacy review dict)."""
    if not process:
        return None
    raw = process.get("state")
    if isinstance(raw, dict):
        return dict(raw)
    raw = (process.get("ai_meta") or {}).get(STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else None


def _parse_missing_titles(state: dict[str, Any]) -> list[dict[str, str]]:
    philosophy = state.get("philosophy")
    if isinstance(philosophy, list) and philosophy:
        return normalize_philosophy(philosophy)
    return default_philosophy()


async def _save_state(
    db: Database,
    *,
    process_id: str,
    state: dict[str, Any],
    actor: AuthUser,
    owner_id: str,
) -> dict[str, Any]:
    """Persist mutable process state only; never touches static summary."""
    updated = await review_process.save_process_state(
        db, process_id, state, actor=actor, owner_id=owner_id
    )
    return updated


# ---------------------------------------------------------------------------
# Draft normalization


_INTERROGATIVE = ("为什么", "怎么", "如何", "是否", "依据", "证据", "帮我", "请问", "吗")

_EDIT_TURN_RE = re.compile(
    r"重写|改写|润色|精简|更简洁|更清晰|更自然|更简短|更精炼|"
    r"用我的视角|以我的视角|我的口吻|只改|只修改|只动|"
    r"其他(?:地方|段落|内容)?(?:保持)?不变|其余(?:保持)?不变"
)
_DELETE_SPAN_RE = re.compile(
    r"(?:删掉|删除|去掉|移除|删去)\s*[^。\n]{0,24}"
    r"(?:片段|这段|这句|那行|那段|这块|这段内容|这部分|段落|用户明确说法|块)|"
    r"(?:把|将)[^。\n]{0,24}(?:删掉|删除|去掉|移除)"
)
_ANSWER_MARKERS = ("关于缺口", "回答", "补充", "我实际", "其实", "本周期", "下周")
_GREETING_ONLY = ("你好", "您好", "谢谢", "好的", "收到", "嗯", "继续", "开始复盘")


def _is_statement(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 3:
        return False
    if stripped.endswith(("?", "？")):
        return False
    if review_quality.is_edit_or_meta_statement(stripped):
        return False
    return not any(stripped.startswith(prefix) for prefix in _INTERROGATIVE)


def _turn_titles(state: dict[str, Any]) -> list[str]:
    """Ordered draft section titles available for editing."""

    philosophy = _parse_missing_titles(state)
    titles = [item["title"] for item in philosophy]
    draft = _as_draft(state.get("draft")) or {}
    for section in draft.get("sections") or []:
        if isinstance(section, dict):
            title = str(section.get("title") or "").strip()
            if title and title not in titles:
                titles.append(title)
    return titles


def _is_answer_turn(draft: dict[str, Any], message: str) -> bool:
    text = message.strip()
    if len(text) <= 6 and any(
        text == greeting or text.startswith(greeting) for greeting in _GREETING_ONLY
    ):
        return False
    if any(marker in text for marker in _ANSWER_MARKERS):
        return True
    gaps = [gap for gap in (draft.get("gaps") or []) if isinstance(gap, dict)]
    for gap in gaps:
        if str(gap.get("resolution") or ""):
            continue
        question = str(gap.get("question") or "")
        tokens = {
            token
            for token in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", question)
            if token not in ("什么", "哪些", "本周期", "下周期", "需要", "确认")
        }
        if any(token in text for token in tokens):
            return True
    return bool("我" in text and not text.endswith(("?", "？")))


def classify_turn(state: dict[str, Any], message: str) -> dict[str, Any]:
    """Classify one user turn: ``answer`` / ``edit`` / ``delete_span`` / ``ordinary``.

    Edit/delete instructions are kept in conversation history only; they never
    enter ``statements`` and are not rendered into draft sections.  The target
    sections are parsed from section titles named in the message; when no
    title is named the whole draft is editable.
    """

    text = str(message or "").strip()
    titles = _turn_titles(state)
    draft = _as_draft(state.get("draft")) or {}
    named = [
        title
        for title in titles
        if title in text
        and (title != EXTRA_SECTION_TITLE or "其他段" in text or "其他部分" in text)
    ]
    kind = "ordinary"
    delete_targets = "|".join(re.escape(t) for t in titles)
    delete_named = bool(named) and bool(
        re.search(r"(?:删掉|删除|去掉|移除|删去)\s*(?:" + delete_targets + r")", text)
    )
    if delete_named or _DELETE_SPAN_RE.search(text):
        kind = "delete_span"
    elif _EDIT_TURN_RE.search(text):
        kind = "edit"
    elif _is_answer_turn(draft, text):
        kind = "answer"
    editable = named or titles
    return {
        "kind": kind,
        "target_titles": named,
        "editable_titles": editable,
        "titles": titles,
        "message": text,
    }


_SOURCE_ID_RE = re.compile(
    r"\b(?:card|cap|file|run|link|child|supp|ctx|health|metrics)_[A-Za-z0-9_\-]+\b"
)
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]*\)")


_LEGACY_SECTION_TITLES = {
    "意图",
    "输入",
    "输出",
    "做成了什么",
    "自身改变",
    "下一步",
    "下周期加强",
    "下一周期重点",
}


def is_legacy_review_state(state: dict[str, Any]) -> bool:
    """True for pre-#33 six-section review processes (e.g. W52 before upgrade)."""
    draft = state.get("draft") if isinstance(state.get("draft"), dict) else {}
    titles: list[str] = []
    philosophy = state.get("philosophy")
    if isinstance(philosophy, list):
        titles.extend(
            str(item.get("title") or "")
            for item in philosophy
            if isinstance(item, dict) and item.get("title")
        )
    if isinstance(draft, dict):
        titles.extend(
            str(section.get("title") or "")
            for section in (draft.get("sections") or [])
            if isinstance(section, dict) and section.get("title")
        )
    new_titles = {item["title"] for item in default_philosophy()}
    return any(title in _LEGACY_SECTION_TITLES for title in titles) and not any(
        title in new_titles for title in titles
    )


def _legacy_section_target(title: str) -> str:
    if title == "意图":
        return "目标回顾"
    if title in ("输入", "输出", "做成了什么"):
        return "进展与成果"
    if title == "自身改变":
        return "反思与收获"
    if title in ("下一步", "下周期加强", "下一周期重点"):
        return "下周期重点"
    if title in ("目标回顾", "进展与成果", "反思与收获", "下周期重点"):
        return title
    return EXTRA_SECTION_TITLE


def migrate_legacy_process_state(
    state: dict[str, Any], material_summary: str = "", based_on_revision: str = ""
) -> bool:
    """Migrate a legacy six-section process state to the four-section structure.

    Preserves all content and structured ``sources``; merges old sections into
    ``目标回顾 / 进展与成果 / 反思与收获 / 下周期重点`` plus ``其他``.  If the
    conversation has no material-summary assistant message, inserts one at the
    beginning while keeping existing history intact.  Returns True if changed.
    """
    if not is_legacy_review_state(state):
        return False
    draft_raw = state.get("draft")
    draft: dict[str, Any] = draft_raw if isinstance(draft_raw, dict) else {}
    old_sections = [
        section for section in (draft.get("sections") or []) if isinstance(section, dict)
    ]
    old_titles = [
        str(section.get("title") or "") for section in old_sections if section.get("title")
    ]
    targets = [*[item["title"] for item in default_philosophy()], EXTRA_SECTION_TITLE]
    contents: dict[str, list[str]] = {title: [] for title in targets}
    sources: dict[str, list[str]] = {title: [] for title in targets}
    for section in old_sections:
        title = str(section.get("title") or "").strip()
        if not title:
            continue
        target = _legacy_section_target(title)
        content = _sanitize_content(str(section.get("content") or "").strip())
        if content:
            contents[target].append(content)
        sources[target].extend(str(item) for item in (section.get("sources") or []) if str(item))
    new_sections = [
        {
            "title": title,
            "content": "\n\n".join(contents[title]).strip(),
            "sources": _dedupe(sources[title]),
        }
        for title in targets
    ]
    draft["sections"] = new_sections
    state["draft"] = draft
    state["philosophy"] = default_philosophy()
    now = now_iso()
    state["legacy_migrated"] = {"at": now, "from_titles": old_titles}
    messages = [dict(item) for item in (state.get("messages") or []) if isinstance(item, dict)]
    if not any(
        message.get("role") == "assistant" and "材料汇总" in str(message.get("content") or "")
        for message in messages
    ):
        summary = str(material_summary or "").strip() or (
            "本周材料汇总：已把旧版六段草稿整理为四段式结构"
            "（目标回顾 / 进展与成果 / 反思与收获 / 下周期重点），可在对话中继续补充或纠正。"
        )
        messages.insert(
            0,
            {
                "role": "assistant",
                "content": summary,
                "created_at": now,
                "ai_generated": {"legacy_migrated": True, "fallback": True},
                "source_ids": [],
                **_output_meta(
                    "material_summary",
                    "rule",
                    model="",
                    prompt="rule",
                    created_at=now,
                    based_on_revision=based_on_revision,
                    is_stale=False,
                ),
            },
        )
        state["messages"] = messages
    return True


def _sanitize_content(text: str) -> str:
    """Remove raw provenance IDs / source lines from human-readable content."""
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        stripped = raw.strip()
        if stripped.startswith(("来源：", "来源:")):
            continue
        cleaned = re.sub(
            r"\[(?:card|cap|file|run|link|child|supp|ctx|health|metrics)_[^\]]+\]", "", raw
        )
        cleaned = _SOURCE_ID_RE.sub("", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).rstrip()
        if cleaned.strip() or not stripped:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def _output_meta(
    kind: str,
    generated_by: str,
    *,
    model: str = "",
    prompt: str = "",
    created_at: str,
    based_on_revision: str,
    is_stale: bool = False,
) -> dict[str, Any]:
    """Std output marker carried by messages, summary, gap set and draft."""

    return {
        "kind": kind,
        "generated_by": generated_by,
        "model": model,
        "prompt": prompt,
        "created_at": created_at,
        "based_on_revision": based_on_revision,
        "is_stale": is_stale,
    }


def _generation_fields(result: AIResult | None, generated_by: str) -> tuple[str, str]:
    if generated_by == "ai" and result is not None:
        prompt = (
            f"{result.prompt_id}@v{result.prompt_version}" if result.prompt_id else "review.chat"
        )
        return str(result.model or ""), prompt
    return "", "rule"


def _strip_urls(text: str) -> str:
    cleaned = _MD_LINK_RE.sub(r"\1", text)
    cleaned = _URL_RE.sub("", cleaned)
    return cleaned


def _sanitize_reply(text: str) -> str:
    """Clean source IDs / URLs from an ordinary AI/rule reply."""

    cleaned = _strip_urls(_sanitize_content(text))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _sanitize_material_summary(text: str) -> str:
    """Clean a material summary: no source IDs/URLs and no questions."""

    cleaned = _strip_urls(_sanitize_content(text))
    lines: list[str] = []
    for raw in cleaned.splitlines():
        line = raw.rstrip()
        if "?" in line or "？" in line:
            # Summary organizes materials only; questions belong to the gap set.
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_material_summary_message(message: dict[str, Any]) -> bool:
    if message.get("role") != "assistant":
        return False
    if message.get("kind") == "material_summary":
        return True
    # Legacy states (pre-#38) only marked the summary message by content.
    return "材料汇总" in str(message.get("content") or "")


def _draft_meaningful(draft: dict[str, Any] | None) -> bool:
    if not isinstance(draft, dict):
        return False
    if draft.get("generated_by") or draft.get("based_on_revision") or draft.get("gaps"):
        return True
    for section in draft.get("sections") or []:
        if isinstance(section, dict) and str(section.get("content") or "").strip():
            return True
    return False


def _archive_draft(
    state: dict[str, Any],
    draft: dict[str, Any] | None,
    now: str,
    *,
    reason: str = "update",
) -> None:
    if not _draft_meaningful(draft):
        return
    history = [dict(item) for item in (state.get("draft_history") or []) if isinstance(item, dict)]
    history.append(
        {
            "archived_at": now,
            "reason": reason,
            "draft": copy.deepcopy(draft),
        }
    )
    state["draft_history"] = history[-50:]


def _archive_summary_message(
    state: dict[str, Any], message: dict[str, Any], now: str, *, reason: str
) -> None:
    history = [
        dict(item)
        for item in (state.get("material_summary_history") or [])
        if isinstance(item, dict)
    ]
    archived = copy.deepcopy(message)
    archived["archived_at"] = now
    archived["archived_reason"] = reason
    history.append(archived)
    state["material_summary_history"] = history[-50:]


def _state_outputs_stale(state: dict[str, Any] | None) -> bool:
    if not isinstance(state, dict):
        return False
    for message in state.get("messages") or []:
        if (
            isinstance(message, dict)
            and message.get("role") == "assistant"
            and message.get("is_stale")
        ):
            return True
    draft = state.get("draft")
    if isinstance(draft, dict):
        if draft.get("is_stale"):
            return True
        gaps_meta = draft.get("gaps_meta")
        if isinstance(gaps_meta, dict) and gaps_meta.get("is_stale"):
            return True
    return False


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
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Return (sections, next_steps, strengthen) normalized against philosophy.

    ``statements`` are never concatenated into section prose (issue #44): the
    old ``- 用户明确说法：`` auto-append logic was removed.  Sections absent from
    AI output keep their previous content and sources byte-for-byte.
    """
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
    extra_ai = ai_by_title.get(EXTRA_SECTION_TITLE)
    extra_prev = prev_by_title.get(EXTRA_SECTION_TITLE)
    for title in titles:
        if title in ai_by_title:
            source = ai_by_title[title]
            content = _sanitize_content(str(source.get("content") or "").strip())
            sources = [str(item) for item in (source.get("sources") or []) if str(item)]
        elif title in prev_by_title:
            source = prev_by_title[title]
            content = _sanitize_content(str(source.get("content") or "").strip())
            sources = [str(item) for item in (source.get("sources") or []) if str(item)]
        else:
            content = ""
            sources = []
        ordered.append({"title": title, "content": content, "sources": sources})
    # Keep AI extra custom sections (not in philosophy/其他) before 其他.
    for title, source in ai_by_title.items():
        if title in titles or title == EXTRA_SECTION_TITLE:
            continue
        ordered.append(
            {
                "title": title,
                "content": _sanitize_content(str(source.get("content") or "").strip()),
                "sources": [str(item) for item in (source.get("sources") or []) if str(item)],
            }
        )
    extra_content = ""
    extra_sources: list[str] = []
    if extra_ai is not None:
        extra_content = _sanitize_content(str(extra_ai.get("content") or "").strip())
        extra_sources = [str(item) for item in (extra_ai.get("sources") or []) if str(item)]
    elif extra_prev is not None:
        extra_content = _sanitize_content(str(extra_prev.get("content") or "").strip())
        extra_sources = [str(item) for item in (extra_prev.get("sources") or []) if str(item)]
    ordered.append(
        {"title": EXTRA_SECTION_TITLE, "content": extra_content, "sources": extra_sources}
    )
    return ordered, next_steps, strengthen


def _next_focus_title(sections: list[dict[str, Any]]) -> str:
    for candidate in ("下周期重点", "下一步", "下一周期重点"):
        if any(str(s.get("title")) == candidate for s in sections):
            return candidate
    return "下周期重点"


def _apply_next_and_strengthen(
    sections: list[dict[str, Any]],
    next_steps: list[str],
    strengthen: list[str],
) -> list[dict[str, Any]]:
    """Issue #44: structured next_steps/strengthen stay separate from prose.

    They are saved on the draft and only used when building next-period
    candidates on save; they are never appended to the 「下周期重点」 section.
    """

    return sections


def _normalize_gaps(
    previous: dict[str, Any], ai_gaps: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    return review_gaps.normalize_gaps(ai_gaps, previous=previous)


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
        line = f"- 对话补充：{title}：{text}".strip()
        target = next(
            (
                s
                for s in sections
                if any(keyword in str(s.get("title") or "") for keyword in ("进展", "成果", "输入"))
            ),
            None,
        )
        if target is None:
            target = next(
                (
                    s
                    for s in sections
                    if str(s.get("title") or "") in ("目标回顾", "意图", "反思与收获", "其他")
                ),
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
    from task_center.material_sources import stage_label, tag_label

    lines: list[str] = []
    for category in materials.get("categories") or []:
        description = str(category.get("description") or "").strip()
        tags = "、".join(tag_label(str(tag)) for tag in (category.get("tags") or [])) or "—"
        stage = stage_label(str(category.get("stage") or ""))
        header = f"### {category['label']}（{category['count']}）"
        if description:
            header += f" — {description}"
        header += f" [标签: {tags}；阶段: {stage}]"
        lines.append(header)
        for item in category.get("items") or []:
            item_tags = "、".join(tag_label(str(tag)) for tag in (item.get("tags") or []))
            lines.append(
                f"- [来源 {item['source_id']}] {item.get('time', '')} · {item.get('source', '')} · "
                f"标签: {item_tags or '—'}：{item.get('title', '')}：{item.get('summary', '')}"
            )
    notes = [str(note).strip() for note in (materials.get("notes") or []) if str(note).strip()]
    if notes:
        lines.append("### 数据源覆盖说明（缺失/不可用，作为覆盖缺口记录，不要向用户追问）")
        for note in notes:
            lines.append(f"- {note}")
    if materials.get("cards"):
        lines.append("### 卡片与材料关联（自动关联，可纠正）")
        for card in materials["cards"]:
            rel = card.get("materials") or []
            related = "、".join(str(item.get("title") or "") for item in rel) or "无"
            lines.append(f"- {card.get('title', '')} ← {related}")
    if materials.get("unlinked"):
        lines.append(
            "### 未关联材料："
            + "、".join(str(item.get("title") or "") for item in materials["unlinked"])
        )
    if materials.get("gaps"):
        lines.append("### 缺口（未确认/缺失子周期）")
        for gap in materials["gaps"]:
            lines.append(
                f"- [{gap.get('kind')} {gap.get('key')}] {gap.get('reason_label', '')} "
                f"({gap.get('href', '')})"
            )
    coverage_notes = materials.get("coverage_notes") or []
    if coverage_notes:
        lines.append("### 材料覆盖提示（不是用户问题）")
        for note in coverage_notes:
            if isinstance(note, dict):
                lines.append(
                    f"- 覆盖提示：{note.get('label') or note.get('title') or '外部数据源缺失'}"
                )
            else:
                lines.append(f"- 覆盖提示：{note}")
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


def _history_text(
    messages: list[dict[str, Any]],
    limit: int = 20,
    *,
    exclude_material_summary: bool = False,
) -> str:
    lines: list[str] = []
    for message in messages[-limit:]:
        if exclude_material_summary and _is_material_summary_message(message):
            continue
        role = "用户" if message.get("role") == "user" else "AI"
        tag = str(message.get("turn_kind") or "")
        suffix = f"[{tag}]" if tag else ""
        lines.append(f"{role}{suffix}：{str(message.get('content') or '')[:500]}")
    return "\n".join(lines) or "(无)"


def _as_draft(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _draft_text(state: dict[str, Any]) -> str:
    draft = _as_draft(state.get("draft")) or {}
    markdown = render_draft_markdown(draft)
    return markdown.strip() or "(空草稿)"


def _section_root(title: str) -> str:
    text = str(title or "")
    if any(word in text for word in ("目标", "意图", "回顾")):
        return "goals"
    if any(word in text for word in ("反思", "收获", "改变", "自身")):
        return "reflection"
    if any(word in text for word in ("下周期", "下一步", "下一周期", "下一步")):
        return "next_focus"
    if "其他" in text:
        return "other"
    if any(word in text for word in ("进展", "成果", "产出", "输出", "做成")):
        return "progress"
    if "输入" in text:
        return "progress"
    return "progress"


def _rule_draft(
    philosophy: list[dict[str, str]],
    materials: dict[str, Any],
    previous: dict[str, Any],
    *,
    fallback_reason: str = "",
    first_turn: bool = False,
) -> dict[str, Any]:
    """Deterministic rule-based draft used when AI is unavailable."""
    by_category: dict[str, list[dict[str, Any]]] = {
        str(category.get("key")): list(category.get("items") or [])
        for category in materials.get("categories") or []
    }
    cards = by_category.get("cards", [])
    captures_items = by_category.get("captures", [])
    files_items = by_category.get("files", [])
    runs_items = by_category.get("runs", [])
    links_items = by_category.get("links", [])
    children_items = by_category.get("children", [])
    supplements = by_category.get("supplements", [])
    context_items = by_category.get("context", [])
    health_items = by_category.get("health", [])
    metrics_items = by_category.get("metrics", [])
    known_keys = {
        "cards",
        "captures",
        "files",
        "runs",
        "links",
        "children",
        "supplements",
        "context",
        "health",
        "metrics",
    }
    other_items = [
        item
        for category in materials.get("categories") or []
        if str(category.get("key")) not in known_keys
        for item in (category.get("items") or [])
    ]

    def _entry_lines(items: list[dict[str, Any]]) -> list[str]:
        return [
            f"- {item.get('title', '')}：{item.get('summary', '')}"
            for item in items
            if str(item.get("title") or "").strip() or str(item.get("summary") or "").strip()
        ]

    sources_by_root: dict[str, list[str]] = {}

    def _add(root: str, items: list[dict[str, Any]], lines: list[str] | None = None) -> None:
        rows = lines if lines is not None else _entry_lines(items)
        if rows:
            previous_rows = lines_by_root.setdefault(root, [])
            for row in rows:
                if row not in previous_rows:
                    previous_rows.append(row)
        ids = [str(item.get("source_id") or "") for item in items if item.get("source_id")]
        if ids:
            sources_by_root[root] = _dedupe([*sources_by_root.get(root, []), *ids])

    lines_by_root: dict[str, list[str]] = {}
    # 目标回顾: context from previous review (intent / next steps / strengthen).
    if context_items:
        _add("goals", context_items)
    # 进展与成果: cards and all factual materials.
    for group in (
        cards,
        runs_items,
        files_items,
        children_items,
        captures_items,
        links_items,
        supplements,
        health_items,
        metrics_items,
        other_items,
    ):
        if group:
            _add("progress", group)
    # 反思与收获: data-grounded observations only (no fabricated feelings).
    observations: list[str] = []
    if cards:
        tag_counts: dict[str, int] = {}
        for card in cards:
            tags = [str(t) for t in (card.get("tags") or []) if str(t) not in ("plan",)]
            key = tags[0] if tags else "other"
            tag_counts[key] = tag_counts.get(key, 0) + 1
        parts = [f"{key} {count} 张" for key, count in sorted(tag_counts.items())]
        observations.append(f"- 本周记录了 {len(cards)} 条周计划卡片（{'、'.join(parts)}）。")
    if runs_items:
        observations.append(f"- 本周有 {len(runs_items)} 条自动化运行记录。")
    health_digest = [
        f"{item.get('title', '')}：{item.get('summary', '')}" for item in health_items[:3]
    ]
    if health_digest:
        observations.append("- 从健康/运动数据看：" + "；".join(health_digest))
    if supplements:
        observations.append(f"- 本周对话补充了 {len(supplements)} 条事实材料。")
    if not observations and materials.get("total", 0) > 0:
        observations.append("- 本周有可用材料，但行为/数据变化线索还不足，等待补充。")
    if observations:
        lines_by_root["reflection"] = observations
        reflection_ids: list[str] = []
        for group in (cards, runs_items, health_items, supplements):
            reflection_ids.extend(str(item.get("source_id") or "") for item in group)
        sources_by_root["reflection"] = _dedupe(reflection_ids)
    next_steps = list(previous.get("next_steps") or [])
    strengthen = list(previous.get("strengthen") or [])

    sections: list[dict[str, Any]] = []
    for item in philosophy:
        title = item["title"]
        root = _section_root(title)
        sections.append(
            {
                "title": title,
                "content": _sanitize_content("\n".join(lines_by_root.get(root, [])).strip()),
                "sources": sources_by_root.get(root, []),
            }
        )
    sections.append(
        {
            "title": EXTRA_SECTION_TITLE,
            "content": "",
            "sources": [],
        }
    )
    gaps = review_gaps.rule_gaps(materials, previous)
    summary_text = str(materials.get("summary_text") or "").strip()
    if first_turn:
        reply = summary_text or "本周材料汇总：当前没有可用材料。"
    elif fallback_reason:
        reply = "AI 暂不可用，已按当前材料更新规则草稿；你可以继续补充事实或材料。"
    else:
        reply = "已按当前材料更新草稿。"
    return {
        "reply": reply,
        "sections": sections,
        "gaps": gaps,
        "next_steps": next_steps,
        "strengthen": strengthen,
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
# Scope protection / quality validation helpers (issue #44)


def _sanitize_section_content(text: str) -> str:
    """Sanitize AI section content: remove source IDs and URLs."""

    cleaned = _strip_urls(_sanitize_content(str(text or "").strip()))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _edit_messages_from_history(
    state: dict[str, Any], current_message: str, turn: dict[str, Any]
) -> list[str]:
    messages: list[str] = []
    for item in state.get("messages") or []:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        marker = str(item.get("turn_kind") or "")
        if marker in ("edit", "delete_span") or review_quality.detect_edit_instruction_leaks(
            content, ()
        ):
            messages.append(content)
    if turn.get("kind") in ("edit", "delete_span") or (
        review_quality.is_edit_or_meta_statement(current_message)
    ):
        messages.append(str(current_message or "").strip())
    return [item for item in dict.fromkeys(messages) if item]


def _previous_sources_for(previous: dict[str, Any], title: str) -> list[str]:
    for section in previous.get("sections") or []:
        if isinstance(section, dict) and str(section.get("title") or "") == title:
            return [str(item) for item in (section.get("sources") or []) if str(item)]
    return []


def _payload_patch_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect patch candidates from ``patches`` and legacy ``sections``."""

    entries: list[dict[str, Any]] = []
    raw_patches = payload.get("patches")
    if isinstance(raw_patches, list):
        for item in raw_patches:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            entries.append(
                {
                    "title": title,
                    "content": item.get("content"),
                    "sources": item.get("sources") if "sources" in item else None,
                    "from": "patch",
                }
            )
    raw_sections = payload.get("sections")
    if isinstance(raw_sections, list):
        for item in raw_sections:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            entries.append(
                {
                    "title": title,
                    "content": item.get("content"),
                    "sources": item.get("sources"),
                    "from": "section",
                }
            )
    return entries


def _validate_ai_payload(
    payload: dict[str, Any],
    *,
    previous: dict[str, Any],
    philosophy: list[dict[str, str]],
    editable_titles: list[str],
    edit_like: bool,
    edit_messages: list[str],
    explicit_sources: bool,
    first_turn: bool,
) -> list[str]:
    """Validate AI payload before applying it to the working draft."""

    errors: list[str] = []
    entries = _payload_patch_entries(payload)
    allowed_edit = set(editable_titles)
    known_titles = set(editable_titles)
    for item in philosophy:
        known_titles.add(item["title"])
    for section in previous.get("sections") or []:
        if isinstance(section, dict) and section.get("title"):
            known_titles.add(str(section["title"]))
    known_titles.add(EXTRA_SECTION_TITLE)
    for entry in entries:
        title = str(entry["title"])
        if edit_like and title not in allowed_edit:
            errors.append(f"越权修改段落：「{title}」不在 editable_titles 中")
            continue
        if not edit_like and title not in known_titles and first_turn and not philosophy:
            errors.append(f"未知段落标题：「{title}」")
        content = _sanitize_section_content(str(entry.get("content") or ""))
        for issue in review_quality.check_text_quality(content, edit_messages=edit_messages):
            detail = f"（{issue.detail}）" if issue.detail else ""
            errors.append(f"段落「{title}」：{issue.message}{detail}")
        if entry.get("sources") is not None:
            source_problems = review_quality.validate_sources(entry.get("sources"))
            errors.extend(f"段落「{title}」：{problem}" for problem in source_problems)
            if edit_like and not explicit_sources:
                prev_sources = _previous_sources_for(previous, title)
                new_sources = [
                    str(item).strip() for item in (entry.get("sources") or []) if str(item).strip()
                ]
                if new_sources != prev_sources:
                    errors.append(f"编辑回合未授权修改 sources：「{title}」")
    if edit_like and not explicit_sources:
        if isinstance(payload.get("gaps"), list) and payload.get("gaps"):
            errors.append("编辑回合未授权修改 gaps")
        if isinstance(payload.get("next_steps"), list) and payload.get("next_steps"):
            errors.append("编辑回合未授权修改 next_steps")
        if isinstance(payload.get("strengthen"), list) and payload.get("strengthen"):
            errors.append("编辑回合未授权修改 strengthen")
    reply = str(payload.get("reply") or "")
    if not first_turn:
        for leak in review_quality.detect_source_leaks(reply):
            errors.append(f"reply 出现来源 ID/URL：{leak}")
        for phrase in review_quality.detect_meta_phrases(reply):
            errors.append(f"reply 出现元话语：{phrase}")
    return errors


def _merge_sections(
    philosophy: list[dict[str, str]],
    previous: dict[str, Any],
    entries: list[dict[str, Any]],
    *,
    allow_sources: bool,
    edit_like: bool,
    editable_titles: list[str],
) -> list[dict[str, Any]]:
    """Merge authorized patches into previous sections.

    Sections not present in ``entries`` keep previous ``content``/``sources``
    byte-for-byte.  Ordering follows philosophy, then previous custom titles,
    with the reserved 「其他」 section last.
    """
    prev_sections = [
        copy.deepcopy(section)
        for section in (previous.get("sections") or [])
        if isinstance(section, dict) and section.get("title")
    ]
    prev_by_title = {str(section["title"]): section for section in prev_sections}
    allowed = set(editable_titles)
    patch_by_title: dict[str, dict[str, Any]] = {}
    for entry in entries:
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        if edit_like and title not in allowed:
            continue
        patch_by_title[title] = entry
    titles: list[str] = [item["title"] for item in philosophy]
    for section in prev_sections:
        title = str(section["title"])
        if title != EXTRA_SECTION_TITLE and title not in titles:
            titles.append(title)
    for title in patch_by_title:
        if title != EXTRA_SECTION_TITLE and title not in titles and not edit_like:
            titles.append(title)
    ordered: list[dict[str, Any]] = []
    for title in titles:
        if title in patch_by_title:
            entry = patch_by_title[title]
            base = copy.deepcopy(prev_by_title.get(title) or {})
            content = _sanitize_section_content(str(entry.get("content") or ""))
            if allow_sources and entry.get("sources") is not None:
                sources = [
                    str(item).strip() for item in (entry.get("sources") or []) if str(item).strip()
                ]
            else:
                sources = [str(item) for item in (base.get("sources") or []) if str(item)]
            ordered.append({"title": title, "content": content, "sources": sources})
        elif title in prev_by_title:
            ordered.append(prev_by_title[title])
        else:
            ordered.append({"title": title, "content": "", "sources": []})
    # Custom titles that AI patches on non-edit turns (not in philosophy/previous).
    for title, entry in patch_by_title.items():
        if title in titles or title == EXTRA_SECTION_TITLE:
            continue
        ordered.append(
            {
                "title": title,
                "content": _sanitize_section_content(str(entry.get("content") or "")),
                "sources": [
                    str(item).strip() for item in (entry.get("sources") or []) if str(item).strip()
                ]
                if allow_sources
                else [],
            }
        )
    extra_prev = copy.deepcopy(prev_by_title.get(EXTRA_SECTION_TITLE) or {})
    if EXTRA_SECTION_TITLE in patch_by_title:
        entry = patch_by_title[EXTRA_SECTION_TITLE]
        ordered.append(
            {
                "title": EXTRA_SECTION_TITLE,
                "content": _sanitize_section_content(str(entry.get("content") or "")),
                "sources": (
                    [
                        str(item).strip()
                        for item in (entry.get("sources") or [])
                        if str(item).strip()
                    ]
                    if allow_sources and entry.get("sources") is not None
                    else [str(item) for item in (extra_prev.get("sources") or []) if str(item)]
                ),
            }
        )
    elif extra_prev:
        ordered.append(extra_prev)
    else:
        ordered.append({"title": EXTRA_SECTION_TITLE, "content": "", "sources": []})
    return ordered


def _preserved_draft(
    previous: dict[str, Any],
) -> dict[str, Any]:
    """Byte-for-byte copy of the previous draft for fallback/no-op turns."""

    return copy.deepcopy(previous)


async def _invoke_review_ai(
    gateway: AIGateway | None,
    variables: dict[str, Any],
    *,
    owner_id: str,
    actor_id: str,
) -> tuple[AIResult | None, str]:
    if gateway is None:
        return None, "未配置 AI Gateway"
    try:
        result = await gateway.invoke(
            "review.chat",
            variables,
            owner_id=owner_id,
            actor_id=actor_id,
        )
    except Exception as exc:  # pragma: no cover - gateway should not raise
        return None, redact_text(str(exc))
    return result, ""


def _explicit_sources_requested(message: str) -> bool:
    text = str(message or "")
    if any(word in text for word in ("来源", "依据", "引用", "sources")):
        return True
    if review_quality.SOURCE_ID_RE.search(text):
        return True
    return bool(review_quality.URL_RE.search(text))


def _retry_variables(
    variables: dict[str, Any],
    errors: list[str],
    *,
    turn: dict[str, Any],
) -> dict[str, Any]:
    retry = dict(variables)
    retry["validation_errors"] = "\n".join(f"- {error}" for error in errors)
    retry["turn_kind"] = turn.get("kind") or "ordinary"
    return retry


def _fallback_reply_for_preserve(reason: str) -> str:
    if "校验" in reason or "非法" in reason:
        return "AI 输出未通过校验，已保留上一版草稿；请调整表述后重试。"
    if "不可用" in reason or "预算" in reason or "限流" in reason:
        return "AI 暂不可用，已保留上一版草稿；你可以继续补充事实或材料。"
    return "AI 本次未返回可用结果，已保留上一版草稿；你可以继续补充事实或材料。"


async def _invoke_update(
    db: Database,
    *,
    config: Config | None,
    gateway: AIGateway | None,
    actor: AuthUser,
    owner_id: str,
    period: dict[str, Any],
    process: dict[str, Any],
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
        actor=actor,
        overrides={
            str(key): str(value) for key, value in (state.get("material_links") or {}).items()
        },
    )
    revision, _revision_changed = review_materials.sync_material_revision(state, materials)
    revision_id = str(revision.get("id") or "")
    digest = review_materials.build_material_digest(materials, period=period, revision=revision)
    materials["digest"] = digest
    period_label = (
        f"{period.get('kind')} {period.get('key')} "
        f"({period.get('start_date')}~{period.get('end_date')})"
    )
    titles = _turn_titles(state)
    if first_turn:
        turn: dict[str, Any] = {
            "kind": "ordinary",
            "target_titles": [],
            "editable_titles": titles,
            "titles": titles,
            "message": "",
        }
    else:
        turn = classify_turn(state, message)
    turn_kind = str(turn["kind"])
    edit_like = turn_kind in ("edit", "delete_span")
    editable_titles = list(turn["editable_titles"]) or titles
    explicit_sources = _explicit_sources_requested(message)
    variables = {
        "period": period_label,
        "philosophy": _philosophy_text(philosophy),
        "materials": json.dumps(digest, ensure_ascii=False, indent=2),
        "draft": _draft_text(state),
        "editable_titles": "、".join(editable_titles) or "(全部段落)",
        "turn_kind": turn_kind,
        "history": _history_text(list(state.get("messages") or [])),
        "validation_errors": "(无)",
        "message": message or "(开始复盘)",
    }
    result, ai_error = await _invoke_review_ai(
        gateway, variables, owner_id=owner_id, actor_id=actor.id
    )
    payload: dict[str, Any] | None = None
    validation_errors: list[str] = []
    if result is not None and result.ok:
        payload = _parse_ai_payload(result)
        if payload is None:
            validation_errors = ["AI 输出不是合法 JSON 对象"]
        if (
            payload is not None
            and first_turn
            and not _sanitize_material_summary(str(payload.get("reply") or ""))
        ):
            validation_errors = ["AI 未返回有效材料汇总"]
            payload = None
    elif payload is None:
        ai_error = ai_error or (
            str(result.error or result.status) if result is not None else "AI 不可用"
        )
    edit_messages = _edit_messages_from_history(state, message, turn)

    def _validate_once(candidate: dict[str, Any]) -> list[str]:
        return _validate_ai_payload(
            candidate,
            previous=draft_previous,
            philosophy=philosophy,
            editable_titles=editable_titles,
            edit_like=edit_like,
            edit_messages=edit_messages,
            explicit_sources=explicit_sources,
            first_turn=first_turn,
        )

    if payload is not None:
        validation_errors = _validate_once(payload)
    if validation_errors and gateway is not None:
        # One retry with the validation errors fed back into the prompt.
        retry = _retry_variables(variables, validation_errors, turn=turn)
        result2, retry_error = await _invoke_review_ai(
            gateway, retry, owner_id=owner_id, actor_id=actor.id
        )
        second_payload: dict[str, Any] | None = None
        if result2 is not None and result2.ok:
            second_payload = _parse_ai_payload(result2)
            if (
                second_payload is not None
                and first_turn
                and not _sanitize_material_summary(str(second_payload.get("reply") or ""))
            ):
                second_payload = None
        if second_payload is not None:
            second_errors = _validate_once(second_payload)
            if not second_errors:
                result = result2
                payload = second_payload
                validation_errors = []
            else:
                validation_errors = second_errors
                payload = None
        else:
            payload = None
            validation_errors = validation_errors or ["AI 重试未返回有效输出"]
            ai_error = retry_error or (
                str(result2.error or result2.status) if result2 is not None else ai_error
            )
    elif validation_errors:
        payload = None
    if validation_errors:
        ai_error = "AI 输出校验失败：" + "；".join(validation_errors)
    ai_error = redact_text(ai_error)
    now = now_iso()
    messages = [dict(item) for item in (state.get("messages") or []) if isinstance(item, dict)]
    raw_statements = [
        str(item) for item in (draft_previous.get("statements") or []) if str(item).strip()
    ]
    statements, removed_statements = review_quality.clean_statement_list(raw_statements)
    if removed_statements:
        cleanup_log = [
            dict(item) for item in (state.get("statement_cleanup") or []) if isinstance(item, dict)
        ]
        cleanup_log.append(
            {
                "at": now,
                "reason": "edit_or_meta_statement_removed",
                "removed": list(removed_statements),
            }
        )
        state["statement_cleanup"] = cleanup_log[-20:]
    if message and not first_turn:
        user_entry: dict[str, Any] = {
            "role": "user",
            "content": message,
            "created_at": now,
            "ai_generated": False,
            "turn_kind": turn_kind,
        }
        if turn["target_titles"]:
            user_entry["target_titles"] = list(turn["target_titles"])
        messages.append(user_entry)
        # Only factual answers/ordinary statements enter the fact list;
        # edit/delete instructions are never recorded as facts.
        if turn_kind in ("answer", "ordinary") and _is_statement(message):
            statements = _dedupe([*statements, message])
    first_turn_fallback = False
    if payload is None:
        reason = ai_error or (
            str(result.error or result.status) if result is not None else "AI 不可用"
        )
        preserving = not first_turn
        if preserving:
            reply = _fallback_reply_for_preserve(reason)
            preserved = _preserved_draft(draft_previous)
            sections = preserved.get("sections") or []
            next_steps = list(preserved.get("next_steps") or [])
            strengthen = list(preserved.get("strengthen") or [])
            gaps_payload = None
            gaps = copy.deepcopy(preserved.get("gaps") or [])
            generated_by = "rule"
            ai_meta = {
                "fallback": True,
                "ai_status": result.status if result is not None else "disabled",
                "preserved_previous": True,
            }
            if validation_errors:
                ai_meta["validation_errors"] = [
                    redact_text(str(item)) for item in validation_errors
                ]
            source_ids: list[str] = []
        else:
            first_turn_fallback = True
            rule = _rule_draft(
                philosophy,
                materials,
                draft_previous,
                fallback_reason=reason,
                first_turn=True,
            )
            sections = [
                dict(item) for item in (rule.get("sections") or []) if isinstance(item, dict)
            ]
            next_steps = list(rule.get("next_steps") or [])
            strengthen = list(rule.get("strengthen") or [])
            gaps_payload = rule.get("gaps") or []
            gaps = _normalize_gaps(
                draft_previous, gaps_payload if isinstance(gaps_payload, list) else []
            )
            reply = _sanitize_reply(str(rule.get("reply") or "")) or (
                "本周材料汇总：当前周期还没有可用材料。"
            )
            generated_by = "rule"
            ai_meta = {
                "fallback": True,
                "ai_status": result.status if result is not None else "disabled",
            }
            source_ids = []
    else:
        entries = _payload_patch_entries(payload)
        allow_sources = (not edit_like) or explicit_sources
        sections = _merge_sections(
            philosophy,
            draft_previous,
            entries,
            allow_sources=allow_sources,
            edit_like=edit_like,
            editable_titles=editable_titles,
        )
        if edit_like:
            next_steps = list(draft_previous.get("next_steps") or [])
            strengthen = list(draft_previous.get("strengthen") or [])
            gaps = copy.deepcopy(draft_previous.get("gaps") or [])
        else:
            next_steps = (
                _dedupe(
                    [str(item) for item in (payload.get("next_steps") or []) if str(item).strip()]
                )
                if isinstance(payload.get("next_steps"), list)
                else list(draft_previous.get("next_steps") or [])
            )
            strengthen = (
                _dedupe(
                    [str(item) for item in (payload.get("strengthen") or []) if str(item).strip()]
                )
                if isinstance(payload.get("strengthen"), list)
                else list(draft_previous.get("strengthen") or [])
            )
            gaps = (
                _normalize_gaps(draft_previous, payload.get("gaps"))
                if isinstance(payload.get("gaps"), list)
                else copy.deepcopy(draft_previous.get("gaps") or [])
            )
        reply = str(payload.get("reply") or "").strip()
        if first_turn:
            reply = _sanitize_material_summary(reply) or (
                review_materials.material_summary_text(materials)
            )
        else:
            reply = _sanitize_reply(reply) or "已更新当前草稿。"
        generated_by = "ai"
        ai_meta = dict(result.ai_generated or {}) if result is not None else {}
        if result is not None and result.audit_id:
            ai_meta["invocation_id"] = result.audit_id
        source_ids = list(result.source_ids) if result is not None else []
        ai_meta["source_ids"] = source_ids
        ai_meta["turn_kind"] = turn_kind
        if edit_like:
            ai_meta["editable_titles"] = list(editable_titles)
    model, prompt = _generation_fields(result if generated_by == "ai" else None, generated_by)
    kind = "material_summary" if first_turn else "draft_update"
    output_meta = _output_meta(
        kind,
        generated_by,
        model=model,
        prompt=prompt,
        created_at=now,
        based_on_revision=revision_id,
    )
    draft_meta = _output_meta(
        "draft_update",
        generated_by,
        model=model,
        prompt=prompt,
        created_at=now,
        based_on_revision=revision_id,
    )
    gaps_meta = _output_meta(
        "gap_set",
        generated_by,
        model=model,
        prompt=prompt,
        created_at=now,
        based_on_revision=revision_id,
    )
    _archive_draft(state, draft_previous, now, reason="update")
    normalized_next = _dedupe([*next_steps])
    normalized_strengthen = _dedupe([*strengthen])
    sections = _apply_next_and_strengthen(sections, normalized_next, normalized_strengthen)
    if not edit_like:
        _ensure_supplements_in_sections(
            sections,
            [item for item in (state.get("supplements") or []) if isinstance(item, dict)],
            philosophy,
        )
    draft = {
        "sections": sections,
        "gaps": gaps,
        "next_steps": normalized_next,
        "strengthen": normalized_strengthen,
        "statements": statements,
        "updated_at": now,
        **draft_meta,
        "gaps_meta": gaps_meta,
    }
    assistant_message: dict[str, Any] = {
        "role": "assistant",
        "content": reply,
        "created_at": now,
        "ai_generated": ai_meta,
        "source_ids": source_ids,
        **output_meta,
    }
    if not first_turn:
        assistant_message["turn_kind"] = turn_kind
    if validation_errors:
        assistant_message["validation_errors"] = list(validation_errors)
    messages.append(assistant_message)
    state["philosophy"] = philosophy
    state["messages"] = messages[-60:]
    state["draft"] = draft
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=actor,
        owner_id=owner_id,
    )
    return {
        "ok": payload is not None,
        "fallback": payload is None,
        "status": "ok" if payload is not None else "fallback",
        "error": "" if payload is not None else ai_error,
        "reply": reply,
        "generated_by": generated_by,
        "turn_kind": turn_kind,
        "editable_titles": list(editable_titles),
        "validation_errors": list(validation_errors),
        "first_turn_fallback": first_turn_fallback,
        "process": updated,
        "state": updated["state"],
        "working_markdown": render_draft_markdown(draft),
        "materials": materials,
        "material_revision": revision,
        "material_digest": digest,
    }


async def _collect_process_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    config: Config | None,
    state: dict[str, Any],
    actor: AuthUser,
) -> dict[str, Any]:
    return await review_materials.collect_materials(
        db,
        owner_id=owner_id,
        period=period,
        config=config,
        extras=[item for item in (state.get("supplements") or []) if isinstance(item, dict)],
        actor=actor,
        overrides={
            str(key): str(value) for key, value in (state.get("material_links") or {}).items()
        },
    )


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
    """Start or resume the mutable review process (never creates a summary)."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，不再进入复盘过程", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    if process is not None and process.get("skipped_at"):
        raise ValidationError("该周期复盘已跳过，请先取消跳过", code="review_skipped")
    state = chat_state(process)
    if process is not None and state is not None and isinstance(state.get("draft"), dict):
        materials = None
        changed = False
        if is_legacy_review_state(state):
            materials = await _collect_process_materials(
                db, owner_id=target, period=period, config=config, state=state, actor=acting
            )
            revision, _revision_changed = review_materials.sync_material_revision(state, materials)
            if migrate_legacy_process_state(
                state,
                str(materials.get("summary_text") or ""),
                based_on_revision=str(revision.get("id") or ""),
            ):
                changed = True
        if review_gaps.legacy_gaps_need_cleanup(state):
            if materials is None:
                materials = await _collect_process_materials(
                    db, owner_id=target, period=period, config=config, state=state, actor=acting
                )
            if review_gaps.cleanup_legacy_gaps(state, materials):
                changed = True
        if changed:
            process = await _save_state(
                db,
                process_id=str(process["id"]),
                state=state,
                actor=acting,
                owner_id=target,
            )
            state = chat_state(process) or state
        return {"process": process, "state": state, "started": False, "summary": None}
    philosophy = read_philosophy(config)
    state = state or _initial_state(philosophy)
    state.setdefault("philosophy", philosophy)
    state.setdefault("messages", [])
    state.setdefault("supplements", [])
    state.setdefault("next_candidates", [])
    state.setdefault("created_candidates", {})
    process, created = await review_process.ensure_process(
        db, period_id, state=state, actor=acting, owner_id=target
    )
    process = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    if not created and state.get("draft") and state.get("messages"):
        return {"process": process, "state": state, "started": False, "summary": None}
    result = await _invoke_update(
        db,
        config=config,
        gateway=gateway,
        actor=acting,
        owner_id=target,
        period=period,
        process=process,
        state=state,
        message="",
        first_turn=True,
    )
    return {
        "process": result["process"],
        "state": result["state"],
        "started": True,
        "summary": None,
        "materials": result.get("materials"),
        "material_revision": result.get("material_revision"),
    }


async def _process_for_write(
    db: Database,
    period_id: str,
    *,
    gateway: AIGateway | None,
    config: Config | None,
    actor: AuthUser,
    owner_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = await reviews.get_review_for_period(db, period_id, actor=actor, owner_id=owner_id)
    if summary is not None:
        raise ValidationError(
            "该周期已有静态总结，只能编辑 Markdown，不能继续复盘过程",
            code="summary_exists",
        )
    started = await start_or_resume(
        db, period_id, gateway=gateway, config=config, actor=actor, owner_id=owner_id
    )
    state = started["state"] or _initial_state(read_philosophy(config))
    return started["process"], state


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
    """One user turn: AI replies with full context and updates process state."""
    clean = str(message or "").strip()
    if not clean:
        raise ValidationError("发言不能为空", code="invalid_review_message")
    if len(clean) > 4000:
        raise ValidationError("发言过长（最多 4000 字）", code="invalid_review_message")
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    process, state = await _process_for_write(
        db,
        period_id,
        gateway=gateway,
        config=config,
        actor=acting,
        owner_id=target,
    )
    return await _invoke_update(
        db,
        config=config,
        gateway=gateway,
        actor=acting,
        owner_id=target,
        period=period,
        process=process,
        state=state,
        message=clean,
    )


async def regenerate_material_summary(
    db: Database,
    period_id: str,
    *,
    gateway: AIGateway | None,
    config: Config | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Regenerate only the ``material_summary`` message, preserving chat history.

    Old summary messages are archived in ``material_summary_history``; normal
    user/assistant messages, the working draft and gap set are left untouched.
    """

    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，不能重新汇总材料", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if process is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    if process.get("skipped_at"):
        raise ValidationError("该周期复盘已跳过，请先取消跳过", code="review_skipped")
    philosophy = _parse_missing_titles(state)
    supplements = [item for item in (state.get("supplements") or []) if isinstance(item, dict)]
    materials = await review_materials.collect_materials(
        db,
        owner_id=target,
        period=period,
        config=config,
        extras=supplements,
        actor=acting,
        overrides={
            str(key): str(value) for key, value in (state.get("material_links") or {}).items()
        },
    )
    if dry_run:
        state_status = review_materials.material_state_status(state, materials)
        digest = review_materials.build_material_digest(
            materials, period=period, revision=state_status["revision_id"]
        )
        materials["digest"] = digest
        current_summary = next(
            (
                dict(item)
                for item in (state.get("messages") or [])
                if isinstance(item, dict) and _is_material_summary_message(item)
            ),
            None,
        )
        return {
            "ok": True,
            "dry_run": True,
            "fallback": False,
            "status": "dry_run",
            "error": "",
            "period": period,
            "material_revision": state_status["revision_id"],
            "latest_revision": state_status["latest_revision_id"],
            "material_changed": state_status["changed"],
            "material_diff": state_status["pending_diff"],
            "source_count": int(materials.get("total") or 0),
            "current_summary": current_summary,
            "digest": digest,
            "materials": materials,
            "process": process,
            "state": state,
        }
    revision, revision_changed = review_materials.sync_material_revision(state, materials)
    revision_id = str(revision.get("id") or "")
    digest = review_materials.build_material_digest(materials, period=period, revision=revision)
    materials["digest"] = digest
    period_label = (
        f"{period.get('kind')} {period.get('key')} "
        f"({period.get('start_date')}~{period.get('end_date')})"
    )
    variables = {
        "period": period_label,
        "philosophy": _philosophy_text(philosophy),
        "materials": json.dumps(digest, ensure_ascii=False, indent=2),
        "draft": _draft_text(state),
        "history": _history_text(list(state.get("messages") or []), exclude_material_summary=True),
        "message": "(重新汇总材料)",
    }
    result, ai_error = await _invoke_review_ai(
        gateway, variables, owner_id=target, actor_id=acting.id
    )
    payload: dict[str, Any] | None = None
    if result is not None and result.ok:
        payload = _parse_ai_payload(result)
        if payload is None and result.text.strip():
            payload = {"reply": result.text.strip()}
    now = now_iso()
    if payload is None:
        reason = ai_error or (
            str(result.error or result.status) if result is not None else "AI 不可用"
        )
        content = review_materials.material_summary_text(materials)
        generated_by = "rule"
        fallback = True
        status = "fallback"
        error = reason
        ai_meta = {
            "fallback": True,
            "ai_status": result.status if result is not None else "disabled",
        }
        source_ids: list[str] = []
    else:
        content = _sanitize_material_summary(str(payload.get("reply") or ""))
        if not content:
            content = review_materials.material_summary_text(materials)
            generated_by = "rule"
            fallback = True
            status = "fallback"
            error = "AI 未返回有效材料汇总"
            ai_meta = {
                "fallback": True,
                "ai_status": result.status if result is not None else "ok",
            }
            source_ids = []
        else:
            generated_by = "ai"
            fallback = False
            status = "ok"
            error = ""
            ai_meta = dict(result.ai_generated or {}) if result is not None else {}
            if result is not None and result.audit_id:
                ai_meta["invocation_id"] = result.audit_id
            source_ids = list(result.source_ids) if result is not None else []
            ai_meta["source_ids"] = source_ids
    model, prompt = _generation_fields(result if generated_by == "ai" else None, generated_by)
    message = {
        "role": "assistant",
        "content": content,
        "created_at": now,
        "ai_generated": ai_meta,
        "source_ids": source_ids,
        **_output_meta(
            "material_summary",
            generated_by,
            model=model,
            prompt=prompt,
            created_at=now,
            based_on_revision=revision_id,
        ),
    }
    messages = [dict(item) for item in (state.get("messages") or []) if isinstance(item, dict)]
    summary_indices = [
        index for index, item in enumerate(messages) if _is_material_summary_message(item)
    ]
    archived = 0
    for index in summary_indices:
        _archive_summary_message(state, messages[index], now, reason="regenerated")
        archived += 1
    if summary_indices:
        first_index = summary_indices[0]
        new_messages: list[dict[str, Any]] = []
        for index, item in enumerate(messages):
            if index == first_index:
                new_messages.append(message)
            elif index in summary_indices:
                continue
            else:
                new_messages.append(item)
        messages = new_messages
    else:
        messages.insert(0, message)
    state["philosophy"] = philosophy
    state["messages"] = messages
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {
        "ok": generated_by == "ai",
        "dry_run": False,
        "fallback": fallback,
        "status": status,
        "error": error,
        "generated_by": generated_by,
        "summary": content,
        "message": message,
        "archived": archived,
        "period": period,
        "material_revision": revision,
        "material_revision_changed": revision_changed,
        "material_diff": revision.get("material_diff") if revision_changed else None,
        "materials": materials,
        "material_digest": digest,
        "process": updated,
        "state": updated["state"],
    }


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
    """Add a conversation-supplied material; it enters dynamic materials + context."""
    clean_text = str(text or "").strip()
    clean_title = str(title or "").strip()
    if not clean_text and not clean_title:
        raise ValidationError("补充材料需要标题或内容", code="invalid_review_supplement")
    acting, target = await _owner_write(db, actor, owner_id)
    process, state = await _process_for_write(
        db,
        period_id,
        gateway=gateway,
        config=config,
        actor=acting,
        owner_id=target,
    )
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
    materials = await review_materials.collect_materials(
        db,
        owner_id=target,
        period=await _period_dict(db, period_id, actor=acting, owner_id=target),
        config=config,
        extras=[item for item in (state.get("supplements") or []) if isinstance(item, dict)],
        actor=acting,
        overrides={
            str(key): str(value) for key, value in (state.get("material_links") or {}).items()
        },
    )
    revision, revision_changed = review_materials.sync_material_revision(state, materials)
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {
        "process": updated,
        "state": updated["state"],
        "supplement": supplement,
        "material_revision": revision,
        "material_revision_changed": revision_changed,
    }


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
    """Add the user's own content to the process working draft."""
    clean = str(content or "").strip()
    if not clean:
        raise ValidationError("草稿内容不能为空", code="invalid_review_draft")
    acting, target = await _owner_write(db, actor, owner_id)
    process, state = await _process_for_write(
        db,
        period_id,
        gateway=gateway,
        config=config,
        actor=acting,
        owner_id=target,
    )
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
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {"process": updated, "state": updated["state"]}


async def set_material_link(
    db: Database,
    period_id: str,
    *,
    material_source_id: str,
    card_source_id: str = "",
    config: Config | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Persist a manual material→card association override (empty = unlink)."""
    clean_material = str(material_source_id or "").strip()
    clean_card = str(card_source_id or "").strip()
    if not clean_material:
        raise ValidationError("缺少材料 ID", code="invalid_material_link")
    if clean_card and not clean_card.startswith("card_"):
        raise ValidationError("无效的卡片 ID", code="invalid_material_link")
    acting, target = await _owner_write(db, actor, owner_id)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，不能调整材料关联", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if process is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    links_map = dict(state.get("material_links") or {})
    if clean_card:
        links_map[clean_material] = clean_card
    else:
        links_map[clean_material] = ""
    state["material_links"] = links_map
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    materials = await review_materials.collect_materials(
        db,
        owner_id=target,
        period=period,
        config=config,
        extras=[item for item in (state.get("supplements") or []) if isinstance(item, dict)],
        actor=acting,
        overrides=links_map,
    )
    revision, revision_changed = review_materials.sync_material_revision(state, materials)
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {
        "process": updated,
        "state": updated["state"],
        "material_source_id": clean_material,
        "card_source_id": clean_card,
        "material_revision": revision,
        "material_revision_changed": revision_changed,
    }


async def resolve_gap(
    db: Database,
    period_id: str,
    *,
    index: int,
    action: str,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Persist a gap decision in process state: now / next_cycle."""
    if action not in ("now", "next_cycle"):
        raise ValidationError("无效缺口处理方式", code="invalid_review_gap")
    acting, target = await _owner_write(db, actor, owner_id)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，不能修改复盘过程", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if process is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    draft = state.setdefault("draft", _empty_draft(_parse_missing_titles(state)))
    gaps = draft.get("gaps") or []
    if index < 0 or index >= len(gaps):
        raise ValidationError("缺口不存在", code="invalid_review_gap")
    gap = gaps[index]
    if not isinstance(gap, dict):
        raise ValidationError("缺口不存在", code="invalid_review_gap")
    if str(gap.get("kind") or "") == "coverage":
        raise ValidationError("材料覆盖提示不需要处理", code="invalid_review_gap")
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
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {
        "process": updated,
        "state": updated["state"],
        "draft": draft,
        "gap": gap,
    }


# ---------------------------------------------------------------------------
# End / candidates / confirm


def _candidate_key(review_id: str, kind: str, text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{review_id}:{kind}:{digest}"


def _next_focus_lines(draft: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        if str(section.get("title") or "") not in ("下周期重点", "下一步", "下一周期重点"):
            continue
        for raw in str(section.get("content") or "").splitlines():
            text = raw.strip()
            if text.startswith(("- ", "* ")):
                text = text[2:].strip()
            text = _sanitize_content(text)
            if text and text not in lines:
                lines.append(text)
    for item in draft.get("next_steps") or []:
        text = str(item or "").strip()
        if text and text not in lines:
            lines.append(text)
    return lines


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
    next_section_titles = {"下周期重点", "下一步", "下一周期重点"}
    for section in draft.get("sections") or []:
        if (
            not isinstance(section, dict)
            or str(section.get("title") or "") not in next_section_titles
        ):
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


async def save_process_as_summary(
    db: Database,
    period_id: str,
    *,
    selected_keys: list[str] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Single-step action: persist current process draft as static summary.

    Creates selected next-step candidates idempotently.  No separate confirm
    status or second confirmation step exists.
    """
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_dict(db, period_id, actor=acting, owner_id=target)
    existing = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if existing is not None:
        raise ValidationError("该周期已有静态总结", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if process is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    if process.get("skipped_at"):
        raise ValidationError("该周期复盘已跳过", code="review_skipped")
    migrate_legacy_process_state(state)
    review_gaps.cleanup_legacy_gaps(state)
    draft = _as_draft(state.get("draft")) or {}
    markdown = render_draft_markdown(draft)
    if not markdown.strip():
        raise ValidationError("复盘过程还没有可保存的内容", code="empty_summary")
    next_focus_meta = _next_focus_lines(draft)
    provenance_meta = [
        {"title": str(section.get("title") or ""), "sources": list(section.get("sources") or [])}
        for section in (draft.get("sections") or [])
        if isinstance(section, dict) and section.get("sources")
    ]
    summary_meta: dict[str, Any] = {
        "source": "review_process",
        "philosophy": list(state.get("philosophy") or []),
        "next_steps": list(draft.get("next_steps") or []),
        "strengthen": list(draft.get("strengthen") or []),
        "next_period_focus": next_focus_meta,
        "provenance": provenance_meta,
    }
    if isinstance(state.get("rollup"), dict):
        summary_meta["rollup"] = state["rollup"]
    summary = await reviews.save_summary(
        db,
        period_id,
        markdown,
        actor=acting,
        owner_id=target,
        metadata=summary_meta,
    )
    candidates = build_candidates(str(period["id"]), draft)
    by_key = {
        item["key"]: item
        for item in state.get("next_candidates") or []
        if isinstance(item, dict) and item.get("key")
    }
    for item in candidates:
        by_key.setdefault(item["key"], item)
    chosen_keys = list(selected_keys or [])
    chosen = [by_key[key] for key in chosen_keys if key in by_key]
    created_entries: list[dict[str, Any]] = []
    skipped_entries: list[dict[str, Any]] = []
    if chosen:
        created_entries, skipped_entries = await _create_candidate_entries(
            db,
            period=period,
            review=summary,
            state=state,
            chosen=chosen,
            actor=acting,
            owner_id=target,
        )
    state["next_candidates"] = list(by_key.values())
    state["ended"] = True
    state["ended_at"] = now_iso()
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    return {
        "summary": summary,
        "review": summary,
        "process": updated,
        "state": updated["state"],
        "markdown": markdown,
        "created_entries": created_entries,
        "skipped_entries": skipped_entries,
    }


async def skip_period_review(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，无需跳过", code="summary_exists")
    return await review_process.set_process_skipped(
        db, period_id, skipped=True, actor=acting, owner_id=target
    )


async def confirm_review_with_candidates(
    db: Database,
    period_id: str,
    *,
    selected_keys: list[str],
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper for the single-step save-summary action."""
    return await save_process_as_summary(
        db,
        period_id,
        selected_keys=selected_keys,
        actor=actor,
        owner_id=owner_id,
    )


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


_AI_FIELD_TITLES = {
    "intent": "意图",
    "input_summary": "输入",
    "output_text": "输出",
    "change_did": "做成了什么",
    "change_self": "自身改变",
    "next_steps": "下一步",
}


def _apply_ai_fields_to_state(state: dict[str, Any], fields: dict[str, Any]) -> None:
    philosophy = _parse_missing_titles(state)
    draft = _as_draft(state.get("draft")) or _empty_draft(philosophy)
    sections = list(draft.get("sections") or [])
    by_title = {
        str(section.get("title") or ""): section
        for section in sections
        if isinstance(section, dict)
    }
    for key, title in _AI_FIELD_TITLES.items():
        value = str(fields.get(key) or "").strip()
        if not value:
            continue
        section = by_title.get(title)
        if section is None:
            section = {"title": title, "content": "", "sources": []}
            sections.append(section)
            by_title[title] = section
        if not str(section.get("content") or "").strip():
            section["content"] = value
    draft["sections"] = sections
    draft["updated_at"] = now_iso()
    state["draft"] = draft


def process_ai_draft(process: dict[str, Any] | None) -> dict[str, Any] | None:
    state = chat_state(process)
    if not state:
        return None
    draft = state.get("ai_draft")
    if isinstance(draft, dict):
        return dict(draft)
    legacy = state.get("legacy_review")
    if isinstance(legacy, dict) and isinstance(legacy.get("ai_draft"), dict):
        return dict(legacy["ai_draft"])
    return None


async def save_process_ai_draft(
    db: Database,
    period_id: str,
    *,
    draft: dict[str, Any],
    meta: dict[str, Any] | None = None,
    config: Config | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Store an AI draft on the mutable review process (not on summary)."""
    acting, target = await _owner_write(db, actor, owner_id)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        return None
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if state is None:
        state = _initial_state(read_philosophy(config))
    state["ai_draft"] = dict(draft)
    if meta:
        ai_meta = dict(state.get("ai_meta") or {})
        ai_meta.update(meta)
        state["ai_meta"] = ai_meta
    fields = draft.get("fields")
    if isinstance(fields, dict):
        _apply_ai_fields_to_state(state, fields)
    if process is None:
        process, _created = await review_process.ensure_process(
            db, period_id, state=state, actor=acting, owner_id=target
        )
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    updated = dict(updated)
    updated["state"] = dict(updated.get("state") or {})
    updated["ai_draft"] = updated["state"].get("ai_draft")
    return updated


async def decide_process_ai_draft(
    db: Database,
    period_id: str,
    *,
    action: str,
    fields: list[str] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    if action not in ("adopt", "ignore"):
        raise ValidationError(f"无效 AI 草稿操作: {action!r}", code="invalid_ai_draft")
    acting, target = await _owner_write(db, actor, owner_id)
    summary = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if summary is not None:
        raise ValidationError("该周期已有静态总结，不能修改复盘过程", code="summary_exists")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = chat_state(process)
    if process is None or state is None:
        raise NotFoundError("复盘尚未开始", code="review_not_started")
    draft = process_ai_draft(process)
    if draft is None:
        raise NotFoundError("没有可处理的 AI 草稿", code="ai_draft_missing")
    now = now_iso()
    draft = dict(draft)
    if action == "ignore":
        draft["status"] = "ignored"
        draft["decided_at"] = now
        draft["decided_by"] = acting.id
    else:
        raw_fields = draft.get("fields")
        draft_fields = raw_fields if isinstance(raw_fields, dict) else {}
        requested = fields if fields is not None else list(draft_fields)
        adopted: list[str] = []
        chosen: dict[str, Any] = {}
        for key in requested:
            if key in _AI_FIELD_TITLES and key in draft_fields:
                text = str(draft_fields.get(key) or "")
                if text:
                    adopted.append(key)
                    chosen[key] = text
        _apply_ai_fields_to_state(state, chosen)
        draft["status"] = "accepted"
        draft["adopted_fields"] = adopted
        draft["decided_at"] = now
        draft["decided_by"] = acting.id
    state["ai_draft"] = draft
    updated = await _save_state(
        db,
        process_id=str(process["id"]),
        state=state,
        actor=acting,
        owner_id=target,
    )
    updated["ai_draft"] = state.get("ai_draft")
    return updated


async def build_review_view(
    db: Database,
    *,
    period: dict[str, Any],
    owner_id: str,
    config: Config | None,
    can_write: bool,
    gateway: AIGateway | None = None,
    actor: AuthUser | None = None,
    include_raw: bool = False,
) -> dict[str, Any]:
    """Assemble review workbench data read-only (never starts AI or writes)."""
    summary = await reviews.get_review_for_period(
        db, str(period["id"]), actor=actor, owner_id=owner_id
    )
    process = await review_process.get_process_for_period(
        db, str(period["id"]), actor=actor, owner_id=owner_id
    )
    raw_state = chat_state(process)
    supplements = list(raw_state.get("supplements") or []) if raw_state else []
    materials = await review_materials.collect_materials(
        db,
        owner_id=owner_id,
        period=period,
        config=config,
        extras=[item for item in supplements if isinstance(item, dict)],
        actor=actor,
        include_raw=include_raw,
        overrides={
            str(key): str(value)
            for key, value in ((raw_state or {}).get("material_links") or {}).items()
        },
    )
    material_status = review_materials.material_state_status(raw_state, materials)
    digest = review_materials.build_material_digest(
        materials, period=period, revision=material_status["revision_id"]
    )
    materials["digest"] = digest
    state = copy.deepcopy(raw_state) if raw_state is not None else None
    if state is not None and is_legacy_review_state(state):
        migrate_legacy_process_state(
            state,
            str(materials.get("summary_text") or ""),
            based_on_revision=str(material_status["revision_id"]),
        )
    if state is not None:
        review_gaps.cleanup_legacy_gaps(state, materials)
    material_stale = bool(material_status["changed"] and material_status["has_outputs"])
    if state is not None and material_stale:
        review_materials.mark_outputs_stale(state, str(material_status["revision_id"]), force=True)
    latest_revision = material_status["revision"]
    material_revision = (
        {key: value for key, value in latest_revision.items() if key != "snapshot"}
        if isinstance(latest_revision, dict)
        else None
    )
    outputs_stale = material_stale or _state_outputs_stale(state)
    philosophy = (
        normalize_philosophy(state.get("philosophy"))
        if state is not None
        else read_philosophy(config)
    )
    draft = _as_draft(state.get("draft")) if state else None
    source_map: dict[str, dict[str, Any]] = {}
    for category in materials.get("categories") or []:
        for item in category.get("items") or []:
            source_map[str(item["source_id"])] = {
                **item,
                "category_label": category.get("label", ""),
            }
    summary_markdown = effective_review_markdown(summary) if summary else ""
    draft_markdown = render_draft_markdown(draft) if draft is not None else ""
    if summary is not None:
        view_state = "saved"
    elif process is not None and process.get("skipped_at"):
        view_state = "skipped"
    elif draft is not None:
        view_state = "draft"
    else:
        view_state = "empty"
    messages = list(state.get("messages") or []) if state else []
    candidates = list(state.get("next_candidates") or []) if state else []
    if draft is not None and not candidates and summary is None:
        candidates = build_candidates(str(period["id"]), draft)
    created_map = dict(state.get("created_candidates") or {}) if state else {}
    for candidate in candidates:
        candidate["created"] = bool(created_map.get(candidate["key"]))
    return {
        "review": summary,
        "summary": summary,
        "process": process,
        "state": state,
        "view_state": view_state,
        "philosophy": philosophy,
        "draft": draft,
        "draft_markdown": draft_markdown,
        "summary_markdown": summary_markdown,
        "markdown_html": None,
        "messages": messages,
        "materials": materials,
        "material_digest": digest,
        "material_revision": material_revision,
        "material_revision_id": str(material_status["revision_id"] or ""),
        "material_stale": material_stale,
        "material_diff": material_status["pending_diff"],
        "outputs_stale": outputs_stale,
        "material_summary": str(materials.get("summary_text") or ""),
        "material_links": dict((state or {}).get("material_links") or {}),
        "source_map": source_map,
        "supplements": supplements,
        "skipped": bool(process and process.get("skipped_at")),
        "ended": False,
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
    "decide_process_ai_draft",
    "effective_review_markdown",
    "legacy_fields_markdown",
    "load_review_or_none",
    "next_week_for_period",
    "process_ai_draft",
    "regenerate_material_summary",
    "render_draft_markdown",
    "resolve_gap",
    "save_process_ai_draft",
    "save_process_as_summary",
    "send_message",
    "set_material_link",
    "skip_period_review",
    "start_or_resume",
]
