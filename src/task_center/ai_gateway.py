"""AI Gateway kernel service: invoke prompts with budget, audit, structured output.

``AIGateway`` composes the kernel AI building blocks:

* :mod:`task_center.prompt_registry` - prompt id/version/templates
* :mod:`task_center.context_builder` - minimal, cited, trust-tagged context
* :mod:`task_center.ai_provider` - provider abstraction + OpenAI-compatible HTTP
* :mod:`task_center.tool_registry` - read/write tools with confirmation + audit

Guarantees:

* Never raises for expected failures: returns a structured :class:`AIResult`
  with ``status`` in ``ok | error | disabled | unavailable | fallback``.
* ``ai.enabled = false`` short-circuits before any provider call.
* Budgets (per owner, per profile override), simple per-minute rate limit and
  retries/timeouts are configurable.
* Every call can be audited in ``ai_invocations`` (no raw prompt/response
  stored; only prompt id/version, usage/cost, refs, status) and rows can be
  listed/deleted per owner.
* Successful outputs carry ``ai_generated`` metadata for storage by callers.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select

from task_center.ai_provider import (
    ERROR_MISSING_KEY,
    ERROR_UNAVAILABLE,
    AIProvider,
    AIProviderError,
    AIRequest,
    AIResponse,
    build_provider,
    estimate_cost_usd,
    estimate_tokens,
)
from task_center.ai_schema import validate_json_schema
from task_center.config import AiConfig, AiProfileConfig, Config
from task_center.context_builder import (
    ContextBuilder,
    ContextBuildResult,
    build_context,
    sources_from_list,
)
from task_center.prompt_registry import PromptRegistry, PromptTemplate, get_prompt_registry
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import AiInvocation, User
from task_center.timeutil import now_iso
from task_center.tool_registry import (
    PERMISSION_READ,
    ToolCallResult,
    ToolRegistry,
    get_tool_registry,
)

ProviderFactory = Callable[[AiProfileConfig], AIProvider]

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_DISABLED = "disabled"
STATUS_UNAVAILABLE = "unavailable"
STATUS_FALLBACK = "fallback"
_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


@dataclass
class AIResult:
    """Structured result of one ``AIGateway.invoke`` call."""

    ok: bool
    status: str
    prompt_id: str
    prompt_version: int = 0
    profile: str = ""
    provider: str = ""
    model: str = ""
    text: str = ""
    data: Any = None
    error: str = ""
    error_kind: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_ms: int = 0
    attempts: int = 0
    source_ids: list[str] = field(default_factory=list)
    refs: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False
    ai_generated: dict[str, Any] | None = None
    audit_id: str | None = None
    tool_schemas: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def __setattr__(self, name: str, value: Any) -> None:
        # Issue #47: diagnostic error text (provider bodies, exception
        # messages) is redacted centrally every time it is attached.
        if name == "error" and isinstance(value, str):
            value = redact_text(value)
        object.__setattr__(self, name, value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "prompt_id": self.prompt_id,
            "prompt_version": self.prompt_version,
            "profile": self.profile,
            "provider": self.provider,
            "model": self.model,
            "text": self.text,
            "data": self.data,
            "error": self.error,
            "error_kind": self.error_kind,
            "usage": dict(self.usage),
            "cost_usd": self.cost_usd,
            "costUsd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "attempts": self.attempts,
            "source_ids": list(self.source_ids),
            "refs": list(self.refs),
            "truncated": self.truncated,
            "ai_generated": self.ai_generated,
            "audit_id": self.audit_id,
            "tool_schemas": list(self.tool_schemas),
            "tool_calls": list(self.tool_calls),
        }


def parse_json_content(text: str) -> Any:
    """Parse JSON from model text, tolerating a ```json fence."""

    candidate = text.strip()
    match = _JSON_FENCE.match(candidate)
    if match:
        candidate = match.group(1).strip()
    return json.loads(candidate)


def _coerce_context(context: Any, *, max_input_chars: int) -> ContextBuildResult | None:
    if context is None:
        return None
    if isinstance(context, ContextBuildResult):
        return context
    if isinstance(context, ContextBuilder):
        context.max_input_chars = min(context.max_input_chars, max_input_chars)
        return context.build()
    if isinstance(context, dict):
        allowed = {
            "sources",
            "user_text",
            "facts",
            "ai_generated",
            "untrusted",
        }
        kwargs = {key: value for key, value in context.items() if key in allowed}
        for key in ("sources", "untrusted"):
            if isinstance(kwargs.get(key), list):
                kwargs[key] = sources_from_list(kwargs[key])
        return build_context(
            max_input_chars=min(
                int(context.get("max_input_chars", max_input_chars)), max_input_chars
            ),
            **kwargs,
        )
    if isinstance(context, str):
        return build_context(max_input_chars=max_input_chars, user_text=context)
    return None


def invocation_dict(row: AiInvocation) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "prompt_id": row.prompt_id,
        "prompt_version": row.prompt_version,
        "profile": row.profile,
        "provider": row.provider,
        "model": row.model,
        "status": row.status,
        "error": redact_text(row.error or ""),
        "error_kind": row.error_kind,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cost_usd": row.cost_usd,
        "latency_ms": row.latency_ms,
        "source_refs": list(row.source_refs or []),
        "created_at": row.created_at,
    }


class AIGateway:
    """Kernel AI Gateway (provider routing, prompts, budget, audit, tools)."""

    def __init__(
        self,
        config: AiConfig | Config,
        *,
        db: Database | None = None,
        provider_factory: ProviderFactory | None = None,
        transport: Any = None,
        sleep: Any = None,
        mock_responses: list[Any] | None = None,
        prompt_registry: PromptRegistry | None = None,
        tool_registry: ToolRegistry | None = None,
        clock: Callable[[], float] | None = None,
        actor: Any = None,
    ) -> None:
        self.ai_config = config.ai if isinstance(config, Config) else config
        self.db = db
        self._provider_factory = provider_factory
        self._transport = transport
        self._sleep = sleep
        self._mock_responses = mock_responses
        self.prompts = prompt_registry or get_prompt_registry()
        self.tools = tool_registry or get_tool_registry()
        self._clock = clock or time.monotonic
        self._actor = actor
        self._spent: dict[str, float] = {}
        self._requests: dict[str, list[float]] = {}

    # -- provider / profile helpers ------------------------------------
    def resolve_profile(
        self, profile: str | None = None, *, override: dict[str, Any] | None = None
    ) -> AiProfileConfig:
        name = profile or self.ai_config.default_profile
        resolved = self.ai_config.get_profile(name)
        if resolved is None:
            raise KeyError(f"未知 AI profile: {name}")
        if override:
            merged = AiProfileConfig(**{**resolved.__dict__, **override, "name": name})
            return merged
        return resolved

    def _build_provider(self, profile: AiProfileConfig) -> AIProvider:
        if self._provider_factory is not None:
            return self._provider_factory(profile)
        return build_provider(
            profile,
            transport=self._transport,
            sleep=self._sleep,
            mock_responses=self._mock_responses,
        )

    def _profile_availability(self, profile: AiProfileConfig) -> tuple[bool, str]:
        """Return ``(available, unavailable_reason)`` for one profile.

        ``unavailable_reason`` is empty when available and a user-facing
        Chinese explanation otherwise (issue #35: clear reason in settings).
        """

        if not self.ai_config.enabled:
            return False, "AI 已关闭"
        if profile.provider == "mock":
            return True, ""
        if profile.provider != "openai":
            return False, f"不支持的 provider: {profile.provider}"
        if not profile.model or not profile.model.strip():
            return False, "未配置模型"
        if not profile.api_key_env or not profile.api_key_env.strip():
            return False, "缺少 API Key（未配置 api_key_env）"
        if not profile.key_available():
            return False, f"缺少 API Key（环境变量 {profile.api_key_env} 未设置）"
        if not profile.resolved_base_url().strip():
            return False, "未配置 base_url"
        return True, ""

    def profile_status(self, profile: AiProfileConfig) -> dict[str, Any]:
        available, unavailable_reason = self._profile_availability(profile)
        return {
            "name": profile.name,
            "provider": profile.provider,
            "model": profile.model,
            "base_url": profile.resolved_base_url(),
            "api_key_env": profile.api_key_env,
            "key_available": profile.key_available(),
            "available": available,
            "unavailable_reason": unavailable_reason,
            "timeout_seconds": profile.timeout_seconds,
            "max_output_tokens": profile.max_output_tokens,
            "temperature": profile.temperature,
            "input_cost_per_1k": profile.input_cost_per_1k,
            "output_cost_per_1k": profile.output_cost_per_1k,
            "budget_usd": profile.budget_usd,
        }

    def status(self) -> dict[str, Any]:
        ai = self.ai_config
        profiles = [self.profile_status(profile) for profile in ai.resolved_profiles().values()]
        default = ai.get_profile()
        key_ok = bool(default and default.key_available())
        if not ai.enabled:
            state = "disabled"
        elif default is None or (default.provider == "openai" and not default.model):
            state = "unconfigured"
        elif default.provider == "openai" and not key_ok:
            state = "missing_key"
        else:
            state = "ready"
        if not ai.enabled:
            available = False
            unavailable_reason = "AI 已关闭"
        elif default is None:
            available = False
            unavailable_reason = f"未找到默认 profile: {ai.default_profile}"
        else:
            default_row = self.profile_status(default)
            available = bool(default_row["available"])
            unavailable_reason = str(default_row["unavailable_reason"])
        return {
            "enabled": ai.enabled,
            "state": state,
            "available": available,
            "unavailable_reason": unavailable_reason,
            "default_profile": ai.default_profile,
            "budget_usd": ai.budget_usd,
            "rate_limit_per_minute": ai.rate_limit_per_minute,
            "profiles": profiles,
            "key_available": key_ok,
        }

    # -- budget / rate limit -------------------------------------------
    async def spent_usd(self, owner_id: str) -> float:
        if self.db is not None:
            async with self.db.session() as session:
                rows = (
                    (
                        await session.execute(
                            select(AiInvocation.cost_usd).where(
                                AiInvocation.owner_id == owner_id,
                                AiInvocation.status.in_([STATUS_OK, STATUS_FALLBACK]),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            return round(sum(float(value or 0.0) for value in rows), 8)
        return round(self._spent.get(owner_id, 0.0), 8)

    def _check_rate_limit(self, owner_id: str) -> bool:
        limit = self.ai_config.rate_limit_per_minute
        if limit <= 0:
            return True
        now = self._clock()
        window = [stamp for stamp in self._requests.get(owner_id, []) if now - stamp < 60.0]
        if len(window) >= limit:
            self._requests[owner_id] = window
            return False
        window.append(now)
        self._requests[owner_id] = window
        return True

    def _estimate_request_cost(
        self, profile: AiProfileConfig, system: str, user: str, max_output: int
    ) -> float:
        est_input = estimate_tokens(system + user)
        return estimate_cost_usd(profile, est_input, max_output)

    # -- audit ---------------------------------------------------------
    async def _record_audit(
        self,
        *,
        result: AIResult,
        owner_id: str | None,
        actor_id: str | None,
        db: Database | None,
    ) -> str | None:
        if not owner_id:
            return None
        audit_id = f"aiinv_{secrets.token_hex(8)}"
        self._audit_callback: Callable[[dict[str, Any]], None] | None = getattr(
            self, "_audit_callback", None
        )
        row_data = {
            "id": audit_id,
            "owner_id": owner_id,
            "actor_id": actor_id or owner_id,
            "prompt_id": result.prompt_id,
            "prompt_version": result.prompt_version,
            "profile": result.profile,
            "provider": result.provider,
            "model": result.model,
            "status": result.status,
            "error": result.error[:500],
            "error_kind": result.error_kind,
            "input_tokens": int(result.usage.get("input_tokens", 0)),
            "output_tokens": int(result.usage.get("output_tokens", 0)),
            "cost_usd": float(result.cost_usd),
            "latency_ms": int(result.latency_ms),
            "source_refs": [
                {"id": ref.get("id", ""), "type": ref.get("type", "")} for ref in result.refs
            ],
            "created_at": now_iso(),
        }
        target_db = db or self.db
        if target_db is not None:
            try:
                async with target_db.write_lock, target_db.session() as session:
                    session.add(AiInvocation(**row_data))
                    await session.commit()
            except Exception:
                return None
        elif self._audit_callback is not None:
            try:
                self._audit_callback(row_data)
            except Exception:
                return None
        else:
            return None
        return audit_id

    # -- invoke --------------------------------------------------------
    async def invoke(
        self,
        prompt_id: str,
        variables: dict[str, Any] | None = None,
        *,
        context: Any = None,
        profile: str | None = None,
        profile_override: dict[str, Any] | None = None,
        tools: list[str] | None = None,
        response_schema: dict[str, Any] | None = None,
        structured: bool | None = None,
        prompt_version: int | None = None,
        owner_id: str | None = None,
        actor_id: str | None = None,
        actor: Any = None,
        db: Database | None = None,
        fallback: Any = None,
        confirm: Any = None,
        execute_tools: bool = False,
        max_output_tokens: int | None = None,
    ) -> AIResult:
        started = self._clock()
        target_db = db or self.db
        acting = actor or self._actor
        if owner_id is None and acting is not None:
            owner_id = getattr(acting, "id", None)
        if actor_id is None and acting is not None:
            actor_id = getattr(acting, "id", None)
        if owner_id is None and actor_id is None:
            # Local CLI / tests without explicit actor: fall back to default admin.
            try:
                if target_db is not None:
                    from task_center.services import access

                    default_actor = await access.ensure_default_admin(target_db)
                    owner_id = default_actor.id
                    actor_id = default_actor.id
                    acting = acting or default_actor
            except Exception:
                owner_id = None

        def elapsed_ms() -> int:
            return int(max(0.0, (self._clock() - started) * 1000))

        profile_name = profile or self.ai_config.default_profile
        result = AIResult(ok=False, status=STATUS_ERROR, prompt_id=prompt_id, profile=profile_name)

        # 1) Emergency off switch: never resolve provider or call out.
        if not self.ai_config.enabled:
            result.status = STATUS_DISABLED
            result.error_kind = "disabled"
            result.error = "AI 已通过 ai.enabled=false 关闭"
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result

        # 2) Resolve prompt.
        try:
            prompt: PromptTemplate | None = self.prompts.get(prompt_id, prompt_version)
            if prompt_id == "assistant.chat" and prompt is not None and prompt.version < 3:
                # Issue #26: assistant.chat v2 adds date context + relative time rules.
                # Issue #40: v3 adds GitHub read-only tools guidance.
                prompt = self.prompts.get(prompt_id, 3) or prompt
        except Exception as exc:  # defensive: registry should not raise here
            prompt = None
            result.error = f"prompt 查找失败: {exc}"
        if prompt is None:
            result.status = STATUS_ERROR
            result.error_kind = "unknown_prompt"
            result.error = f"未知 prompt: {prompt_id}"
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        result.prompt_version = prompt.version

        # 3) Resolve profile (configuration errors are structured).
        try:
            resolved_profile = self.resolve_profile(profile_name, override=profile_override)
        except KeyError as exc:
            result.status = STATUS_ERROR
            result.error_kind = "unknown_profile"
            result.error = str(exc)
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        result.provider = resolved_profile.provider
        result.model = resolved_profile.model

        # 4) Availability checks before consuming budget/rate limit.
        if resolved_profile.provider == "openai" and not resolved_profile.key_available():
            result.status = STATUS_UNAVAILABLE
            result.error_kind = ERROR_MISSING_KEY
            result.error = (
                f"未设置环境变量 {resolved_profile.api_key_env or '(api_key_env 为空)'}，AI 不可用"
            )
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        if resolved_profile.provider == "openai" and not resolved_profile.model:
            result.status = STATUS_UNAVAILABLE
            result.error_kind = ERROR_UNAVAILABLE
            result.error = "未配置模型（profile.model 为空）"
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result

        # 5) Context + prompt rendering.
        context_result = _coerce_context(context, max_input_chars=resolved_profile.max_input_chars)
        if context_result is not None:
            result.source_ids = list(context_result.included_source_ids)
            result.refs = list(context_result.refs)
            result.truncated = context_result.truncated

        render_vars: dict[str, Any] = dict(variables or {})
        if context_result is not None:
            render_vars.setdefault("context", context_result.text)
            render_vars.setdefault("sources", context_result.refs)
            render_vars.setdefault("source_ids", context_result.included_source_ids)
        try:
            system_text, user_text = prompt.render(render_vars)
        except Exception as exc:
            result.status = STATUS_ERROR
            result.error_kind = "prompt_render_failed"
            result.error = f"prompt 渲染失败: {type(exc).__name__}: {exc}"
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        if (
            context_result is not None
            and context_result.text
            and "{context}" not in prompt.user
            and "{{context}}" not in prompt.user
        ):
            user_text = f"{user_text}\n\n## 上下文\n{context_result.text}"
        if len(user_text) > resolved_profile.max_input_chars:
            user_text = user_text[: resolved_profile.max_input_chars - 1] + "…"
            result.truncated = True

        # 6) Budget check (before calling the provider).
        budget = (
            resolved_profile.budget_usd
            if resolved_profile.budget_usd is not None
            else self.ai_config.budget_usd
        )
        max_out = max_output_tokens or resolved_profile.max_output_tokens
        estimated_cost = self._estimate_request_cost(
            resolved_profile, system_text, user_text, max_out
        )
        owner_key = owner_id or "_global"
        if budget > 0 and owner_id is not None:
            already_spent = await self.spent_usd(owner_key)
            if already_spent + estimated_cost > budget + 1e-9:
                result.status = STATUS_ERROR
                result.error_kind = "budget_exceeded"
                result.error = (
                    f"AI 预算超限：已用 ${already_spent:.6f}，"
                    f"本次预估 ${estimated_cost:.6f}，上限 ${budget:.2f}"
                )
                result.latency_ms = elapsed_ms()
                result.audit_id = await self._record_audit(
                    result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
                )
                return result

        # 7) Rate limit.
        if owner_id is not None and not self._check_rate_limit(owner_key):
            result.status = STATUS_ERROR
            result.error_kind = "rate_limited"
            result.error = f"AI 调用频率超限（每分钟 {self.ai_config.rate_limit_per_minute} 次）"
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result

        # 8) Tools schemas (read/write separation enforced by ToolRegistry).
        if tools:
            result.tool_schemas = self.tools.schemas(list(tools))

        # 9) Structured output setup.
        schema = response_schema if response_schema is not None else prompt.response_schema
        want_structured = bool(structured) if structured is not None else schema is not None
        if not want_structured:
            schema = None

        # 10) Provider call with one structured-output retry.
        provider = self._build_provider(resolved_profile)
        json_mode = bool(schema) and resolved_profile.provider == "openai"
        current_user = user_text
        response: AIResponse | None = None
        attempts = 0
        validation_errors: list[str] = []
        parsed: Any = None
        max_attempts = 2 if schema else 1
        if schema is None and resolved_profile.provider != "openai":
            max_attempts = 1
        try:
            for attempt in range(max_attempts):
                attempts += 1
                request = AIRequest(
                    model=resolved_profile.model,
                    system=system_text,
                    user=current_user,
                    max_output_tokens=max_out,
                    temperature=resolved_profile.temperature,
                    timeout_seconds=resolved_profile.timeout_seconds,
                    json_mode=json_mode,
                    metadata={
                        "prompt_id": prompt.id,
                        "prompt_version": prompt.version,
                        "profile": resolved_profile.name,
                        "tool_schemas": result.tool_schemas,
                        "owner_id": owner_id,
                    },
                )
                # Enforce configured timeout at the gateway even if a custom
                # provider ignores ``request.timeout_seconds``.
                try:
                    response = await _await_with_timeout(
                        provider.complete(request), resolved_profile.timeout_seconds
                    )
                except TimeoutError as exc:
                    raise AIProviderError("AI 请求超时", kind="timeout", retryable=False) from exc
                if schema is None:
                    break
                try:
                    parsed = parse_json_content(response.text)
                except (ValueError, TypeError) as exc:
                    validation_errors = [f"输出不是合法 JSON: {exc}"]
                    parsed = None
                else:
                    validation_errors = validate_json_schema(parsed, schema)
                if not validation_errors:
                    break
                if attempt + 1 < max_attempts:
                    current_user = (
                        f"{user_text}\n\n上一次输出未通过校验（{'; '.join(validation_errors)}）。"
                        "请只输出符合 JSON schema 的合法 JSON，不要附加解释。"
                    )
        except AIProviderError as exc:
            result.attempts = attempts
            result.error = str(exc)
            result.error_kind = exc.kind
            result.status = (
                STATUS_UNAVAILABLE
                if exc.kind in {ERROR_MISSING_KEY, ERROR_UNAVAILABLE}
                else STATUS_ERROR
            )
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        except Exception as exc:  # never leak unhandled provider errors
            result.attempts = attempts
            result.error = f"AI 调用异常: {type(exc).__name__}: {exc}"
            result.error_kind = ERROR_UNAVAILABLE
            result.status = STATUS_ERROR
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result

        result.attempts = attempts
        if response is None:
            result.status = STATUS_ERROR
            result.error = "AI 未返回响应"
            result.error_kind = ERROR_UNAVAILABLE
            result.latency_ms = elapsed_ms()
            result.audit_id = await self._record_audit(
                result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
            )
            return result
        result.text = response.text
        result.provider = response.provider or resolved_profile.provider
        result.model = response.model or resolved_profile.model
        input_tokens = response.input_tokens or estimate_tokens(system_text + current_user)
        output_tokens = response.output_tokens or estimate_tokens(response.text)
        cost = estimate_cost_usd(resolved_profile, input_tokens, output_tokens)
        result.cost_usd = cost
        result.usage = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "estimated": bool(response.usage_estimated),
        }
        if owner_id is not None and self.db is None:
            self._spent[owner_key] = round(self._spent.get(owner_key, 0.0) + cost, 8)

        # 11) Optional tool-call execution (explicit opt-in; writes still need confirm).
        if execute_tools and tools and parsed is not None and isinstance(parsed, dict):
            raw_calls = parsed.get("tool_calls")
            if isinstance(raw_calls, list):
                for call in raw_calls:
                    if not isinstance(call, dict):
                        continue
                    tool_name = str(call.get("name") or "")
                    tool_args = call.get("arguments") or call.get("args") or {}
                    tool_result: ToolCallResult = await self.execute_tool(
                        tool_name,
                        tool_args if isinstance(tool_args, dict) else {},
                        confirm=confirm,
                        owner_id=owner_id,
                        actor_id=actor_id,
                        allowed_tools=tools,
                        context={"db": target_db, "actor": acting, "owner_id": owner_id},
                        trigger="gateway",
                    )
                    result.tool_calls.append(tool_result.to_dict())

        # 12) Structured validation outcome / fallback.
        if schema is not None:
            if validation_errors:
                result.status = STATUS_FALLBACK if fallback is not None else STATUS_ERROR
                result.error_kind = "invalid_output"
                result.error = "结构化输出校验失败: " + "; ".join(validation_errors)
                result.data = fallback
                result.latency_ms = elapsed_ms()
                result.audit_id = await self._record_audit(
                    result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
                )
                return result
            result.data = parsed

        # 13) Success: build ai_generated metadata and audit.
        result.status = STATUS_OK
        result.ok = True
        result.latency_ms = elapsed_ms()
        result.ai_generated = {
            "prompt_id": prompt.id,
            "prompt_version": prompt.version,
            "profile": resolved_profile.name,
            "provider": result.provider,
            "model": result.model,
            "created_at": now_iso(),
            "source_ids": list(result.source_ids),
            "usage": dict(result.usage),
            "costUsd": result.cost_usd,
        }
        result.audit_id = await self._record_audit(
            result=result, owner_id=owner_id, actor_id=actor_id, db=target_db
        )
        if result.audit_id:
            result.ai_generated["invocation_id"] = result.audit_id
        return result

    # -- tool execution ------------------------------------------------
    async def execute_tool(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        confirm: Any = None,
        owner_id: str | None = None,
        actor_id: str | None = None,
        allowed_tools: list[str] | None = None,
        context: dict[str, Any] | None = None,
        invocation_id: str | None = None,
        conversation_id: str | None = None,
        trigger: str = "gateway",
        timeout_seconds: float | None = None,
    ) -> ToolCallResult:
        from task_center.services.ai_tool_audit import record_tool_invocation

        ctx = context or {}
        audit_db = ctx.get("db") or self.db
        audit_owner = owner_id or (str(ctx.get("owner_id")) if ctx.get("owner_id") else None)
        if allowed_tools is not None and name not in allowed_tools:
            tool_def = self.tools.get(name)
            result = ToolCallResult(
                ok=False,
                tool=name,
                status="error",
                error="工具不在本次允许清单内",
                permission=tool_def.permission if tool_def is not None else PERMISSION_READ,
            )
            await record_tool_invocation(
                audit_db if isinstance(audit_db, Database) else None,
                owner_id=audit_owner,
                actor_id=actor_id or audit_owner,
                tool=name,
                permission=result.permission,
                source=trigger,
                status="rejected",
                ok=False,
                error=result.error,
                error_kind="tool_not_allowed",
                confirmed=None,
                duration_ms=0,
                conversation_id=conversation_id,
                invocation_id=invocation_id,
            )
            return result
        result = await self.tools.execute(
            name,
            args or {},
            confirm=confirm,
            owner_id=owner_id,
            actor_id=actor_id,
            context=context,
            invocation_id=invocation_id,
            conversation_id=conversation_id,
            trigger=trigger,
            timeout_seconds=timeout_seconds,
        )
        if result.status == "error":
            error_kind = "unknown_tool" if "未知 tool" in result.error else "tool_error"
        elif result.status == "ok":
            error_kind = ""
        else:
            error_kind = result.status
        await record_tool_invocation(
            audit_db if isinstance(audit_db, Database) else None,
            owner_id=audit_owner,
            actor_id=actor_id or audit_owner,
            tool=name,
            permission=result.permission,
            source=trigger,
            status=result.status,
            ok=bool(result.ok),
            error=result.error,
            error_kind=error_kind,
            confirmed=result.confirmed,
            duration_ms=result.duration_ms,
            conversation_id=conversation_id,
            invocation_id=invocation_id,
        )
        return result


async def _await_with_timeout(awaitable: Any, timeout_seconds: float) -> Any:
    import asyncio

    return await asyncio.wait_for(awaitable, timeout=timeout_seconds)


# ---------------------------------------------------------------------------
# Audit queries (owner-scoped)


async def list_ai_invocations(
    db: Database,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 100,
    status: str | None = None,
) -> list[dict[str, Any]]:
    from task_center.services import access

    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    statement = select(AiInvocation).where(AiInvocation.owner_id == target)
    if status:
        statement = statement.where(AiInvocation.status == status)
    statement = statement.order_by(AiInvocation.created_at.desc()).limit(max(1, min(limit, 500)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [invocation_dict(row) for row in rows]


async def delete_ai_invocations(
    db: Database,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    invocation_id: str | None = None,
) -> int:
    """Delete audit rows for an owner (or one row). Returns deleted count."""

    from task_center.services import access

    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    async with db.write_lock, db.session() as session:
        statement = delete(AiInvocation).where(AiInvocation.owner_id == target)
        if invocation_id is not None:
            statement = statement.where(AiInvocation.id == invocation_id)
        result = await session.execute(statement)
        await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)


async def ai_status(
    db: Database | None = None, *, config: AiConfig | Config | None = None
) -> dict[str, Any]:
    """Status payload for CLI ``ai status`` and ``GET /api/v1/ai/status``."""

    ai_config: AiConfig
    if isinstance(config, Config):
        ai_config = config.ai
    elif isinstance(config, AiConfig):
        ai_config = config
    else:
        from task_center.config import load_config

        ai_config = load_config().ai
    gateway = AIGateway(ai_config, db=db)
    data = gateway.status()
    if db is not None:
        try:
            async with db.session() as session:
                owner_ids = (await session.execute(select(User.id))).scalars().all()
                if owner_ids:
                    rows = (
                        (
                            await session.execute(
                                select(AiInvocation)
                                .where(AiInvocation.owner_id.in_(list(owner_ids)))
                                .order_by(AiInvocation.created_at.desc())
                                .limit(5)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    data["recent_invocations"] = [invocation_dict(row) for row in rows]
        except Exception:
            data["recent_invocations"] = []
    return data


__all__ = [
    "AIGateway",
    "AIResult",
    "ai_status",
    "delete_ai_invocations",
    "invocation_dict",
    "list_ai_invocations",
    "parse_json_content",
]
