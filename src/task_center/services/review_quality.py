"""Pure quality checks for AI-generated review content (issue #44).

These helpers are shared by production draft updates and the offline review
evaluation suite.  They never perform I/O and never call an AI provider.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

SOURCE_PREFIXES = (
    "card",
    "cap",
    "file",
    "run",
    "link",
    "child",
    "supp",
    "ctx",
    "health",
    "metrics",
)

SOURCE_ID_RE = re.compile(r"\b(?:" + "|".join(SOURCE_PREFIXES) + r")_[A-Za-z0-9_\-]+\b")
URL_RE = re.compile(r"https?://\S+|www\.\S+")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|www\.)[^)]*\)")

# Meta talk that leaks conversation/source identity into the first-person prose.
META_PHRASE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("用户明确说法", re.compile(r"用户明确说法")),
    ("用户明确说过", re.compile(r"用户明确(?:说过|指出|表示|提到|说)")),
    ("你补充的", re.compile(r"你补充的")),
    ("你给出的", re.compile(r"你给出的")),
    ("你确认的", re.compile(r"你确认的")),
    ("你提到的", re.compile(r"你提到的")),
    ("原话", re.compile(r"原话")),
    ("用户说", re.compile(r"用户(?:说|表示|指出|补充|给出|确认|提到|明确)")),
)

# Imperative edit/delete instructions that must never leak into prose.
EDIT_PHRASE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("只改", re.compile(r"(?:只改|只修改|只动)")),
    ("其他不变", re.compile(r"(?:其他(?:地方|段落|内容)?(?:保持)?不变|其余(?:保持)?不变)")),
    ("用我的视角", re.compile(r"(?:用我的视角|以我的视角|我的口吻)")),
    (
        "重写指令",
        re.compile(
            r"(?:帮我|请|麻烦|你)(?:重写|改写|润色|精简)"
            r"|(?:重写|改写)(?:一下|这段|这句|两段|目标|反思|进展|下周期)"
        ),
    ),
    (
        "更简洁",
        re.compile(
            r"(?:^|[，。；：！？\s])(?:请|帮我|麻烦|你|再|要)?(?:写|改|表达)?得?"
            r"(?:更简洁|更清晰|更自然|更简短|更精炼)"
        ),
    ),
    (
        "删除指令",
        re.compile(r"(?:删除|删掉|去掉|移除).{0,12}(?:片段|这段|这句|那行|那段|块|用户明确说法)"),
    ),
    ("你重写", re.compile(r"你重写一下|你重写|帮我重写")),
)

GREETING_MARKERS = (
    "你好",
    "您好",
    "谢谢",
    "好的",
    "收到",
    "嗯",
    "可以",
    "继续",
    "开始复盘",
)


@dataclass
class QualityIssue:
    code: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


@dataclass
class QualityReport:
    passed: bool = True
    issues: list[QualityIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def add(self, code: str, message: str, detail: str = "") -> None:
        self.issues.append(QualityIssue(code=code, message=message, detail=detail))
        self.passed = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "issues": [issue.to_dict() for issue in self.issues],
            "warnings": list(self.warnings),
            "metrics": dict(self.metrics),
        }


def detect_meta_phrases(text: str) -> list[str]:
    """Return meta-talk phrases found in ``text`` (empty list when clean)."""

    found: list[str] = []
    for label, pattern in META_PHRASE_PATTERNS:
        if pattern.search(str(text or "")) and label not in found:
            found.append(label)
    return found


def detect_edit_instruction_leaks(
    text: str, edit_messages: list[str] | tuple[str, ...]
) -> list[str]:
    """Detect leaked edit instructions (patterns or verbatim user messages)."""

    cleaned = str(text or "")
    found: list[str] = []
    for label, pattern in EDIT_PHRASE_PATTERNS:
        if pattern.search(cleaned) and label not in found:
            found.append(label)
    for raw in edit_messages:
        message = str(raw or "").strip()
        if len(message) < 4:
            continue
        if message in cleaned and message not in found:
            found.append(message[:60])
        else:
            # Also catch long distinctive chunks without surrounding punctuation.
            compact = " ".join(message.split())
            if len(compact) >= 10 and compact in " ".join(cleaned.split()):
                found.append(compact[:60])
    return found


def detect_source_leaks(text: str) -> list[str]:
    """Return raw source IDs or URLs found in human-readable prose."""

    cleaned = str(text or "")
    leaks: list[str] = []
    for match in SOURCE_ID_RE.finditer(cleaned):
        token = match.group(0)
        if token not in leaks:
            leaks.append(token)
    for match in URL_RE.finditer(cleaned):
        token = match.group(0).strip()
        if token and token not in leaks:
            leaks.append(token)
    return leaks


def validate_sources(
    sources: Any, *, allowed_ids: set[str] | list[str] | tuple[str, ...] | None = None
) -> list[str]:
    """Validate structured ``sources`` entries; return human-readable problems."""

    if sources is None:
        return []
    if not isinstance(sources, list):
        return ["sources 必须是数组"]
    problems: list[str] = []
    allowed = set(allowed_ids) if allowed_ids is not None else None
    for raw in sources:
        if not isinstance(raw, str):
            problems.append(f"sources 含非字符串项: {raw!r}")
            continue
        value = raw.strip()
        if not value:
            problems.append("sources 含空字符串")
            continue
        if URL_RE.search(value):
            problems.append(f"sources 不得包含 URL: {value}")
            continue
        if not SOURCE_ID_RE.fullmatch(value):
            problems.append(f"sources 含非法来源 ID: {value}")
            continue
        if allowed is not None and value not in allowed:
            problems.append(f"sources 含未知来源 ID: {value}")
    return problems


def _normalize_line(line: str) -> str:
    return " ".join(line.strip().lower().split())


def _bullet_text(line: str) -> str:
    text = line.strip()
    if text[:2] in ("- ", "* ") or text.startswith("• "):
        text = text[2:].strip()
    return text


def detect_duplicate_lines(text: str) -> list[str]:
    """Return duplicated non-empty lines (normalized comparison)."""

    seen: set[str] = set()
    duplicates: list[str] = []
    for raw in str(text or "").splitlines():
        line = _normalize_line(raw)
        if not line:
            continue
        if line in seen and line not in duplicates:
            duplicates.append(line)
        seen.add(line)
    return duplicates


def detect_duplicate_bullets(text: str) -> list[str]:
    """Return duplicated bullet lines (normalized comparison)."""

    seen: set[str] = set()
    duplicates: list[str] = []
    for raw in str(text or "").splitlines():
        stripped = raw.strip()
        if not (stripped.startswith(("- ", "* ", "• "))):
            continue
        key = _normalize_line(stripped)
        if key in seen and key not in duplicates:
            duplicates.append(key)
        seen.add(key)
    return duplicates


def bullet_items(text: str) -> list[str]:
    """Return bullet item texts (without bullet prefix)."""

    return [
        _bullet_text(raw)
        for raw in str(text or "").splitlines()
        if raw.strip().startswith(("- ", "* ", "• "))
    ]


def has_first_person(text: str) -> bool:
    return "我" in str(text or "")


def check_first_person(text: str, *, require: bool = False) -> dict[str, Any]:
    """Check first-person perspective / meta violations for one text block."""

    cleaned = str(text or "")
    violations = detect_meta_phrases(cleaned)
    warnings: list[str] = []
    present = has_first_person(cleaned)
    if require and cleaned.strip() and not present:
        warnings.append("正文未出现第一人称「我」")
    return {
        "ok": not violations,
        "has_first_person": present,
        "violations": violations,
        "warnings": warnings,
    }


def check_next_focus_granularity(
    content: str,
    *,
    next_steps: list[str] | tuple[str, ...] | None = None,
    strengthen: list[str] | tuple[str, ...] | None = None,
    strict_cross_field: bool = False,
) -> list[str]:
    """Return violations for the 「下周期重点」 granularity/de-duplication rules."""

    cleaned = str(content or "")
    violations: list[str] = []
    items = bullet_items(cleaned)
    if len(items) > 3:
        violations.append(f"下周期重点 bullet 超过 3 条（{len(items)} 条）")
    duplicates = detect_duplicate_bullets(cleaned)
    if duplicates:
        violations.append("下周期重点存在重复 bullet")
    trimmed_items = [_normalize_line(item) for item in items if item.strip()]
    if (
        len(trimmed_items) != len(set(trimmed_items))
        and "下周期重点存在重复 bullet" not in violations
    ):
        violations.append("下周期重点存在重复 bullet")
    checklist_markers = ("- [ ]", "- [x]", "- [X]", "逐台", "逐项核对", "逐条核对")
    if any(marker in cleaned for marker in checklist_markers):
        violations.append("下周期重点包含执行清单式内容")
    strengthen_items = [
        _normalize_line(str(item)) for item in (strengthen or []) if str(item).strip()
    ]
    if strengthen_items and any(
        len(item) >= 4 and item in _normalize_line(cleaned) for item in strengthen_items
    ):
        violations.append("下周期重点与 strengthen 重复")
    if strict_cross_field:
        forbidden_items = {
            _normalize_line(str(item))
            for item in (list(next_steps or []) + list(strengthen or []))
            if str(item).strip()
        }
        for item in trimmed_items:
            if item and item in forbidden_items:
                violations.append(f"下周期重点与 next_steps/strengthen 重复：{item[:40]}")
                break
    return violations


def check_gap_constraints(
    gaps: list[dict[str, Any]] | None,
    *,
    max_gaps: int = 5,
    max_question_chars: int = 40,
) -> list[str]:
    """Validate the structural gap rules (count/length/kind/noise)."""

    from task_center.services import review_gaps

    violations: list[str] = []
    rows = [gap for gap in (gaps or []) if isinstance(gap, dict)]
    if len(rows) > max_gaps:
        violations.append(f"缺口数量超过上限（{len(rows)} > {max_gaps}）")
    for gap in rows:
        kind = str(gap.get("kind") or "")
        question = str(gap.get("question") or "").strip()
        if kind not in review_gaps.GAP_KINDS:
            violations.append(f"缺口 kind 非法: {kind!r}")
        if not question:
            violations.append("缺口 question 为空")
        elif len(question) > max_question_chars:
            violations.append(f"缺口问题过长（{len(question)} > {max_question_chars}）")
        if question and review_gaps.is_noisy_gap(question, kind=kind):
            violations.append(f"缺口问题属于噪声：{question[:40]}")
    return violations


def check_text_quality(
    text: str,
    *,
    edit_messages: list[str] | tuple[str, ...] = (),
    require_first_person: bool = False,
) -> list[QualityIssue]:
    """Run text-level quality checks returning structured issues."""

    issues: list[QualityIssue] = []
    cleaned = str(text or "")
    if not cleaned.strip():
        return issues
    for phrase in detect_meta_phrases(cleaned):
        issues.append(
            QualityIssue(
                code="meta_phrase",
                message=f"正文出现元话语：{phrase}",
                detail=phrase,
            )
        )
    for leak in detect_edit_instruction_leaks(cleaned, edit_messages):
        issues.append(
            QualityIssue(
                code="edit_instruction_leak",
                message="正文泄露编辑指令原文",
                detail=leak,
            )
        )
    for leak in detect_source_leaks(cleaned):
        issues.append(
            QualityIssue(
                code="source_leak",
                message="正文出现来源 ID/URL",
                detail=leak,
            )
        )
    for duplicate in detect_duplicate_lines(cleaned):
        issues.append(
            QualityIssue(
                code="duplicate_line",
                message="正文出现重复行",
                detail=duplicate[:80],
            )
        )
    for duplicate in detect_duplicate_bullets(cleaned):
        issues.append(
            QualityIssue(
                code="duplicate_bullet",
                message="正文出现重复 bullet",
                detail=duplicate[:80],
            )
        )
    first = check_first_person(cleaned, require=require_first_person)
    for violation in first["violations"]:
        if violation in detect_meta_phrases(cleaned):
            continue  # already reported as meta_phrase
        issues.append(
            QualityIssue(
                code="first_person_violation",
                message="第一人称视角违规",
                detail=violation,
            )
        )
    return issues


def validate_reply_quality(
    reply: str,
    *,
    edit_messages: list[str] | tuple[str, ...] = (),
) -> QualityReport:
    report = QualityReport()
    for issue in check_text_quality(reply, edit_messages=edit_messages):
        if issue.code == "duplicate_line" and len(str(reply or "").splitlines()) <= 2:
            continue
        report.issues.append(issue)
        report.passed = False
    return report


def validate_section_quality(
    title: str,
    content: str,
    *,
    edit_messages: list[str] | tuple[str, ...] = (),
    require_first_person: bool = False,
    next_steps: list[str] | tuple[str, ...] | None = None,
    strengthen: list[str] | tuple[str, ...] | None = None,
    strict_cross_field: bool = False,
) -> list[QualityIssue]:
    issues = check_text_quality(
        content,
        edit_messages=edit_messages,
        require_first_person=require_first_person,
    )
    if "下周期" in str(title or "") or "下一步" in str(title or ""):
        for violation in check_next_focus_granularity(
            content,
            next_steps=next_steps,
            strengthen=strengthen,
            strict_cross_field=strict_cross_field,
        ):
            issues.append(
                QualityIssue(code="next_focus_granularity", message=violation, detail=violation)
            )
    return issues


def validate_draft_quality(
    draft: dict[str, Any],
    *,
    edit_messages: list[str] | tuple[str, ...] = (),
    reply: str = "",
    require_first_person: bool = False,
    strict_cross_field: bool = False,
    max_gaps: int = 5,
) -> QualityReport:
    """Aggregate quality checks for a whole draft state."""

    report = QualityReport()
    next_steps = [str(item) for item in (draft.get("next_steps") or []) if str(item).strip()]
    strengthen = [str(item) for item in (draft.get("strengthen") or []) if str(item).strip()]
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "")
        content = str(section.get("content") or "")
        for issue in validate_section_quality(
            title,
            content,
            edit_messages=edit_messages,
            require_first_person=require_first_person,
            next_steps=next_steps,
            strengthen=strengthen,
            strict_cross_field=strict_cross_field,
        ):
            report.issues.append(issue)
            report.passed = False
        source_problems = validate_sources(section.get("sources"))
        for problem in source_problems:
            report.add("invalid_sources", problem, detail=title)
    if reply:
        reply_report = validate_reply_quality(reply, edit_messages=edit_messages)
        for issue in reply_report.issues:
            report.issues.append(issue)
            report.passed = False
    gap_violations = check_gap_constraints(
        [gap for gap in (draft.get("gaps") or []) if isinstance(gap, dict)],
        max_gaps=max_gaps,
    )
    for violation in gap_violations:
        report.add("gap_constraint", violation)
    report.metrics["sections"] = len(draft.get("sections") or [])
    report.metrics["has_first_person"] = any(
        has_first_person(str(section.get("content") or ""))
        for section in (draft.get("sections") or [])
        if isinstance(section, dict)
    )
    return report


def is_edit_or_meta_statement(text: str) -> bool:
    """True when a stored ``statement`` is really an edit instruction/meta talk."""

    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    if detect_meta_phrases(cleaned):
        return True
    if detect_edit_instruction_leaks(cleaned, ()):
        return True
    lowered = cleaned.lower()
    if lowered.startswith(
        ("用户说", "用户表示", "用户要求", "用户明确", "用户让", "请帮我", "帮我")
    ):
        return True
    return bool("你重写" in cleaned or "其他不变" in cleaned or "用我的视角" in cleaned)


def clean_statement_list(statements: list[Any] | None) -> tuple[list[str], list[str]]:
    """Return ``(kept, removed)`` for stored statements."""

    kept: list[str] = []
    removed: list[str] = []
    seen: set[str] = set()
    for raw in statements or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if is_edit_or_meta_statement(text):
            removed.append(text)
            continue
        if text in seen:
            removed.append(text)
            continue
        seen.add(text)
        kept.append(text)
    return kept, removed


USER_QUOTE_LINE_RE = re.compile(r"^\s*[-*]?\s*用户明确说法\s*[：:].*$")


def strip_meta_lines(text: str) -> tuple[str, list[str]]:
    """Remove auto-concatenated ``- 用户明确说法：...`` lines from a section."""

    kept_lines: list[str] = []
    removed: list[str] = []
    for raw in str(text or "").splitlines():
        if USER_QUOTE_LINE_RE.match(raw):
            removed.append(raw.strip())
            continue
        kept_lines.append(raw.rstrip())
    if not removed:
        return str(text or ""), []
    while kept_lines and not kept_lines[0].strip():
        kept_lines.pop(0)
    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()
    cleaned = "\n".join(kept_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, removed


__all__ = [
    "EDIT_PHRASE_PATTERNS",
    "META_PHRASE_PATTERNS",
    "SOURCE_ID_RE",
    "QualityIssue",
    "QualityReport",
    "bullet_items",
    "check_first_person",
    "check_gap_constraints",
    "check_next_focus_granularity",
    "check_text_quality",
    "clean_statement_list",
    "detect_duplicate_bullets",
    "detect_duplicate_lines",
    "detect_edit_instruction_leaks",
    "detect_meta_phrases",
    "detect_source_leaks",
    "has_first_person",
    "is_edit_or_meta_statement",
    "strip_meta_lines",
    "validate_draft_quality",
    "validate_reply_quality",
    "validate_section_quality",
    "validate_sources",
]
