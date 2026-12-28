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


def test_proxy_urls_sends_bearer_token() -> None:
    fake = FakeHttpClient([response({"proxy_path": "/l/l_one"})])
    client = LinkProxyClient("http://127.0.0.1:8765", fake, "  sl-secret-token  ")
    client.proxy_urls([("https://example.com/a", "A")], source="s")
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer sl-secret-token"


def test_proxy_urls_without_token_has_no_authorization_header() -> None:
    fake = FakeHttpClient([response({"proxy_path": "/l/l_one"})])
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    client.proxy_urls([("https://example.com/a", "A")], source="s")
    assert "Authorization" not in fake.calls[0]["headers"]


def test_list_links_sends_bearer_token() -> None:
    fake = FakeHttpClient([response({"items": [], "total": 0}, status=200)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake, token="sl-secret-token")
    client.list_links(source="tech-radar/2026-W46")
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer sl-secret-token"


def test_list_links_without_token_has_no_authorization_header() -> None:
    fake = FakeHttpClient([response({"items": [], "total": 0}, status=200)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake)
    client.list_links(source="tech-radar/2026-W46")
    assert "Authorization" not in fake.calls[0]["headers"]


def test_blank_token_is_ignored() -> None:
    fake = FakeHttpClient([response({"items": [], "total": 0}, status=200)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake, token="   ")
    assert client.token is None
    client.list_links(source="s")
    assert "Authorization" not in fake.calls[0]["headers"]


def test_invalid_token_characters_rejected_without_leaking_value() -> None:
    secret = "sl-bad\ntoken-value"
    with pytest.raises(LinkProxyError) as excinfo:
        LinkProxyClient("http://127.0.0.1:8765", FakeHttpClient([]), secret)
    assert "token-value" not in str(excinfo.value)
    assert "sl-bad" not in str(excinfo.value)


def test_token_not_in_error_messages() -> None:
    secret = "sl-secret-token"
    fake = FakeHttpClient([response({"error": "unauthorized"}, status=401)])
    client = LinkProxyClient("http://127.0.0.1:8765", fake, token=secret)
    with pytest.raises(LinkProxyError) as excinfo:
        client.proxy_urls([("https://example.com/a", "A")], source="s")
    assert secret not in str(excinfo.value)

    fake_get = FakeHttpClient([response({"error": "unauthorized"}, status=401)])
    client_get = LinkProxyClient("http://127.0.0.1:8765", fake_get, token=secret)
    with pytest.raises(LinkProxyError) as get_excinfo:
        client_get.list_links(source="s")
    assert secret not in str(get_excinfo.value)


def test_link_proxy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SELF_LOOP_URL", "SELF_LOOP_TOKEN", "TASK_CENTER_URL", "TASK_CENTER_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TASK_CENTER_URL", "http://127.0.0.1:9000")
    assert link_proxy_from_env(False) is None
    auto_client = link_proxy_from_env(None)
    required_client = link_proxy_from_env(True)
    assert auto_client is not None
    assert required_client is not None
    assert auto_client.base_url == "http://127.0.0.1:9000"
    assert required_client.base_url == "http://127.0.0.1:9000"
    assert auto_client.token is None


def test_link_proxy_from_env_prefers_self_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SELF_LOOP_URL", "http://127.0.0.1:8324")
    monkeypatch.setenv("TASK_CENTER_URL", "http://127.0.0.1:9000")
    monkeypatch.setenv("SELF_LOOP_TOKEN", "  sl-token  ")
    monkeypatch.setenv("TASK_CENTER_TOKEN", "old-token")
    client = link_proxy_from_env(True)
    assert client is not None
    assert client.base_url == "http://127.0.0.1:8324"
    assert client.token == "sl-token"


def test_link_proxy_from_env_falls_back_to_task_center_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SELF_LOOP_TOKEN", raising=False)
    monkeypatch.setenv("TASK_CENTER_TOKEN", "legacy-token")
    client = link_proxy_from_env(None)
    assert client is not None
    assert client.token == "legacy-token"


def test_link_proxy_from_env_blank_token_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SELF_LOOP_TOKEN", "   ")
    monkeypatch.delenv("TASK_CENTER_TOKEN", raising=False)
    client = link_proxy_from_env(None)
    assert client is not None
    assert client.token is None


def test_invalid_base_url() -> None:
    with pytest.raises(LinkProxyError):
        LinkProxyClient("file:///tmp", FakeHttpClient([]))
