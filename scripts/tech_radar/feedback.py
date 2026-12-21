"""Click feedback from previous report links."""

from __future__ import annotations

from collections import defaultdict

from .link_proxy import LinkProxyClient, LinkProxyError
from .report_types import CategoryFeedback, FeedbackTrace, HistoryEntry, HistoryTrace
from .taxonomy import Taxonomy
from .urls import canonicalize_url, title_key


def build_feedback(
    client: LinkProxyClient | None,
    history: HistoryTrace,
    taxonomy: Taxonomy,
    *,
    weeks: int = 12,
    weight: float = 0.15,
) -> FeedbackTrace:
    if client is None:
        return FeedbackTrace(available=False, error="未启用 Task Center 链接代理")
    selected_weeks = history.weeks[-weeks:] if weeks > 0 else history.weeks
    feedback = FeedbackTrace(available=True, weeks=list(selected_weeks))
    if not selected_weeks:
        return feedback

    selected_by_category: dict[str, int] = defaultdict(int)
    for entry in history.entries.values():
        if entry.week in selected_weeks and entry.category:
            selected_by_category[entry.category] += 1

    clicks_by_category: dict[str, int] = defaultdict(int)
    top: list[dict[str, object]] = []
    unmatched: list[dict[str, object]] = []
    try:
        for week in selected_weeks:
            for link in client.list_links(source=f"tech-radar/{week}"):
                url = str(link.get("url") or "")
                title = str(link.get("title") or "")
                clicks = int(link.get("click_count") or 0)
                if not url:
                    continue
                matched = _lookup(history, url, title)
                if matched is None:
                    unmatched.append({"week": week, "url": url, "title": title, "clicks": clicks})
                    continue
                if matched.category:
                    clicks_by_category[matched.category] += clicks
                top.append(
                    {
                        "week": week,
                        "url": url,
                        "title": title or matched.title,
                        "clicks": clicks,
                        "category": matched.category,
                    }
                )
    except LinkProxyError as exc:
        return FeedbackTrace(
            available=False,
            weeks=list(selected_weeks),
            error=str(exc),
        )

    ctr_by_category: dict[str, float] = {}
    for key in set(selected_by_category) | set(clicks_by_category):
        selected = selected_by_category.get(key, 0)
        clicks = clicks_by_category.get(key, 0)
        ctr_by_category[key] = (clicks / selected) if selected else 0.0
    positive = [value for value in ctr_by_category.values() if value > 0]
    mean = sum(positive) / len(positive) if positive else 0.0
    categories: list[CategoryFeedback] = []
    for key in sorted(set(selected_by_category) | set(clicks_by_category)):
        selected = selected_by_category.get(key, 0)
        clicks = clicks_by_category.get(key, 0)
        ctr = ctr_by_category[key]
        boost = 1.0
        if mean > 0 and selected:
            ratio = ctr / mean
            boost = round(max(0.85, min(1.15, 1.0 + weight * (ratio - 1.0))), 4)
        categories.append(
            CategoryFeedback(
                key=key,
                label=taxonomy.label(key),
                clicks=clicks,
                selected=selected,
                ctr=round(ctr, 4),
                boost=boost,
            )
        )
    feedback.categories = categories
    feedback.total_clicks = sum(clicks_by_category.values())
    feedback.top_items = sorted(top, key=lambda item: -int(str(item["clicks"])))[:10]
    feedback.unmatched = sorted(unmatched, key=lambda item: -int(str(item["clicks"])))[:10]
    return feedback


def feedback_boost(feedback: FeedbackTrace | None, category: str) -> float:
    if feedback is None or not feedback.available:
        return 1.0
    for entry in feedback.categories:
        if entry.key == category:
            return entry.boost
    return 1.0


def _lookup(history: HistoryTrace, url: str, title: str) -> HistoryEntry | None:
    canonical = canonicalize_url(url)
    if canonical and canonical in history.entries:
        return history.entries[canonical]
    key = title_key(title)
    if key and key in history.by_title:
        return history.by_title[key]
    return None
