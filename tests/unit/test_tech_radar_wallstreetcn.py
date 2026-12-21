from __future__ import annotations

from pathlib import Path

import pytest
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.wallstreetcn import (
    API_URL,
    META,
    WallstreetcnSource,
    parse_payload,
)
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_json,
    make_settings,
    now_for_tests,
    response_json,
)


def test_wallstreetcn_parse() -> None:
    items = parse_payload(fixture_json("wallstreetcn.json"))
    assert len(items) == 2
    first = items[0]
    assert first.source == "wallstreetcn"
    assert first.external_id == "3785952"
    assert first.title == "谁对黄仁勋“下黑手”？鲁比奥还是Anthropic？"
    assert first.url == "https://wallstreetcn.com/articles/3785952"
    assert first.author == "鲍奕龙"
    assert first.score is None
    assert first.score_label == "最多阅读榜"
    assert first.extra["rank"] == 1
    assert first.extra["score_display"] == "最多阅读榜第 1 位"
    assert first.published_at is not None
    assert first.tags[:3] == ("华尔街见闻", "全球市场", "财经")
    assert "AI" in first.tags
    assert "美股" in first.tags

    second = items[1]
    assert second.external_id == "3785940"
    assert second.url == "https://wallstreetcn.com/articles/3785940"
    assert second.author == "张雅琦"
    assert second.extra["source_name"] == "新华社"
    assert second.extra["is_paid"] is True
    assert "付费" in second.tags
    assert "<p>" not in second.summary
    assert "美股" in second.summary


def test_wallstreetcn_fetch(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    client = FakeHttpClient([response_json(fixture_json("wallstreetcn.json"), url=API_URL)])
    result = WallstreetcnSource().fetch(client, now=now_for_tests(), settings=settings)
    assert len(result.items) == 2
    assert result.warnings == ()
    assert client.calls[0][0] == "GET"
    assert client.calls[0][1] == API_URL
    assert META.key == "wallstreetcn"


def test_wallstreetcn_empty_list_is_warning(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    payload = {"code": 20000, "data": {"items": []}}
    client = FakeHttpClient([response_json(payload, url=API_URL)])
    result = WallstreetcnSource().fetch(client, now=now_for_tests(), settings=settings)
    assert result.items == ()
    assert result.warnings


def test_wallstreetcn_api_error_is_source_error(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    payload = {"code": 50000, "message": "榜单服务不可用"}
    client = FakeHttpClient([response_json(payload, url=API_URL)])
    with pytest.raises(SourceError, match="榜单服务不可用"):
        WallstreetcnSource().fetch(client, now=now_for_tests(), settings=settings)
