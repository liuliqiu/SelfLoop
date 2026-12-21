from __future__ import annotations

from datetime import UTC, datetime

import pytest
from scripts.tech_radar.sources.ai_index import parse_payload as parse_ai_index
from scripts.tech_radar.sources.base import SourceError
from scripts.tech_radar.sources.cool_papers import (
    CoolPapersSource,
)
from scripts.tech_radar.sources.cool_papers import (
    parse_html as parse_cool_papers,
)
from scripts.tech_radar.sources.github_trending import parse_html
from scripts.tech_radar.sources.hacker_news import parse_payload as parse_hn
from scripts.tech_radar.sources.huggingface_papers import (
    HuggingFacePapersSource,
)
from scripts.tech_radar.sources.huggingface_papers import (
    parse_payload as parse_hf_papers,
)
from scripts.tech_radar.sources.juejin import parse_payload as parse_juejin
from scripts.tech_radar.sources.modelscope_papers import (
    ModelScopePapersSource,
)
from scripts.tech_radar.sources.modelscope_papers import (
    parse_payload as parse_modelscope_papers,
)
from scripts.tech_radar.sources.product_hunt import parse_feed
from scripts.tech_radar.sources.zhihu import parse_payload as parse_zhihu
from tech_radar_helpers import (
    FakeHttpClient,
    fixture_json,
    fixture_json_list,
    fixture_text,
    make_response,
    make_settings,
    now_for_tests,
    response_json,
)


def test_github_parse() -> None:
    items = parse_html(fixture_text("github_trending.html"))
    assert len(items) == 2
    first = items[0]
    assert first.external_id == "meta/astryx"
    assert first.language == "TypeScript"
    assert first.score == 13660
    assert first.extra["stars"] == 28199
    assert first.tags == ("github", "TypeScript")


def test_ai_index_parse() -> None:
    items = parse_ai_index(fixture_json("ai_index.json"))
    assert len(items) == 2
    assert items[0].external_id == "100#2605.29713"
    assert items[0].score == 4033
    assert items[0].published_at is not None
    assert items[1].tags and "agent_tool_use" in items[1].tags


def test_cool_papers_parse() -> None:
    items = parse_cool_papers(fixture_text("cool_papers.html"))
    assert len(items) == 2
    first = items[0]
    assert first.external_id == "2611.31228"
    assert first.title.startswith("Language Models Steer")
    assert first.author == "Daniel Theron"
    assert first.published_at == datetime(2026, 11, 23, 18, 58, 52, tzinfo=UTC)
    assert first.tags == ("cool_papers", "cs.AI")
    assert first.extra["rank"] == 1
    assert first.extra["pdf_url"] == "https://arxiv.org/pdf/2611.31228"


def test_modelscope_papers_parse_and_filter_old_items() -> None:
    payload = fixture_json("modelscope_papers.json")
    unfiltered = parse_modelscope_papers(payload)
    assert len(unfiltered) == 3
    assert unfiltered[0].external_id == "2609.39030"
    assert unfiltered[0].score == 430
    assert "智能体框架" in unfiltered[0].tags
    assert unfiltered[0].summary.startswith("本文提出 SURE-EVAL")

    filtered = parse_modelscope_papers(
        payload,
        now=datetime(2026, 11, 24, 3, 0, tzinfo=UTC),
    )
    assert [item.external_id for item in filtered] == ["2609.39030", "2611.26745"]


def test_huggingface_papers_parse() -> None:
    items = parse_hf_papers(fixture_json_list("huggingface_papers.json"))
    assert len(items) == 2
    first = items[0]
    assert first.external_id == "2611.31198"
    assert first.score == 3
    assert first.score_label == "点赞"
    assert first.author == "Rui Sun, Junhua Huang, Luca Zancato 等"
    assert first.extra["organization"] == "UCLA NLP"
    assert first.extra["github_repo"] == "https://github.com/uclanlp/OpenVLHarness"


def test_huggingface_papers_rejects_non_array_json(tmp_path) -> None:  # type: ignore[no-untyped-def]
    source = HuggingFacePapersSource()
    client = FakeHttpClient([make_response(b'{"paper": {}}')])
    with pytest.raises(SourceError):
        source.fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))


def test_cool_papers_source_rejects_empty_page(tmp_path) -> None:  # type: ignore[no-untyped-def]
    source = CoolPapersSource()
    client = FakeHttpClient([make_response(b"<html><body></body></html>")])
    with pytest.raises(SourceError):
        source.fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))


def test_modelscope_source_rejects_api_error(tmp_path) -> None:  # type: ignore[no-untyped-def]
    source = ModelScopePapersSource()
    payload = {"Code": 500, "Success": False, "Message": "upstream error"}
    client = FakeHttpClient([response_json(payload)])
    with pytest.raises(SourceError, match="upstream error"):
        source.fetch(client, now=now_for_tests(), settings=make_settings(tmp_path))


def test_juejin_parse() -> None:
    items = parse_juejin(fixture_json("juejin.json"))
    assert len(items) == 2
    assert items[0].url == "https://juejin.cn/post/7707101130299539496"
    assert items[0].tags[0] == "前端"
    assert items[0].score == 711


def test_hn_parse_and_sort() -> None:
    items = parse_hn(fixture_json("hacker_news.json"))
    assert len(items) == 2
    assert items[0].score == 1234
    assert items[1].url.startswith("https://news.ycombinator.com/item?id=")


def test_product_hunt_parse_filters_old_entries() -> None:
    items = parse_feed(fixture_text("product_hunt.xml"), now=now_for_tests())
    assert len(items) == 2
    assert items[0].external_id == "1315230"
    assert items[0].summary == "Build interactive group experiences with AI."


def test_zhihu_parse_heat() -> None:
    items = parse_zhihu(fixture_json("zhihu.json"))
    assert len(items) == 2
    assert items[0].score == 57_420_000
    assert items[0].url == "https://www.zhihu.com/question/2105016991765509602"


def test_markdown_link_is_not_escaped_twice() -> None:
    from scripts.tech_radar.sources.github_trending import GithubTrendingSource

    items = parse_html(fixture_text("github_trending.html"))
    source = GithubTrendingSource()
    markdown = source.render_markdown(
        result=type("R", (), {"items": tuple(items), "warnings": ()})(),
        fetched_at=datetime(2026, 11, 15, tzinfo=UTC),
        raw_paths=(),
    )
    assert "](<https://github.com/meta/astryx>)" in markdown
    assert "&lt;https://github.com" not in markdown


def test_markdown_table_escapes_pipe_once() -> None:
    from scripts.tech_radar.sources.base import md_link, render_table

    table = render_table(["标题"], [[md_link("A | B", "https://example.com")]])
    assert "A \\| B" in table
    assert "A \\\\| B" not in table
