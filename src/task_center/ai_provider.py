"""Provider abstraction for the AI Gateway (stdlib only).

``AIProvider`` is a small Protocol: ``complete(request) -> AIResponse``.
Two providers ship in the kernel:

* ``OpenAICompatibleProvider`` - OpenAI-compatible ``/chat/completions`` HTTP
  endpoint using ``urllib.request`` via ``asyncio.to_thread``.  The transport
  is injectable so tests never touch the network.
* ``MockProvider`` - deterministic in-memory provider for tests and for
  ``provider = "mock"`` configuration.

Secrets are never stored: the API key is read from the environment variable
named by the profile (``api_key_env``) at request time.  Missing keys produce
a structured ``AIProviderError(kind="missing_key")``.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from task_center.config import AiProfileConfig
from task_center.services.redaction import redact_text

Transport = Callable[[str, dict[str, str], bytes, float], bytes]
SleepFn = Callable[[float], Awaitable[None]]

# Error kinds surfaced in structured results and audit records.
ERROR_AUTH = "auth"
ERROR_MISSING_KEY = "missing_key"
ERROR_TIMEOUT = "timeout"
ERROR_NETWORK = "network"
ERROR_RATE_LIMIT = "rate_limit"
ERROR_SERVER = "server"
ERROR_BAD_RESPONSE = "bad_response"
ERROR_UNAVAILABLE = "unavailable"


class AIProviderError(RuntimeError):
    """Classified provider failure safe to map into structured gateway results."""

    def __init__(self, message: str, *, kind: str = ERROR_UNAVAILABLE, retryable: bool = False):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


@dataclass(frozen=True)
class AIRequest:
    """One provider-agnostic completion request."""

    model: str
    system: str = ""
    user: str = ""
    max_output_tokens: int = 4000
    temperature: float = 0.2
    timeout_seconds: float = 60.0
    json_mode: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AIResponse:
    """Normalized provider response (content + usage, no secrets)."""

    text: str
    model: str
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str = "stop"
    usage_estimated: bool = False
    raw_usage: dict[str, Any] = field(default_factory=dict)


class AIProvider(Protocol):
    name: str

    async def complete(self, request: AIRequest) -> AIResponse: ...


def estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars per token) used when usage is missing."""

    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def estimate_cost_usd(profile: AiProfileConfig, input_tokens: int, output_tokens: int) -> float:
    """Estimate USD cost from configured per-1k-token prices."""

    cost = (input_tokens / 1000.0) * profile.input_cost_per_1k + (
        output_tokens / 1000.0
    ) * profile.output_cost_per_1k
    return round(cost, 8)


def _urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data: bytes = response.read()
            return data
    except urllib.error.HTTPError as exc:
        detail = redact_text(exc.read(500).decode("utf-8", errors="replace"))
        status = int(exc.code)
        if status in {401, 403}:
            raise AIProviderError(
                f"AI 服务认证失败 HTTP {status}: {detail[:200]}", kind=ERROR_AUTH
            ) from exc
        if status == 429:
            raise AIProviderError(
                "AI 服务限流 HTTP 429", kind=ERROR_RATE_LIMIT, retryable=True
            ) from exc
        if status >= 500:
            raise AIProviderError(
                f"AI 服务不可用 HTTP {status}: {detail[:200]}",
                kind=ERROR_SERVER,
                retryable=True,
            ) from exc
        raise AIProviderError(
            f"AI 服务返回 HTTP {status}: {detail[:200]}", kind=ERROR_BAD_RESPONSE
        ) from exc
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason))
        if isinstance(exc.reason, TimeoutError) or "timed out" in reason.lower():
            raise AIProviderError("AI 服务请求超时", kind=ERROR_TIMEOUT, retryable=True) from exc
        raise AIProviderError(
            f"AI 服务连接失败: {reason}", kind=ERROR_NETWORK, retryable=True
        ) from exc
    except TimeoutError as exc:
        raise AIProviderError("AI 服务请求超时", kind=ERROR_TIMEOUT, retryable=True) from exc


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class OpenAICompatibleProvider:
    """OpenAI-compatible chat completions provider with timeout and retries."""

    name = "openai"

    def __init__(
        self,
        profile: AiProfileConfig,
        *,
        transport: Transport | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        self.profile = profile
        self._transport = transport or _urllib_transport
        self._sleep = sleep or _default_sleep

    def _endpoint(self) -> str:
        base = self.profile.resolved_base_url().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _build_payload(self, request: AIRequest) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.user})
        payload: dict[str, Any] = {
            "model": request.model or self.profile.model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
        }
        if request.json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _request_sync(self, request: AIRequest, api_key: str) -> bytes:
        body = json.dumps(self._build_payload(request), ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        try:
            return self._transport(self._endpoint(), headers, body, request.timeout_seconds)
        except AIProviderError:
            raise
        except TimeoutError as exc:
            raise AIProviderError("AI 服务请求超时", kind=ERROR_TIMEOUT, retryable=True) from exc
        except OSError as exc:
            raise AIProviderError(
                redact_text(f"AI 服务请求失败: {exc}"), kind=ERROR_NETWORK, retryable=True
            ) from exc

    async def _attempt(self, request: AIRequest, api_key: str) -> AIResponse:
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(self._request_sync, request, api_key),
                timeout=request.timeout_seconds,
            )
        except TimeoutError as exc:
            raise AIProviderError("AI 服务请求超时", kind=ERROR_TIMEOUT, retryable=True) from exc
        try:
            data: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AIProviderError("AI 响应不是合法 JSON", kind=ERROR_BAD_RESPONSE) from exc
        if not isinstance(data, dict):
            raise AIProviderError("AI 响应格式无效", kind=ERROR_BAD_RESPONSE)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise AIProviderError("AI 响应缺少 choices", kind=ERROR_BAD_RESPONSE)
        first = choices[0] if isinstance(choices[0], dict) else {}
        finish_reason = str(first.get("finish_reason") or "stop")
        if finish_reason == "length":
            raise AIProviderError("AI 输出被截断（finish_reason=length）", kind=ERROR_BAD_RESPONSE)
        message = first.get("message")
        content: Any = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") in {None, "text"}
            )
        if not isinstance(content, str) or not content.strip():
            raise AIProviderError("AI 响应内容为空", kind=ERROR_BAD_RESPONSE)
        usage_value = data.get("usage")
        raw_usage: dict[str, Any] = dict(usage_value) if isinstance(usage_value, dict) else {}
        input_tokens = int(raw_usage.get("prompt_tokens") or 0)
        output_tokens = int(raw_usage.get("completion_tokens") or 0)
        estimated = False
        if input_tokens <= 0:
            input_tokens = estimate_tokens(request.system + request.user)
            estimated = True
        if output_tokens <= 0:
            output_tokens = estimate_tokens(content)
            estimated = True
        return AIResponse(
            text=content.strip(),
            model=str(data.get("model") or request.model or self.profile.model),
            provider=self.name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            finish_reason=finish_reason,
            usage_estimated=estimated,
            raw_usage=raw_usage,
        )

    async def complete(self, request: AIRequest) -> AIResponse:
        api_key = self.profile.api_key()
        if api_key is None:
            raise AIProviderError(
                f"未设置环境变量 {self.profile.api_key_env or '(api_key_env 为空)'}，"
                "无法调用 AI 服务",
                kind=ERROR_MISSING_KEY,
            )
        attempts = max(0, self.profile.max_retries) + 1
        last_error: AIProviderError | None = None
        for attempt in range(attempts):
            try:
                return await self._attempt(request, api_key)
            except AIProviderError as exc:
                last_error = exc
                if not exc.retryable or attempt >= attempts - 1:
                    raise
                await self._sleep(min(0.5 * (2**attempt), 2.0))
        raise last_error or AIProviderError("AI 请求失败", kind=ERROR_UNAVAILABLE)


