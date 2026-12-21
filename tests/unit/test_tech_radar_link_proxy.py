from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.link_proxy import (
    LinkProxyClient,
    LinkProxyError,
    link_proxy_from_env,
)


class FakeHttpClient:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "json": dict(json_body or {}),
            }
        )
        return self.responses.pop(0)


def response(payload: dict[str, Any], status: int = 201) -> HttpResponse:
    return HttpResponse(
        url="http://127.0.0.1:8765/api/v1/links",
        status=status,
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )


def test_proxy_urls_sends_requests_and_dedupes() -> None:
    fake = FakeHttpClient(
        [
            response(
                {
                    "proxy_url": "http://127.0.0.1:8765/l/l_one",
                    "proxy_path": "/l/l_one",
                }
            ),
            response({"proxy_path": "/l/l_two"}),
        ]
    )
    client = LinkProxyClient("http://127.0.0.1:8765/", fake)
    mapping = client.proxy_urls(
        [
            ("https://example.com/a", "A"),
            ("https://example.com/a", "A again"),
            ("https://example.com/b", "B"),
        ],
        source="tech-radar/2026-W46",
    )
    assert mapping["https://example.com/a"] == "http://127.0.0.1:8765/l/l_one"
    assert mapping["https://example.com/b"] == "http://127.0.0.1:8765/l/l_two"
    assert len(fake.calls) == 2
    assert fake.calls[0]["url"] == "http://127.0.0.1:8765/api/v1/links"
    assert fake.calls[0]["json"]["source"] == "tech-radar/2026-W46"


def test_proxy_urls_builds_url_from_path() -> None:
    fake = FakeHttpClient([response({"proxy_path": "/l/l_two"})])
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    mapping = client.proxy_urls([("https://example.com/a", "A")], source="s")
    assert mapping["https://example.com/a"] == "http://127.0.0.1:8765/l/l_two"


def test_proxy_urls_http_error() -> None:
    fake = FakeHttpClient([response({"error": "bad"}, status=500)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    with pytest.raises(LinkProxyError):
        client.proxy_urls([("https://example.com/a", "A")], source="s")


def test_list_links_paginates() -> None:
    fake = FakeHttpClient(
        [
            response({"items": [{"url": "https://a", "click_count": 1}], "total": 2}, status=200),
            response({"items": [{"url": "https://b", "click_count": 2}], "total": 2}, status=200),
        ]
    )
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    links = client.list_links(source="tech-radar/2026-W46", limit=1)
    assert [link["url"] for link in links] == ["https://a", "https://b"]
    assert len(fake.calls) == 2
    assert "source=tech-radar%2F2026-W46" in str(fake.calls[0]["url"])


def test_list_links_http_error() -> None:
    fake = FakeHttpClient([response({"error": "bad"}, status=500)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    with pytest.raises(LinkProxyError):
        client.list_links(source="tech-radar/2026-W46")


def test_link_proxy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TASK_CENTER_URL", "http://127.0.0.1:9000")
    assert link_proxy_from_env(False) is None
    auto_client = link_proxy_from_env(None)
    required_client = link_proxy_from_env(True)
    assert auto_client is not None
    assert required_client is not None
    assert auto_client.base_url == "http://127.0.0.1:9000"
    assert required_client.base_url == "http://127.0.0.1:9000"


def test_invalid_base_url() -> None:
    with pytest.raises(LinkProxyError):
        LinkProxyClient("file:///tmp", FakeHttpClient([]))
