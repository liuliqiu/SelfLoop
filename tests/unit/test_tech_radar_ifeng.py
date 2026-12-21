from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.pipeline import run_source
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.ifeng import URL, IfengSource, parse_page
from scripts.tech_radar.storage import RadarStore
from scripts.tech_radar.taxonomy import load_taxonomy
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_text,
    make_response,
    make_settings,
    now_for_tests,
)

TZ = ZoneInfo("Asia/Shanghai")
NOW = now_for_tests()
WEEK = "2026-W46"


def _html(name: str) -> HttpResponse:
    return make_response(
        fixture_text(name).encode("utf-8"),
        url=URL,
        content_type="text/html; charset=utf-8",
    )


def test_ifeng_parse_news_stream() -> None:
    items = parse_page(fixture_text("ifeng.html"), now=NOW, tz=TZ)
    assert len(items) == 2
    first = items[0]
    assert first.source == "ifeng"
    assert first.external_id == "ifeng001"
    assert first.title == "金价新低，投资者关注美联储政策"
    assert first.url == "https://finance.ifeng.com/c/ifeng001"
    assert first.score is None
    assert first.score_label == "资讯流"
    assert first.published_at == datetime(2026, 11, 15, 1, 0, tzinfo=UTC)
    assert first.tags == ("凤凰网", "财经")
    assert first.extra["rank"] == 1
    assert first.extra["score_display"] == "财经首页第 1 条"
    assert items[1].external_id == "ifeng002"


def test_ifeng_fetch_and_markdown(tmp_path: Path) -> None:
    client = FakeHttpClient([_html("ifeng.html")])
    result = IfengSource().fetch(client, now=NOW, settings=make_settings(tmp_path))
    assert len(result.items) == 2
    assert result.warnings == ()
    assert client.calls[0][1] == URL
    markdown = IfengSource().render_markdown(result, fetched_at=NOW, raw_paths=())
    assert "金价新低" in markdown
    assert "| 1 |" in markdown


def test_ifeng_fetch_empty_is_warning(tmp_path: Path) -> None:
    html = 'var allData = {"newsData":[]};'
    client = FakeHttpClient([make_response(html.encode(), url=URL, content_type="text/html")])
    result = IfengSource().fetch(client, now=NOW, settings=make_settings(tmp_path))
    assert result.items == ()
    assert result.warnings


def test_ifeng_missing_news_data_is_source_error() -> None:
    with pytest.raises(SourceError, match="newsData"):
        parse_page("<html>changed</html>", now=NOW, tz=TZ)


def test_ifeng_pipeline_saves_source_week(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    summary = run_source(
        "ifeng",
        settings=settings,
        taxonomy=taxonomy,
        client=FakeHttpClient([_html("ifeng.html")]),
        now=NOW,
    )
    assert summary.status == "success"
    assert summary.item_count == 2
    assert summary.raw_paths
    assert summary.markdown_path is not None
    with RadarStore(settings.database_path) as store:
        assert len(store.weekly_items(WEEK)) == 2
