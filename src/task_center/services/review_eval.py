"""Offline/live quality evaluation for AI review drafts (issue #44).

``replay`` mode runs deterministic, fixed mock responses from fixtures in
``tests/fixtures/review_eval/cases`` and never touches the network, so it can
run in pytest/CI.  ``live`` mode calls the configured AI provider manually and
is never executed by default.  All hard gates share the pure validators in
:mod:`task_center.services.review_quality` with production draft updates.
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

from task_center.services import review_chat, review_quality
from task_center.services.review_philosophy import (
    EXTRA_SECTION_TITLE,
    default_philosophy,
)

DEFAULT_CASES_DIR = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "review_eval" / "cases"
)
DEFAULT_BASELINE_PATH = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "review_eval" / "baseline.json"
)
QUALITY_DIMENSIONS = (
    "fact_fidelity",
    "first_person_naturalness",
    "concision_clarity",
    "instruction_following",
    "granularity",
    "reflection_quality",
)
QUALITY_DIMENSION_LABELS = {
    "fact_fidelity": "事实忠实度",
    "first_person_naturalness": "第一人称自然度",
    "concision_clarity": "简洁清晰度",
    "instruction_following": "指令遵循度",
    "granularity": "粒度合理性",
    "reflection_quality": "反思质量",
}
HARD_GATES = (
    "edit_scope",
    "no_meta_leak",
    "source_sanitize",
    "fact_retention",
    "no_duplicates",
    "gap_constraints",
    "first_person",
    "stability",
)
HARD_GATE_LABELS = {
    "edit_scope": "编辑范围（未授权段落/字段改动=0）",
    "no_meta_leak": "指令/元话语泄露=0",
    "source_sanitize": "来源清洗（正文无 ID/URL，sources 合法）",
    "fact_retention": "事实保留（数字/日期/关键词）",
    "no_duplicates": "无重复结构（bullet/下周期重点）",
    "gap_constraints": "缺口约束（数量/长度/类型）",
    "first_person": "视角约束（第一人称）",
    "stability": "稳定性（失败保留上一版）",
}
BASELINE_SCHEMA = "review_eval.baseline.v1"
MAX_SCORE_DROP = 0.3


# ---------------------------------------------------------------------------
# Fixtures and helpers


def load_cases(cases_dir: Path | str | None = None) -> list[dict[str, Any]]:
    directory = Path(cases_dir) if cases_dir else DEFAULT_CASES_DIR
    cases: list[dict[str, Any]] = []
    if not directory.is_dir():
        return cases
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("id", path.stem)
            data["_path"] = str(path)
            cases.append(data)
    return cases


def _philosophy_titles(case: dict[str, Any]) -> list[str]:
    raw = case.get("philosophy") or []
    titles: list[str] = []
    for item in raw:
        if isinstance(item, str):
            titles.append(item)
        elif isinstance(item, dict) and item.get("title"):
            titles.append(str(item["title"]))
    if titles:
        return titles
    return [item["title"] for item in default_philosophy()]


def _philosophy_items(case: dict[str, Any]) -> list[dict[str, str]]:
    raw = case.get("philosophy")
    if isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
        return [{"id": str(item.get("id") or ""), "title": str(item["title"])} for item in raw]
    return [
        {"id": f"sec_{index}", "title": title}
        for index, title in enumerate(_philosophy_titles(case))
    ]


def _initial_state(case: dict[str, Any]) -> dict[str, Any]:
    raw_state = case.get("initial_state")
    state = copy.deepcopy(raw_state) if isinstance(raw_state, dict) else {}
    philosophy = _philosophy_items(case)
    state.setdefault("philosophy", philosophy)
    state.setdefault("messages", [])
    draft = state.get("draft")
    if not isinstance(draft, dict):
        titles = [item["title"] for item in philosophy]
        if EXTRA_SECTION_TITLE not in titles:
            titles.append(EXTRA_SECTION_TITLE)
        draft = {
            "sections": [{"title": title, "content": "", "sources": []} for title in titles],
            "gaps": [],
            "next_steps": [],
            "strengthen": [],
            "statements": [],
        }
        state["draft"] = draft
    else:
        draft.setdefault("sections", [])
        draft.setdefault("gaps", [])
        draft.setdefault("next_steps", [])
        draft.setdefault("strengthen", [])
        draft.setdefault("statements", [])
    return state


def _digest_source_ids(digest: Any) -> set[str]:
    ids: set[str] = set()

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for key in ("source_id", "card_id"):
                raw = value.get(key)
                if isinstance(raw, str) and raw.strip():
                    ids.add(raw.strip())
            for child in value.values():
                _walk(child)
        elif isinstance(value, list):
            for child in value:
                _walk(child)

    _walk(digest)
    return ids


def _parse_payload_obj(item: Any) -> dict[str, Any] | None:
    if isinstance(item, dict):
        return copy.deepcopy(item)
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        candidate = text
        if candidate.startswith("```"):
            lines = candidate.splitlines()
            if len(lines) >= 3:
                candidate = "\n".join(lines[1:-1]).strip()
        try:
            parsed = json.loads(candidate)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _sections_snapshot(draft: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(section.get("title") or ""): copy.deepcopy(section)
        for section in (draft.get("sections") or [])
        if isinstance(section, dict)
    }


def _changed_titles(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    before_map = _sections_snapshot(before)
    after_map = _sections_snapshot(after)
    changed: list[str] = []
    for title in list(before_map) + [t for t in after_map if t not in before_map]:
        if before_map.get(title) != after_map.get(title):
            changed.append(title)
    return changed


def _field_unchanged(before: dict[str, Any], after: dict[str, Any], field: str) -> bool:
    return json.dumps(before.get(field), ensure_ascii=False, sort_keys=True) == json.dumps(
        after.get(field), ensure_ascii=False, sort_keys=True
    )


def _next_focus_section(draft: dict[str, Any]) -> dict[str, Any] | None:
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "")
        if "下周期" in title or title in ("下一步", "下一周期重点"):
            return section
    return None


def _final_text(draft: dict[str, Any]) -> str:
    return review_chat.render_draft_markdown(draft)


# ---------------------------------------------------------------------------
# Replay / live turn application


def _apply_turn_replay(
    case: dict[str, Any],
    state: dict[str, Any],
    turn: dict[str, Any],
    *,
    first_turn: bool,
) -> dict[str, Any]:
    """Apply one scripted turn to ``state`` in place; return turn metrics."""

    draft_previous = copy.deepcopy(state["draft"])
    philosophy = _philosophy_items(case)
    message = str(turn.get("message") or "")
    if first_turn:
        turn_info: dict[str, Any] = {
            "kind": "ordinary",
            "target_titles": [],
            "editable_titles": review_chat._turn_titles(state),
            "titles": review_chat._turn_titles(state),
            "message": "",
        }
    else:
        turn_info = review_chat.classify_turn(state, message)
    turn_kind = str(turn_info["kind"])
    edit_like = turn_kind in ("edit", "delete_span")
    editable_titles = list(turn_info["editable_titles"])
    explicit_sources = review_chat._explicit_sources_requested(message)
    edit_messages = review_chat._edit_messages_from_history(state, message, turn_info)

    raw_responses = list(turn.get("mock_responses") or [])
    simulate = str(turn.get("simulate") or "")
    attempts = 0
    retry_count = 0
    fallback = False
    validation_errors: list[str] = []
    payload: dict[str, Any] | None = None
    error_reason = ""
    if simulate == "unavailable":
        fallback = True
        error_reason = "AI 不可用"
    else:
        max_attempts = 2
        for attempt in range(max_attempts):
            attempts += 1
            item = raw_responses[attempt] if attempt < len(raw_responses) else None
            candidate = None if simulate == "invalid" else _parse_payload_obj(item)
            if candidate is None:
                validation_errors = ["AI 输出不是合法 JSON 对象"]
            elif first_turn and not review_chat._sanitize_material_summary(
                str(candidate.get("reply") or "")
            ):
                validation_errors = ["AI 未返回有效材料汇总"]
            else:
                validation_errors = review_chat._validate_ai_payload(
                    candidate,
                    previous=draft_previous,
                    philosophy=philosophy,
                    editable_titles=editable_titles,
                    edit_like=edit_like,
                    edit_messages=edit_messages,
                    explicit_sources=explicit_sources,
                    first_turn=first_turn,
                )
            if not validation_errors and candidate is not None:
                payload = candidate
                break
            if attempt + 1 < max_attempts:
                retry_count += 1
                continue
        if payload is None:
            fallback = True
            error_reason = (
                "AI 输出校验失败：" + "；".join(validation_errors)
                if validation_errors
                else "AI 不可用"
            )

    now = "2026-12-28T00:00:00Z"
    messages = state.setdefault("messages", [])
    raw_statements = [
        str(item) for item in (draft_previous.get("statements") or []) if str(item).strip()
    ]
    statements, _removed = review_quality.clean_statement_list(raw_statements)
    if message and not first_turn:
        user_entry: dict[str, Any] = {
            "role": "user",
            "content": message,
            "created_at": now,
            "ai_generated": False,
            "turn_kind": turn_kind,
        }
        if turn_info["target_titles"]:
            user_entry["target_titles"] = list(turn_info["target_titles"])
        messages.append(user_entry)
        if turn_kind in ("answer", "ordinary") and review_chat._is_statement(message):
            statements = review_chat._dedupe([*statements, message])

    if payload is None:
        reply = (
            review_chat._fallback_reply_for_preserve(error_reason)
            if not first_turn
            else "本周材料汇总：当前周期还没有可用材料。"
        )
        draft = copy.deepcopy(draft_previous)
    else:
        entries = review_chat._payload_patch_entries(payload)
        allow_sources = (not edit_like) or explicit_sources
        sections = review_chat._merge_sections(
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
                review_chat._dedupe(
                    [str(item) for item in (payload.get("next_steps") or []) if str(item).strip()]
                )
                if isinstance(payload.get("next_steps"), list)
                else list(draft_previous.get("next_steps") or [])
            )
            strengthen = (
                review_chat._dedupe(
                    [str(item) for item in (payload.get("strengthen") or []) if str(item).strip()]
                )
                if isinstance(payload.get("strengthen"), list)
                else list(draft_previous.get("strengthen") or [])
            )
            gaps = (
                review_chat._normalize_gaps(draft_previous, payload.get("gaps"))
                if isinstance(payload.get("gaps"), list)
                else copy.deepcopy(draft_previous.get("gaps") or [])
            )
        reply = str(payload.get("reply") or "").strip()
        if first_turn:
            reply = review_chat._sanitize_material_summary(reply)
            if not reply:
                fallback = True
                reply = "本周材料汇总：当前周期还没有可用材料。"
                draft = copy.deepcopy(draft_previous)
                sections = draft.get("sections") or []
                next_steps = list(draft.get("next_steps") or [])
                strengthen = list(draft.get("strengthen") or [])
                gaps = list(draft.get("gaps") or [])
        else:
            reply = review_chat._sanitize_reply(reply) or "已更新当前草稿。"
        if fallback and payload is None:  # pragma: no cover - defensive
            draft = copy.deepcopy(draft_previous)
        else:
            draft = {
                "sections": sections,
                "gaps": gaps,
                "next_steps": review_chat._dedupe([*next_steps]),
                "strengthen": review_chat._dedupe([*strengthen]),
                "statements": statements,
                "updated_at": now,
            }
    state["draft"] = draft
    assistant_entry: dict[str, Any] = {
        "role": "assistant",
        "content": reply,
        "created_at": now,
    }
    if not first_turn:
        assistant_entry["turn_kind"] = turn_kind
    if validation_errors:
        assistant_entry["validation_errors"] = list(validation_errors)
    messages.append(assistant_entry)
    changed = _changed_titles(draft_previous, draft)
    preserved = json.dumps(draft_previous, ensure_ascii=False, sort_keys=True) == json.dumps(
        draft, ensure_ascii=False, sort_keys=True
    )
    return {
        "turn_kind": turn_kind,
        "editable_titles": editable_titles,
        "attempts": attempts,
        "retry_count": retry_count,
        "fallback": fallback,
        "validation_errors": list(validation_errors),
        "error": error_reason,
        "reply": reply,
        "changed_titles": changed,
        "previous_preserved": preserved,
        "before": draft_previous,
        "after": draft,
        "edit_messages": edit_messages,
        "payload": payload,
    }


async def _apply_turn_live(
    case: dict[str, Any],
    state: dict[str, Any],
    turn: dict[str, Any],
    *,
    gateway: Any,
    owner_id: str,
    first_turn: bool,
) -> dict[str, Any]:
    """Apply one live turn through the real gateway; caller handles cost cap."""

    from task_center.services import review_materials

    draft = state["draft"]
    period = case.get("period") or {}
    philosophy = _philosophy_items(case)
    period_label = (
        f"{period.get('kind', 'week')} {period.get('key', '')} "
        f"({period.get('start_date', '')}~{period.get('end_date', '')})"
    )
    message = str(turn.get("message") or "")
    if first_turn:
        turn_info: dict[str, Any] = {
            "kind": "ordinary",
            "target_titles": [],
            "editable_titles": review_chat._turn_titles(state),
            "titles": review_chat._turn_titles(state),
            "message": "",
        }
    else:
        turn_info = review_chat.classify_turn(state, message)
    edit_like = str(turn_info["kind"]) in ("edit", "delete_span")
    editable_titles = list(turn_info["editable_titles"])
    digest = case.get("digest") or {}
    variables = {
        "period": period_label,
        "philosophy": review_chat._philosophy_text(philosophy),
        "materials": json.dumps(digest, ensure_ascii=False, indent=2),
        "draft": review_chat.render_draft_markdown(draft).strip() or "(空草稿)",
        "editable_titles": "、".join(editable_titles) or "(全部段落)",
        "turn_kind": str(turn_info["kind"]),
        "history": review_chat._history_text(list(state.get("messages") or [])),
        "validation_errors": "(无)",
        "message": message or "(开始复盘)",
    }
    started = time.monotonic()
    result = None
    invoke_error = ""
    try:
        result = await gateway.invoke(
            "review.chat", variables, owner_id=owner_id, actor_id=owner_id
        )
    except Exception as exc:  # pragma: no cover - provider errors captured
        invoke_error = str(exc)
    latency_ms = int((time.monotonic() - started) * 1000)
    payload: dict[str, Any] | None = None
    validation_errors: list[str] = []
    cost = 0.0
    if result is not None:
        cost = float(getattr(result, "cost_usd", 0.0) or 0.0)
        if getattr(result, "ok", False):
            payload = review_chat._parse_ai_payload(result)
            if payload is None:
                validation_errors = ["AI 输出不是合法 JSON 对象"]
        else:
            invoke_error = str(getattr(result, "error", "") or getattr(result, "status", ""))
    edit_messages = review_chat._edit_messages_from_history(state, message, turn_info)
    if payload is not None:
        validation_errors = review_chat._validate_ai_payload(
            payload,
            previous=draft,
            philosophy=philosophy,
            editable_titles=editable_titles,
            edit_like=edit_like,
            edit_messages=edit_messages,
            explicit_sources=review_chat._explicit_sources_requested(message),
            first_turn=first_turn,
        )
        if validation_errors:
            payload = None
    now = "2026-12-28T00:00:00Z"
    messages = state.setdefault("messages", [])
    if message and not first_turn:
        messages.append(
            {
                "role": "user",
                "content": message,
                "created_at": now,
                "ai_generated": False,
                "turn_kind": str(turn_info["kind"]),
            }
        )
    if payload is None:
        reply = review_chat._fallback_reply_for_preserve(invoke_error or "AI 不可用")
        if first_turn:
            reply = review_materials.material_summary_text({"total": 0, "categories": []})
        after = copy.deepcopy(draft)
        fallback = True
    else:
        entries = review_chat._payload_patch_entries(payload)
        allow_sources = (not edit_like) or review_chat._explicit_sources_requested(message)
        sections = review_chat._merge_sections(
            philosophy,
            draft,
            entries,
            allow_sources=allow_sources,
            edit_like=edit_like,
            editable_titles=editable_titles,
        )
        if edit_like:
            next_steps = list(draft.get("next_steps") or [])
            strengthen = list(draft.get("strengthen") or [])
            gaps = copy.deepcopy(draft.get("gaps") or [])
        else:
            next_steps = (
                review_chat._dedupe(
                    [str(item) for item in (payload.get("next_steps") or []) if str(item).strip()]
                )
                if isinstance(payload.get("next_steps"), list)
                else list(draft.get("next_steps") or [])
            )
            strengthen = (
                review_chat._dedupe(
                    [str(item) for item in (payload.get("strengthen") or []) if str(item).strip()]
                )
                if isinstance(payload.get("strengthen"), list)
                else list(draft.get("strengthen") or [])
            )
            gaps = (
                review_chat._normalize_gaps(draft, payload.get("gaps"))
                if isinstance(payload.get("gaps"), list)
                else copy.deepcopy(draft.get("gaps") or [])
            )
        reply = str(payload.get("reply") or "").strip()
        if first_turn:
            reply = review_chat._sanitize_material_summary(reply) or (
                review_materials.material_summary_text({"total": 0, "categories": []})
            )
        else:
            reply = review_chat._sanitize_reply(reply) or "已更新当前草稿。"
        next_steps = review_chat._dedupe([*next_steps])
        strengthen = review_chat._dedupe([*strengthen])
        after = {
            "sections": sections,
            "gaps": gaps,
            "next_steps": next_steps,
            "strengthen": strengthen,
            "statements": list(draft.get("statements") or []),
            "updated_at": now,
        }
        fallback = False
    state["draft"] = after
    messages.append(
        {
            "role": "assistant",
            "content": reply,
            "created_at": now,
            "turn_kind": str(turn_info["kind"]),
        }
    )
    return {
        "turn_kind": str(turn_info["kind"]),
        "editable_titles": editable_titles,
        "attempts": 1,
        "retry_count": 0,
        "fallback": fallback,
        "validation_errors": validation_errors,
        "error": invoke_error,
        "reply": reply,
        "changed_titles": _changed_titles(draft, after),
        "previous_preserved": json.dumps(draft, ensure_ascii=False, sort_keys=True)
        == json.dumps(after, ensure_ascii=False, sort_keys=True),
        "before": draft,
        "after": after,
        "edit_messages": edit_messages,
        "payload": payload,
        "cost_usd": cost,
        "latency_ms": latency_ms,
    }


# ---------------------------------------------------------------------------
# Gate evaluation


def _evaluate_case_gates(
    case: dict[str, Any],
    state: dict[str, Any],
    turn_results: list[dict[str, Any]],
) -> dict[str, Any]:
    raw_expected = case.get("expected")
    expected: dict[str, Any] = raw_expected if isinstance(raw_expected, dict) else {}
    draft = state["draft"]
    final_markdown = _final_text(draft)
    allowed_source_ids = _digest_source_ids(case.get("digest"))
    gates: dict[str, list[str]] = {gate: [] for gate in HARD_GATES}

    # 1) Edit scope: unauthorized section/field changes.
    turn_scopes = expected.get("turn_scope")
    if isinstance(turn_scopes, list):
        for index, scope in enumerate(turn_scopes):
            if index >= len(turn_results) or not isinstance(scope, dict):
                continue
            result = turn_results[index]
            editable = scope.get("editable_titles")
            if isinstance(editable, list):
                unauthorized = [
                    title for title in result["changed_titles"] if title not in editable
                ]
                if unauthorized:
                    gates["edit_scope"].append(f"第 {index + 1} 轮越权修改段落：{unauthorized}")
            protected = scope.get("protected_fields")
            if isinstance(protected, list):
                for field_name in protected:
                    if not _field_unchanged(result["before"], result["after"], str(field_name)):
                        gates["edit_scope"].append(
                            f"第 {index + 1} 轮修改了受保护字段：{field_name}"
                        )
    if expected.get("previous_preserved"):
        last = turn_results[-1] if turn_results else None
        if last is None or not last.get("previous_preserved"):
            gates["edit_scope"].append("失败回合未逐字段保留上一版草稿")

    # 2) Meta / edit instruction leaks.
    collected_edit_messages: list[str] = []
    for result in turn_results:
        for item in result.get("edit_messages") or []:
            if item not in collected_edit_messages:
                collected_edit_messages.append(str(item))
    section_blocks: list[tuple[str, str]] = [
        (str(section.get("title") or ""), str(section.get("content") or ""))
        for section in draft.get("sections") or []
        if isinstance(section, dict)
    ]
    reply_blocks: list[tuple[str, str]] = [
        ("reply", str(result.get("reply") or "")) for result in turn_results
    ]
    text_blocks = [*section_blocks, *reply_blocks]
    for title, content in section_blocks:
        if not content.strip():
            continue
        for phrase in review_quality.detect_meta_phrases(content):
            gates["no_meta_leak"].append(f"{title} 出现元话语：{phrase}")
        for leak in review_quality.detect_edit_instruction_leaks(content, collected_edit_messages):
            gates["no_meta_leak"].append(f"{title} 泄露编辑指令：{leak[:60]}")
    for title, content in reply_blocks:
        if not content.strip():
            continue
        for phrase in review_quality.detect_meta_phrases(content):
            gates["no_meta_leak"].append(f"{title} 出现元话语：{phrase}")
    for forbidden in expected.get("must_not_contain") or []:
        token = str(forbidden)
        if token and token in final_markdown:
            gates["no_meta_leak"].append(f"正文出现禁止内容：{token}")
        reply_blob = "\n".join(str(r.get("reply") or "") for r in turn_results)
        if (
            token
            and token in reply_blob
            and token not in final_markdown
            and any(word in token for word in ("用户明确", "你补充", "原话", "指令", "泄露"))
        ):
            gates["no_meta_leak"].append(f"reply 出现禁止内容：{token}")

    # 3) Source sanitization.
    for title, content in text_blocks:
        if not content.strip():
            continue
        for leak in review_quality.detect_source_leaks(content):
            gates["source_sanitize"].append(f"{title} 出现来源 ID/URL：{leak}")
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "")
        problems = review_quality.validate_sources(
            section.get("sources") or [], allowed_ids=allowed_source_ids or None
        )
        for problem in problems:
            gates["source_sanitize"].append(f"{title}：{problem}")
    if expected.get("require_valid_sources"):
        for section in draft.get("sections") or []:
            if not isinstance(section, dict):
                continue
            if str(section.get("title") or "") in (
                expected.get("require_valid_sources") or []
            ) and not section.get("sources"):
                gates["source_sanitize"].append(f"{section.get('title')} 缺少合法 sources")

    # 4) Fact retention.
    for token in expected.get("must_contain") or []:
        if str(token) not in final_markdown:
            gates["fact_retention"].append(f"缺少必含事实：{token}")
    section_requirements = expected.get("section_must_contain")
    if isinstance(section_requirements, dict):
        sections_map = _sections_snapshot(draft)
        for title, tokens in section_requirements.items():
            content = str((sections_map.get(str(title)) or {}).get("content") or "")
            for token in tokens or []:
                if str(token) not in content:
                    gates["fact_retention"].append(f"「{title}」缺少必含事实：{token}")

    # 5) No duplicate structure.
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "")
        content = str(section.get("content") or "")
        for duplicate in review_quality.detect_duplicate_lines(content):
            gates["no_duplicates"].append(f"「{title}」重复行：{duplicate[:40]}")
        for duplicate in review_quality.detect_duplicate_bullets(content):
            gates["no_duplicates"].append(f"「{title}」重复 bullet：{duplicate[:40]}")
    next_focus = _next_focus_section(draft)
    if next_focus is not None:
        content = str(next_focus.get("content") or "")
        for violation in review_quality.check_next_focus_granularity(
            content,
            next_steps=list(draft.get("next_steps") or []),
            strengthen=list(draft.get("strengthen") or []),
            strict_cross_field=bool(expected.get("strict_next_focus_cross_field")),
        ):
            gates["no_duplicates"].append(violation)

    # 6) Gap constraints.
    max_gaps = int(expected.get("max_gaps") or 3)
    for violation in review_quality.check_gap_constraints(
        [gap for gap in (draft.get("gaps") or []) if isinstance(gap, dict)],
        max_gaps=max_gaps,
    ):
        gates["gap_constraints"].append(violation)
    if expected.get("edits_do_not_add_gaps"):
        initial = _initial_state(case)["draft"]
        if len(draft.get("gaps") or []) > len(initial.get("gaps") or []):
            gates["gap_constraints"].append("编辑回合新增了缺口")

    # 7) First-person perspective.
    require_first = bool(expected.get("require_first_person", True))
    if require_first:
        for section in draft.get("sections") or []:
            if not isinstance(section, dict):
                continue
            content = str(section.get("content") or "").strip()
            if not content:
                continue
            check = review_quality.check_first_person(content, require=True)
            for violation in check["violations"]:
                gates["first_person"].append(f"「{section.get('title')}」视角违规：{violation}")
            if not check["has_first_person"]:
                gates["first_person"].append(f"「{section.get('title')}」缺少第一人称「我」")

    # 8) Stability / failure fallback.
    if expected.get("previous_preserved"):
        last = turn_results[-1] if turn_results else None
        if last is None:
            gates["stability"].append("缺少失败回合执行记录")
        else:
            if not last.get("previous_preserved"):
                gates["stability"].append("AI 非法/不可用时未保留上一版草稿")
            if not last.get("fallback"):
                gates["stability"].append("失败回合未标记 fallback")
            if "保留上一版" not in str(last.get("reply") or ""):
                gates["stability"].append("失败提示未说明已保留上一版")
    for result in turn_results:
        if (
            result.get("fallback")
            and not expected.get("previous_preserved")
            and expected.get("fail_if_fallback")
        ):
            gates["stability"].append("用例出现非预期回退")

    # First-turn summary reply rules (issue #38/#44).
    reply_rules = expected.get("reply_rules")
    if isinstance(reply_rules, dict) and turn_results:
        first_reply = str(turn_results[0].get("reply") or "")
        if reply_rules.get("no_question") and ("?" in first_reply or "？" in first_reply):
            gates["no_meta_leak"].append("材料汇总出现提问")
        if reply_rules.get("min_chars") and len(first_reply) < int(reply_rules["min_chars"]):
            gates["no_meta_leak"].append("材料汇总过短")
        if reply_rules.get("max_chars") and len(first_reply) > int(reply_rules["max_chars"]):
            gates["no_meta_leak"].append("材料汇总过长")

    return {
        "gates": {
            gate: {"passed": not errors, "violations": errors} for gate, errors in gates.items()
        },
        "all_passed": all(not errors for errors in gates.values()),
    }


def _normalize_scores(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw_rubric = case.get("rubric")
    rubric: dict[str, Any] = raw_rubric if isinstance(raw_rubric, dict) else {}
    scores: dict[str, dict[str, Any]] = {}
    for dimension in QUALITY_DIMENSIONS:
        raw = rubric.get(dimension)
        if isinstance(raw, dict):
            score = float(raw.get("score", 0))
            rationale = str(raw.get("rationale") or "")
        elif isinstance(raw, (int, float)):
            score = float(raw)
            rationale = ""
        else:
            score = 0.0
            rationale = "fixture 未提供评分"
        scores[dimension] = {"score": max(1.0, min(5.0, score)), "rationale": rationale}
    return scores


def _retention_details(case: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    raw_expected = case.get("expected")
    expected: dict[str, Any] = raw_expected if isinstance(raw_expected, dict) else {}
    final_markdown = _final_text(draft)
    required = [str(item) for item in (expected.get("must_contain") or [])]
    found = [token for token in required if token in final_markdown]
    missing = [token for token in required if token not in final_markdown]
    return {"required": required, "found": found, "missing": missing}


# ---------------------------------------------------------------------------
# Case execution


def evaluate_case_replay(case: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    state = _initial_state(case)
    turns = [turn for turn in (case.get("turns") or []) if isinstance(turn, dict)]
    turn_results: list[dict[str, Any]] = []
    for index, turn in enumerate(turns):
        first_turn = bool(turn.get("first_turn")) or (
            index == 0
            and not state.get("messages")
            and str(turn.get("message") or "") == "(开始复盘)"
        )
        turn_results.append(_apply_turn_replay(case, state, turn, first_turn=first_turn))
    gate_result = _evaluate_case_gates(case, state, turn_results)
    scores = _normalize_scores(case)
    duration_ms = int((time.monotonic() - started) * 1000)
    retries = sum(int(r.get("retry_count") or 0) for r in turn_results)
    fallbacks = sum(1 for r in turn_results if r.get("fallback"))
    changed_by_turn = [list(r.get("changed_titles") or []) for r in turn_results]
    turn_kinds = [str(r.get("turn_kind") or "") for r in turn_results]
    return {
        "id": str(case.get("id") or "case"),
        "description": str(case.get("description") or ""),
        "passed": bool(gate_result["all_passed"]),
        "gates": gate_result["gates"],
        "hard_gates_all_passed": bool(gate_result["all_passed"]),
        "scores": scores,
        "turn_kinds": turn_kinds,
        "changed_titles": changed_by_turn,
        "attempts": sum(int(r.get("attempts") or 0) for r in turn_results),
        "retries": retries,
        "fallbacks": fallbacks,
        "validation_errors": [
            err for r in turn_results for err in (r.get("validation_errors") or [])
        ],
        "retention": _retention_details(case, state["draft"]),
        "reply": str(turn_results[-1].get("reply") or "") if turn_results else "",
        "draft": state["draft"],
        "duration_ms": duration_ms,
        "cost_usd": 0.0,
        "latency_ms": 0,
        "mode": "replay",
    }


async def evaluate_case_live(
    case: dict[str, Any],
    *,
    gateway: Any,
    owner_id: str,
    judge: bool = False,
    max_cost: float | None = None,
) -> dict[str, Any]:
    """Manual live evaluation for one case (never called by default)."""

    started = time.monotonic()
    state = _initial_state(case)
    turns = [turn for turn in (case.get("turns") or []) if isinstance(turn, dict)]
    turn_results: list[dict[str, Any]] = []
    total_cost = 0.0
    skipped_reason = ""
    for index, turn in enumerate(turns):
        if max_cost is not None and total_cost >= max_cost:
            skipped_reason = f"达到 --max-cost 上限（${max_cost:.4f}），后续回合未执行"
            break
        first_turn = bool(turn.get("first_turn")) or (index == 0 and not state.get("messages"))
        result = await _apply_turn_live(
            case,
            state,
            turn,
            gateway=gateway,
            owner_id=owner_id,
            first_turn=first_turn,
        )
        total_cost += float(result.get("cost_usd") or 0.0)
        turn_results.append(result)
    gate_result = _evaluate_case_gates(case, state, turn_results)
    scores: dict[str, Any] | None = None
    if judge and turn_results and not skipped_reason:
        judge_result = await _run_judge(case, state["draft"], gateway=gateway, owner_id=owner_id)
        if judge_result:
            total_cost += float(judge_result.get("cost_usd") or 0.0)
            scores = judge_result.get("scores")
    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "id": str(case.get("id") or "case"),
        "description": str(case.get("description") or ""),
        "passed": bool(gate_result["all_passed"]),
        "gates": gate_result["gates"],
        "hard_gates_all_passed": bool(gate_result["all_passed"]),
        "scores": scores,
        "judge_used": bool(judge and scores),
        "turn_kinds": [str(r.get("turn_kind") or "") for r in turn_results],
        "changed_titles": [list(r.get("changed_titles") or []) for r in turn_results],
        "attempts": sum(int(r.get("attempts") or 0) for r in turn_results),
        "retries": sum(int(r.get("retry_count") or 0) for r in turn_results),
        "fallbacks": sum(1 for r in turn_results if r.get("fallback")),
        "validation_errors": [
            err for r in turn_results for err in (r.get("validation_errors") or [])
        ],
        "retention": _retention_details(case, state["draft"]),
        "reply": str(turn_results[-1].get("reply") or "") if turn_results else "",
        "draft": state["draft"],
        "duration_ms": duration_ms,
        "latency_ms": sum(int(r.get("latency_ms") or 0) for r in turn_results),
        "cost_usd": round(total_cost, 8),
        "skipped_reason": skipped_reason,
        "mode": "live",
    }


async def _run_judge(
    case: dict[str, Any], draft: dict[str, Any], *, gateway: Any, owner_id: str
) -> dict[str, Any] | None:  # pragma: no cover - live mode manual
    variables = {
        "case_id": str(case.get("id") or ""),
        "rubric_dimensions": "\n".join(
            f"- {dim}: {QUALITY_DIMENSION_LABELS[dim]} (1-5)" for dim in QUALITY_DIMENSIONS
        ),
        "draft": _final_text(draft),
        "reference": json.dumps(case.get("rubric") or {}, ensure_ascii=False),
    }
    result = await gateway.invoke("review.chat", variables, owner_id=owner_id, actor_id=owner_id)
    if not getattr(result, "ok", False):
        return None
    payload = review_chat._parse_ai_payload(result)
    if not isinstance(payload, dict):
        return None
    raw_scores_raw = payload.get("scores")
    raw_scores: dict[str, Any] = raw_scores_raw if isinstance(raw_scores_raw, dict) else {}
    scores: dict[str, dict[str, Any]] = {}
    for dim in QUALITY_DIMENSIONS:
        raw = raw_scores.get(dim)
        if isinstance(raw, dict):
            value = float(raw.get("score", 0))
            rationale = str(raw.get("rationale") or "")
        else:
            value = float(raw or 0)
            rationale = ""
        if value <= 0:
            return None
        scores[dim] = {"score": max(1.0, min(5.0, value)), "rationale": rationale}
    return {"scores": scores, "cost_usd": float(getattr(result, "cost_usd", 0.0) or 0.0)}


# ---------------------------------------------------------------------------
# Aggregation / baseline / report


def _aggregate_quality(case_reports: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    scored = [report for report in case_reports if isinstance(report.get("scores"), dict)]
    for dim in QUALITY_DIMENSIONS:
        values = [
            float(report["scores"][dim]["score"])
            for report in scored
            if isinstance(report.get("scores"), dict) and dim in report["scores"]
        ]
        if not values:
            summary[dim] = {"mean": None, "min": None, "count": 0}
            continue
        summary[dim] = {
            "mean": round(sum(values) / len(values), 3),
            "min": round(min(values), 3),
            "count": len(values),
        }
    return summary


def _aggregate_gates(case_reports: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    total = len(case_reports)
    for gate in HARD_GATES:
        passed = sum(
            1
            for report in case_reports
            if isinstance(report.get("gates"), dict) and report["gates"].get(gate, {}).get("passed")
        )
        result[gate] = {
            "passed": passed,
            "total": total,
            "rate": round(passed / total, 4) if total else 0.0,
        }
    return result


def build_report(
    case_reports: list[dict[str, Any]],
    *,
    mode: str,
    prompt_version: str = "review.chat@v3",
    cost_usd: float | None = None,
    duration_ms: int | None = None,
    live_executed: bool = True,
    skipped_reason: str = "",
    max_cost: float | None = None,
) -> dict[str, Any]:
    gates = _aggregate_gates(case_reports)
    quality = _aggregate_quality(case_reports)
    cases_passed = sum(1 for report in case_reports if report.get("passed"))
    total_cost = (
        round(cost_usd, 8)
        if cost_usd is not None
        else round(sum(float(report.get("cost_usd") or 0.0) for report in case_reports), 8)
    )
    total_duration = (
        duration_ms
        if duration_ms is not None
        else sum(int(report.get("duration_ms") or 0) for report in case_reports)
    )
    hard_gates_all_passed = (
        bool(case_reports)
        and all(bool(report.get("hard_gates_all_passed")) for report in case_reports)
        and all(info["rate"] == 1.0 for info in gates.values())
    )
    report: dict[str, Any] = {
        "schema": "review_eval.report.v1",
        "mode": mode,
        "prompt": prompt_version,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "live_executed": live_executed,
        "skipped_reason": skipped_reason,
        "max_cost": max_cost,
        "cases_total": len(case_reports),
        "cases_passed": cases_passed,
        "hard_gates_all_passed": hard_gates_all_passed,
        "hard_gates": gates,
        "quality": quality,
        "cost_usd": total_cost,
        "duration_ms": total_duration,
        "retries": sum(int(report.get("retries") or 0) for report in case_reports),
        "fallbacks": sum(int(report.get("fallbacks") or 0) for report in case_reports),
        "cases": case_reports,
        "baseline": None,
    }
    return report


def build_baseline(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": BASELINE_SCHEMA,
        "mode": report["mode"],
        "prompt": report["prompt"],
        "generated_at": report["generated_at"],
        "cases_total": report["cases_total"],
        "cases_passed": report["cases_passed"],
        "hard_gates_all_passed": report["hard_gates_all_passed"],
        "hard_gates": {
            gate: {
                "passed": info["passed"],
                "total": info["total"],
                "rate": info["rate"],
            }
            for gate, info in report["hard_gates"].items()
        },
        "quality": {
            dim: {"mean": info["mean"], "min": info["min"], "count": info["count"]}
            for dim, info in report["quality"].items()
        },
        "cost_usd": report.get("cost_usd", 0.0),
        "cases": {
            case["id"]: {
                "passed": case["passed"],
                "scores": {
                    dim: {"score": value["score"], "rationale": value.get("rationale", "")}
                    for dim, value in (case.get("scores") or {}).items()
                }
                if isinstance(case.get("scores"), dict)
                else None,
            }
            for case in report["cases"]
        },
    }


def compare_baseline(report: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    regressions: list[str] = []
    gate_diffs: dict[str, Any] = {}
    baseline_gates = (
        baseline.get("hard_gates") if isinstance(baseline.get("hard_gates"), dict) else {}
    )
    for gate, info in report["hard_gates"].items():
        base_info = baseline_gates.get(gate) if isinstance(baseline_gates, dict) else None
        base_rate = float(base_info.get("rate", 0.0)) if isinstance(base_info, dict) else 0.0
        rate = float(info["rate"])
        delta = round(rate - base_rate, 4)
        gate_diffs[gate] = {"baseline_rate": base_rate, "current_rate": rate, "delta": delta}
        if delta < 0:
            regressions.append(f"硬门禁 {gate} 通过率下降：{base_rate:.2%} -> {rate:.2%}")
    quality_diffs: dict[str, Any] = {}
    baseline_quality = baseline.get("quality") if isinstance(baseline.get("quality"), dict) else {}
    for dim in QUALITY_DIMENSIONS:
        current = (report["quality"].get(dim) or {}).get("mean")
        base_raw = baseline_quality.get(dim) if isinstance(baseline_quality, dict) else None
        base_mean = base_raw.get("mean") if isinstance(base_raw, dict) else None
        if current is None or base_mean is None:
            quality_diffs[dim] = {
                "baseline_mean": base_mean,
                "current_mean": current,
                "delta": None,
            }
            continue
        delta = round(float(current) - float(base_mean), 3)
        quality_diffs[dim] = {
            "baseline_mean": float(base_mean),
            "current_mean": float(current),
            "delta": delta,
        }
        if delta < -MAX_SCORE_DROP:
            regressions.append(
                f"质量维度 {dim} 下降 {-delta:.2f}（>{MAX_SCORE_DROP}）：{base_mean} -> {current}"
            )
    baseline_cases = baseline.get("cases") if isinstance(baseline.get("cases"), dict) else {}
    current_cases = {case["id"]: case for case in report["cases"]}
    for case_id, case in current_cases.items():
        base_case = baseline_cases.get(case_id) if isinstance(baseline_cases, dict) else None
        if isinstance(base_case, dict) and base_case.get("passed") and not case.get("passed"):
            regressions.append(f"用例由通过变为失败：{case_id}")
    added = sorted(set(current_cases) - set(baseline_cases or {}))
    removed = sorted(set(baseline_cases or {}) - set(current_cases))
    if baseline.get("hard_gates_all_passed") and not report.get("hard_gates_all_passed"):
        regressions.append("硬性门禁整体由全部通过变为存在失败")
    return {
        "baseline_prompt": baseline.get("prompt"),
        "baseline_generated_at": baseline.get("generated_at"),
        "passed": not regressions,
        "regressions": regressions,
        "gates": gate_diffs,
        "quality": quality_diffs,
        "added_cases": added,
        "removed_cases": removed,
    }


def render_report_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 复盘 AI 质量测评报告（issue #44）")
    lines.append("")
    lines.append(f"- 模式：`{report['mode']}`")
    lines.append(f"- Prompt：`{report['prompt']}`")
    lines.append(f"- 生成时间：{report['generated_at']}")
    lines.append(f"- 用例：{report['cases_passed']}/{report['cases_total']} 通过")
    lines.append(f"- 硬性门禁：{'全部通过' if report['hard_gates_all_passed'] else '存在失败'}")
    lines.append(f"- 成本：${report.get('cost_usd', 0.0):.4f}")
    lines.append(f"- 耗时：{report.get('duration_ms', 0)} ms")
    lines.append(f"- 重试次数：{report.get('retries', 0)}；回退次数：{report.get('fallbacks', 0)}")
    if report["mode"] == "live":
        if report.get("live_executed"):
            lines.append("- live 执行：已执行（手动）")
        else:
            reason = report.get("skipped_reason") or "未执行"
            lines.append(f"- live 执行：未执行（{reason}）；不编造 live 分数")
    lines.append("")

    lines.append("## 硬性门禁（必须 100%）")
    lines.append("")
    lines.append("| 门禁 | 通过/总数 | 通过率 |")
    lines.append("| --- | --- | --- |")
    for gate in HARD_GATES:
        info = report["hard_gates"][gate]
        lines.append(
            f"| {HARD_GATE_LABELS[gate]} (`{gate}`) | {info['passed']}/{info['total']} | "
            f"{info['rate'] * 100:.1f}% |"
        )
    lines.append("")

    lines.append("## 质量评分（1–5）")
    lines.append("")
    lines.append("| 维度 | 均值 | 最低 | 样本数 |")
    lines.append("| --- | --- | --- | --- |")
    for dim in QUALITY_DIMENSIONS:
        info = report["quality"][dim]
        mean = "—" if info["mean"] is None else f"{info['mean']:.2f}"
        minimum = "—" if info["min"] is None else f"{info['min']:.2f}"
        lines.append(
            f"| {QUALITY_DIMENSION_LABELS[dim]} (`{dim}`) | {mean} | {minimum} | "
            f"{info.get('count', 0)} |"
        )
    lines.append("")

    baseline = report.get("baseline")
    if isinstance(baseline, dict):
        lines.append("## 与基线差异")
        lines.append("")
        lines.append(
            f"- 基线 prompt：`{baseline.get('baseline_prompt')}`"
            f"（{baseline.get('baseline_generated_at')}）"
        )
        lines.append(f"- 基线对比：{'通过' if baseline.get('passed') else '存在回退'}")
        for gate, diff in (baseline.get("gates") or {}).items():
            lines.append(
                f"  - 门禁 `{gate}`：{diff['baseline_rate'] * 100:.1f}% -> "
                f"{diff['current_rate'] * 100:.1f}% ({diff['delta']:+.4f})"
            )
        for dim, diff in (baseline.get("quality") or {}).items():
            if diff.get("delta") is None:
                lines.append(f"  - 质量 `{dim}`：无基线可比较")
            else:
                lines.append(
                    f"  - 质量 `{dim}`：{diff['baseline_mean']:.2f} -> "
                    f"{diff['current_mean']:.2f} ({diff['delta']:+.2f})"
                )
        if baseline.get("added_cases"):
            lines.append(f"- 新增用例：{', '.join(baseline['added_cases'])}")
        if baseline.get("removed_cases"):
            lines.append(f"- 移除用例：{', '.join(baseline['removed_cases'])}")
        for regression in baseline.get("regressions") or []:
            lines.append(f"- **回退**：{regression}")
        lines.append("")
    else:
        lines.append("## 与基线差异")
        lines.append("")
        lines.append("- 本次未提供基线进行对比")
        lines.append("")

    lines.append("## 逐用例明细")
    lines.append("")
    for case in report["cases"]:
        status = "PASS" if case.get("passed") else "FAIL"
        lines.append(f"### {case['id']} — {status}")
        lines.append("")
        if case.get("description"):
            lines.append(f"{case['description']}")
            lines.append("")
        lines.append(
            f"- 回合类型：{', '.join(case.get('turn_kinds') or []) or '—'}；"
            f"变更段落：{case.get('changed_titles')}"
        )
        lines.append(
            f"- 尝试次数：{case.get('attempts', 0)}；重试：{case.get('retries', 0)}；"
            f"回退：{case.get('fallbacks', 0)}；成本：${case.get('cost_usd', 0.0):.4f}；"
            f"耗时：{case.get('duration_ms', 0)} ms"
        )
        failed_gates = [
            gate for gate, info in (case.get("gates") or {}).items() if not info.get("passed")
        ]
        lines.append(f"- 硬门禁失败：{', '.join(failed_gates) if failed_gates else '无'}")
        for gate, info in (case.get("gates") or {}).items():
            if not info.get("passed"):
                for violation in info.get("violations") or []:
                    lines.append(f"  - `{gate}`：{violation}")
        if case.get("scores"):
            lines.append("- 质量评分：")
            lines.append("")
            lines.append("  | 维度 | 分数 | 依据 |")
            lines.append("  | --- | --- | --- |")
            for dim in QUALITY_DIMENSIONS:
                info = case["scores"].get(dim) or {}
                lines.append(
                    f"  | {QUALITY_DIMENSION_LABELS[dim]} | {info.get('score', '—')} | "
                    f"{info.get('rationale', '')} |"
                )
            lines.append("")
        else:
            lines.append("- 质量评分：未评分（live 需 --judge）")
        retention = case.get("retention") or {}
        if retention.get("required"):
            lines.append(
                f"- 事实保留：{len(retention.get('found') or [])}/"
                f"{len(retention.get('required') or [])}；缺失：{retention.get('missing') or '无'}"
            )
        if case.get("validation_errors"):
            lines.append(f"- 校验/重试记录：{'; '.join(case['validation_errors'])}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def run_eval(
    *,
    mode: str = "replay",
    cases_dir: Path | str | None = None,
    baseline: dict[str, Any] | None = None,
    max_cost: float | None = None,
    gateway: Any = None,
    owner_id: str = "eval",
    judge: bool = False,
    prompt_version: str = "review.chat@v3",
) -> dict[str, Any]:
    """Run replay (offline) or live evaluation and return a report dict."""

    cases = load_cases(cases_dir)
    if mode == "replay":
        case_reports = [evaluate_case_replay(case) for case in cases]
        report = build_report(
            case_reports,
            mode="replay",
            prompt_version=prompt_version,
            cost_usd=0.0,
            live_executed=True,
        )
    else:
        raise ValueError(f"未知测评模式: {mode}（live 请使用 run_eval_live）")
    if baseline is not None:
        report["baseline"] = compare_baseline(report, baseline)
    return report


async def run_eval_live(
    *,
    cases_dir: Path | str | None = None,
    baseline: dict[str, Any] | None = None,
    max_cost: float | None = None,
    gateway: Any = None,
    owner_id: str = "eval",
    judge: bool = False,
    prompt_version: str = "review.chat@v3",
) -> dict[str, Any]:
    """Manual live evaluation (never called by tests/CI by default)."""

    cases = load_cases(cases_dir)
    if gateway is None:
        report = build_report(
            [],
            mode="live",
            prompt_version=prompt_version,
            live_executed=False,
            skipped_reason="未配置可用的 AI Gateway（仅手动执行 live 测评）",
            max_cost=max_cost,
        )
        report["judge"] = bool(judge)
        if baseline is not None:
            report["baseline"] = compare_baseline(report, baseline)
        return report
    case_reports: list[dict[str, Any]] = []
    total_cost = 0.0
    skipped_reason = ""
    for case in cases:
        if max_cost is not None and total_cost >= max_cost:
            skipped_reason = f"达到 --max-cost 上限（${max_cost:.4f}），后续用例未执行"
            break
        remaining = None if max_cost is None else max(0.0, max_cost - total_cost)
        case_report = await evaluate_case_live(
            case,
            gateway=gateway,
            owner_id=owner_id,
            judge=judge,
            max_cost=remaining,
        )
        total_cost += float(case_report.get("cost_usd") or 0.0)
        case_reports.append(case_report)
    report = build_report(
        case_reports,
        mode="live",
        prompt_version=prompt_version,
        cost_usd=total_cost,
        live_executed=bool(case_reports),
        skipped_reason=skipped_reason,
        max_cost=max_cost,
    )
    report["judge"] = bool(judge)
    if baseline is not None:
        report["baseline"] = compare_baseline(report, baseline)
    return report


def load_baseline(path: Path | str | None = None) -> dict[str, Any] | None:
    target = Path(path) if path else DEFAULT_BASELINE_PATH
    if not target.is_file():
        return None
    data = json.loads(target.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def write_baseline(report: dict[str, Any], path: Path | str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(build_baseline(report), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def write_report(report: dict[str, Any], output: Path | str) -> Path:
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_report_markdown(report), encoding="utf-8")
    return target


def report_exit_code(report: dict[str, Any]) -> int:
    if report.get("mode") == "live" and not report.get("live_executed"):
        return 0
    if not report.get("hard_gates_all_passed"):
        return 1
    baseline = report.get("baseline")
    if isinstance(baseline, dict) and not baseline.get("passed"):
        return 1
    max_cost = report.get("max_cost")
    if (
        max_cost is not None
        and report["mode"] == "live"
        and float(report.get("cost_usd") or 0.0) > float(max_cost) + 1e-9
    ):
        return 1
    return 0


# ---------------------------------------------------------------------------
# Export real period for local evaluation (never committed)


async def export_week(
    db: Any,
    *,
    week: str,
    owner_id: str,
    actor: Any = None,
    config: Any = None,
) -> dict[str, Any]:
    """Assemble a local case JSON for a real period (stored under var/ only)."""

    from task_center.services import periods, review_materials, review_process, reviews

    period_row = await periods.get_period_by_key(db, "week", week, actor=actor, owner_id=owner_id)
    if period_row is None:
        raise ValueError(f"周期不存在: {week}")
    period = periods.period_dict(period_row)
    process = await review_process.get_process_for_period(
        db, str(period["id"]), actor=actor, owner_id=owner_id
    )
    state = review_chat.chat_state(process) or {}
    supplements = [item for item in (state.get("supplements") or []) if isinstance(item, dict)]
    materials = await review_materials.collect_materials(
        db,
        owner_id=owner_id,
        period=period,
        config=config,
        extras=supplements,
        actor=actor,
        overrides={
            str(key): str(value) for key, value in (state.get("material_links") or {}).items()
        },
    )
    digest = review_materials.build_material_digest(materials, period=period)
    summary = await reviews.get_review_for_period(
        db, str(period["id"]), actor=actor, owner_id=owner_id
    )
    messages = list(state.get("messages") or [])
    user_messages = [
        str(msg.get("content") or "")
        for msg in messages
        if isinstance(msg, dict) and msg.get("role") == "user"
    ]
    draft = copy.deepcopy(state.get("draft")) or {}
    return {
        "id": f"export-{week}",
        "description": f"本地导出：{week}（不提交仓库）",
        "period": {
            "kind": period.get("kind"),
            "key": period.get("key"),
            "start_date": period.get("start_date"),
            "end_date": period.get("end_date"),
        },
        "philosophy": list(state.get("philosophy") or []) or default_philosophy(),
        "digest": digest,
        "initial_state": {
            "philosophy": list(state.get("philosophy") or []) or default_philosophy(),
            "draft": draft,
            "messages": messages,
        },
        "turns": [{"message": text, "mock_responses": []} for text in user_messages[-3:]]
        or [{"message": "", "mock_responses": []}],
        "expected": {},
        "rubric": {},
        "exported": {
            "week": week,
            "summary_markdown_included": bool(summary),
            "message_count": len(messages),
        },
    }


__all__ = [
    "BASELINE_SCHEMA",
    "DEFAULT_BASELINE_PATH",
    "DEFAULT_CASES_DIR",
    "HARD_GATES",
    "HARD_GATE_LABELS",
    "MAX_SCORE_DROP",
    "QUALITY_DIMENSIONS",
    "QUALITY_DIMENSION_LABELS",
    "build_baseline",
    "build_report",
    "compare_baseline",
    "evaluate_case_live",
    "evaluate_case_replay",
    "export_week",
    "load_baseline",
    "load_cases",
    "render_report_markdown",
    "report_exit_code",
    "run_eval",
    "run_eval_live",
    "write_baseline",
    "write_report",
]
