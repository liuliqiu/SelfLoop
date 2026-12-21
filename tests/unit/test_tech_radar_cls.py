from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.pipeline import run_source
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.cls import URL, ClsSource, parse_page
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_text,
    make_response,
    make_settings,
    now_for_tests,
)

NOW = now_for_tests()
WEEK = "2026-W46"


def _html(name: str) -> HttpResponse:
    return make_response(
        fixture_text(name).encode("utf-8"),
        url=URL,
        content_type="text/html; charset=utf-8",
    )


def test_cls_parse_hot_articles() -> None:
    items = parse_page(fixture_text("cls.html"), now=NOW)
    assert len(items) == 2
    first = items[0]
    assert first.source == "cls"
    assert first.external_id == "1001"
    assert first.title == "央行开展公开市场操作，资金面保持平稳"
    assert first.url == "https://www.cls.cn/detail/1001"
    assert first.author == "财联社 张三"
    assert "逆回购" in first.summary
    assert first.score == 12345
    assert first.score_label == "阅读量"
    assert first.published_at == datetime(2026, 11, 15, 1, 0, tzinfo=UTC)
    assert first.tags == ("财联社", "财经")
    assert first.extra["rank"] == 1
    assert first.extra["score_display"] == "阅读量 12,345"
    assert items[1].external_id == "1002"


def test_cls_fetch_and_markdown(tmp_path: Path) -> None:
    client = FakeHttpClient([_html("cls.html")])
    result = ClsSource().fetch(client, now=NOW, settings=make_settings(tmp_path))
    assert len(result.items) == 2
    assert result.warnings == ()
    assert client.calls[0][1] == URL
    markdown = ClsSource().render_markdown(result, fetched_at=NOW, raw_paths=())
    assert "央行开展公开市场操作" in markdown
    assert "| 1 |" in markdown
    assert "12345" in markdown


def test_cls_fetch_empty_is_warning(tmp_path: Path) -> None:
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"hotArticleData":[]}}}</script>'
    )
    client = FakeHttpClient([make_response(html.encode(), url=URL, content_type="text/html")])
    result = ClsSource().fetch(client, now=NOW, settings=make_settings(tmp_path))
    assert result.items == ()
    assert result.warnings


def test_cls_missing_next_data_is_source_error() -> None:
    with pytest.raises(SourceError, match="__NEXT_DATA__"):
        parse_page("<html>changed</html>", now=NOW)


def test_cls_pipeline_saves_source_week(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "cls",
        settings=settings,
        taxonomy=taxonomy,
        client=FakeHttpClient([_html("cls.html")]),
        now=NOW,
    )
    assert summary.status == "success"
    assert summary.item_count == 2
    assert summary.raw_paths
    assert summary.markdown_path is not None
    with RadarStore(settings.database_path) as store:
        assert len(store.weekly_items(WEEK)) == 2
