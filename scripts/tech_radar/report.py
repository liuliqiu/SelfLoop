"""Weekly report aggregation and trace building."""

from __future__ import annotations

import calendar
import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .classify import Classifier
from .config import ConfigError, Settings
from .feedback import feedback_boost
from .models import SOURCE_ORDER, RawItem
from .report_history import classify_novelty
from .report_input import (
    InputItem,
    InputRun,
    ReportInput,
    load_file_input,
    select_input_mode,
)
from .report_paths import category_filenames, report_stem
from .report_types import (
    CategoryFeedback,
    CategoryTrace,
    DedupeTrace,
    FeedbackTrace,
    HistoryEntry,
    HistoryTrace,
    ItemTrace,
    PeriodTrace,
    ReportTrace,
    RunTrace,
    SectionTrace,
)
from .rewrite import SectionRewriter
from .sources import source_fetch_type
from .storage import RadarStore
from .taxonomy import Taxonomy
from .timeutil import from_utc_iso, week_range
from .urls import canonicalize_url, content_identity, title_key

LIMITATIONS = [
    "AI Index 榜单为本周热度，论文发表时间可能早于本周。",
    "Cool Papers 只抓 arXiv cs.AI 列表页当前展示的前 25 篇，不是 cs.AI 全量。",
    "ModelScope Papers 取列表接口前 50 条并过滤 14 天前旧条目；排序沿用页面。",
    "Hugging Face Daily Papers 取最近一期最多 50 篇；只包含每日推荐。",
    "Product Hunt 使用公开 Atom feed，没有投票数，按 feed 顺序展示。",
    "华尔街见闻最多阅读榜只提供榜单顺序，不提供阅读数；排名按 API 返回顺序。",
    "华尔街见闻付费/VIP 文章只保存标题、摘要和链接，不抓取正文。",
    "财联社为首页热门文章，按阅读量展示，不等同于全站完整资讯。",
    "凤凰网为财经首页资讯流，最近 7 天、按页面顺序展示，没有阅读量。",
    "中指云为月度源，仅在实际抓取的那一周进入周报；页面只展示最新月份，无法补抓历史月份。",
    "中指云雷达条目为全国百城汇总；100 城明细保存在源 Markdown 和 raw 文件中。",
    "内容型条目的周报链接指向抓取 Markdown；需 Task Center artifacts.roots 覆盖数据目录。",
    "内容型 AI 摘要为可选功能；关闭或失败时回退规则摘要，且不会自动重算历史周报。",
    "易车为新能源零售量；车企/品牌份额分母为易车榜单内合计，不是全市场总销量。",
    "易车子品牌拆分依赖车型明细；明细不可用时只输出品牌榜，不输出不完整的车企份额。",
    "分类是规则匹配；低置信度条目建议人工复核。",
    "抓取失败的来源不会阻塞其他来源，缺口见数据源状态。",
]


