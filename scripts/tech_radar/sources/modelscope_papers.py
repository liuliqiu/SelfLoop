"""ModelScope paper-list source."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from ..config import Settings
from ..http import HttpClient, HttpError, json_object
from ..models import FetchResult, RawItem, SourceMeta
from .base import SourceError, strip_html
from .paper_common import render_paper_markdown

API_URL = "https://modelscope.cn/api/v1/papers"
PAGE_SIZE = 50
MAX_AGE_DAYS = 14

META = SourceMeta(
    key="modelscope_papers",
    label="ModelScope Papers",
    url="https://modelscope.cn/papers",
    method="GET",
    notes="论文列表前 50 条，过滤 14 天前旧条目",
)


class ModelScopePapersSource:
    meta = META

    def fetch(
        self,
        client: HttpClient,
        *,
        now: datetime,
        settings: Settings,
    ) -> FetchResult:
        del settings
        query = urlencode({"PageNumber": 1, "PageSize": PAGE_SIZE})
        try:
            response = client.request(
                "GET",
                f"{API_URL}?{query}",
                headers={"Accept": "application/json"},
            )
        except HttpError as exc:
            status = exc.response.status if exc.response is not None else "?"
            raise SourceError(self.meta.key, f"HTTP {status}") from exc
        payload = json_object(response)
        if payload.get("Code") not in (200, None) or payload.get("Success") is False:
            message = payload.get("Message") or payload.get("Code")
            raise SourceError(self.meta.key, f"接口返回错误：{message}")
        items = parse_payload(payload, now=now)
        warnings = ("论文列表中没有最近 14 天的条目",) if not items else ()
        return FetchResult(items=tuple(items), warnings=warnings)

    def render_markdown(
        self,
        result: FetchResult,
        *,
        fetched_at: datetime,
        raw_paths: Sequence[Path],
    ) -> str:
        return render_paper_markdown(
            self.meta,
            result,
            fetched_at=fetched_at,
            raw_paths=raw_paths,
        )


def parse_payload(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> list[RawItem]:
    data = payload.get("Data")
    if not isinstance(data, dict):
        return []
    papers_raw = data.get("Papers")
    if not isinstance(papers_raw, list):
        return []
    cutoff = now - timedelta(days=MAX_AGE_DAYS) if now is not None else None
    items: list[RawItem] = []
    for raw in papers_raw:
        if not isinstance(raw, dict):
            continue
        paper_id = str(raw.get("Id") or "").strip()
        arxiv_id = str(raw.get("ArxivId") or "").strip()
        external_id = arxiv_id or paper_id
        title = str(raw.get("Title") or "").strip()
        if not external_id or not title:
            continue
        published_at = _parse_datetime(raw.get("PublishDate"))
        if cutoff is not None and published_at is not None and published_at < cutoff:
            continue
        authors = _split_authors(str(raw.get("Authors") or ""))
        author_text = ", ".join(authors[:3])
        if len(authors) > 3:
            author_text += " 等"
        summary = strip_html(str(raw.get("AbstractCn") or raw.get("AbstractEn") or ""))
        tags = tuple(
            dict.fromkeys(
                [
                    "modelscope_papers",
                    *_string_list(raw.get("Type")),
                    *_split_domains(str(raw.get("ModelDomain") or "")),
                ]
            )
        )
        modelscope_url = f"https://modelscope.cn/papers/{paper_id}" if paper_id else META.url
        url = str(raw.get("ArxivUrl") or "").strip() or modelscope_url
        items.append(
            RawItem(
                source=META.key,
                external_id=external_id,
                title=title,
                url=url,
                summary=summary,
                author=author_text or None,
                tags=tags,
                score=_int_or_none(raw.get("ImpactScore")),
                score_label="影响力",
                published_at=published_at,
                extra={
                    "rank": len(items) + 1,
                    "arxiv_id": arxiv_id or None,
                    "pdf_url": str(raw.get("PdfUrl") or "").strip() or None,
                    "modelscope_url": modelscope_url,
                    "star": _float_or_none(raw.get("Star")),
                    "innovation_score": _int_or_none(raw.get("InnovationScore")),
                    "technical_depth_score": _int_or_none(raw.get("TechnicalDepthScore")),
                    "model_name": str(raw.get("ModelName") or "").strip() or None,
                    "model_domain": [
                        domain for domain in _split_domains(str(raw.get("ModelDomain") or ""))
                    ],
                    "code_link": str(raw.get("CodeLink") or "").strip() or None,
                },
            )
        )
    return items


def _split_authors(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[,，]", value) if part.strip()]


def _split_domains(value: str) -> list[str]:
    return [part.strip() for part in re.split(r"[、,，]", value) if part.strip()]


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _float_or_none(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None
