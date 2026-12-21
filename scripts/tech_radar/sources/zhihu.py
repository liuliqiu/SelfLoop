"""Zhihu hot list source."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..http import HttpClient, HttpStatusError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, render_table, source_header, strip_html, truncate

URL = "https://api.zhihu.com/topstory/hot-lists/total?limit=50"

META = SourceMeta(
    key="zhihu",
    label="知乎热榜",
    url=URL,
    method="GET",
    notes="公开热榜接口；必要时可配置 cookie",
)

_HEAT_RE = re.compile(r"([\d.]+)\s*(万|亿)?\s*热度")


class ZhihuSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now
        headers = {
            "Accept": "application/json",
            "Referer": "https://www.zhihu.com/hot",
        }
        if settings.zhihu_cookie:
            headers["Cookie"] = settings.zhihu_cookie
        try:
            response = client.request("GET", URL, headers=headers)
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            hint = "（可配置 TECH_RADAR_ZHIHU_COOKIE）" if status == 403 else ""
            raise SourceError(self.meta.key, f"HTTP {status}{hint}") from exc
        payload = json_object(response)
        items = parse_payload(payload)
        warnings = ("知乎热榜暂无条目",) if not items else ()
        return FetchResult(items=tuple(items), warnings=warnings)

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        rows: list[list[str]] = []
        for index, item in enumerate(result.items, start=1):
            extra = item.extra
            heat_text = str(
                extra.get("heat_text") or (item.score if item.score is not None else "-")
            )
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    escape_md(heat_text),
                    escape_md(truncate(item.summary, 120)),
                ]
            )
        return (
            source_header(
                self.meta,
                fetched_at=fetched_at,
                raw_paths=raw_paths,
                item_count=len(result.items),
                warnings=result.warnings,
            )
            + "\n"
            + render_table(["#", "标题", "热度", "摘要"], rows)
        )


def parse_payload(payload: Mapping[str, Any]) -> list[RawItem]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    items: list[RawItem] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        target = raw.get("target")
        if not isinstance(target, dict):
            continue
        target_id = str(target.get("id") or "").strip()
        title = str(target.get("title") or "").strip()
        if not target_id or not title:
            continue
        target_type = str(target.get("type") or "question")
        url = _target_url(target_id, target_type)
        excerpt = strip_html(str(target.get("excerpt") or ""))
        author_raw = target.get("author")
        author = str(author_raw.get("name") or "").strip() if isinstance(author_raw, dict) else ""
        heat_text = str(raw.get("detail_text") or "").strip()
        heat = _parse_heat(heat_text)
        created = _int_or_none(target.get("created"))
        published = datetime.fromtimestamp(created, tz=UTC) if created and created > 0 else None
        items.append(
            RawItem(
                source=META.key,
                external_id=target_id,
                title=title,
                url=url,
                summary=excerpt,
                author=author or None,
                language="zh",
                tags=("知乎热榜", target_type),
                score=heat,
                score_label="热榜热度",
                published_at=published,
                extra={
                    "heat_text": heat_text,
                    "answer_count": _int_or_none(target.get("answer_count")),
                    "follower_count": _int_or_none(target.get("follower_count")),
                    "score_display": heat_text
                    or (f"热榜热度 {heat:,}" if heat is not None else "-"),
                },
            )
        )
    return items


def _target_url(target_id: str, target_type: str) -> str:
    if target_type == "article":
        return f"https://zhuanlan.zhihu.com/p/{target_id}"
    if target_type == "zvideo":
        return f"https://www.zhihu.com/zvideo/{target_id}"
    return f"https://www.zhihu.com/question/{target_id}"


def _parse_heat(value: str) -> int | None:
    match = _HEAT_RE.search(value)
    if match is None:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    multiplier = 10000 if match.group(2) == "万" else 100000000 if match.group(2) == "亿" else 1
    return int(number * multiplier)


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
