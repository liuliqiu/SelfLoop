"""Optional OpenAI-compatible summaries for content sources."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any, Protocol

from .config import AiSettings
from .http import HttpClient, HttpError, UrllibHttpClient
from .proxy import ProxySettings


class SummaryError(RuntimeError):
    """Raised when one AI summary cannot be generated."""


class ContentSummarizer(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def prompt_version(self) -> str: ...

    def summarize(self, *, title: str, content: str, source_label: str) -> str:
        """Return a short Chinese summary for one content item."""
        ...


class OpenAICompatibleSummarizer:
    """Minimal client for the OpenAI chat-completions contract."""

    def __init__(
        self,
        ai: AiSettings,
        *,
        proxy: ProxySettings | None = None,
        client: HttpClient | None = None,
    ) -> None:
        if not ai.enabled:
            raise SummaryError("AI 摘要未启用")
        self.ai = ai
        self._api_key = os.environ.get(ai.api_key_env, "").strip()
        if not self._api_key:
            raise SummaryError(f"AI 已启用但环境变量 {ai.api_key_env} 未设置")
        self.client = client or UrllibHttpClient(
            timeout_seconds=ai.timeout_seconds,
            retries=1,
            proxy=proxy,
        )

    @property
    def endpoint(self) -> str:
        base = self.ai.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    @property
    def model(self) -> str:
        return self.ai.model

    @property
    def prompt_version(self) -> str:
        return self.ai.prompt_version

    def summarize(self, *, title: str, content: str, source_label: str) -> str:
        text = content.strip()
        if not text:
            raise SummaryError("抓取内容为空")
        if len(text) > self.ai.max_input_chars:
            text = text[: self.ai.max_input_chars].rstrip() + "\n\n[内容已截断]"
        body: dict[str, Any] = {
            "model": self.ai.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是严谨的中文技术雷达编辑。只依据用户提供的抓取内容写摘要，"
                        "不得补充未出现的事实。输出 80-160 字纯文本，突出关键数据、"
                        "趋势、变化和影响；不要标题、列表、Markdown 或链接。"
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"来源：{source_label}\n标题：{title}\n抓取内容：\n{text}\n\n请写摘要。"
                    ),
                },
            ],
            "temperature": self.ai.temperature,
            "max_tokens": self.ai.max_output_tokens,
        }
        try:
            response = self.client.request(
                "POST",
                self.endpoint,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json_body=body,
            )
        except HttpError as exc:
            raise SummaryError(f"AI 请求失败: {_http_message(exc)}") from exc
        try:
            payload: Any = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise SummaryError("AI 返回非 JSON") from exc
        summary = _choice_text(payload)
        if not summary:
            raise SummaryError("AI 返回空摘要")
        cleaned = _clean(summary)
        if not cleaned:
            raise SummaryError("AI 返回空摘要")
        return cleaned


def build_summarizer(
    ai: AiSettings,
    *,
    proxy: ProxySettings | None = None,
) -> ContentSummarizer | None:
    """Build the configured summarizer, or return None when disabled."""

    if not ai.enabled:
        return None
    return OpenAICompatibleSummarizer(ai, proxy=proxy)


def _choice_text(payload: object) -> str:
    if not isinstance(payload, Mapping):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, Mapping):
        return ""
    message = first.get("message")
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(str(part["text"]))
        return "".join(parts).strip()
    return ""


def _clean(value: str) -> str:
    text = " ".join(value.split())
    if len(text) > 600:
        text = text[:599].rstrip() + "…"
    return text


def _http_message(exc: HttpError) -> str:
    if exc.response is not None:
        return f"HTTP {exc.response.status}"
    return str(exc)
