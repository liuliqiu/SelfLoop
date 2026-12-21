from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from scripts.tech_radar.report_links import (
    display_summary,
    item_link,
    uses_content_artifact,
)


def _item(**overrides: object):
    values: dict[str, object] = {
        "fetch_type": "content",
        "source_markdown_paths": ["/tmp/抓取 结果.md"],
        "url": "https://example.com/original",
        "summary": "规则摘要",
        "ai_summary": "AI 摘要",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_content_item_links_to_encoded_artifact_path() -> None:
    item = _item()
    link = item_link(item, None)
    parsed = urlsplit(link)
    assert parsed.path == "/artifacts/view"
    assert parse_qs(parsed.query)["path"] == ["/tmp/抓取 结果.md"]
    assert uses_content_artifact(item) is True
    assert display_summary(item) == "AI 摘要"


def test_list_item_uses_proxy_or_original_link() -> None:
    item = _item(fetch_type="list", source_markdown_paths=[])
    assert uses_content_artifact(item) is False
    assert item_link(item, {"https://example.com/original": "/l/l_1"}) == "/l/l_1"
    assert item_link(item, None) == "https://example.com/original"
    assert display_summary(item) == "AI 摘要"


def test_content_without_markdown_falls_back_to_original() -> None:
    item = _item(source_markdown_paths=[])
    assert uses_content_artifact(item) is False
    assert item_link(item, None) == "https://example.com/original"
