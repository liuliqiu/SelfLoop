"""Optional OpenAI-compatible client used for parent summary generation."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from task_center.config import AiConfig
from task_center.services.redaction import redact_text


class AiError(RuntimeError):
    """Raised when an AI request fails or returns an unusable answer."""


class ParentSummaryAI(Protocol):
    model: str

    async def summarize(self, *, system: str, prompt: str) -> str: ...


Transport = Callable[[str, dict[str, str], bytes, float], bytes]


def _urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data: bytes = response.read()
            return data
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", errors="replace")
        raise AiError(redact_text(f"AI 服务返回 HTTP {exc.code}: {detail[:300]}")) from exc
    except urllib.error.URLError as exc:
        raise AiError(redact_text(f"AI 服务连接失败: {exc.reason}")) from exc
    except TimeoutError as exc:
        raise AiError("AI 服务请求超时") from exc


class OpenAICompatibleParentAI:
    def __init__(self, config: AiConfig, *, transport: Transport | None = None) -> None:
        self.config = config
        self.model = config.model
        self._transport = transport or _urllib_transport
        self._profile_api_key_env = config.api_key_env
        if not self._profile_api_key_env:
            # Legacy configs may rely on the default env var; fall back to it
            # rather than rejecting at construction time.
            self._profile_api_key_env = "TASK_CENTER_AI_API_KEY"

    def _endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _request_sync(self, system: str, prompt: str) -> str:
        api_key = os.environ.get(self.config.api_key_env, "").strip()
        if not api_key:
            raise AiError(f"未设置环境变量 {self.config.api_key_env}")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_output_tokens,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        try:
            raw = self._transport(self._endpoint(), headers, body, self.config.timeout_seconds)
        except AiError:
            raise
        except Exception as exc:
            raise AiError(redact_text(f"AI 请求失败: {exc}")) from exc
        try:
            data: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AiError("AI 响应不是合法 JSON") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise AiError("AI 响应缺少 choices")
        first = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = first.get("finish_reason")
        if finish_reason == "length":
            raise AiError("AI 输出被截断（finish_reason=length）")
        message = first.get("message")
        content: Any = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") in {None, "text"}
            ]
            content = "".join(parts)
        if not isinstance(content, str) or not content.strip():
            raise AiError("AI 响应内容为空")
        return content.strip()

    async def summarize(self, *, system: str, prompt: str) -> str:
        return await asyncio.to_thread(self._request_sync, system, prompt)


def build_parent_ai(config: AiConfig) -> ParentSummaryAI | None:
    # ``usable`` requires enabled + a configured model; default-on with an
    # unconfigured profile degrades to rules summaries instead of failing.
    if not config.usable:
        return None
    return OpenAICompatibleParentAI(config)
