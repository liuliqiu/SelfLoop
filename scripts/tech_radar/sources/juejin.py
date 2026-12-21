"""Juejin hot article rank source."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..http import HttpClient, HttpStatusError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, render_table, source_header

URL = "https://api.juejin.cn/content_api/v1/content/article_rank?category_id=1&type=hot"

CATEGORY_NAMES: dict[str, str] = {
    "6809637769959178254": "后端",
    "6809637767543259144": "前端",
    "6809635626879549454": "Android",
    "6809635626661445640": "iOS",
    "6809637773935378440": "人工智能",
    "6809637771511070734": "开发工具",
    "6809637776263217160": "代码人生",
    "6809637772874219534": "阅读",
}

META = SourceMeta(
    key="juejin",
    label="稀土掘金",
    url=URL,
    method="GET",
    notes="综合热榜，category_id=1",
)


class JuejinSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now, settings
        try:
            response = client.request(
                "GET",
                URL,
                headers={"Accept": "application/json", "Referer": "https://juejin.cn/"},
            )
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        payload = json_object(response)
        if payload.get("err_no") not in (0, None):
            raise SourceError(self.meta.key, f"接口返回错误：{payload.get('err_msg')}")
        items = parse_payload(payload)
        warnings = ("热榜暂无文章",) if not items else ()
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
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    escape_md(item.author or "-"),
                    escape_md(item.tags[0] if item.tags else "-"),
                    str(item.score if item.score is not None else "-"),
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
            + render_table(["#", "标题", "作者", "分类", "热榜热度"], rows)
        )


def parse_payload(payload: Mapping[str, Any]) -> list[RawItem]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    items: list[RawItem] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        content = raw.get("content")
        if not isinstance(content, dict):
            continue
        content_id = str(content.get("content_id") or "").strip()
        title = str(content.get("title") or "").strip()
        if not content_id or not title:
            continue
        category_id = str(content.get("category_id") or "")
        category_name = CATEGORY_NAMES.get(category_id, category_id or "综合")
        author_raw = raw.get("author")
        author = str(author_raw.get("name") or "").strip() if isinstance(author_raw, dict) else ""
        counter = raw.get("content_counter")
        hot_rank = _int_or_none(counter.get("hot_rank")) if isinstance(counter, dict) else None
        view = _int_or_none(counter.get("view")) if isinstance(counter, dict) else None
        like = _int_or_none(counter.get("like")) if isinstance(counter, dict) else None
        comment_count = (
            _int_or_none(counter.get("comment_count")) if isinstance(counter, dict) else None
        )
        brief = str(content.get("brief") or "").strip()
        items.append(
            RawItem(
                source=META.key,
                external_id=content_id,
                title=title,
                url=f"https://juejin.cn/post/{content_id}",
                summary=brief,
                author=author or None,
                tags=(category_name, "掘金"),
                score=hot_rank,
                score_label="热榜热度",
                extra={
                    "view": view,
                    "like": like,
                    "comment_count": comment_count,
                    "category_id": category_id,
                    "score_display": f"热榜热度 {hot_rank:,}" if hot_rank is not None else "-",
                },
            )
        )
    return items


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
