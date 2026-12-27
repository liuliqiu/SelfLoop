"""Built-in material source providers registered by plugins.

The review service itself only orchestrates registered ``MaterialSourceProvider``
instances.  Each provider below belongs to a domain plugin and is registered by
that plugin through ``ctx.register_material_source``; disabling the plugin
removes its materials.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import select

from task_center.material_sources import (
    STAGE_EXTERNAL_INPUT,
    STAGE_SELF_OUTPUT,
    MaterialItem,
    MaterialQuery,
    MaterialSpec,
)
from task_center.services import access, artifacts, captures, health, links, planner, runs, uploads
from task_center.services.review_philosophy import EXTRA_SECTION_TITLE
from task_center.storage.models import Period, Review, ReviewProcess
from task_center.weekutil import parse_date, week_label


def _tz(query: MaterialQuery) -> ZoneInfo:
    name = getattr(query.config, "timezone", None) or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - defensive
        return ZoneInfo("UTC")


def _local_date(stamp: str | None, tz: ZoneInfo) -> date | None:
    if not stamp:
        return None
    text = str(stamp).strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return parse_date(text)
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(tz).date()


def _local_window(start: date, end: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    begin = datetime.combine(start, time.min, tzinfo=tz)
    finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    return begin, finish


def _local_stamp(stamp: str | None, tz: ZoneInfo) -> str:
    """Format a stored UTC timestamp in the configured display timezone."""

    if not stamp:
        return ""
    text = str(stamp).strip()
    if not text:
        return ""
    if len(text) == 10:
        return text
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:19]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def _excerpt(text: str, limit: int = 220) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _owner_query(owner_id: str | None) -> str:
    return f"?owner_id={quote(owner_id)}" if owner_id else ""


def _slug_tag(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "other"
    head = text.split("/", 1)[0].strip()
    mapping = {
        "工作": "work",
        "生活": "life",
        "运动": "sport",
        "健康": "health",
        "学习": "study",
        "work": "work",
        "life": "life",
    }
    return mapping.get(head, head)


class CardsMaterialProvider:
    spec = MaterialSpec(
        id="cards",
        title="周计划卡片",
        description="本周期时间范围内的周计划卡片（我的计划与安排），是复盘材料的骨架。",
        tags=("plan",),
        stage=STAGE_SELF_OUTPUT,
        order=10,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None:
            return []
        entries = await planner.list_entries_between(
            query.database,
            owner_id=query.owner_id,
            start_date=query.start_date,
            end_date=query.end_date,
        )
        week_key = week_label(query.start_date)
        items: list[MaterialItem] = []
        for entry in entries:
            time_text = str(entry.get("entry_date") or "")
            if entry.get("time_label"):
                time_text = f"{time_text} {entry['time_label']}"
            content = str(entry.get("content") or "").strip()
            tag_display = str(entry.get("tag_display") or entry.get("tag") or "")
            items.append(
                MaterialItem(
                    source_id=f"card_{entry['id']}",
                    time=time_text,
                    source=f"周计划 · {tag_display}".strip(),
                    title=_excerpt(content, 80) or "（无内容卡片）",
                    summary=_excerpt(content, 220),
                    href=f"/planner?week={quote(week_key)}#{quote(str(entry['id']))}",
                    object_id=str(entry["id"]),
                    tags=(_slug_tag(str(entry.get("tag") or "")), "plan"),
                    stage=STAGE_SELF_OUTPUT,
                    detail=(
                        f"{entry.get('entry_date', '')} {entry.get('time_label') or ''} "
                        f"{tag_display}\n{content}"
                    ).strip(),
                    metadata={
                        "entry_date": entry.get("entry_date"),
                        "edit_href": f"/planner/entries/{quote(str(entry['id']))}/edit",
                        "garmin_run": "<!-- garmin:run -->" in content,
                    },
                )
            )
        return items


class CapturesMaterialProvider:
    spec = MaterialSpec(
        id="captures",
        title="捕获",
        description="本周期关联或期间新增的收件箱捕获（外部信息、链接、随手记）。",
        tags=("capture",),
        stage=STAGE_EXTERNAL_INPUT,
        order=20,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None:
            return []
        tz = _tz(query)
        actor = await access.resolve_actor(query.database, query.actor)
        rows = await captures.list_captures(
            query.database, actor=actor, owner_id=query.owner_id, limit=1000
        )
        period_id = str(query.period.get("id") or "")
        items: list[MaterialItem] = []
        for row in rows:
            meta_period = str((row.get("meta") or {}).get("period_id") or "")
            matched = meta_period == period_id
            if not matched:
                day = _local_date(str(row.get("occurred_at") or ""), tz)
                if (
                    day is not None
                    and query.start_date <= day <= query.end_date
                    and row.get("source") != "other"
                ):
                    matched = True
            if not matched:
                continue
            title = str(row.get("title") or "").strip()
            body = str(row.get("body") or "").strip()
            link = str(row.get("link") or "").strip()
            items.append(
                MaterialItem(
                    source_id=f"cap_{row['id']}",
                    time=_local_stamp(
                        str(row.get("occurred_at") or row.get("created_at") or ""), tz
                    ),
                    source=f"捕获 · {row.get('source') or 'manual'}",
                    title=title or _excerpt(body or link or str(row["id"]), 80),
                    summary=_excerpt(body or link or title, 220),
                    href=f"/capture{_owner_query(query.owner_id)}#capture-{row['id']}",
                    object_id=str(row["id"]),
                    tags=("capture",),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail="\n".join(part for part in (title, body, link) if part),
                )
            )
        return items


class FilesMaterialProvider:
    spec = MaterialSpec(
        id="files",
        title="文件",
        description="本周期修改或上传的文件、产物与文档。",
        tags=("file",),
        stage=STAGE_EXTERNAL_INPUT,
        order=30,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None or query.config is None:
            return []
        admin = await access.ensure_default_admin(query.database)
        tz = _tz(query)
        try:
            files = await asyncio.to_thread(
                uploads.list_uploads,
                query.config,
                owner_ids=[query.owner_id],
                legacy_admin_id=admin.id,
            )
        except Exception:
            return []
        items: list[MaterialItem] = []
        for item in files:
            if item.get("owner_id") not in (query.owner_id, None):
                continue
            day = _local_date(str(item.get("mtime") or ""), tz)
            if day is None or not (query.start_date <= day <= query.end_date):
                continue
            relative = str(item.get("relative") or item.get("name") or "")
            href = str(
                item.get("view_href") if item.get("is_markdown") else item.get("download_href")
            )
            if not href or href == "None":
                href = artifacts.artifact_url_for_path(
                    query.config,
                    str(item.get("path") or ""),
                    action="view" if item.get("is_markdown") else "download",
                )
            items.append(
                MaterialItem(
                    source_id=f"file_{item.get('name')}",
                    time=_local_stamp(str(item.get("mtime") or ""), tz),
                    source="文件",
                    title=str(item.get("title") or item.get("name") or ""),
                    summary=f"{relative} · {item.get('size')} bytes",
                    href=href,
                    object_id=relative,
                    tags=("file",),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail=f"{relative}\n大小: {item.get('size')} bytes",
                )
            )
        return items


_RUN_STDERR_COUNT_RE = re.compile(
    r"[，,；;]?\s*(?:错误输出|标准错误|stderr)\s*[:：]?\s*\d+\s*行", re.IGNORECASE
)
_RUN_OUTPUT_LINES_RE = re.compile(r"输出\s*(\d+)\s*行")
_FAILED_RUN_STATUSES = {"failed", "timed_out", "cancelled", "interrupted"}


def _clean_run_summary(text: str) -> str:
    """Drop ordinary successful-run stderr line-count noise (issue #37)."""

    cleaned = _RUN_STDERR_COUNT_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[，,；;]\s*$", "", cleaned.strip())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _run_output_available(item: dict[str, Any], summary_text: str) -> bool:
    if item.get("summary") and isinstance(item.get("summary"), dict):
        summary = item["summary"]
        if summary.get("kind") == "rsync":
            return True
        metrics = summary.get("metrics") or {}
        if isinstance(metrics, dict) and int(metrics.get("stdout_lines") or 0) > 0:
            return True
    lines = item.get("stdout_lines")
    if isinstance(lines, int) and lines > 0:
        return True
    if isinstance(item.get("stdout_bytes"), int) and int(item.get("stdout_bytes") or 0) > 0:
        return True
    match = _RUN_OUTPUT_LINES_RE.search(summary_text)
    if match:
        return int(match.group(1)) > 0
    if summary_text.startswith("执行失败") or summary_text.startswith("执行超时"):
        return False
    # Unknown legacy success runs without explicit output info are assumed normal;
    # an explicit "输出 0 行" above still marks them as no-output.
    return str(item.get("status") or "") == "success"


def _run_group_key(item: dict[str, Any]) -> str:
    return str(
        item.get("task_id")
        or item.get("script_id")
        or item.get("task_name")
        or item.get("script_name")
        or item.get("id")
        or "run"
    )


class RunsMaterialProvider:
    spec = MaterialSpec(
        id="runs",
        title="运行",
        description="本周期内的自动化任务运行记录与结果摘要。",
        tags=("run",),
        stage=STAGE_SELF_OUTPUT,
        order=40,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None:
            return []
        tz = _tz(query)
        listing = await runs.list_runs(query.database, owner_ids=[query.owner_id], limit=200)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in listing.get("items") or []:
            day = _local_date(str(item.get("created_at") or ""), tz)
            if day is None or not (query.start_date <= day <= query.end_date):
                continue
            grouped.setdefault(_run_group_key(item), []).append(item)
        items: list[MaterialItem] = []
        for group_key, group in grouped.items():
            total = len(group)
            success_count = sum(1 for run in group if str(run.get("status") or "") == "success")
            failed_count = sum(
                1 for run in group if str(run.get("status") or "") in _FAILED_RUN_STATUSES
            )
            cleaned_by_id: dict[str, str] = {}
            no_output_count = 0
            for run in group:
                raw_summary = str(
                    run.get("summary_text") or run.get("command_preview") or ""
                ).strip()
                cleaned = _clean_run_summary(raw_summary)
                cleaned_by_id[str(run.get("id") or "")] = cleaned
                if str(run.get("status") or "") == "success" and not _run_output_available(
                    run, cleaned
                ):
                    no_output_count += 1
            if success_count == total and no_output_count == 0:
                headline = f"本周运行 {total} 次均成功，输出正常"
            elif success_count == total:
                headline = f"本周运行 {total} 次均成功，{no_output_count} 次无输出"
            else:
                parts = [f"本周运行 {total} 次", f"成功 {success_count} 次"]
                if failed_count:
                    parts.append(f"失败 {failed_count} 次")
                if no_output_count:
                    parts.append(f"无输出 {no_output_count} 次")
                headline = "，".join(parts)
            latest = group[0]
            latest_id = str(latest.get("id") or "")
            latest_clean = cleaned_by_id.get(latest_id) or _clean_run_summary(
                str(latest.get("command_preview") or "")
            )
            summary_text = headline
            if latest_clean and latest_clean != headline:
                summary_text = f"{headline}；最新：{latest_clean}"
            first = group[0]
            task_id = str(first.get("task_id") or "")
            script_id = str(first.get("script_id") or "")
            if task_id:
                href = f"/runs?task_id={quote(task_id)}"
            elif script_id:
                href = f"/runs?script_id={quote(script_id)}"
            else:
                href = f"/runs/{quote(latest_id)}"
            href += _owner_query(query.owner_id)
            detail_lines = [
                f"本周共 {total} 次运行：成功 {success_count}，失败 {failed_count}，"
                f"无输出 {no_output_count}"
            ]
            for run in group:
                run_id = str(run.get("id") or "")
                stamp = _local_stamp(str(run.get("created_at") or ""), tz)
                detail_text = (
                    cleaned_by_id.get(run_id) or str(run.get("command_preview") or "").strip()
                )
                detail_lines.append(
                    f"- {stamp} · {run.get('status') or ''} · {run_id}：{detail_text}"
                )
            if total == 1:
                source_id = f"run_{latest_id}"
            else:
                safe_key = re.sub(r"[^A-Za-z0-9_\-]+", "_", group_key).strip("_") or "group"
                source_id = f"run_group_{safe_key}"
            status = (
                "success"
                if success_count == total and failed_count == 0 and no_output_count == 0
                else ("failed" if success_count == 0 and failed_count else "mixed")
            )
            items.append(
                MaterialItem(
                    source_id=source_id,
                    time=_local_stamp(str(first.get("created_at") or ""), tz),
                    source=f"运行 · {status}",
                    title=str(first.get("task_name") or first.get("script_name") or group_key),
                    summary=_excerpt(summary_text, 240),
                    href=href,
                    object_id=latest_id if total == 1 else group_key,
                    tags=("run",),
                    stage=STAGE_SELF_OUTPUT,
                    detail="\n".join(detail_lines),
                    metadata={
                        "run_ids": [str(run.get("id") or "") for run in group],
                        "total": total,
                        "success_count": success_count,
                        "failed_count": failed_count,
                        "no_output_count": no_output_count,
                        "output_available": no_output_count == 0,
                        "status": status,
                        "latest_run_id": latest_id,
                    },
                )
            )
        return items


class LinksMaterialProvider:
    spec = MaterialSpec(
        id="links",
        title="读过的链接",
        description="本周期逐次打开过的链接记录（标题与地址，不抓取正文）。",
        tags=("link",),
        stage=STAGE_EXTERNAL_INPUT,
        order=50,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None:
            return []
        tz = _tz(query)
        begin, finish = _local_window(query.start_date, query.end_date, tz)
        events = await links.list_link_clicks_between(
            query.database,
            owner_id=query.owner_id,
            start_utc=begin,
            end_utc=finish,
        )
        items: list[MaterialItem] = []
        for event in events:
            title = str(event.get("title") or "").strip() or str(event.get("url") or "")
            items.append(
                MaterialItem(
                    source_id=f"link_{event['link_id']}_{event['id']}",
                    time=_local_stamp(str(event.get("clicked_at") or ""), tz),
                    source=f"链接 · {event.get('source') or 'link'}",
                    title=title,
                    summary=str(event.get("url") or ""),
                    href=str(event.get("proxy_path") or ""),
                    object_id=str(event["link_id"]),
                    tags=("link",),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail=str(event.get("url") or ""),
                )
            )
        return items


class SupplementsMaterialProvider:
    spec = MaterialSpec(
        id="supplements",
        title="对话补充",
        description="复盘对话过程中用户主动补充的事实与材料。",
        tags=("supplement",),
        stage=STAGE_SELF_OUTPUT,
        order=60,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        tz = _tz(query)
        items: list[MaterialItem] = []
        for extra in query.extras:
            items.append(
                MaterialItem(
                    source_id=f"supp_{extra.get('id')}",
                    time=_local_stamp(str(extra.get("added_at") or ""), tz),
                    source="对话补充",
                    title=str(extra.get("title") or "补充材料"),
                    summary=_excerpt(str(extra.get("text") or ""), 240),
                    href="#review-materials",
                    object_id=str(extra.get("id") or ""),
                    tags=("supplement",),
                    stage=STAGE_SELF_OUTPUT,
                    detail=str(extra.get("text") or ""),
                )
            )
        return items


class PeriodContextMaterialProvider:
    spec = MaterialSpec(
        id="context",
        title="周期上下文",
        description=(
            "跨周期上下文：上一周期留下的下一周期重点（本周期意图）、上一周期下一步与下周期加强项。"
        ),
        tags=("context",),
        stage=STAGE_SELF_OUTPUT,
        order=5,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None:
            return []
        if str(query.period.get("kind") or "") != "week":
            return []
        try:
            prev_start = parse_date(str(query.period.get("start_date"))) - timedelta(days=7)
        except ValueError:
            return []
        prev_key = week_label(prev_start)
        async with query.database.session() as session:
            prev_period = await session.scalar(
                select(Period).where(
                    Period.owner_id == query.owner_id,
                    Period.kind == "week",
                    Period.key == prev_key,
                )
            )
            if prev_period is None:
                return []
            review = await session.scalar(
                select(Review).where(
                    Review.owner_id == query.owner_id,
                    Review.period_id == prev_period.id,
                )
            )
            process = await session.scalar(
                select(ReviewProcess).where(
                    ReviewProcess.owner_id == query.owner_id,
                    ReviewProcess.period_id == prev_period.id,
                )
            )
        meta = dict(review.ai_meta or {}) if review is not None else {}
        markdown = str(review.markdown or "") if review is not None else ""
        focus = _string_list(meta.get("next_period_focus"))
        if not focus:
            focus = _section_lines(markdown, ("下周期重点", "下一周期重点"))
        next_steps = _string_list(meta.get("next_steps"))
        if not next_steps:
            next_steps = _section_lines(markdown, ("下一步", "下周期重点"))
            next_steps = [line for line in next_steps if line not in focus]
        strengthen = _string_list(meta.get("strengthen"))
        if not strengthen:
            strengthen = _section_lines(markdown, ("下周期加强",))
        if process is not None and isinstance(process.state, dict):
            draft = process.state.get("draft")
            if isinstance(draft, dict):
                last_messages = [
                    str(m.get("content") or "")
                    for m in process.state.get("messages") or []
                    if isinstance(m, dict) and m.get("role") == "user"
                ]
                if not next_steps and not markdown:
                    next_steps = _string_list(draft.get("next_steps"))
                if not strengthen and not markdown:
                    strengthen = _string_list(draft.get("strengthen"))
                del last_messages
        items: list[MaterialItem] = []
        if focus:
            summary = "；".join(focus)
            items.append(
                MaterialItem(
                    source_id="ctx_intent",
                    time=f"{query.start_date.isoformat()}",
                    source=f"来自上周期 {prev_key} 复盘",
                    title="本周期意图（上一周期留下的下一周期重点）",
                    summary=_excerpt(summary, 240),
                    href=f"/periods/summaries?kind=week&key={quote(prev_key)}",
                    object_id=prev_key,
                    tags=("context", "intent", "next_focus"),
                    stage=STAGE_SELF_OUTPUT,
                    detail=summary,
                )
            )
        if next_steps:
            items.append(
                MaterialItem(
                    source_id="ctx_prev_next",
                    time=prev_key,
                    source=f"上周期 {prev_key} 复盘",
                    title="上周期下一步",
                    summary=_excerpt("；".join(next_steps), 240),
                    href=f"/periods/summaries?kind=week&key={quote(prev_key)}",
                    object_id=prev_key,
                    tags=("context", "next_steps"),
                    stage=STAGE_SELF_OUTPUT,
                    detail="\n".join(f"- {line}" for line in next_steps),
                )
            )
        if strengthen:
            items.append(
                MaterialItem(
                    source_id="ctx_prev_strengthen",
                    time=prev_key,
                    source=f"上周期 {prev_key} 复盘",
                    title="上周期下周期加强",
                    summary=_excerpt("；".join(strengthen), 240),
                    href=f"/periods/summaries?kind=week&key={quote(prev_key)}",
                    object_id=prev_key,
                    tags=("context", "next_steps"),
                    stage=STAGE_SELF_OUTPUT,
                    detail="\n".join(f"- {line}" for line in strengthen),
                )
            )
        return items


class GarminHealthMaterialProvider:
    spec = MaterialSpec(
        id="health",
        title="健康与运动（Garmin）",
        description=(
            "Garmin 手表采集的睡眠、身体电量、训练状态/HRV 等健康数据，以及跑步与"
            "跑步动态等运动数据（设备测量，属于外部输入）。"
        ),
        tags=("health", "sleep", "sport"),
        stage=STAGE_EXTERNAL_INPUT,
        order=70,
        coverage_label="健康数据未抓取（Garmin）",
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        data_dir = getattr(getattr(query.config, "health", None), "data_dir", None)
        if not isinstance(data_dir, Path):
            return []
        weekly_dir = data_dir / "weekly"
        payload: dict[str, Any] | None = None
        if str(query.period.get("kind") or "") == "week":
            payload = health.load_week_health(weekly_dir, str(query.period.get("key") or ""))
        if payload is None:
            payload = _aggregate_daily(data_dir / "daily", query.start_date, query.end_date)
        if not payload:
            return []
        data: dict[str, Any] = payload
        items: list[MaterialItem] = []
        sleep_raw = data.get("sleep")
        sleep: dict[str, Any] = sleep_raw if isinstance(sleep_raw, dict) else {}
        if _num(sleep.get("avg_total_minutes")) is not None:
            total = round(_num(sleep.get("avg_total_minutes")) or 0)
            deep = sleep.get("avg_deep_minutes")
            rem = sleep.get("avg_rem_minutes")
            summary = f"平均睡眠 {total // 60}h{total % 60:02d}（{total} 分钟）"
            if _num(deep) is not None or _num(rem) is not None:
                summary += (
                    f"；深睡 {round(_num(deep) or 0)} 分 / REM {round(_num(rem) or 0)} 分（周均）"
                )
            items.append(
                MaterialItem(
                    source_id="health_sleep",
                    time=query.start_date.isoformat(),
                    source="Garmin 手表 · 睡眠",
                    title="睡眠",
                    summary=_excerpt(summary, 220),
                    href="/health",
                    object_id="sleep",
                    tags=("health", "sleep"),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail=summary,
                    metadata={"metrics": sleep},
                )
            )
        body_raw = data.get("body_battery")
        body: dict[str, Any] = body_raw if isinstance(body_raw, dict) else {}
        training_raw = data.get("training_status")
        training: dict[str, Any] = training_raw if isinstance(training_raw, dict) else {}
        hrv = data.get("hrv")
        health_parts: list[str] = []
        if body:
            max_v = _num(body.get("avg_max", body.get("max")))
            min_v = _num(body.get("avg_min", body.get("min")))
            week_min = _num(body.get("week_min", body.get("min")))
            if max_v is not None or min_v is not None:
                text = f"身体电量平均最高 {_fmt_num(max_v)} / 最低 {_fmt_num(min_v)}"
                if week_min is not None:
                    text += f"（周最低 {_fmt_num(week_min)}）"
                health_parts.append(text)
        if training:
            load = _num(training.get("weekly_load_total", training.get("weekly_load")))
            lo = _num(training.get("load_tunnel_min"))
            hi = _num(training.get("load_tunnel_max"))
            if load is not None:
                text = f"训练负荷 {_fmt_num(load)}"
                if lo is not None and hi is not None:
                    text += f"（区间 {_fmt_num(lo)}–{_fmt_num(hi)}）"
                health_parts.append(text)
            vo2 = _num(training.get("vo2_max_latest", training.get("vo2_max")))
            if vo2 is not None:
                health_parts.append(f"VO2max {vo2:.1f}")
            age = _num(training.get("fitness_age_latest", training.get("fitness_age")))
            if age is not None:
                health_parts.append(f"体能年龄 {round(age)}")
        if isinstance(hrv, dict):
            hrv_val = _num(
                hrv.get("avg")
                or hrv.get("avg_overnight")
                or hrv.get("last_night")
                or hrv.get("weekly_avg")
            )
            if hrv_val is not None:
                health_parts.append(f"HRV {_fmt_num(hrv_val)}")
        elif _num(hrv) is not None:
            health_parts.append(f"HRV {_fmt_num(_num(hrv))}")
        missing = data.get("missing")
        if health_parts:
            items.append(
                MaterialItem(
                    source_id="health_status",
                    time=query.start_date.isoformat(),
                    source="Garmin 手表 · 健康",
                    title="身体电量与训练状态",
                    summary=_excerpt("；".join(health_parts), 220),
                    href="/health",
                    object_id="health_status",
                    tags=("health",),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail="；".join(health_parts)
                    + (f"\n缺失项: {', '.join(map(str, missing))}" if missing else ""),
                    metadata={"body_battery": body, "training_status": training, "hrv": hrv},
                )
            )
        run_raw = data.get("runs")
        run_payload: dict[str, Any] = run_raw if isinstance(run_raw, dict) else {}
        count = _num(run_payload.get("count"))
        if run_payload and count is not None and count > 0:
            part_texts: list[str] = [f"跑步 {round(count)} 次"]
            distance = _num(run_payload.get("total_distance_km", run_payload.get("distance_km")))
            if distance is not None:
                part_texts.append(f"里程 {distance:.2f} km")
            run_lines = health.render_week_data_run_lines(data)
            detail_lines = [
                part_texts[0] + ("；" + "；".join(part_texts[1:]) if len(part_texts) > 1 else "")
            ]
            detail_lines.extend(run_lines)
            summary_parts = list(part_texts)
            for line in run_lines:
                cleaned = line.lstrip("- ").strip()
                if cleaned:
                    summary_parts.append(cleaned)
            run_dates: list[str] = []
            for key in ("activities", "runs"):
                entries = run_payload.get(key)
                if isinstance(entries, list):
                    for entry in entries:
                        if isinstance(entry, dict) and entry.get("date"):
                            run_dates.append(str(entry["date"])[:10])
                        elif isinstance(entry, str) and len(entry) >= 10:
                            run_dates.append(entry[:10])
            items.append(
                MaterialItem(
                    source_id="health_runs",
                    time=query.start_date.isoformat(),
                    source="Garmin 手表 · 运动",
                    title="跑步与运动",
                    summary=_excerpt("；".join(summary_parts), 240),
                    href="/health",
                    object_id="runs",
                    tags=("sport", "health"),
                    stage=STAGE_EXTERNAL_INPUT,
                    detail="\n".join(detail_lines),
                    metadata={
                        "runs": run_payload,
                        "explicit_kind": "garmin_run",
                        "garmin_run": True,
                        "run_dates": sorted(set(run_dates)),
                    },
                )
            )
        return items


class WeekMetricsMaterialProvider:
    spec = MaterialSpec(
        id="metrics",
        title="周指标",
        description="周计划指标（体重、跑步里程与次数、力量次数、工作天数等）。",
        tags=("metrics",),
        stage=STAGE_SELF_OUTPUT,
        order=80,
    )

    async def collect(self, query: MaterialQuery) -> list[MaterialItem]:
        if query.database is None or str(query.period.get("kind") or "") != "week":
            return []
        from task_center.services import planner_metrics

        try:
            metrics = await planner_metrics.resolve_week_metrics(
                query.database,
                query.start_date,
                actor=query.actor,
                owner_id=query.owner_id,
            )
        except Exception:
            return []
        parts: list[str] = []
        labels = {
            "weight_kg": "体重",
            "run_km": "跑步里程",
            "run_count": "跑步次数",
            "strength_count": "力量次数",
            "commute_km": "上班行程",
            "work_days": "工作天数",
        }
        units = {
            "weight_kg": "kg",
            "run_km": "km",
            "run_count": "次",
            "strength_count": "次",
            "commute_km": "km",
            "work_days": "天",
        }
        for key, value in metrics.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            if key == "previous_weight_kg":
                continue
            label = labels.get(key)
            if not label:
                continue
            parts.append(f"{label} {round(float(value), 2):g} {units.get(key, '')}".rstrip())
        if not parts:
            return []
        summary = "；".join(parts)
        return [
            MaterialItem(
                source_id="metrics_week",
                time=query.start_date.isoformat(),
                source="周计划指标",
                title="本周数据",
                summary=_excerpt(summary, 220),
                href=f"/planner?week={quote(week_label(query.start_date))}",
                object_id="week_metrics",
                tags=("metrics", "health", "sport"),
                stage=STAGE_SELF_OUTPUT,
                detail=summary,
                metadata={"metrics": metrics},
            )
        ]


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _fmt_num(value: float | None) -> str:
    if value is None:
        return "未记录"
    return f"{value:.1f}".rstrip("0").rstrip(".")


def _aggregate_daily(daily_dir: Path, start: date, end: date) -> dict[str, Any]:
    if not daily_dir.is_dir():
        return {}
    days: list[dict[str, Any]] = []
    cursor = start
    while cursor <= end:
        path = daily_dir / f"{cursor.isoformat()}.json"
        if path.is_file():
            try:
                import json

                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                days.append(raw)
        cursor += timedelta(days=1)
    if not days:
        return {}

    def _avg(path: tuple[str, ...]) -> float | None:
        values: list[float] = []
        for day in days:
            current: Any = day
            for key in path:
                if not isinstance(current, dict):
                    current = None
                    break
                current = current.get(key)
            number = _num(current)
            if number is not None:
                values.append(number)
        return sum(values) / len(values) if values else None

    sleep_values = [
        _num((d.get("sleep") or {}).get("total_minutes"))
        for d in days
        if isinstance(d.get("sleep"), dict)
    ]
    sleep_present = [v for v in sleep_values if v is not None]
    deep_values = [
        _num((d.get("sleep") or {}).get("deep_minutes"))
        for d in days
        if isinstance(d.get("sleep"), dict)
    ]
    rem_values = [
        _num((d.get("sleep") or {}).get("rem_minutes"))
        for d in days
        if isinstance(d.get("sleep"), dict)
    ]
    body_mins = [
        _num((d.get("body_battery") or {}).get("min"))
        for d in days
        if isinstance(d.get("body_battery"), dict)
    ]
    body_maxs = [
        _num((d.get("body_battery") or {}).get("max"))
        for d in days
        if isinstance(d.get("body_battery"), dict)
    ]
    loads = [
        _num((d.get("training_status") or {}).get("weekly_load"))
        for d in days
        if isinstance(d.get("training_status"), dict)
    ]
    result: dict[str, Any] = {}
    if sleep_present:
        result["sleep"] = {
            "avg_total_minutes": sum(sleep_present) / len(sleep_present),
            "avg_deep_minutes": (
                sum(v for v in deep_values if v is not None)
                / max(1, len([v for v in deep_values if v is not None]))
            ),
            "avg_rem_minutes": (
                sum(v for v in rem_values if v is not None)
                / max(1, len([v for v in rem_values if v is not None]))
            ),
        }
    if body_mins or body_maxs:
        mins = [v for v in body_mins if v is not None]
        maxs = [v for v in body_maxs if v is not None]
        result["body_battery"] = {
            "avg_max": sum(maxs) / len(maxs) if maxs else None,
            "avg_min": sum(mins) / len(mins) if mins else None,
            "week_min": min(mins) if mins else None,
        }
    if any(v is not None for v in loads):
        vals = [v for v in loads if v is not None]
        result["training_status"] = {
            "weekly_load_total": sum(vals),
            "vo2_max_latest": _avg(("training_status", "vo2_max")),
            "fitness_age_latest": _avg(("training_status", "fitness_age")),
        }
    return result


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        output: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text:
                output.append(text)
        return output
    return []


def _section_lines(markdown: str, titles: tuple[str, ...]) -> list[str]:
    lines = str(markdown or "").splitlines()
    collected: list[str] = []
    current = ""
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("## "):
            current = stripped[3:].strip()
            continue
        if current in titles and stripped:
            text = stripped
            if text.startswith(("- ", "* ")):
                text = text[2:].strip()
            text = re.sub(r"^\[\d+\]\s*", "", text)
            if text and text not in (EXTRA_SECTION_TITLE,):
                collected.append(text)
    return collected


__all__ = [
    "CapturesMaterialProvider",
    "CardsMaterialProvider",
    "FilesMaterialProvider",
    "GarminHealthMaterialProvider",
    "LinksMaterialProvider",
    "PeriodContextMaterialProvider",
    "RunsMaterialProvider",
    "SupplementsMaterialProvider",
    "WeekMetricsMaterialProvider",
]
