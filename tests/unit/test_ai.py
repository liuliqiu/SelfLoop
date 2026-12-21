from __future__ import annotations

import json

import pytest

from task_center.ai import AiError, OpenAICompatibleParentAI, build_parent_ai
from task_center.config import AiConfig


def _ai_config(**overrides) -> AiConfig:
    values = {
        "enabled": True,
        "model": "test-model",
        "api_key_env": "TEST_AI_KEY",
        "base_url": "https://example.com/v1",
        "timeout_seconds": 5,
    }
    values.update(overrides)
    return AiConfig(**values)


async def test_build_parent_ai_disabled() -> None:
    assert build_parent_ai(AiConfig()) is None
    assert isinstance(build_parent_ai(_ai_config()), OpenAICompatibleParentAI)


async def test_client_sends_request_and_parses_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AI_KEY", "secret")
    captured: dict[str, object] = {}

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = json.loads(body)
        captured["timeout"] = timeout
        return json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "## 工作\n\n完成。"},
                    }
                ]
            }
        ).encode()

    client = OpenAICompatibleParentAI(_ai_config(), transport=transport)
    result = await client.summarize(system="system", prompt="prompt")
    assert result == "## 工作\n\n完成。"
    assert captured["url"] == "https://example.com/v1/chat/completions"
    assert captured["headers"] == {
        "Content-Type": "application/json",
        "Authorization": "Bearer secret",
    }
    payload = captured["body"]
    assert isinstance(payload, dict)
    assert payload["model"] == "test-model"
    assert payload["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "prompt"},
    ]
    assert payload["max_tokens"] == 4000
    assert captured["timeout"] == 5


async def test_client_supports_content_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AI_KEY", "secret")

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        return json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": [
                                {"type": "text", "text": "## 工作\n"},
                                {"type": "text", "text": "ok"},
                            ]
                        },
                    }
                ]
            }
        ).encode()

    client = OpenAICompatibleParentAI(_ai_config(), transport=transport)
    assert await client.summarize(system="s", prompt="p") == "## 工作\nok"


async def test_client_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_AI_KEY", raising=False)
    client = OpenAICompatibleParentAI(_ai_config())
    with pytest.raises(AiError, match="TEST_AI_KEY"):
        await client.summarize(system="s", prompt="p")


async def test_client_rejects_empty_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AI_KEY", "secret")

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        return b'{"choices": []}'

    client = OpenAICompatibleParentAI(_ai_config(), transport=transport)
    with pytest.raises(AiError, match="choices"):
        await client.summarize(system="s", prompt="p")


async def test_client_rejects_truncated_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AI_KEY", "secret")

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        return json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "## 工作\n\n被截断"},
                    }
                ]
            }
        ).encode()

    client = OpenAICompatibleParentAI(_ai_config(), transport=transport)
    with pytest.raises(AiError, match="截断"):
        await client.summarize(system="s", prompt="p")


async def test_client_wraps_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_AI_KEY", "secret")

    def transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        raise OSError("boom")

    client = OpenAICompatibleParentAI(_ai_config(), transport=transport)
    with pytest.raises(AiError, match="boom"):
        await client.summarize(system="s", prompt="p")