def build_report(
    settings: Settings,
    taxonomy: Taxonomy,
    week: str,
    *,
    per_category: int | None = None,
    per_source: int | None = None,
    explain: bool = False,
    now: datetime | None = None,
    input_mode: str = "auto",
    history: HistoryTrace | None = None,
    feedback: FeedbackTrace | None = None,
    history_weeks: int | None = None,
    max_items_per_section: int | None = None,
    repeat_policy: str | None = None,
    history_dir: Path | None = None,
) -> ReportTrace:
    start, end = week_range(week, settings.tz)
    generated_at = now or datetime.now(UTC)
    category_cap = settings.per_category if per_category is None else per_category
    source_cap = settings.per_source if per_source is None else per_source
    section_cap = (
        settings.max_items_per_section if max_items_per_section is None else max_items_per_section
    )
    policy = repeat_policy or settings.repeat_policy
    if category_cap < 0 or source_cap < 0:
        raise ConfigError("per_category/per_source 不能小于 0")
    if section_cap < 0:
        raise ConfigError("max_items_per_section 不能小于 0")
    if policy not in {"suppress", "include"}:
        raise ConfigError("repeat_policy 必须是 suppress 或 include")

    selected_mode = select_input_mode(settings, week, input_mode)
    if selected_mode == "files":
        bundle = load_file_input(settings, week)
        run_map, items, flow = _load_file_input(bundle, taxonomy)
        input_files = bundle.files
        input_warnings = bundle.warnings
        input_dir = settings.inputs_dir
    else:
        run_map, items, flow = _load_store_input(settings, week, taxonomy)
        input_files = []
        input_warnings = []
        input_dir = settings.database_path

    deduped, dedupe_traces = _dedupe(items)
    history_trace = history or HistoryTrace()
    for item in deduped:
        item.novelty, item.novelty_reason = classify_novelty(item, history_trace)
        if item.novelty == "repeat":
            history_entry = _history_entry(history_trace, item)
            item.last_shown_week = history_entry.week if history_entry is not None else None
        item.feedback_boost = feedback_boost(feedback, item.report_category)
        if item.feedback_boost != 1.0:
            item.feedback_reason = f"上期反馈系数 {item.feedback_boost:+.2f}"

    categories, selected = _select(
        deduped,
        taxonomy,
        category_cap,
        source_cap,
        repeat_policy=policy,
    )
    sections = _build_sections(categories, selected, section_cap)
    for category in categories:
        category.section_count = sum(
            1 for section in sections if section.parent_key == category.key
        )
    periods = _collect_periods(selected)
    recommendations = _recommendations(feedback, categories, deduped)

    flow.update(
        {
            "deduped_items": len(deduped),
            "classified_items": len(deduped),
            "selected_items": len(selected),
            "dedupe_merges": len(dedupe_traces),
            "new_items": sum(1 for item in deduped if item.novelty == "new"),
            "progress_items": sum(1 for item in deduped if item.novelty == "progress"),
            "repeat_items": sum(1 for item in deduped if item.novelty == "repeat"),
            "suppressed_items": sum(1 for item in deduped if item.decision == "repeat_suppressed"),
        }
    )
    return ReportTrace(
        week=week,
        start=start,
        end=end,
        generated_at=generated_at,
        timezone=settings.timezone,
        settings=settings,
        taxonomy=taxonomy,
        runs=list(run_map.values()),
        flow=flow,
        items=deduped,
        dedupe=dedupe_traces,
        categories=categories,
        selected_items=selected,
        limitations=list(LIMITATIONS),
        explain=explain,
        per_category=category_cap,
        per_source=source_cap,
        input_mode=selected_mode,
        input_dir=input_dir,
        history_dir=history_dir,
        input_files=input_files,
        input_warnings=input_warnings,
        sections=sections,
        periods=periods,
        history=history_trace,
        feedback=feedback,
        recommendations=recommendations,
    )


def write_reports(
    trace: ReportTrace,
    output_dir: Path | None = None,
    link_urls: Mapping[str, str] | None = None,
    *,
    rewriter: SectionRewriter | None = None,
) -> dict[str, Path]:
    from .artifacts import atomic_write_text
    from .render_process import process_to_dict, render_process_markdown
    from .render_summary import (
        render_category_markdown,
        render_summary_markdown,
        summary_to_dict,
    )

    base = output_dir or trace.output_dir or trace.settings.output_dir
    week_dir = base / trace.week
    week_dir.mkdir(parents=True, exist_ok=True)
    stem = report_stem(trace.week)
    summary_md = week_dir / f"{stem}.md"
    summary_json = week_dir / f"{stem}.json"
    process_md = week_dir / f"{stem}.process.md"
    process_json = week_dir / f"{stem}.process.json"
    category_dir = week_dir / stem
    category_dir.mkdir(parents=True, exist_ok=True)
    names = category_filenames([(category.key, category.label) for category in trace.categories])
    trace.output_dir = base
    trace.summary_md_path = summary_md
    trace.summary_json_path = summary_json
    trace.process_md_path = process_md
    trace.process_json_path = process_json
    trace.category_dir = category_dir
    trace.category_md_paths = {
        category.key: category_dir / names[category.key] for category in trace.categories
    }

    atomic_write_text(
        summary_md,
        render_summary_markdown(trace, link_urls, rewriter=rewriter),
    )
    for category in trace.categories:
        atomic_write_text(
            trace.category_md_paths[category.key],
            render_category_markdown(
                trace,
                category,
                link_urls,
                rewriter=rewriter,
            ),
        )
    atomic_write_text(
        summary_json,
        json.dumps(summary_to_dict(trace, link_urls), ensure_ascii=False, indent=2) + "\n",
    )
    atomic_write_text(process_md, render_process_markdown(trace))
    atomic_write_text(
        process_json,
        json.dumps(process_to_dict(trace), ensure_ascii=False, indent=2) + "\n",
    )
    return {
        "summary_md": summary_md,
        "summary_json": summary_json,
        "process_md": process_md,
        "process_json": process_json,
        "category_dir": category_dir,
    }


