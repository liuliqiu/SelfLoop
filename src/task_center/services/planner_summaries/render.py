"""Pure content rendering and prompt helpers for parent/append summaries."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from task_center.ai import AiError
from task_center.review_sections import strip_review_sections
from task_center.services.planner import TOP_TAGS, demote_headings
from task_center.services.planner_summaries._common import _H2_TAG_RE
from task_center.weekutil import format_period


def clean_ai_body(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    lines = [line for line in text.splitlines() if not re.match(r"^#\s+", line)]
    text = "\n".join(lines).strip()
    if not text:
        raise AiError("AI 输出为空")
    if not _H2_TAG_RE.search(text):
        raise AiError("AI 输出缺少 ## 工作 或 ## 生活 标题")
    return text


def _compose(title: str, start: date, end: date, body: str) -> str:
    return f"# {title}\n\n> {format_period(start, end)}\n\n{body.strip()}\n"


def _truncate_input(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n\n[内容已截断]", True


def _extract_section(content: str, label: str) -> str:
    lines = content.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        if line.startswith("## "):
            heading = line[3:].strip()
            if collecting:
                break
            if heading == label:
                collecting = True
            continue
        if collecting:
            collected.append(line)
    return "\n".join(collected).strip()


def build_parent_content(title: str, start: date, end: date, children: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", "", f"> {format_period(start, end)}", ""]
    used: set[str] = set()
    for _top, label in TOP_TAGS.items():
        sections = []
        for child in children:
            body = _extract_section(strip_review_sections(str(child["content"])), label)
            if body:
                sections.append((child, body))
                used.add(str(child["id"]))
        if not sections:
            continue
        lines.append(f"## {label}")
        lines.append("")
        for child, body in sections:
            lines.append(f"### {child['title']}")
            lines.append("")
            lines.append(f"> {child['period_start']} ~ {child['period_end']}")
            lines.append("")
            lines.append(demote_headings(body, 2))
            lines.append("")
    unknown = [child for child in children if str(child["id"]) not in used]
    if unknown:
        if "## 工作" not in lines:
            lines.extend(["## 工作", ""])
        for child in unknown:
            lines.append(f"### {child['title']}")
            lines.append("")
            lines.append(f"> {child['period_start']} ~ {child['period_end']}")
            lines.append("")
            lines.append(demote_headings(strip_review_sections(str(child["content"])), 2))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parent_prompt(title: str, start: date, end: date, children: list[dict[str, Any]]) -> str:
    parts = [f"父总结标题：{title}", f"周期：{format_period(start, end)}", ""]
    for child in children:
        parts.append(f"## 子总结：{child['title']}")
        parts.append(f"周期：{child['period_start']} ~ {child['period_end']}")
        parts.append("")
        parts.append(strip_review_sections(str(child["content"])))
        parts.append("")
    parts.append("请按 tag 形成 ## 工作 / ## 生活 和必要的 ### 子标签，汇总以上子总结。")
    return "\n".join(parts)
