"""Render the weekly summary report."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .models import MONTHLY_SOURCE_KEYS, SOURCE_KEYS, SOURCE_LABELS
from .report_links import display_summary, item_link
from .report_types import (
    CategoryFeedback,
    CategoryTrace,
    ItemTrace,
    ReportTrace,
    RunTrace,
    SectionTrace,
)
from .rewrite import SectionRewriter
from .sources import source_fetch_type
from .sources.base import escape_md, md_link, truncate

_CN_NUMBERS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]


def render_summary_markdown(
    trace: ReportTrace,
    link_urls: Mapping[str, str] | None = None,
    *,
    rewriter: SectionRewriter | None = None,
) -> str:
    lines = _report_header(trace, f"雷达周报 · {trace.week}")
    lines.extend(["## 本期要点", ""])
    highlights = _highlights(trace, link_urls)
    if highlights:
        lines.extend(highlights)
    else:
        lines.append("_本周暂无新增内容。_")
    lines.extend(["", "## 分类概览", ""])
    lines.extend(_overview_table(trace))
    if trace.category_md_paths:
        lines.extend(_category_index(trace))
    else:
        lines.extend(_all_sections(trace, link_urls, rewriter))
    lines.extend(_feedback_section(trace))
    lines.extend(_source_status_section(trace))
    lines.extend(_limitations_section(trace))
    if trace.process_md_path is not None:
        lines.extend(
            [
                "---",
                "",
                f"生成过程：`{trace.process_md_path.name}`",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def render_category_markdown(
    trace: ReportTrace,
    category: CategoryTrace,
    link_urls: Mapping[str, str] | None = None,
    *,
    rewriter: SectionRewriter | None = None,
) -> str:
    from .report_paths import report_stem, short_category_label

    label = short_category_label(category.label)
    lines = _report_header(trace, f"{label} · {trace.week}")
    if category.description:
        lines.extend([f"> {escape_md(category.description)}", ""])
    lines.extend(
        [
            "## 分类统计",
            "",
            f"- 展示：{category.selected_count} 条；新增 {category.new_count}；"
            f"进展 {category.progress_count}；重复抑制 {category.suppressed_count}；"
            f"分节 {category.section_count}",
        ]
    )
    feedback = _feedback_for(trace, category.key)
    if feedback is not None and feedback.selected:
        lines.append(
            f"- 上期展示 {feedback.selected} 条，点击 {feedback.clicks} 次，"
            f"点击/条 {feedback.ctr:.2f}，本期配额系数 {feedback.boost:.2f}"
        )
    lines.extend(["", f"> 总览：`{report_stem(trace.week)}.md`", ""])

    sections = [section for section in trace.sections if section.parent_key == category.key]
    for index, section in enumerate(sections):
        lines.extend(_section_lines(trace, section, index, link_urls, rewriter))
    if not sections:
        lines.extend(["_本周暂无符合条件的条目。_", ""])
    lines.extend(
        [
            "---",
            "",
            f"返回总览：`{report_stem(trace.week)}.md`",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _report_header(trace: ReportTrace, title: str) -> list[str]:
    tz = trace.settings.tz
    source_count = len({run.source for run in trace.runs})
    return [
        f"# {title}",
        "",
        f"> 周报周期：{_local(trace.start, tz)} — {_local(trace.end, tz)}（{trace.timezone}）",
        f"> 数据周期：{_period_header(trace)}",
        f"> 生成：{_local(trace.generated_at, tz)}",
        f"> 数据源：{source_count} 个来源 / {len(trace.runs)} 次运行；"
        f"raw 响应 {trace.flow.get('raw_responses', 0)}，"
        f"新增 {trace.flow.get('new_items', 0)}，"
        f"进展 {trace.flow.get('progress_items', 0)}，"
        f"展示 {trace.flow.get('selected_items', 0)}",
        "",
    ]


def _overview_table(trace: ReportTrace) -> list[str]:
    lines = [
        "| 分类 | 新增 | 进展 | 重复抑制 | 展示 | 分节 | 上期点击/条 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for category in trace.categories:
        feedback = _feedback_for(trace, category.key)
        ctr = f"{feedback.ctr:.2f}" if feedback is not None and feedback.selected else "-"
        lines.append(
            f"| {escape_md(category.label)} | {category.new_count} | "
            f"{category.progress_count} | {category.suppressed_count} | "
            f"{category.selected_count} | {category.section_count} | {ctr} |"
        )
    lines.append("")
    return lines


def _category_index(trace: ReportTrace) -> list[str]:
    from .report_paths import category_filename, report_stem

    directory = (
        trace.category_dir.name if trace.category_dir is not None else report_stem(trace.week)
    )
    lines = ["## 分类分册", "", f"目录：`{directory}/`", ""]
    lines.extend(["| 分类 | 文件 | 展示 | 分节 |", "| --- | --- | ---: | ---: |"])
    for category in trace.categories:
        path = trace.category_md_paths.get(category.key)
        name = path.name if path is not None else category_filename(category.label, category.key)
        lines.append(
            f"| {escape_md(category.label)} | `{name}` | "
            f"{category.selected_count} | {category.section_count} |"
        )
    lines.append("")
    return lines


def _all_sections(
    trace: ReportTrace,
    link_urls: Mapping[str, str] | None,
    rewriter: SectionRewriter | None,
) -> list[str]:
    lines: list[str] = []
    for index, section in enumerate(trace.sections):
        lines.extend(_section_lines(trace, section, index, link_urls, rewriter))
    return lines


def _section_lines(
    trace: ReportTrace,
    section: SectionTrace,
    index: int,
    link_urls: Mapping[str, str] | None,
    rewriter: SectionRewriter | None,
) -> list[str]:
    lines = [f"## {_number(index)}、{escape_md(section.label)}", ""]
    rewritten = (
        rewriter.rewrite(section, section.items, trace.settings.tz)
        if rewriter is not None
        else None
    )
    if rewritten:
        lines.append(rewritten.rstrip())
        lines.append("")
        return lines
    items = section.items
    if not items:
        suppressed = _category_suppressed(trace, section.parent_key)
        if suppressed:
            lines.append(f"_本周无新增内容；已抑制 {suppressed} 条历史重复。_")
        else:
            lines.append("_本周暂无符合条件的条目。_")
        lines.append("")
        return lines
    for item_index, item in enumerate(items, start=1):
        link = item_link(item, link_urls)
        lines.append(f"{item_index}. {md_link(item.title, link)}")
        meta = [
            f"来源：{' / '.join(_source_label(source) for source in item.sources)}",
            item.score_display,
            f"本周出现 {item.seen_count} 次",
        ]
        if item.period_label:
            meta.append(f"数据周期：{item.period_label}")
        lines.append(f"   - {' · '.join(part for part in meta if part)}")
        novelty = _novelty_text(item)
        if novelty:
            lines.append(f"   - {novelty}")
        published = (
            f"发表：{_local(item.published_at, trace.settings.tz)} · " if item.published_at else ""
        )
        author = f"作者：{escape_md(item.author)}" if item.author else ""
        if published or author:
            lines.append(f"   - {published}{author}".rstrip(" ·"))
        summary = display_summary(item)
        if summary:
            label = "AI 摘要" if item.ai_summary else "摘要"
            lines.append(f"   - {label}：{escape_md(truncate(summary, 240))}")
        if item.tags:
            lines.append(f"   - 标签：{escape_md('、'.join(item.tags[:8]))}")
        if trace.explain:
            lines.append(f"   - 分类依据：{escape_md(item.reason)}")
        lines.append("")
    return lines


def _source_status_section(trace: ReportTrace) -> list[str]:
    lines = ["## 数据源状态", ""]
    lines.extend(
        [
            "| 来源 | 状态 | 条目 | 最近抓取 | 错误 |",
            "| --- | --- | ---: | --- | --- |",
        ]
    )
    for source in _visible_sources(trace):
        run = _latest_run(trace.runs, source)
        if run is None:
            lines.append(f"| {_source_label(source)} | 未抓取 | 0 | - | - |")
            continue
        finished = _local(run.finished_at, trace.settings.tz) if run.finished_at else "-"
        lines.append(
            f"| {_source_label(source)} | {run.status} | {run.item_count} | "
            f"{finished} | {escape_md(truncate(run.error, 120)) if run.error else '-'} |"
        )
    lines.append("")
    return lines


def _limitations_section(trace: ReportTrace) -> list[str]:
    lines = ["## 说明与缺口", ""]
    for limitation in trace.limitations:
        lines.append(f"- {escape_md(limitation)}")
    if trace.input_warnings:
        for warning in trace.input_warnings:
            lines.append(f"- 输入提示：{escape_md(warning)}")
    lines.append("")
    return lines


def summary_to_dict(
    trace: ReportTrace,
    link_urls: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    tz = trace.settings.tz
    categories: list[dict[str, Any]] = []
    for category in trace.categories:
        categories.append(
            {
                "key": category.key,
                "label": category.label,
                "description": category.description,
                "candidate_count": category.candidate_count,
                "selected_count": category.selected_count,
                "new_count": category.new_count,
                "progress_count": category.progress_count,
                "repeat_count": category.repeat_count,
                "suppressed_count": category.suppressed_count,
                "section_count": category.section_count,
                "source_counts": category.source_counts,
                "items": [
                    _item_dict(item, tz, link_urls)
                    for item in trace.selected_items
                    if item.report_category == category.key
                ],
            }
        )
    return {
        "report_version": 2,
        "week": trace.week,
        "period": {
            "start": trace.start.isoformat(timespec="seconds"),
            "end": trace.end.isoformat(timespec="seconds"),
            "timezone": trace.timezone,
        },
        "periods": [
            {
                "kind": period.kind,
                "label": period.label,
                "start": period.start,
                "end": period.end,
                "sources": period.sources,
            }
            for period in trace.periods
        ],
        "generated_at": trace.generated_at.isoformat(timespec="seconds"),
        "input": {
            "mode": trace.input_mode,
            "dir": str(trace.input_dir) if trace.input_dir else None,
            "files": [str(path) for path in trace.input_files],
            "warnings": list(trace.input_warnings),
        },
        "flow": trace.flow,
        "categories": categories,
        "sections": [
            {
                "parent_key": section.parent_key,
                "parent_label": section.parent_label,
                "key": section.key,
                "label": section.label,
                "index": section.index,
                "total": section.total,
                "items": [_item_dict(item, tz, link_urls) for item in section.items],
            }
            for section in trace.sections
        ],
        "sources": [
            {
                "source": source,
                "label": _source_label(source),
                "fetch_type": source_fetch_type(source),
                "latest": _run_dict(_latest_run(trace.runs, source), tz),
            }
            for source in _visible_sources(trace)
        ],
        "novelty": {
            "new": trace.flow.get("new_items", 0),
            "progress": trace.flow.get("progress_items", 0),
            "repeat": trace.flow.get("repeat_items", 0),
            "suppressed": trace.flow.get("suppressed_items", 0),
        },
        "feedback": _feedback_dict(trace),
        "limitations": trace.limitations,
        "outputs": _outputs(trace),
    }


def _highlights(trace: ReportTrace, link_urls: Mapping[str, str] | None) -> list[str]:
    chosen: list[ItemTrace] = []
    seen_categories: set[str] = set()
    for item in sorted(trace.selected_items, key=lambda entry: -entry.rank_score):
        if item.report_category in seen_categories:
            continue
        seen_categories.add(item.report_category)
        chosen.append(item)
        if len(chosen) >= 5:
            break
    lines: list[str] = []
    for item in chosen:
        link = item_link(item, link_urls)
        category = trace.taxonomy.label(item.report_category)
        novelty = _novelty_text(item)
        suffix = f"（{novelty}）" if novelty else ""
        summary = escape_md(truncate(display_summary(item) or item.title, 100))
        lines.append(
            f"- **{escape_md(category)}**：{md_link(item.title, link)}{suffix} — {summary}"
        )
    return lines


def _feedback_section(trace: ReportTrace) -> list[str]:
    feedback = trace.feedback
    if feedback is None or not feedback.available:
        return []
    if not feedback.top_items and not feedback.categories:
        return []
    lines = ["## 上期反馈", "", "| 分类 | 上期展示 | 点击 | 点击/条 | 本期配额系数 |"]
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for entry in feedback.categories:
        lines.append(
            f"| {escape_md(entry.label)} | {entry.selected} | {entry.clicks} | "
            f"{entry.ctr:.2f} | {entry.boost:.2f} |"
        )
    if feedback.top_items:
        lines.extend(["", "点击最高的条目："])
        for item in feedback.top_items[:5]:
            lines.append(
                f"- [{escape_md(str(item.get('title') or item.get('url')))}]"
                f"({item.get('url')}) — {item.get('clicks', 0)} 次"
            )
    if feedback.unmatched:
        lines.append(f"\n有 {len(feedback.unmatched)} 条点击未匹配到历史报告条目。")
    lines.append("")
    return lines


def _item_dict(
    item: ItemTrace, tz: ZoneInfo, link_urls: Mapping[str, str] | None = None
) -> dict[str, Any]:
    return {
        "item_id": item.item_id,
        "item_key": item.item_key,
        "title": item.title,
        "url": item_link(item, link_urls),
        "source_url": item.url,
        "fetch_type": item.fetch_type,
        "sources": item.sources,
        "summary": item.summary,
        "display_summary": display_summary(item),
        "ai_summary": item.ai_summary,
        "ai_summary_status": item.ai_summary_status,
        "author": item.author,
        "language": item.language,
        "tags": item.tags,
        "score": item.score,
        "score_label": item.score_label,
        "score_display": item.score_display,
        "published_at": _iso(item.published_at, tz),
        "first_seen_at": _iso(item.first_seen_at, tz),
        "last_seen_at": _iso(item.last_seen_at, tz),
        "best_rank": item.best_rank,
        "best_score": item.best_score,
        "seen_count": item.seen_count,
        "fetch_category": item.fetch_category,
        "report_category": item.report_category,
        "confidence": item.confidence,
        "reason": item.reason,
        "rank_score": item.rank_score,
        "decision": item.decision,
        "decision_reason": item.decision_reason,
        "period_label": item.period_label,
        "period_kind": item.period_kind,
        "period_start": item.period_start or None,
        "period_end": item.period_end or None,
        "novelty": item.novelty,
        "novelty_reason": item.novelty_reason,
        "last_shown_week": item.last_shown_week,
        "feedback_boost": item.feedback_boost,
        "feedback_reason": item.feedback_reason,
    }


def _run_dict(run: RunTrace | None, tz: ZoneInfo) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "run_id": run.run_id,
        "fetch_type": run.fetch_type,
        "status": run.status,
        "item_count": run.item_count,
        "started_at": _iso(run.started_at, tz),
        "finished_at": _iso(run.finished_at, tz),
        "error": run.error,
        "raw_paths": list(run.raw_paths),
        "markdown_path": run.markdown_path,
    }


def _visible_sources(trace: ReportTrace) -> list[str]:
    return [
        source
        for source in SOURCE_KEYS
        if source not in MONTHLY_SOURCE_KEYS or _latest_run(trace.runs, source) is not None
    ]


def _latest_run(runs: list[RunTrace], source: str) -> RunTrace | None:
    candidates = [run for run in runs if run.source == source]
    if not candidates:
        return None
    return max(candidates, key=lambda run: run.started_at)


def _outputs(trace: ReportTrace) -> dict[str, Any]:
    return {
        "summary_md": str(trace.summary_md_path) if trace.summary_md_path else None,
        "summary_json": str(trace.summary_json_path) if trace.summary_json_path else None,
        "process_md": str(trace.process_md_path) if trace.process_md_path else None,
        "process_json": str(trace.process_json_path) if trace.process_json_path else None,
        "category_dir": str(trace.category_dir) if trace.category_dir else None,
        "category_mds": {key: str(path) for key, path in sorted(trace.category_md_paths.items())},
    }


def _source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


def _number(index: int) -> str:
    return _CN_NUMBERS[index] if index < len(_CN_NUMBERS) else str(index + 1)


def _local(moment: datetime | None, tz: ZoneInfo) -> str:
    if moment is None:
        return "-"
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _iso(moment: datetime | None, tz: ZoneInfo) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(tz).isoformat(timespec="seconds")


def _period_header(trace: ReportTrace) -> str:
    if not trace.periods:
        return "周度数据"
    parts = [f"{period.label}（{_period_kind_label(period.kind)}）" for period in trace.periods]
    return "周度数据；" + "、".join(parts)


def _period_kind_label(kind: str) -> str:
    return {"month": "月度", "quarter": "季度", "year": "年度"}.get(kind, "周期")


def _novelty_text(item: ItemTrace) -> str:
    if item.novelty == "new":
        return "新增"
    if item.novelty == "progress":
        return f"进展：{item.novelty_reason}" if item.novelty_reason else "进展"
    if item.novelty == "repeat":
        return f"重复：{item.novelty_reason}" if item.novelty_reason else "重复"
    return ""


def _feedback_for(trace: ReportTrace, key: str) -> CategoryFeedback | None:
    if trace.feedback is None:
        return None
    for entry in trace.feedback.categories:
        if entry.key == key:
            return entry
    return None


def _feedback_dict(trace: ReportTrace) -> dict[str, Any]:
    feedback = trace.feedback
    if feedback is None:
        return {"available": False, "error": "未启用"}
    return {
        "available": feedback.available,
        "weeks": feedback.weeks,
        "total_clicks": feedback.total_clicks,
        "categories": [
            {
                "key": entry.key,
                "label": entry.label,
                "clicks": entry.clicks,
                "selected": entry.selected,
                "ctr": entry.ctr,
                "boost": entry.boost,
            }
            for entry in feedback.categories
        ],
        "top_items": feedback.top_items,
        "unmatched": feedback.unmatched,
        "error": feedback.error,
    }


def _category_suppressed(trace: ReportTrace, key: str) -> int:
    for category in trace.categories:
        if category.key == key:
            return category.suppressed_count
    return 0