def _load_store_input(
    settings: Settings,
    week: str,
    taxonomy: Taxonomy,
) -> tuple[dict[str, RunTrace], list[ItemTrace], dict[str, int]]:
    with RadarStore(settings.database_path) as store:
        rows = store.weekly_items(week)
        run_rows = store.runs_for_week(week)
        observation_rows = store.observation_runs(week)
        observation_count = store.count_observations(week)

    run_map: dict[str, RunTrace] = {
        str(row["id"]): RunTrace(
            run_id=str(row["id"]),
            source=str(row["source"]),
            status=str(row["status"]),
            started_at=from_utc_iso(str(row["started_at"])),
            finished_at=(from_utc_iso(str(row["finished_at"])) if row.get("finished_at") else None),
            item_count=int(row.get("item_count") or 0),
            error=str(row.get("error") or ""),
            raw_paths=tuple(str(path) for path in row.get("raw_paths") or []),
            markdown_path=(str(row["markdown_path"]) if row.get("markdown_path") else None),
            fetch_type=source_fetch_type(str(row["source"])),
        )
        for row in run_rows
    }
    item_runs: dict[int, list[str]] = {}
    for row in observation_rows:
        item_id = int(row["item_id"])
        item_runs.setdefault(item_id, []).append(str(row["run_id"]))

    items: list[ItemTrace] = []
    for row in rows:
        item_id = int(row["id"])
        run_ids = item_runs.get(item_id, [])
        markdown_paths: list[str] = []
        raw_paths: list[str] = []
        for run_id in run_ids:
            run = run_map.get(run_id)
            if run is None:
                continue
            if run.markdown_path:
                markdown_paths.append(run.markdown_path)
            raw_paths.extend(str(path) for path in run.raw_paths)
        raw_item = _to_raw_item(row)
        classification = Classifier(taxonomy).classify(raw_item)
        score = _int_or_none(row.get("best_score"))
        score_display = str(
            _extra(row).get("score_display") or (f"{score:,}" if score is not None else "-")
        )
        period_label, period_kind, period_start, period_end = _period(raw_item)
        item = ItemTrace(
            item_id=item_id,
            sources=[raw_item.source],
            title=raw_item.title,
            url=raw_item.url,
            canonical_url=canonicalize_url(raw_item.url),
            summary=raw_item.summary,
            author=raw_item.author,
            language=raw_item.language,
            tags=list(raw_item.tags),
            score=score,
            score_label=raw_item.score_label,
            score_display=score_display,
            published_at=raw_item.published_at,
            first_seen_at=from_utc_iso(str(row.get("first_seen_week") or row["first_seen_at"])),
            last_seen_at=from_utc_iso(str(row.get("last_seen_week") or row["last_seen_at"])),
            best_rank=int(row.get("best_rank") or 0),
            best_score=score,
            seen_count=int(row.get("seen_count") or 0),
            fetch_category=str(row.get("category") or ""),
            report_category=classification.category,
            confidence=classification.confidence,
            reason=classification.reason,
            source_markdown_paths=list(dict.fromkeys(markdown_paths)),
            raw_paths=list(dict.fromkeys(raw_paths)),
            item_key=f"{raw_item.source}:{raw_item.external_id}",
            content_key=content_identity(raw_item.url, raw_item.extra),
            period_label=period_label,
            period_kind=period_kind,
            period_start=period_start,
            period_end=period_end,
            fetch_type=source_fetch_type(raw_item.source),
            ai_summary=_extra_text(_extra(row), "ai_summary"),
            ai_summary_status=_extra_text(_extra(row), "ai_summary_status"),
            ai_summary_model=_extra_text(_extra(row), "ai_summary_model"),
            ai_summary_input_chars=_extra_int(_extra(row), "ai_summary_input_chars"),
        )
        item.rank_score = _rank_score(item)
        items.append(item)

    flow = {
        "runs": len(run_map),
        "raw_responses": sum(len(run.raw_paths) for run in run_map.values()),
        "parsed_items": sum(run.item_count for run in run_map.values()),
        "observations": observation_count,
        "unique_items": len(rows),
    }
    return run_map, items, flow


