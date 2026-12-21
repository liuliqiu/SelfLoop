"""AI Index weekly hot papers source."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, cast

from ..config import Settings
from ..http import HttpClient, HttpStatusError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, escape_md, md_link, source_header, strip_html, truncate

URL = "https://index.shlab.org.cn/api/v2/paper/list"
PAGE_SIZE = 20
MAX_PAGES = 3

META = SourceMeta(
    key="ai_index",
    label="AI Index",
    url=URL,
    method="POST",
    notes="本周热门论文，sort_cycle=week、sort_type=total_index",
)


class AiIndexSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del now, settings
        items: list[RawItem] = []
        warnings: list[str] = []
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            if page == 1:
                payload = self._request_page(client, page)
            else:
                try:
                    payload = self._request_page(client, page)
                except SourceError as exc:
                    warnings.append(f"第 {page} 页失败：{exc.message}")
                    break
            page_items = parse_payload(payload)
            for item in page_items:
                if item.external_id in seen:
                    continue
                seen.add(item.external_id)
                items.append(item)
            if len(page_items) < PAGE_SIZE:
                break
        if not items and not warnings:
            warnings.append("本周榜单暂无论文")
        return FetchResult(items=tuple(items), warnings=tuple(warnings))

    def _request_page(self, client: HttpClient, page: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            "page": page,
            "size": PAGE_SIZE,
            "query": "",
            "journal_name": [],
            "domains": [],
            "sub_domains": [],
            "conferences": [],
            "award_list": [],
            "author_ids": [],
            "sort_type": "total_index",
            "sort_cycle": "week",
        }
        try:
            response = client.request(
                "POST",
                URL,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Origin": "https://index.shlab.org.cn",
                    "Referer": "https://index.shlab.org.cn/paper",
                },
                json_body=body,
            )
        except HttpStatusError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"第 {page} 页 HTTP {status}") from exc
        payload = json_object(response)
        if payload.get("code") not in (0, None):
            message = payload.get("msg") or payload.get("code")
            raise SourceError(self.meta.key, f"接口返回错误：{message}")
        return payload

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        lines = [
            source_header(
                self.meta,
                fetched_at=fetched_at,
                raw_paths=raw_paths,
                item_count=len(result.items),
                warnings=result.warnings,
            )
        ]
        for index, item in enumerate(result.items, start=1):
            lines.append(f"## {index}. {md_link(item.title, item.url)}")
            lines.append("")
            if item.author:
                lines.append(f"- 作者：{escape_md(item.author)}")
            if item.published_at:
                lines.append(f"- 发表：{item.published_at.date().isoformat()}")
            lines.append(f"- 本周热度：{item.score if item.score is not None else '-'}")
            if item.tags:
                lines.append(f"- 标签：{escape_md('、'.join(item.tags))}")
            if item.summary:
                lines.append(f"- 摘要：{escape_md(truncate(item.summary, 500))}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def parse_payload(payload: Mapping[str, Any]) -> list[RawItem]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    items_raw = data.get("list")
    if not isinstance(items_raw, list):
        return []
    items: list[RawItem] = []
    for raw in items_raw:
        if not isinstance(raw, dict):
            continue
        paper_id = str(raw.get("paper_id") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not paper_id or not title:
            continue
        authors_raw = raw.get("authors")
        authors: list[str] = []
        if isinstance(authors_raw, list):
            for author in authors_raw:
                if isinstance(author, dict):
                    name = str(author.get("display_name") or "").strip()
                    if name:
                        authors.append(name)
        author_text = ", ".join(authors[:3])
        if len(authors) > 3:
            author_text += " 等"
        domains = _string_list(raw.get("domains"))
        sub_domains = _string_list(raw.get("sub_domains"))
        strategic_tags = _string_list(raw.get("strategic_tags"))
        tags = tuple(dict.fromkeys(["ai_index", *domains, *sub_domains, *strategic_tags]))
        stats = raw.get("index_stats")
        score: int | None = None
        if isinstance(stats, dict):
            score = _int_or_none(stats.get("total_index"))
        if score is None:
            score = _int_or_none(raw.get("total_index"))
        url = str(
            raw.get("landing_page_url") or raw.get("pdf_url") or "https://index.shlab.org.cn/paper"
        )
        summary = strip_html(str(raw.get("abstract") or ""))
        items.append(
            RawItem(
                source=META.key,
                external_id=paper_id,
                title=title,
                url=url,
                summary=summary,
                author=author_text or None,
                tags=tags,
                score=score,
                score_label="本周热度",
                published_at=_parse_date(raw.get("pub_date")),
                extra={
                    "authors": authors,
                    "institutions": _string_list(raw.get("institutions")),
                    "citation_count": _int_or_none(raw.get("cited_by_count")),
                    "pdf_url": raw.get("pdf_url"),
                    "journal_name": raw.get("journal_name"),
                    "index_stats": stats if isinstance(stats, dict) else {},
                    "score_display": f"本周热度 {score:,}" if score is not None else "-",
                },
            )
        )
    return items


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            parsed_date = date.fromisoformat(text)
            return datetime.combine(parsed_date, time.min, tzinfo=UTC)
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _as_mapping(value: object) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, dict) else {}