class MockProvider:
    """Scripted in-memory provider used by tests (no network, no key needed).

    Items in ``responses`` may be:

    * ``str`` - returned as content.
    * ``AIResponse`` - returned verbatim.
    * ``Exception`` - raised on that call (for retry/error classification tests).
    * mapping with ``text``/``content``, ``delay``, ``error``, ``error_kind``,
      ``retryable``, ``input_tokens``, ``output_tokens``.
    """

    name = "mock"

    def __init__(
        self,
        responses: Sequence[Any] | None = None,
        *,
        default_text: str = "mock response",
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._default_text = default_text
        self._sleep = sleep or _default_sleep
        self.calls: list[AIRequest] = []

    async def complete(self, request: AIRequest) -> AIResponse:
        self.calls.append(request)
        item = self._responses.pop(0) if self._responses else self._default_text
        if isinstance(item, Exception):
            if isinstance(item, AIProviderError):
                raise item
            raise AIProviderError(str(item), kind=ERROR_UNAVAILABLE, retryable=False) from item
        if isinstance(item, AIResponse):
            return item
        if isinstance(item, str):
            return AIResponse(
                text=item,
                model=request.model or "mock-model",
                provider=self.name,
                input_tokens=estimate_tokens(request.system + request.user),
                output_tokens=estimate_tokens(item),
                usage_estimated=True,
            )
        if isinstance(item, dict):
            delay = float(item.get("delay") or 0.0)
            if delay > 0:
                await self._sleep(delay)
            if item.get("error") is not None:
                error = item["error"]
                kind = str(item.get("error_kind") or ERROR_UNAVAILABLE)
                if isinstance(error, AIProviderError):
                    raise error
                raise AIProviderError(
                    str(error), kind=kind, retryable=bool(item.get("retryable", False))
                )
            text = str(item.get("text", item.get("content", "")))
            return AIResponse(
                text=text,
                model=str(item.get("model") or request.model or "mock-model"),
                provider=self.name,
                input_tokens=int(
                    item.get("input_tokens") or estimate_tokens(request.system + request.user)
                ),
                output_tokens=int(item.get("output_tokens") or estimate_tokens(text)),
                finish_reason=str(item.get("finish_reason") or "stop"),
                usage_estimated=not ("input_tokens" in item and "output_tokens" in item),
            )
        raise AIProviderError("MockProvider 无法解析脚本响应", kind=ERROR_BAD_RESPONSE)


def build_provider(
    profile: AiProfileConfig,
    *,
    transport: Transport | None = None,
    sleep: SleepFn | None = None,
    mock_responses: Sequence[Any] | None = None,
) -> AIProvider:
    """Create a provider for ``profile`` (``openai`` or ``mock``)."""

    if profile.provider == "mock":
        provider = MockProvider(mock_responses, sleep=sleep)
        provider.name = "mock"
        return provider
    if profile.provider == "openai":
        return OpenAICompatibleProvider(profile, transport=transport, sleep=sleep)
    raise AIProviderError(f"不支持的 provider: {profile.provider}", kind=ERROR_UNAVAILABLE)
