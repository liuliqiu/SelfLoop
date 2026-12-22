"""Provider layer: OpenAI-compatible HTTP provider and MockProvider."""

from __future__ import annotations

import json

import pytest

from task_center.ai_provider import (
    ERROR_AUTH,
    ERROR_BAD_RESPONSE,
    ERROR_MISSING_KEY,
    ERROR_NETWORK,
    ERROR_RATE_LIMIT,
    ERROR_SERVER,
    ERROR_TIMEOUT,
    AIProviderError,
    AIRequest,
    AIResponse,
    MockProvider,
    OpenAICompatibleProvider,
    build_provider,
    estimate_cost_usd,
    estimate_tokens,
)
from task_center.config import AiProfileConfig


def _profile(**overrides) -> AiProfileConfig:
    values = {
        "name": "test",
        "provider": "openai",
        "model": "test-model",
        "api_key_env": "TEST_PROVIDER_KEY",
        "base_url": "https://example.com/v1",
        "timeout_seconds": 5.0,
        "max_retries": 1,
        "input_cost_per_1k": 0.001,
        "output_cost_per_1k": 0.002,
    }
    values.update(overrides)
    return AiProfileConfig(**values)


def _request(**overrides) -> AIRequest:
    values = {"model": "test-model", "system": "sys", "user": "hello", "timeout_seconds": 5.0}
    values.update(overrides)
    return AIRequest(**values)


def _completion(text: str, *, usage: dict | None = None, finish: str = "stop") -> bytes:
    payload: dict[str, object] = {
        "model": "test-model",
        "choices": [{"finish_reason": finish, "message": {"content": text}}],
    }
    if usage is not None:
        payload["usage"] = usage
    return json.dumps(payload).encode()


async def test_openai_provider_success_and_request_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    captured: dict[str, object] = {}

    def transport(url, headers, body, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = json.loads(body)
        captured["timeout"] = timeout
        return _completion(
            "answer",
            usage={"prompt_tokens": 10, "completion_tokens": 5},
        )

    provider = OpenAICompatibleProvider(_profile(), transport=transport)
    response = await provider.complete(_request(json_mode=True))
    assert response.text == "answer"
    assert response.provider == "openai"
    assert response.input_tokens == 10
    assert response.output_tokens == 5
    assert response.usage_estimated is False
    assert captured["url"] == "https://example.com/v1/chat/completions"
    assert captured["headers"] == {
        "Content-Type": "application/json",
        "Authorization": "Bearer secret",
    }
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["model"] == "test-model"
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]
    assert body["response_format"] == {"type": "json_object"}
    assert captured["timeout"] == 5.0


async def test_openai_provider_estimates_usage_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    provider = OpenAICompatibleProvider(_profile(), transport=lambda *a: _completion("hello world"))
    response = await provider.complete(_request())
    assert response.usage_estimated is True
    assert response.input_tokens > 0 and response.output_tokens > 0
    assert estimate_tokens("abcd") == 1


async def test_openai_provider_supports_content_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")

    def transport(*a):
        return json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "part1 "},
                                {"type": "text", "text": "part2"},
                            ]
                        }
                    }
                ]
            }
        ).encode()

    provider = OpenAICompatibleProvider(_profile(), transport=transport)
    response = await provider.complete(_request())
    assert response.text == "part1 part2"


async def test_openai_provider_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_PROVIDER_KEY", raising=False)
    provider = OpenAICompatibleProvider(_profile(), transport=lambda *a: _completion("x"))
    with pytest.raises(AIProviderError) as excinfo:
        await provider.complete(_request())
    assert excinfo.value.kind == ERROR_MISSING_KEY
    assert "TEST_PROVIDER_KEY" in str(excinfo.value)


async def test_openai_provider_retries_retryable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    attempts: list[float] = []
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    def transport(*a):
        attempts.append(1.0)
        if len(attempts) == 1:
            raise AIProviderError("busy", kind=ERROR_SERVER, retryable=True)
        return _completion("ok after retry")

    provider = OpenAICompatibleProvider(
        _profile(max_retries=1), transport=transport, sleep=fake_sleep
    )
    response = await provider.complete(_request())
    assert response.text == "ok after retry"
    assert len(attempts) == 2
    assert slept and slept[0] > 0


async def test_openai_provider_does_not_retry_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    attempts: list[int] = []

    def transport(*a):
        attempts.append(1)
        raise AIProviderError("bad key", kind=ERROR_AUTH, retryable=False)

    provider = OpenAICompatibleProvider(_profile(max_retries=3), transport=transport)
    with pytest.raises(AIProviderError) as excinfo:
        await provider.complete(_request())
    assert excinfo.value.kind == ERROR_AUTH
    assert len(attempts) == 1


