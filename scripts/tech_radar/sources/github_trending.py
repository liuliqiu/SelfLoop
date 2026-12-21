"""GitHub Trending weekly source."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from ..config import Settings
from ..http import HttpClient, HttpStatusError
from ..models import FetchResult, RawItem, SourceMeta
from .base import (
    SourceError,
    escape_md,
    md_link,
    render_table,
    source_header,
    strip_html,
)

ARTICLE_RE = re.compile(r'<article class="Box-row">(.*?)</article>', re.DOTALL)
H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.DOTALL)
HREF_RE = re.compile(r'href="(/[^"/]+/[^"/]+)"')
DESC_RE = re.compile(r'<p[^>]*class="[^"]*col-9[^"]*"[^>]*>(.*?)</p>', re.DOTALL)
LANG_RE = re.compile(r'itemprop="programmingLanguage">([^<]+)<')
STARS_RE = re.compile(r'href="/[^"]+/stargazers"[^>]*>.*?([\d,]+)</a>', re.DOTALL)
FORKS_RE = re.compile(r'href="/[^"]+/forks"[^>]*>.*?([\d,]+)</a>', re.DOTALL)
WEEK_STARS_RE = re.compile(r"([\d,]+)\s+stars this week", re.DOTALL)

META = SourceMeta(
    key="github_trending",
    label="GitHub Trending",
    url="https://github.com/trending?since=weekly",
    method="GET",
    notes="本周最活跃仓库；HTML 解析",
)


class GithubTrendingSource:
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
            response = client.request("GET", self.meta.url, headers={"Accept": "text/html"})
        except HttpStatusError as exc:
            status = exc.response.status if exc.response else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        items = parse_html(response.text)
        if not items:
            raise SourceError(self.meta.key, "页面中没有找到 trending 项目，HTML 结构可能已变化")
        return FetchResult(items=tuple(items))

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
            rows.append(
                [
                    str(index),
                    md_link(item.title, item.url),
                    escape_md(item.language or "-"),
                    str(extra.get("stars_this_week") or "-"),
                    str(extra.get("stars") or "-"),
                    escape_md(item.summary),
                ]
            )
        header = source_header(
            self.meta,
            fetched_at=fetched_at,
            raw_paths=raw_paths,
            item_count=len(result.items),
            warnings=result.warnings,
        )
        return (
            header
            + "\n"
            + render_table(["#", "仓库", "语言", "本周 stars", "总 stars", "描述"], rows)
        )


def parse_html(content: str) -> list[RawItem]:
    items: list[RawItem] = []
    for block in ARTICLE_RE.findall(content):
        h2 = H2_RE.search(block)
        if h2 is None:
            continue
        href = HREF_RE.search(h2.group(1))
        if href is None:
            continue
        repo = href.group(1).strip("/")
        description = ""
        desc_match = DESC_RE.search(block)
        if desc_match is not None:
            description = strip_html(desc_match.group(1))
        language_match = LANG_RE.search(block)
        language = language_match.group(1).strip() if language_match is not None else None
        stars_match = STARS_RE.search(block)
        forks_match = FORKS_RE.search(block)
        week_match = WEEK_STARS_RE.search(block)
        total_stars = _number(stars_match.group(1)) if stars_match else None
        forks = _number(forks_match.group(1)) if forks_match else None
        week_stars = _number(week_match.group(1)) if week_match else None
        score = week_stars if week_stars is not None else total_stars
        score_label = "本周新增 stars" if week_stars is not None else "总 stars"
        tags = ["github"]
        if language:
            tags.append(language)
        items.append(
            RawItem(
                source=META.key,
                external_id=repo,
                title=repo,
                url=f"https://github.com/{repo}",
                summary=description,
                language=language,
                tags=tuple(tags),
                score=score,
                score_label=score_label,
                extra={
                    "stars": total_stars,
                    "forks": forks,
                    "stars_this_week": week_stars,
                    "score_display": (
                        f"本周新增 stars {week_stars:,}"
                        if week_stars is not None
                        else (f"总 stars {total_stars:,}" if total_stars is not None else "-")
                    ),
                },
            )
        )
    return items


def _number(value: str) -> int | None:
    try:
        return int(value.replace(",", ""))
    except ValueError:
        return None
