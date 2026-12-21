"""Tech radar fetch orchestration."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .ai import ContentSummarizer, SummaryError, build_summarizer
from .artifacts import ArtifactWriter, error_document
from .classify import Classifier
from .config import Settings
from .http import HttpClient, RecordingHttpClient, UrllibHttpClient
from .models import ClassifiedItem, FetchResult, RunSummary
from .report_input import InputItem, write_input_file
from .report_types import RunTrace
from .sources import get_source
from .sources.base import Source, SourceError
from .storage import RadarStore
from .taxonomy import Taxonomy
from .timeutil import week_key

LOGGER = logging.getLogger(__name__)


def run_source(
    source_key: str,
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    client: HttpClient | None = None,
    now: datetime | None = None,
    summarizer: ContentSummarizer | None = None,
) -> RunSummary:
    source = get_source(source_key)
    moment = now or datetime.now(UTC)
    week = week_key(moment, settings.tz)
    run_id = uuid4().hex
    base_client = client or UrllibHttpClient(
        timeout_seconds=settings.timeout_seconds,
        retries=settings.retries,
        proxy=settings.proxy,
    )
    recorder = RecordingHttpClient(base_client, clock=lambda: moment)
    writer = ArtifactWriter(
        raw_dir=settings.raw_dir,
        markdown_dir=settings.markdown_dir,
        tz=settings.tz,
    )
    store = RadarStore(settings.database_path)
    store.initialize()
    started_at = moment
    result: FetchResult | None = None
    classified: tuple[ClassifiedItem, ...] = ()
    error = ""
    artifact_error = ""
    raw_paths: list[Path] = []
    markdown_path: Path | None = None
    try:
        store.start_run(
            run_id=run_id,
            source=source_key,
            started_at=started_at,
            week=week,
            taxonomy_sha256=taxonomy.sha256,
        )
        try:
            result = source.fetch(recorder, now=moment, settings=settings)
        except SourceError as exc:
            error = exc.message
            LOGGER.warning("%s 抓取失败: %s", source_key, exc.message)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("%s 抓取异常", source_key)

        try:
            for index, recorded in enumerate(recorder.responses, start=1):
                page = index if len(recorder.responses) > 1 else None
                artifact = writer.write_raw(
                    run_id=run_id,
                    source=source_key,
                    week=week,
                    fetched_at=recorded.fetched_at,
                    response=recorded.response,
                    page=page,
                )
                raw_paths.append(artifact.path)
            if result is not None:
                markdown_text = source.render_markdown(
                    result,
                    fetched_at=moment,
                    raw_paths=tuple(raw_paths),
                )
            else:
                markdown_text = error_document(
                    source_label=source.meta.label,
                    source_url=source.meta.url,
                    fetched_at=moment,
                    raw_paths=tuple(raw_paths),
                    error=error or "未知错误",
                    tz=settings.tz,
                )
            markdown_path = writer.write_markdown(
                run_id=run_id,
                source=source_key,
                week=week,
                fetched_at=moment,
                content=markdown_text,
            )
        except OSError as exc:
            artifact_error = f"文件归档失败: {exc}"
            LOGGER.exception("%s 文件归档失败", source_key)

        if result is not None and source.meta.fetch_type == "content":
            active_summarizer = summarizer
            ai_error = ""
            if active_summarizer is None and settings.ai.enabled:
                try:
                    active_summarizer = build_summarizer(settings.ai, proxy=settings.proxy)
                except SummaryError as exc:
                    ai_error = str(exc)
            if active_summarizer is not None:
                result = _summarize_content(
                    source,
                    result,
                    summarizer=active_summarizer,
                    fetched_at=moment,
                    raw_paths=tuple(raw_paths),
                )
            elif ai_error:
                result = _mark_ai_unavailable(result, ai_error)

        if result is not None:
            try:
                classifier = Classifier(taxonomy)
                classified = tuple(
                    ClassifiedItem(item=item, classification=classifier.classify(item))
                    for item in result.items
                )
            except Exception as exc:
                error = f"分类失败: {type(exc).__name__}: {exc}"
                LOGGER.exception("%s 分类失败", source_key)
            try:
                store.save_items(
                    run_id=run_id,
                    source=source_key,
                    week=week,
                    fetched_at=moment,
                    items=classified,
                )
            except Exception as exc:
                error = f"写入数据库失败: {type(exc).__name__}: {exc}"
                LOGGER.exception("%s 写入数据库失败", source_key)

        complete = result is not None and result.complete and not error and not artifact_error
        if result is None or error:
            status = "failed" if result is None else "partial"
        elif result.warnings or not result.complete:
            status = "partial"
        else:
            status = "success"
        if artifact_error:
            status = "partial" if result is not None else "failed"
            complete = False
            error = f"{error}; {artifact_error}".strip("; ")

        finished_at = datetime.now(UTC)
        run_trace = RunTrace(
            run_id=run_id,
            source=source_key,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            item_count=len(result.items) if result is not None else 0,
            error=error,
            raw_paths=tuple(str(path) for path in raw_paths),
            markdown_path=str(markdown_path) if markdown_path is not None else None,
            fetch_type=source.meta.fetch_type,
        )
        input_items = [
            InputItem(
                item=entry.item,
                rank=index,
                fetched_at=moment,
                fetch_category=entry.classification.category,
                confidence=entry.classification.confidence,
                reason=entry.classification.reason,
            )
            for index, entry in enumerate(classified, start=1)
        ]
        try:
            write_input_file(
                settings=settings,
                week=week,
                run=run_trace,
                items=input_items,
                taxonomy_sha256=taxonomy.sha256,
            )
        except OSError as exc:
            artifact_error = f"inputs 归档失败: {exc}"
            LOGGER.exception("%s inputs 归档失败", source_key)
            status = "partial" if result is not None else "failed"
            complete = False
            error = f"{error}; {artifact_error}".strip("; ")

        store.finish_run(
            run_id=run_id,
            finished_at=finished_at,
            status=status,
            item_count=len(result.items) if result is not None else 0,
            error=error,
            raw_paths=tuple(raw_paths),
            markdown_path=markdown_path,
        )
        return RunSummary(
            run_id=run_id,
            source=source_key,
            status=status,
            item_count=len(result.items) if result is not None else 0,
            error=error,
            raw_paths=tuple(raw_paths),
            markdown_path=markdown_path,
            started_at=started_at,
            finished_at=finished_at,
            complete=complete,
        )
    finally:
        store.close()


def run_sources(
    source_keys: Sequence[str],
    *,
    settings: Settings,
    taxonomy: Taxonomy,
    client: HttpClient | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
    summarizer: ContentSummarizer | None = None,
) -> list[RunSummary]:
    summaries: list[RunSummary] = []
    for index, source_key in enumerate(source_keys):
        summaries.append(
            run_source(
                source_key,
                settings=settings,
                taxonomy=taxonomy,
                client=client,
                now=now,
                summarizer=summarizer,
            )
        )
        if index + 1 < len(source_keys) and settings.delay_seconds > 0:
            sleep(settings.delay_seconds)
    return summaries


def _summarize_content(
    source: Source,
    result: FetchResult,
    *,
    summarizer: ContentSummarizer,
    fetched_at: datetime,
    raw_paths: tuple[Path, ...],
) -> FetchResult:
    items = []
    warnings = list(result.warnings)
    for item in result.items:
        try:
            document = source.render_markdown(
                FetchResult(items=(item,)),
                fetched_at=fetched_at,
                raw_paths=raw_paths,
            )
            content = _content_body(document)
            summary = summarizer.summarize(
                title=item.title,
                content=content,
                source_label=source.meta.label,
            )
        except Exception as exc:
            message = f"《{item.title}》AI 摘要失败：{exc}"
            LOGGER.warning("%s", message)
            warnings.append(message)
            extra = dict(item.extra)
            extra.update(
                {
                    "ai_summary_status": "failed",
                    "ai_summary_error": str(exc)[:200],
                }
            )
            items.append(replace(item, extra=extra))
            continue
        extra = dict(item.extra)
        extra.update(
            {
                "ai_summary": summary,
                "ai_summary_status": "ok",
                "ai_summary_model": getattr(summarizer, "model", ""),
                "ai_summary_generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "ai_summary_input_chars": len(content),
                "ai_summary_prompt_version": getattr(summarizer, "prompt_version", ""),
            }
        )
        items.append(replace(item, extra=extra))
    return replace(result, items=tuple(items), warnings=tuple(warnings))


def _mark_ai_unavailable(result: FetchResult, message: str) -> FetchResult:
    warning = f"AI 摘要不可用：{message}"
    items = []
    for item in result.items:
        extra = dict(item.extra)
        extra.update(
            {
                "ai_summary_status": "failed",
                "ai_summary_error": message[:200],
            }
        )
        items.append(replace(item, extra=extra))
    return replace(
        result,
        items=tuple(items),
        warnings=tuple([*result.warnings, warning]),
    )


def _content_body(document: str) -> str:
    marker = "\n## "
    index = document.find(marker)
    if index >= 0:
        return document[index + 1 :].strip()
    if document.startswith("## "):
        return document.strip()
    return document.strip()


def render_summary_table(summaries: Sequence[RunSummary]) -> str:
    lines = [f"{'source':<18} {'status':<9} {'items':>5}  error"]
    for summary in summaries:
        error = summary.error.replace("\n", " ")[:80]
        lines.append(f"{summary.source:<18} {summary.status:<9} {summary.item_count:>5}  {error}")
    return "\n".join(lines)