async def test_openai_provider_timeout_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")

    def transport(url, headers, body, timeout):
        raise TimeoutError("slow")

    provider = OpenAICompatibleProvider(_profile(max_retries=0), transport=transport)
    with pytest.raises(AIProviderError) as excinfo:
        await provider.complete(_request())
    assert excinfo.value.kind == ERROR_TIMEOUT
    assert excinfo.value.retryable is True


async def test_openai_provider_enforces_timeout_via_wait_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    import time as time_module

    def transport(*a):
        time_module.sleep(0.2)
        return _completion("too late")

    provider = OpenAICompatibleProvider(_profile(max_retries=0), transport=transport)
    with pytest.raises(AIProviderError) as excinfo:
        await provider.complete(_request(timeout_seconds=0.01))
    assert excinfo.value.kind == ERROR_TIMEOUT


async def test_openai_provider_classifies_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    import urllib.error

    class _FakeHttpError(urllib.error.HTTPError):
        def __init__(self, code: int) -> None:
            super().__init__("http://x", code, "err", {}, None)  # type: ignore[arg-type]

        def read(self, n: int = -1) -> bytes:
            return b"detail"

    from task_center.ai_provider import _urllib_transport

    for code, kind in [
        (401, ERROR_AUTH),
        (429, ERROR_RATE_LIMIT),
        (500, ERROR_SERVER),
        (400, ERROR_BAD_RESPONSE),
    ]:

        def fake_urlopen(*args, code=code, **kwargs):
            raise _FakeHttpError(code)

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        with pytest.raises(AIProviderError) as mapped:
            _urllib_transport("http://x", {}, b"{}", 1.0)
        assert mapped.value.kind == kind


def test_urllib_transport_network_error_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    from task_center.ai_provider import _urllib_transport

    def fake_urlopen(*args, **kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(AIProviderError) as excinfo:
        _urllib_transport("http://x", {}, b"{}", 1.0)
    assert excinfo.value.kind == ERROR_NETWORK


async def test_openai_provider_rejects_bad_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    for raw in [b"not json", b"{}", b'{"choices": []}']:
        provider = OpenAICompatibleProvider(
            _profile(max_retries=0), transport=lambda *a, raw=raw: raw
        )
        with pytest.raises(AIProviderError) as excinfo:
            await provider.complete(_request())
        assert excinfo.value.kind == ERROR_BAD_RESPONSE
    truncated = OpenAICompatibleProvider(
        _profile(max_retries=0),
        transport=lambda *a: _completion("partial", finish="length"),
    )
    with pytest.raises(AIProviderError) as excinfo:
        await truncated.complete(_request())
    assert "截断" in str(excinfo.value)


def test_profile_resolution_cost_and_mock_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(base_url_env="ALT_BASE_URL")
    monkeypatch.setenv("ALT_BASE_URL", "http://localhost:11434/v1")
    assert profile.resolved_base_url() == "http://localhost:11434/v1"
    monkeypatch.delenv("ALT_BASE_URL", raising=False)
    assert profile.resolved_base_url() == "https://example.com/v1"
    assert profile.key_available() is False
    monkeypatch.setenv("TEST_PROVIDER_KEY", "k")
    assert profile.key_available() is True
    assert profile.api_key() == "k"
    cost = estimate_cost_usd(profile, 1000, 1000)
    assert cost == pytest.approx(0.003)
    mock_profile = AiProfileConfig(name="m", provider="mock", model="mock")
    assert mock_profile.key_available() is True
    provider = build_provider(mock_profile, mock_responses=["hi"])
    assert isinstance(provider, MockProvider)
    with pytest.raises(AIProviderError):
        build_provider(AiProfileConfig(name="x", provider="unknown"))


async def test_mock_provider_scripted_responses() -> None:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    provider = MockProvider(
        [
            "plain text",
            AIResponse(text="rich", model="m", provider="mock", input_tokens=3, output_tokens=4),
            {"text": "delayed", "delay": 0.1, "input_tokens": 7, "output_tokens": 8},
            {"error": "rate limited", "error_kind": ERROR_RATE_LIMIT, "retryable": True},
            RuntimeError("wrapped"),
        ],
        sleep=fake_sleep,
    )
    first = await provider.complete(_request())
    assert first.text == "plain text" and first.usage_estimated is True
    second = await provider.complete(_request())
    assert second.text == "rich" and second.input_tokens == 3
    third = await provider.complete(_request())
    assert third.text == "delayed" and third.input_tokens == 7
    assert slept == [0.1]
    with pytest.raises(AIProviderError) as excinfo:
        await provider.complete(_request())
    assert excinfo.value.kind == ERROR_RATE_LIMIT and excinfo.value.retryable is True
    with pytest.raises(AIProviderError):
        await provider.complete(_request())
    assert len(provider.calls) == 5
    assert provider.name == "mock"
