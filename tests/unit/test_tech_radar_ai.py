from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from scripts.tech_radar.ai import (
    OpenAICompatibleSummarizer,
    SummaryError,
    build_summarizer,
)
from scripts.tech_radar.config import AiSettings, ConfigError, load_settings
from tech_radar_helpers import make_response, response_json


class RecordingClient:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[tuple[str, str, Mapping[str, str] | None, Mapping[str, Any] | None]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ):
        self.calls.append((method, url, headers, json_body))
        return self.response


def _ai(**overrides: Any) -> AiSettings:
    values: dict[str, Any] = {
        "enabled": True,
        "base_url": "https://api.example.com/v1",
        "model": "test-model",
        "api_key_env": "TECH_RADAR_TEST_AI_KEY",
    }
    values.update(overrides)
    return AiSettings(**values)


def test_disabled_ai_returns_no_summarizer() -> None:
    assert build_summarizer(AiSettings(enabled=False)) is None


def test_enabled_ai_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TECH_RADAR_TEST_AI_KEY", raising=False)
    with pytest.raises(SummaryError, match="TECH_RADAR_TEST_AI_KEY"):
        OpenAICompatibleSummarizer(_ai())


def test_summarizer_sends_openai_chat_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TECH_RADAR_TEST_AI_KEY", "secret")
    client = RecordingClient(
        response_json({"choices": [{"message": {"content": "  这是一个  摘要。 "}}]})
    )
    summarizer = OpenAICompatibleSummarizer(_ai(), client=client)

    summary = summarizer.summarize(
        title="标题",
        content="## 正文\n内容",
        source_label="中指云",
    )

    assert summary == "这是一个 摘要。"
    method, url, headers, body = client.calls[0]
    assert method == "POST"
    assert url == "https://api.example.com/v1/chat/completions"
    assert headers == {"Authorization": "Bearer secret"}
    assert body is not None
    assert body["model"] == "test-model"
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 500
    assert "标题" in body["messages"][1]["content"]


def test_summarizer_accepts_full_chat_completions_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TECH_RADAR_TEST_AI_KEY", "secret")
    client = RecordingClient(response_json({"choices": [{"message": {"content": "ok"}}]}))
    summarizer = OpenAICompatibleSummarizer(
        _ai(base_url="https://api.example.com/v1/chat/completions"),
        client=client,
    )
    summarizer.summarize(title="t", content="c", source_label="s")
    assert client.calls[0][1] == "https://api.example.com/v1/chat/completions"


def test_summarizer_truncates_long_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TECH_RADAR_TEST_AI_KEY", "secret")
    client = RecordingClient(response_json({"choices": [{"message": {"content": "ok"}}]}))
    summarizer = OpenAICompatibleSummarizer(_ai(max_input_chars=1000), client=client)
    summarizer.summarize(title="t", content="x" * 2000, source_label="s")
    body = client.calls[0][3]
    assert body is not None
    assert "[内容已截断]" in body["messages"][1]["content"]


def test_summarizer_rejects_empty_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TECH_RADAR_TEST_AI_KEY", "secret")
    client = RecordingClient(response_json({"choices": []}))
    summarizer = OpenAICompatibleSummarizer(_ai(), client=client)
    with pytest.raises(SummaryError, match="空摘要"):
        summarizer.summarize(title="t", content="c", source_label="s")


def test_summarizer_rejects_non_json_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TECH_RADAR_TEST_AI_KEY", "secret")
    client = RecordingClient(make_response(b"not-json"))
    summarizer = OpenAICompatibleSummarizer(_ai(), client=client)
    with pytest.raises(SummaryError, match="非 JSON"):
        summarizer.summarize(title="t", content="c", source_label="s")


def test_load_ai_settings_disabled_by_default(tmp_path: Path) -> None:
    settings = load_settings(home_override=tmp_path)
    assert settings.ai.enabled is False


def test_load_ai_settings_rejects_enabled_without_model(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[ai]
enabled = true
model = ""
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"ai\.model"):
        load_settings(config, home_override=tmp_path)


def test_load_ai_settings_reads_values(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[ai]
enabled = true
base_url = "https://api.example.com/v1"
model = "test-model"
max_input_chars = 12000
""",
        encoding="utf-8",
    )
    settings = load_settings(config, home_override=tmp_path)
    assert settings.ai.enabled is True
    assert settings.ai.base_url == "https://api.example.com/v1"
    assert settings.ai.model == "test-model"
    assert settings.ai.max_input_chars == 12000