def _load_file_input(
    bundle: ReportInput,
    taxonomy: Taxonomy,
) -> tuple[dict[str, RunTrace], list[ItemTrace], dict[str, int]]:
    run_map = {entry.run.run_id: entry.run for entry in bundle.runs}
    groups: dict[tuple[str, str], list[tuple[InputRun, InputItem]]] = defaultdict(list)
    for input_run in bundle.runs:
        for entry in input_run.items:
            groups[(entry.item.source, entry.item.external_id)].append((input_run, entry))

    classifier = Classifier(taxonomy)
    items: list[ItemTrace] = []
    for key, entries in groups.items():
        entries.sort(
            key=lambda pair: (
                pair[1].confidence,
                pair[0].run.started_at,
                -pair[1].rank,
            ),
            reverse=True,
        )
        primary = entries[0][1]
        raw_item = primary.item
        classification = classifier.classify(raw_item)
        scores = [entry.item.score for _, entry in entries if entry.item.score is not None]
        best_score = max(scores) if scores else None
        score = best_score
        score_display = str(
            raw_item.extra.get("score_display") or (f"{score:,}" if score is not None else "-")
        )
        period_label, period_kind, period_start, period_end = _period(raw_item)
        markdowns = [
            str(run.run.markdown_path) for run, _ in entries if run.run.markdown_path is not None
        ]
        raws = [path for run, _ in entries for path in run.run.raw_paths]
        item = ItemTrace(
            item_id=_stable_item_id(f"{key[0]}:{key[1]}"),
            sources=[raw_item.source],
            title=raw_item.title,
            url=raw_item.url,
            canonical_url=canonicalize_url(raw_item.url),
            summary=raw_item.summary,
            author=raw_item.author,
            language=raw_item.language,
            tags=list(raw_item.tags),
            score=score,
            score_label=raw_item.score_label,
            score_display=score_display,
            published_at=raw_item.published_at,
            first_seen_at=min(run.run.started_at for run, _ in entries),
            last_seen_at=max(run.run.started_at for run, _ in entries),
            best_rank=min(entry.rank for _, entry in entries),
            best_score=best_score,
            seen_count=len({run.run.run_id for run, _ in entries}),
            fetch_category=primary.fetch_category,
            report_category=classification.category,
            confidence=classification.confidence,
            reason=classification.reason,
            source_markdown_paths=list(dict.fromkeys(markdowns)),
            raw_paths=list(dict.fromkeys(raws)),
            item_key=f"{raw_item.source}:{raw_item.external_id}",
            content_key=content_identity(raw_item.url, raw_item.extra),
            period_label=period_label,
            period_kind=period_kind,
            period_start=period_start,
            period_end=period_end,
            fetch_type=entries[0][0].run.fetch_type or source_fetch_type(raw_item.source),
            ai_summary=_extra_text(raw_item.extra, "ai_summary"),
            ai_summary_status=_extra_text(raw_item.extra, "ai_summary_status"),
            ai_summary_model=_extra_text(raw_item.extra, "ai_summary_model"),
            ai_summary_input_chars=_extra_int(raw_item.extra, "ai_summary_input_chars"),
        )
        item.rank_score = _rank_score(item)
        items.append(item)

    flow = {
        "runs": len(run_map),
        "raw_responses": sum(len(run.raw_paths) for run in run_map.values()),
        "parsed_items": sum(run.item_count for run in run_map.values()),
        "observations": sum(len(run.items) for run in bundle.runs),
        "unique_items": len(items),
    }
    return run_map, items, flow


