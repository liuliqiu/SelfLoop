"""Render the report generation process document."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import topic_rules
from .artifacts import relative_display
from .config import AiSettings
from .models import SOURCE_LABELS
from .proxy import ProxySettings
from .report_links import item_link
from .report_types import ItemTrace, ReportTrace
from .sources import source_fetch_type
from .sources.base import escape_md, truncate


def render_process_markdown(trace: ReportTrace) -> str:
    tz = trace.settings.tz
    settings = trace.settings
    lines = [
        f"# 技术雷达周报生成过程 · {trace.week}",
        "",
        f"> 生成时间：{_local(trace.generated_at, tz)}",
        f"> 时区：{trace.timezone}",
        f"> 汇总报告：`{trace.summary_md_path.name if trace.summary_md_path else '-'}`",
        "",
        "## 1. 输入与配置",
        "",
        "| 项 | 值 |",
        "| --- | --- |",
        f"| 配置文件 | `{settings.config_path or '内置默认值'}` |",
        f"| 输入模式 | {trace.input_mode} |",
        f"| 输入目录 | `{trace.input_dir or '-'}` |",
        f"| 历史目录 | `{trace.history_dir or '-'}` |",
        f"| home | `{settings.home}` |",
        f"| raw 目录 | `{settings.raw_dir}` |",
        f"| markdown 目录 | `{settings.markdown_dir}` |",
        f"| inputs 目录 | `{settings.inputs_dir}` |",
        f"| output 目录 | `{trace.output_dir or settings.output_dir}` |",
        f"| 数据库 | `{settings.database_path}` |",
        f"| taxonomy | `{trace.taxonomy.path}` |",
        f"| taxonomy sha256 | `{trace.taxonomy.sha256}` |",
        f"| 抓取超时/重试/间隔 | {settings.timeout_seconds:g}s / "
        f"{settings.retries} / {settings.delay_seconds:g}s |",
        f"| 每分类/每来源上限 | {trace.per_category} / {trace.per_source} |",
        f"| 分节上限 | {settings.max_items_per_section} |",
        f"| 历史窗口 | {settings.history_weeks} 周 |",
        f"| 重复策略 | {settings.repeat_policy} |",
        f"| 启用的源 | {', '.join(settings.sources_enabled) or '-'} |",
        f"| 代理 | {escape_md(_proxy_label(settings.proxy))} |",
        "",
    ]
    if trace.input_files:
        lines.extend(["读取的 inputs 文件：", ""])
        for path in trace.input_files:
            lines.append(f"- `{path}`")
        lines.append("")
    if trace.input_warnings:
        lines.extend(["输入警告：", ""])
        for warning in trace.input_warnings:
            lines.append(f"- {escape_md(warning)}")
        lines.append("")

    lines.extend(
        [
            "## 2. 数据流计数",
            "",
            "```text",
            f"raw 响应数        {trace.flow.get('raw_responses', 0)}",
            f"解析条目数        {trace.flow.get('parsed_items', 0)}",
            f"observations 数   {trace.flow.get('observations', 0)}",
            f"唯一条目数        {trace.flow.get('unique_items', 0)}",
            f"去重后条目数      {trace.flow.get('deduped_items', 0)}",
            f"分类完成数        {trace.flow.get('classified_items', 0)}",
            f"新增/进展/重复    {trace.flow.get('new_items', 0)} / "
            f"{trace.flow.get('progress_items', 0)} / {trace.flow.get('repeat_items', 0)}",
            f"重复抑制数        {trace.flow.get('suppressed_items', 0)}",
            f"选中展示数        {trace.flow.get('selected_items', 0)}",
            f"去重合并组数      {trace.flow.get('dedupe_merges', 0)}",
            "```",
            "",
            "## 3. 源文件清单",
            "",
            "| 来源 | 类型 | 状态 | 条目 | 抓取时间 | raw 文件 | markdown | 错误 |",
            "| --- | --- | --- | ---: | --- | --- | --- | --- |",
        ]
    )
    for run in sorted(trace.runs, key=lambda item: (item.source, item.started_at)):
        fetch_type = run.fetch_type or source_fetch_type(run.source)
        raw_files = (
            "<br>".join(
                f"`{relative_display(Path(path), settings.home)}`" for path in run.raw_paths
            )
            or "-"
        )
        markdown = (
            f"`{relative_display(Path(run.markdown_path), settings.home)}`"
            if run.markdown_path
            else "-"
        )
        lines.append(
            f"| {_source_label(run.source)} | {fetch_type} | {run.status} | {run.item_count} | "
            f"{_local(run.started_at, tz)} | {raw_files} | {markdown} | "
            f"{escape_md(truncate(run.error, 120)) if run.error else '-'} |"
        )
    lines.extend(
        [
            "",
            "## 4. 分类概览",
            "",
            "| 分类 | key | 优先级 | 标签规则 | 标题规则 | 候选 | 新增 | 进展 | 重复 | "
            "抑制 | 展示 | 分节 | 来源分布 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | --- |",
        ]
    )
    rules = trace.taxonomy.effective_rules()
    for category in trace.categories:
        distribution = (
            ", ".join(
                f"{_source_label(source)} {count}"
                for source, count in sorted(category.source_counts.items())
            )
            or "-"
        )
        lines.append(
            f"| {escape_md(category.label)} | `{category.key}` | {category.priority} | "
            f"{len(rules.tag_rules.get(category.key, {}))} | "
            f"{len(rules.title_rules.get(category.key, {}))} | "
            f"{category.candidate_count} | {category.new_count} | "
            f"{category.progress_count} | {category.repeat_count} | "
            f"{category.suppressed_count} | {category.selected_count} | "
            f"{category.section_count} | {escape_md(distribution)} |"
        )
    changed = [item for item in trace.items if item.fetch_category != item.report_category]
    low_confidence = [item for item in trace.items if item.confidence < 0.3]
    lines.extend(
        [
            "",
            "## 5. 分类变化与低置信度",
            "",
            f"- fetch 分类与 report 分类不同的条目：{len(changed)}",
            f"- 置信度低于 0.3 的条目：{len(low_confidence)}",
            "",
        ]
    )
    if changed:
        lines.extend(
            [
                "| item | 标题 | fetch 分类 | report 分类 | 依据 |",
                "| ---: | --- | --- | --- | --- |",
            ]
        )
        for item in changed:
            lines.append(
                f"| {item.item_id} | {escape_md(truncate(item.title, 60))} | "
                f"`{item.fetch_category}` | `{item.report_category}` | "
                f"{escape_md(truncate(item.reason, 100))} |"
            )
        lines.append("")
    if low_confidence:
        lines.extend(["| item | 标题 | 分类 | 置信度 |", "| ---: | --- | --- | ---: |"])
        for item in low_confidence:
            lines.append(
                f"| {item.item_id} | {escape_md(truncate(item.title, 60))} | "
                f"`{item.report_category}` | {item.confidence:.2f} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 6. 条目分类与选择明细",
            "",
            "| item | 来源 | 标题 | 分类 | 置信度 | rank | 出现 | 新颖度 | "
            "决策 | 原因 | 源 markdown |",
            "| ---: | --- | --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |",
        ]
    )
    ordered = sorted(
        trace.items,
        key=lambda item: (
            _category_position(trace, item.report_category),
            item.decision != "selected",
            -item.rank_score,
            item.title.casefold(),
        ),
    )
    for item in ordered:
        markdowns = (
            ", ".join(
                f"`{relative_display(Path(path), settings.home)}`"
                for path in item.source_markdown_paths
            )
            or "-"
        )
        lines.append(
            f"| {item.item_id} | {' / '.join(_source_label(source) for source in item.sources)} | "
            f"{escape_md(truncate(item.title, 70))} | `{item.report_category}` | "
            f"{item.confidence:.2f} | {item.best_rank} | {item.seen_count} | "
            f"{item.novelty} | {item.decision} | {escape_md(item.decision_reason)} | {markdowns} |"
        )
    lines.extend(
        [
            "",
            "## 7. 条目与源文件映射",
            "",
            "| item | markdown 源文档 | raw 文件 |",
            "| ---: | --- | --- |",
        ]
    )
    for item in ordered:
        markdowns = (
            "<br>".join(
                f"`{relative_display(Path(path), settings.home)}`"
                for path in item.source_markdown_paths
            )
            or "-"
        )
        raw_files = (
            "<br>".join(
                f"`{relative_display(Path(path), settings.home)}`" for path in item.raw_paths
            )
            or "-"
        )
        lines.append(f"| {item.item_id} | {markdowns} | {raw_files} |")

    content_items = [item for item in ordered if item.fetch_type == "content"]
    lines.extend(["", "### 7.1 AI 摘要", ""])
    if not content_items:
        lines.append("_本期没有内容型来源条目。_")
    else:
        lines.extend(
            [
                "| item | 类型 | AI 状态 | 模型 | 输入字符 | 展示链接 |",
                "| ---: | --- | --- | --- | ---: | --- |",
            ]
        )
        for item in content_items:
            lines.append(
                f"| {item.item_id} | {item.fetch_type} | {item.ai_summary_status or '-'} | "
                f"{escape_md(item.ai_summary_model or '-')} | {item.ai_summary_input_chars} | "
                f"{item_link(item, None)} |"
            )

    lines.extend(["", "## 8. 去重与聚合", ""])
    if trace.dedupe:
        lines.extend(
            [
                "| 去重键 | 保留 item | 被合并 item | 来源 |",
                "| --- | ---: | --- | --- |",
            ]
        )
        for entry in trace.dedupe:
            discarded = ", ".join(str(item) for item in entry.discarded_item_ids)
            lines.append(
                f"| `{escape_md(entry.key)}` | {entry.kept_item_id} | {discarded} | "
                f"{', '.join(_source_label(source) for source in entry.sources)} |"
            )
    else:
        lines.append("_本次没有跨源重复条目。_")

    lines.extend(["", "## 9. 历史与重复抑制", ""])
    history = trace.history
    if history is None or not history.weeks:
        lines.append("_未读取历史周报；所有条目按首次出现处理。_")
    else:
        lines.append(f"- 历史窗口：{', '.join(history.weeks)}")
        lines.append(f"- 历史条目：{len(history.entries)}")
        if history.warnings:
            for warning in history.warnings:
                lines.append(f"- 警告：{escape_md(warning)}")
        suppressed = [item for item in trace.items if item.decision == "repeat_suppressed"]
        if suppressed:
            lines.extend(
                [
                    "",
                    "| item | 标题 | 分类 | 上次展示 | 原因 |",
                    "| ---: | --- | --- | --- | --- |",
                ]
            )
            for item in suppressed:
                lines.append(
                    f"| {item.item_id} | {escape_md(truncate(item.title, 70))} | "
                    f"`{item.report_category}` | {item.last_shown_week or '-'} | "
                    f"{escape_md(item.novelty_reason)} |"
                )
        else:
            lines.append("")
            lines.append("_本次没有需要抑制的历史重复条目。_")

    lines.extend(["", "## 10. 周期覆盖", ""])
    if trace.periods:
        lines.extend(
            [
                "| 类型 | 周期 | 来源 |",
                "| --- | --- | --- |",
            ]
        )
        for period in trace.periods:
            lines.append(
                f"| {period.kind} | {escape_md(period.label)} | "
                f"{', '.join(_source_label(source) for source in period.sources)} |"
            )
    else:
        lines.append("_本期没有月度/季度/年度周期条目。_")

    lines.extend(["", "## 11. 点击反馈", ""])
    feedback = trace.feedback
    if feedback is None or not feedback.available:
        reason = feedback.error if feedback is not None else "未启用"
        lines.append(f"_不可用：{escape_md(reason)}_")
    else:
        lines.append(f"- 统计窗口：{', '.join(feedback.weeks) or '-'}")
        lines.append(f"- 总点击：{feedback.total_clicks}")
        if feedback.categories:
            lines.extend(
                [
                    "",
                    "| 分类 | 上期展示 | 点击 | 点击/条 | 配额系数 |",
                    "| --- | ---: | ---: | ---: | ---: |",
                ]
            )
            for feedback_entry in feedback.categories:
                lines.append(
                    f"| {escape_md(feedback_entry.label)} | {feedback_entry.selected} | "
                    f"{feedback_entry.clicks} | {feedback_entry.ctr:.2f} | "
                    f"{feedback_entry.boost:.2f} |"
                )
        if feedback.top_items:
            lines.extend(["", "| 标题 | 分类 | 点击 |", "| --- | --- | ---: |"])
            for top_item in feedback.top_items:
                lines.append(
                    f"| {escape_md(truncate(str(top_item.get('title') or ''), 80))} | "
                    f"`{top_item.get('category') or '-'}` | {top_item.get('clicks', 0)} |"
                )
        if feedback.unmatched:
            lines.append(f"\n- 未匹配历史条目的点击：{len(feedback.unmatched)}")

    lines.extend(["", "## 12. 分节与建议", ""])
    if trace.sections:
        lines.extend(
            [
                "| 父分类 | 小节 | 序号 | 条目数 |",
                "| --- | --- | ---: | ---: |",
            ]
        )
        for section in trace.sections:
            lines.append(
                f"| {escape_md(section.parent_label)} | {escape_md(section.label)} | "
                f"{section.index}/{section.total} | {len(section.items)} |"
            )
    for recommendation in trace.recommendations:
        lines.append(f"- {escape_md(recommendation)}")

    lines.extend(["", "## 13. 输出", ""])
    lines.append(f"- 汇总报告 Markdown：`{trace.summary_md_path or '-'}`")
    lines.append(f"- 汇总报告 JSON：`{trace.summary_json_path or '-'}`")
    lines.append(f"- 分类分册目录：`{trace.category_dir or '-'}`")
    for category in trace.categories:
        category_path = trace.category_md_paths.get(category.key)
        if category_path is not None:
            lines.append(f"- 分类分册 {category.label}：`{category_path}`")
    lines.append(f"- 过程文档 Markdown：`{trace.process_md_path or '-'}`")
    lines.append(f"- 过程文档 JSON：`{trace.process_json_path or '-'}`")
    lines.extend(["", "## 14. 限制说明", ""])
    for limitation in trace.limitations:
        lines.append(f"- {escape_md(limitation)}")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def process_to_dict(trace: ReportTrace) -> dict[str, Any]:
    settings = trace.settings
    tz = settings.tz
    rules = trace.taxonomy.effective_rules()
    return {
        "report_version": 2,
        "week": trace.week,
        "period": {
            "start": trace.start.isoformat(timespec="seconds"),
            "end": trace.end.isoformat(timespec="seconds"),
            "timezone": trace.timezone,
        },
        "generated_at": trace.generated_at.isoformat(timespec="seconds"),
        "input": {
            "mode": trace.input_mode,
            "dir": str(trace.input_dir) if trace.input_dir else None,
            "files": [str(path) for path in trace.input_files],
            "warnings": list(trace.input_warnings),
        },
        "config": {
            "config_path": str(settings.config_path) if settings.config_path else None,
            "home": str(settings.home),
            "raw_dir": str(settings.raw_dir),
            "markdown_dir": str(settings.markdown_dir),
            "inputs_dir": str(settings.inputs_dir),
            "output_dir": str(trace.output_dir or settings.output_dir),
            "database": str(settings.database_path),
            "taxonomy_file": str(settings.taxonomy_file),
            "rules_file": str(settings.rules_file or settings.taxonomy_file),
            "timeout_seconds": settings.timeout_seconds,
            "retries": settings.retries,
            "delay_seconds": settings.delay_seconds,
            "per_category": trace.per_category,
            "per_source": trace.per_source,
            "max_items_per_section": settings.max_items_per_section,
            "history_weeks": settings.history_weeks,
            "feedback_weight": settings.feedback_weight,
            "repeat_policy": settings.repeat_policy,
            "sources_enabled": list(settings.sources_enabled),
            "product_hunt_feed": settings.product_hunt_feed,
            "zhihu_cookie_set": bool(settings.zhihu_cookie),
            "proxy": _proxy_snapshot(settings.proxy),
            "ai": _ai_snapshot(settings.ai),
        },
        "taxonomy": {
            "path": str(trace.taxonomy.path),
            "sha256": trace.taxonomy.sha256,
            "categories": [
                {
                    "key": category.key,
                    "label": category.label,
                    "description": category.description,
                    "priority": category.priority,
                    "tag_rules": _rule_list(rules.tag_rules.get(category.key, {})),
                    "title_rules": _rule_list(rules.title_rules.get(category.key, {})),
                }
                for category in trace.taxonomy.categories
            ],
            "rules": {
                "version": topic_rules.RULES_VERSION,
                "ignored_tags": sorted(topic_rules.IGNORED_TAGS),
                "source_defaults": rules.source_defaults,
                "default_fallback_category": rules.fallback_category,
                "product_hunt_category": rules.product_hunt_category,
                "ai_index_default": rules.ai_index_default_category,
                "ai_index_default_weight": topic_rules.AI_INDEX_DEFAULT_WEIGHT,
                "agent_tag_hints": list(topic_rules.AGENT_TAG_HINTS),
                "agent_exclude_terms": list(topic_rules.AGENT_EXCLUDE_TERMS),
                "explicit_agent_title_phrases": list(topic_rules.EXPLICIT_AGENT_TITLE_PHRASES),
                "title_extra_weight": topic_rules.TITLE_EXTRA_WEIGHT,
            },
        },
        "flow": trace.flow,
        "runs": [
            {
                "run_id": run.run_id,
                "source": run.source,
                "fetch_type": run.fetch_type or source_fetch_type(run.source),
                "status": run.status,
                "started_at": _iso(run.started_at, tz),
                "finished_at": _iso(run.finished_at, tz),
                "item_count": run.item_count,
                "error": run.error,
                "raw_paths": list(run.raw_paths),
                "markdown_path": run.markdown_path,
            }
            for run in trace.runs
        ],
        "categories": [
            {
                "key": category.key,
                "label": category.label,
                "priority": category.priority,
                "threshold": category.threshold,
                "candidate_count": category.candidate_count,
                "selected_count": category.selected_count,
                "new_count": category.new_count,
                "progress_count": category.progress_count,
                "repeat_count": category.repeat_count,
                "suppressed_count": category.suppressed_count,
                "section_count": category.section_count,
                "source_counts": category.source_counts,
            }
            for category in trace.categories
        ],
        "items": [_item_dict(item, tz) for item in trace.items],
        "dedupe": [
            {
                "key": entry.key,
                "kept_item_id": entry.kept_item_id,
                "discarded_item_ids": entry.discarded_item_ids,
                "sources": entry.sources,
            }
            for entry in trace.dedupe
        ],
        "history": _history_dict(trace),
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
        "sections": [
            {
                "parent_key": section.parent_key,
                "parent_label": section.parent_label,
                "key": section.key,
                "label": section.label,
                "index": section.index,
                "total": section.total,
                "item_ids": [item.item_id for item in section.items],
            }
            for section in trace.sections
        ],
        "feedback": _feedback_dict(trace),
        "recommendations": trace.recommendations,
        "outputs": {
            "summary_md": str(trace.summary_md_path) if trace.summary_md_path else None,
            "summary_json": str(trace.summary_json_path) if trace.summary_json_path else None,
            "process_md": str(trace.process_md_path) if trace.process_md_path else None,
            "process_json": str(trace.process_json_path) if trace.process_json_path else None,
            "category_dir": str(trace.category_dir) if trace.category_dir else None,
            "category_mds": {
                key: str(path) for key, path in sorted(trace.category_md_paths.items())
            },
        },
        "limitations": trace.limitations,
    }


def _item_dict(item: ItemTrace, tz: ZoneInfo) -> dict[str, Any]:
    return {
        "item_id": item.item_id,
        "item_key": item.item_key,
        "sources": item.sources,
        "title": item.title,
        "url": item.url,
        "source_url": item.url,
        "link_url": item_link(item, None),
        "fetch_type": item.fetch_type,
        "canonical_url": item.canonical_url,
        "content_key": item.content_key,
        "summary": item.summary,
        "ai_summary": item.ai_summary,
        "ai_summary_status": item.ai_summary_status,
        "ai_summary_model": item.ai_summary_model,
        "ai_summary_input_chars": item.ai_summary_input_chars,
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
        "source_markdown_paths": item.source_markdown_paths,
        "raw_paths": item.raw_paths,
    }


def _history_dict(trace: ReportTrace) -> dict[str, Any]:
    history = trace.history
    if history is None:
        return {"weeks": [], "entries": 0, "warnings": []}
    suppressed = [item for item in trace.items if item.decision == "repeat_suppressed"]
    return {
        "weeks": history.weeks,
        "entries": len(history.entries),
        "warnings": history.warnings,
        "suppressed": [
            {
                "item_id": item.item_id,
                "title": item.title,
                "category": item.report_category,
                "last_shown_week": item.last_shown_week,
                "reason": item.novelty_reason,
            }
            for item in suppressed
        ],
    }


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


def _proxy_label(proxy: ProxySettings | None) -> str:
    if proxy is None:
        return "未启用"
    hosts = ", ".join(proxy.hosts) or "全部"
    tunnel = "是" if proxy.auto_start else "否"
    return f"{proxy.safe_url}；hosts={hosts}；自动隧道={tunnel}"


def _rule_list(rules: dict[str, float]) -> list[dict[str, object]]:
    return [
        {"term": term, "weight": weight}
        for term, weight in sorted(rules.items(), key=lambda entry: (-entry[1], entry[0]))
    ]


def _proxy_snapshot(proxy: ProxySettings | None) -> dict[str, Any] | None:
    if proxy is None:
        return None
    return {
        "url": proxy.safe_url,
        "hosts": list(proxy.hosts),
        "auto_start": proxy.auto_start,
        "ssh_target": proxy.ssh_target,
    }


def _ai_snapshot(ai: AiSettings) -> dict[str, Any]:
    return {
        "enabled": ai.enabled,
        "provider": ai.provider,
        "base_url": ai.base_url,
        "model": ai.model,
        "api_key_env": ai.api_key_env,
        "timeout_seconds": ai.timeout_seconds,
        "max_input_chars": ai.max_input_chars,
        "max_output_tokens": ai.max_output_tokens,
        "temperature": ai.temperature,
        "prompt_version": ai.prompt_version,
    }


def _category_position(trace: ReportTrace, key: str) -> int:
    for index, category in enumerate(trace.categories):
        if category.key == key:
            return index
    return len(trace.categories)


def _source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


def _local(moment: datetime | None, tz: ZoneInfo) -> str:
    if moment is None:
        return "-"
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _iso(moment: datetime | None, tz: ZoneInfo) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(tz).isoformat(timespec="seconds")