def _to_raw_item(row: dict[str, Any]) -> RawItem:
    tags = row.get("tags")
    tag_tuple = tuple(str(tag) for tag in tags) if isinstance(tags, list) else ()
    published = row.get("published_at")
    return RawItem(
        source=str(row.get("source") or ""),
        external_id=str(row.get("external_id") or ""),
        title=str(row.get("title") or ""),
        url=str(row.get("url") or ""),
        summary=str(row.get("summary") or ""),
        author=str(row["author"]) if row.get("author") else None,
        language=str(row["language"]) if row.get("language") else None,
        tags=tag_tuple,
        score=_int_or_none(row.get("score")),
        score_label=str(row.get("score_label") or ""),
        published_at=from_utc_iso(str(published)) if published else None,
        extra=_extra(row),
    )


def _extra(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("extra")
    return value if isinstance(value, dict) else {}


def _extra_text(extra: Mapping[str, Any], key: str) -> str:
    value = extra.get(key)
    return value.strip() if isinstance(value, str) else ""


def _extra_int(extra: Mapping[str, Any], key: str) -> int:
    value = extra.get(key)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _rank_score(item: ItemTrace) -> float:
    return round(
        0.8 * (1.0 / (item.best_rank + 1)) + 0.2 * min(item.seen_count / 5.0, 1.0),
        4,
    )


_MIN_TITLE_MERGE_LENGTH = 10


def _dedupe(items: list[ItemTrace]) -> tuple[list[ItemTrace], list[DedupeTrace]]:
    parent = list(range(len(items)))
    content_keys: dict[int, set[str]] = {
        index: {item.content_key} if item.content_key else set() for index, item in enumerate(items)
    }

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root == right_root:
            return
        parent[right_root] = left_root
        content_keys[left_root] = content_keys.get(left_root, set()) | content_keys.get(
            right_root, set()
        )
        content_keys.pop(right_root, None)

    by_content: dict[str, int] = {}
    by_url: dict[str, int] = {}
    for index, item in enumerate(items):
        if item.content_key:
            previous = by_content.get(item.content_key)
            if previous is None:
                by_content[item.content_key] = index
            else:
                union(index, previous)
        if item.canonical_url:
            previous = by_url.get(item.canonical_url)
            if previous is None:
                by_url[item.canonical_url] = index
            else:
                union(index, previous)

    by_title: dict[str, int] = {}
    for index, item in enumerate(items):
        key = title_key(item.title)
        if len(key) < _MIN_TITLE_MERGE_LENGTH:
            continue
        previous = by_title.get(key)
        if previous is None:
            by_title[key] = index
            continue
        left_root = find(index)
        right_root = find(previous)
        if left_root == right_root:
            continue
        left_keys = content_keys.get(left_root, set())
        right_keys = content_keys.get(right_root, set())
        if left_keys and right_keys and not (left_keys & right_keys):
            continue
        union(left_root, right_root)

    grouped: dict[int, list[ItemTrace]] = {}
    for index, item in enumerate(items):
        grouped.setdefault(find(index), []).append(item)

    deduped: list[ItemTrace] = []
    traces: list[DedupeTrace] = []
    for root, group in grouped.items():
        group.sort(
            key=lambda item: (
                item.confidence,
                1.0 / (item.best_rank + 1),
                item.seen_count,
                -item.item_id,
            ),
            reverse=True,
        )
        primary = group[0]
        keys = content_keys.get(root, set())
        if keys:
            primary.content_key = sorted(keys)[0]
            key = primary.content_key
        else:
            urls = {item.canonical_url for item in group if item.canonical_url}
            normalized_title = title_key(primary.title)
            if len(urls) == 1 and primary.canonical_url:
                key = primary.canonical_url
            elif normalized_title:
                key = f"title:{normalized_title}"
            else:
                key = f"id:{primary.item_id}"
        if len(group) > 1:
            discarded = [item.item_id for item in group[1:]]
            for other in group[1:]:
                primary.sources = sorted(
                    set(primary.sources) | set(other.sources),
                    key=lambda source: SOURCE_ORDER.get(source, 99),
                )
                primary.tags = list(dict.fromkeys([*primary.tags, *other.tags]))
                primary.source_markdown_paths = list(
                    dict.fromkeys([*primary.source_markdown_paths, *other.source_markdown_paths])
                )
                primary.raw_paths = list(dict.fromkeys([*primary.raw_paths, *other.raw_paths]))
                primary.best_rank = min(primary.best_rank, other.best_rank)
                if other.best_score is not None and other.score_label == primary.score_label:
                    primary.best_score = (
                        other.best_score
                        if primary.best_score is None
                        else max(primary.best_score, other.best_score)
                    )
                    primary.score = primary.best_score
                primary.seen_count = max(primary.seen_count, other.seen_count)
                primary.first_seen_at = min(primary.first_seen_at, other.first_seen_at)
                primary.last_seen_at = max(primary.last_seen_at, other.last_seen_at)
                if len(other.summary) > len(primary.summary):
                    primary.summary = other.summary
                if not primary.ai_summary and other.ai_summary:
                    primary.ai_summary = other.ai_summary
                    primary.ai_summary_status = other.ai_summary_status
                if primary.fetch_type != "content" and other.fetch_type == "content":
                    primary.fetch_type = "content"
                primary.rank_score = _rank_score(primary)
            traces.append(
                DedupeTrace(
                    key=key,
                    kept_item_id=primary.item_id,
                    discarded_item_ids=discarded,
                    sources=primary.sources,
                )
            )
        deduped.append(primary)
    return deduped, traces


def _select(
    items: list[ItemTrace],
    taxonomy: Taxonomy,
    per_category: int,
    per_source: int,
    *,
    repeat_policy: str,
) -> tuple[list[CategoryTrace], list[ItemTrace]]:
    categories: list[CategoryTrace] = []
    selected: list[ItemTrace] = []
    for category in taxonomy.categories:
        candidates = [item for item in items if item.report_category == category.key]
        candidates.sort(
            key=lambda item: (
                -item.rank_score,
                SOURCE_ORDER.get(item.sources[0] if item.sources else "", 99),
                item.title.casefold(),
            )
        )
        source_counts: dict[str, int] = {}
        selected_count = 0
        suppressed_count = 0
        new_count = sum(1 for item in candidates if item.novelty == "new")
        progress_count = sum(1 for item in candidates if item.novelty == "progress")
        repeat_count = sum(1 for item in candidates if item.novelty == "repeat")
        effective_cap = per_category
        if per_category > 0 and candidates:
            effective_cap = max(1, round(per_category * candidates[0].feedback_boost))
        for item in candidates:
            if item.novelty == "repeat" and repeat_policy == "suppress":
                item.decision = "repeat_suppressed"
                item.decision_reason = item.novelty_reason
                suppressed_count += 1
                continue
            if per_category > 0 and selected_count >= effective_cap:
                item.decision = "excluded"
                item.decision_reason = "category_cap"
                continue
            primary_source = item.sources[0] if item.sources else "unknown"
            if per_source > 0 and source_counts.get(primary_source, 0) >= per_source:
                item.decision = "excluded"
                item.decision_reason = "source_cap"
                continue
            item.decision = "selected"
            item.decision_reason = (
                "novelty_repeat_kept" if item.novelty == "repeat" else item.novelty
            )
            source_counts[primary_source] = source_counts.get(primary_source, 0) + 1
            selected_count += 1
            selected.append(item)
        categories.append(
            CategoryTrace(
                key=category.key,
                label=category.label,
                description=category.description,
                priority=category.priority,
                threshold=category.threshold,
                candidate_count=len(candidates),
                selected_count=selected_count,
                source_counts=source_counts,
                new_count=new_count,
                progress_count=progress_count,
                repeat_count=repeat_count,
                suppressed_count=suppressed_count,
            )
        )
    for item in items:
        if item.decision == "candidate":
            item.decision = "excluded"
            item.decision_reason = "unknown_category"
    return categories, selected


def _build_sections(
    categories: list[CategoryTrace],
    selected: list[ItemTrace],
    max_items: int,
) -> list[SectionTrace]:
    sections: list[SectionTrace] = []
    for category in categories:
        items = [item for item in selected if item.report_category == category.key]
        if not items:
            sections.append(
                SectionTrace(
                    parent_key=category.key,
                    parent_label=category.label,
                    key=category.key,
                    label=category.label,
                    index=1,
                    total=1,
                    items=[],
                )
            )
            continue
        chunk_size = max_items if max_items > 0 else len(items)
        chunks = [items[start : start + chunk_size] for start in range(0, len(items), chunk_size)]
        for index, chunk in enumerate(chunks, start=1):
            label = (
                category.label if len(chunks) == 1 else f"{category.label}（{index}/{len(chunks)}）"
            )
            sections.append(
                SectionTrace(
                    parent_key=category.key,
                    parent_label=category.label,
                    key=f"{category.key}:{index}",
                    label=label,
                    index=index,
                    total=len(chunks),
                    items=chunk,
                )
            )
    return sections


def _collect_periods(items: list[ItemTrace]) -> list[PeriodTrace]:
    grouped: dict[tuple[str, str], PeriodTrace] = {}
    for item in items:
        if not item.period_label:
            continue
        key = (item.period_kind or "other", item.period_label)
        period = grouped.get(key)
        if period is None:
            period = PeriodTrace(
                kind=key[0],
                label=key[1],
                start=item.period_start or None,
                end=item.period_end or None,
            )
            grouped[key] = period
        for source in item.sources:
            if source not in period.sources:
                period.sources.append(source)
    return list(grouped.values())


def _recommendations(
    feedback: FeedbackTrace | None,
    categories: list[CategoryTrace],
    items: list[ItemTrace],
) -> list[str]:
    result: list[str] = []
    suppressed = sum(1 for item in items if item.decision == "repeat_suppressed")
    if suppressed:
        result.append(f"本期抑制 {suppressed} 条历史重复内容；有新进展时会重新展示。")
    if feedback is not None and feedback.available:
        ranked = sorted(
            [category for category in categories if category.selected_count > 0],
            key=lambda category: -_feedback_for(feedback, category.key).ctr,
        )
        for category in ranked[:2]:
            entry = _feedback_for(feedback, category.key)
            if entry.clicks > 0:
                result.append(
                    f"{category.label} 上期点击 {entry.clicks} 次、点击/条 {entry.ctr:.2f}，"
                    f"本期配额系数 {entry.boost:.2f}。"
                )
        for category in ranked:
            entry = _feedback_for(feedback, category.key)
            if entry.selected > 0 and entry.clicks == 0:
                result.append(f"{category.label} 上期 0 点击，建议继续观察或降低配额。")
        if feedback.unmatched:
            result.append(f"有 {len(feedback.unmatched)} 条点击未匹配到历史条目。")
    if not result:
        result.append("暂无历史反馈；本期按分类优先级和条目得分选择。")
    return result


def _feedback_for(feedback: FeedbackTrace, key: str) -> CategoryFeedback:
    for entry in feedback.categories:
        if entry.key == key:
            return entry
    return CategoryFeedback(key=key, label=key, clicks=0, selected=0, ctr=0.0)


def _history_entry(history: HistoryTrace, item: ItemTrace) -> HistoryEntry | None:
    if item.canonical_url and item.canonical_url in history.entries:
        return history.entries[item.canonical_url]
    key = title_key(item.title)
    return history.by_title.get(key) if key else None


def _period(item: RawItem) -> tuple[str, str, str, str]:
    extra = item.extra
    period = extra.get("period")
    if isinstance(period, Mapping):
        label = str(period.get("label") or "")
        kind = str(period.get("kind") or "")
        if label:
            return (
                label,
                kind,
                str(period.get("start") or ""),
                str(period.get("end") or ""),
            )
    month = str(extra.get("month_label") or "")
    if month:
        start, end = _month_bounds(str(extra.get("month") or ""))
        return month, "month", start, end
    quarter = str(extra.get("quarter_label") or "")
    if quarter:
        return quarter, "quarter", "", ""
    year = str(extra.get("year_label") or "")
    if year:
        return year, "year", "", ""
    return "", "", "", ""


def _month_bounds(value: str) -> tuple[str, str]:
    parts = value.split("-")
    if len(parts) != 2:
        return "", ""
    try:
        year, month = int(parts[0]), int(parts[1])
        last = calendar.monthrange(year, month)[1]
    except (ValueError, calendar.IllegalMonthError):
        return "", ""
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def _stable_item_id(value: str) -> int:
    digest = hashlib.blake2b(value.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 63) - 1)


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
