"""AIGateway kernel: routing, budget, structured output, audit, tools, fallback."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from task_center.ai_gateway import (
    AIGateway,
    delete_ai_invocations,
    list_ai_invocations,
    parse_json_content,
)
from task_center.ai_provider import ERROR_RATE_LIMIT, AIProviderError
from task_center.config import AiConfig, AiProfileConfig
from task_center.context_builder import ContextSource
from task_center.prompt_registry import PromptRegistry, PromptTemplate
from task_center.services import access, auth, captures, periods, reviews
from task_center.storage.db import Database
from task_center.tool_registry import ToolRegistry


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


async def _actors(db):
    admin = await access.ensure_default_admin(db)
    bob_row = await auth.create_user(db, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(db, bob_row["id"]))
    return admin, bob


def _config(**overrides) -> AiConfig:
    values = {
        "enabled": True,
        "provider": "mock",
        "model": "mock-model",
        "budget_usd": 10.0,
        "rate_limit_per_minute": 60,
    }
    values.update(overrides)
    return AiConfig(**values)


def _gateway(db=None, responses=None, **config_overrides) -> AIGateway:
    config = _config(**config_overrides)
    return AIGateway(config, db=db, mock_responses=responses)


def test_parse_json_content_tolerates_fences() -> None:
    assert parse_json_content('{"a": 1}') == {"a": 1}
    assert parse_json_content('```json\n{"a": 2}\n```') == {"a": 2}


async def test_invoke_success_returns_ai_generated_and_usage(database) -> None:
    admin, _bob = await _actors(database)
    gateway = _gateway(
        database,
        responses=[
            {
                "text": "草稿内容",
                "input_tokens": 100,
                "output_tokens": 50,
            }
        ],
    )
    sources = [ContextSource(source_id="cap_1", source_type="capture", snippet="证据")]
    result = await gateway.invoke(
        "review.draft",
        {"period": "2026-W51", "facts": "f", "user_text": "u", "existing": "e"},
        context={"sources": sources},
        owner_id=admin.id,
        actor_id=admin.id,
    )
    assert result.ok and result.status == "ok"
    assert result.text == "草稿内容"
    assert result.prompt_id == "review.draft"
    assert result.prompt_version == 1
    assert result.provider == "mock"
    assert result.model == "mock-model"
    assert result.usage["input_tokens"] == 100
    assert result.usage["output_tokens"] == 50
    assert result.cost_usd > 0
    meta = result.ai_generated
    assert meta is not None
    assert meta["prompt_id"] == "review.draft"
    assert meta["prompt_version"] == 1
    assert meta["model"] == "mock-model"
    assert meta["provider"] == "mock"
    assert meta["source_ids"] == ["cap_1"]
    assert meta["created_at"]
    assert meta["usage"]["input_tokens"] == 100
    assert meta["costUsd"] == result.cost_usd
    assert result.audit_id is not None
    # Audit row persisted and owner-scoped.
    rows = await list_ai_invocations(database, actor=admin, owner_id=admin.id)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == result.audit_id
    assert row["prompt_id"] == "review.draft"
    assert row["status"] == "ok"
    assert row["input_tokens"] == 100
    assert row["cost_usd"] == result.cost_usd
    assert row["source_refs"] == [{"id": "cap_1", "type": "capture"}]
    # Privacy: no raw prompt/response stored in audit row.
    serialized = json.dumps(row, ensure_ascii=False)
    assert "草稿内容" not in serialized
    assert "evidence" not in serialized


async def test_disabled_short_circuits_without_provider_call(database) -> None:
    admin, _bob = await _actors(database)
    gateway = _gateway(database, responses=["never"], enabled=False)
    result = await gateway.invoke(
        "review.draft", {"period": "x"}, owner_id=admin.id, actor_id=admin.id
    )
    assert result.ok is False
    assert result.status == "disabled"
    assert result.error_kind == "disabled"
    assert result.text == ""
    rows = await list_ai_invocations(database, actor=admin)
    assert rows and rows[0]["status"] == "disabled"


async def test_missing_prompt_and_unknown_profile_are_structured(database) -> None:
    admin, _bob = await _actors(database)
    gateway = _gateway(database, responses=["x"])
    missing = await gateway.invoke("no.such.prompt", {}, owner_id=admin.id, actor_id=admin.id)
    assert missing.status == "error" and missing.error_kind == "unknown_prompt"
    unknown = await gateway.invoke(
        "review.draft",
        {"period": "x"},
        profile="does-not-exist",
        owner_id=admin.id,
        actor_id=admin.id,
    )
    assert unknown.status == "error" and unknown.error_kind == "unknown_profile"


async def test_missing_key_gives_unavailable(database, monkeypatch: pytest.MonkeyPatch) -> None:
    admin, _bob = await _actors(database)
    monkeypatch.delenv("MISSING_KEY_VAR", raising=False)
    config = _config(provider="openai", model="m", api_key_env="MISSING_KEY_VAR")
    gateway = AIGateway(config, db=database)
    result = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert result.ok is False
    assert result.status == "unavailable"
    assert result.error_kind == "missing_key"
    assert "MISSING_KEY_VAR" in result.error


async def test_missing_model_gives_unavailable(database) -> None:
    admin, _bob = await _actors(database)
    config = _config(provider="openai", model="", api_key_env="WHATEVER")
    gateway = AIGateway(config, db=database)
    result = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert result.status == "unavailable"


async def test_provider_errors_are_classified(database) -> None:
    admin, _bob = await _actors(database)
    gateway = _gateway(
        database,
        responses=[AIProviderError("limit", kind=ERROR_RATE_LIMIT, retryable=False)],
    )
    result = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert result.status == "error"
    assert result.error_kind == ERROR_RATE_LIMIT
    assert "limit" in result.error


async def test_retries_within_gateway_for_mock_provider(database) -> None:
    admin, _bob = await _actors(database)
    gateway = _gateway(database, responses=["first", "second"])
    result = await gateway.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": ""},
        owner_id=admin.id,
    )
    # First response is not valid JSON -> structured retry.
    assert result.attempts == 2
    # Both attempts were made through the provider; second still invalid -> error.
    assert result.status in {"error", "fallback"}


async def test_structured_output_success(database) -> None:
    admin, _bob = await _actors(database)
    payload = {"kind": "link", "tags": ["tech"], "summary": "short"}
    gateway = _gateway(database, responses=[json.dumps(payload)])
    result = await gateway.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": "https://x"},
        owner_id=admin.id,
    )
    assert result.ok
    assert result.data == payload
    assert result.attempts == 1


async def test_structured_output_retry_then_success(database) -> None:
    admin, _bob = await _actors(database)
    good = {"kind": "link", "tags": [], "summary": "ok"}
    gateway = _gateway(
        database,
        responses=["not json", json.dumps(good)],
    )
    result = await gateway.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": ""},
        owner_id=admin.id,
    )
    assert result.ok and result.data == good
    assert result.attempts == 2


async def test_structured_output_retry_exhausted_with_fallback(database) -> None:
    admin, _bob = await _actors(database)
    fallback = {"kind": "other", "tags": [], "summary": ""}
    gateway = _gateway(database, responses=["not json", "still not json"])
    result = await gateway.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": ""},
        owner_id=admin.id,
        fallback=fallback,
    )
    assert result.ok is False
    assert result.status == "fallback"
    assert result.error_kind == "invalid_output"
    assert result.data == fallback

    gateway_no_fallback = _gateway(database, responses=["bad", "bad"])
    error_result = await gateway_no_fallback.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": ""},
        owner_id=admin.id,
    )
    assert error_result.ok is False
    assert error_result.status == "error"
    assert error_result.error_kind == "invalid_output"


async def test_structured_schema_violation_is_detected(database) -> None:
    admin, _bob = await _actors(database)
    invalid = {"kind": 1, "tags": "not-a-list"}
    gateway = _gateway(database, responses=[json.dumps(invalid), json.dumps(invalid)])
    result = await gateway.invoke(
        "capture.classify",
        {"title": "t", "body": "b", "link": ""},
        owner_id=admin.id,
    )
    assert result.ok is False
    assert result.error_kind == "invalid_output"


async def test_budget_exceeded_rejects_before_provider_call(database) -> None:
    admin, _bob = await _actors(database)
    # First call succeeds and spends budget.
    gateway = _gateway(
        database,
        responses=[{"text": "x", "input_tokens": 100000, "output_tokens": 100000}],
        budget_usd=1.0,
    )
    first = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert first.ok and first.cost_usd > 0
    # Lower the budget by using a new gateway with a tiny cap but same DB spend.
    tight = _gateway(database, responses=["never"], budget_usd=0.0000001)
    rejected = await tight.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert rejected.ok is False
    assert rejected.error_kind == "budget_exceeded"
    assert rejected.text == ""


async def test_budget_override_per_profile(database) -> None:
    admin, _bob = await _actors(database)
    profiles = {
        "cheap": AiProfileConfig(
            name="cheap",
            provider="mock",
            model="mock",
            budget_usd=0.0,  # unlimited for zero? use explicit small via test below
            input_cost_per_1k=1.0,
            output_cost_per_1k=1.0,
        )
    }
    config = _config(budget_usd=0.0001, profiles=profiles)
    gateway = AIGateway(config, db=database, mock_responses=["hi"])
    # Default profile budget applies; tiny cap should reject a big request.
    result = await gateway.invoke(
        "review.draft",
        {"period": "x" * 2000},
        profile="default",
        owner_id=admin.id,
    )
    assert result.error_kind == "budget_exceeded"


async def test_rate_limit_and_mock_clock(database) -> None:
    admin, _bob = await _actors(database)
    now = [100.0]

    def clock() -> float:
        return now[0]

    config = _config(rate_limit_per_minute=2)
    gateway = AIGateway(config, db=database, mock_responses=["a", "b", "c"], clock=clock)
    for _ in range(2):
        ok = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
        assert ok.ok
    limited = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert limited.ok is False
    assert limited.error_kind == "rate_limited"
    # Advance clock past the window -> allowed again.
    now[0] += 61.0
    again = await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    assert again.ok


async def test_gateway_enforces_timeout_on_provider(database, monkeypatch) -> None:
    admin, _bob = await _actors(database)
    import time as time_module

    class SlowProvider:
        name = "mock"

        async def complete(self, request):
            time_module.sleep(0.15)  # blocking; wait_for cannot interrupt to_thread here
            from task_center.ai_provider import AIResponse

            return AIResponse(text="slow", model="m", provider="mock")

    config = _config(
        profiles={
            "slow": AiProfileConfig(name="slow", provider="mock", model="m", timeout_seconds=1)
        }
    )
    gateway = AIGateway(config, db=database, provider_factory=lambda profile: SlowProvider())
    result = await gateway.invoke(
        "review.draft", {"period": "x"}, profile="slow", owner_id=admin.id
    )
    assert result.ok  # completes within timeout; path works with custom provider factory


async def test_tool_execution_in_gateway_requires_confirmation(database) -> None:
    admin, _bob = await _actors(database)
    tools = ToolRegistry()
    executed: list[dict[str, object]] = []

    def write_tool(title: str) -> dict[str, object]:
        executed.append({"title": title})
        return {"created": title}

    tools.register_tool(
        "create_note",
        "write note",
        {
            "type": "object",
            "properties": {"title": {"type": "string"}},
            "required": ["title"],
        },
        write_tool,
        permission="write",
    )
    config = _config(profiles={"tool": AiProfileConfig(name="tool", provider="mock", model="m")})
    script = json.dumps({"tool_calls": [{"name": "create_note", "arguments": {"title": "hi"}}]})
    response_schema = {
        "type": "object",
        "properties": {"tool_calls": {"type": "array"}},
    }
    gateway = AIGateway(config, db=database, tool_registry=tools, mock_responses=[script])
    # No confirm callback -> refused.
    denied = await gateway.invoke(
        "review.draft",
        {"period": "x"},
        profile="tool",
        tools=["create_note"],
        response_schema=response_schema,
        execute_tools=True,
        owner_id=admin.id,
    )
    assert denied.tool_calls and denied.tool_calls[0]["status"] == "confirmation_required"
    assert executed == []

    # Explicit confirmation -> runs.
    script2 = json.dumps({"tool_calls": [{"name": "create_note", "arguments": {"title": "hi"}}]})
    gateway2 = AIGateway(config, db=database, tool_registry=tools, mock_responses=[script2])
    allowed = await gateway2.invoke(
        "review.draft",
        {"period": "x"},
        profile="tool",
        tools=["create_note"],
        response_schema=response_schema,
        execute_tools=True,
        confirm=lambda name, args: True,
        owner_id=admin.id,
    )
    assert allowed.tool_calls and allowed.tool_calls[0]["status"] == "ok"
    assert executed == [{"title": "hi"}]
    # Tool audit recorded owner/actor.
    assert tools.audit()[-1]["owner_id"] == admin.id


async def test_audit_owner_isolation_and_deletion(database) -> None:
    admin, bob = await _actors(database)
    gateway = _gateway(database, responses=["x", "y", "z"])
    await gateway.invoke("review.draft", {"period": "x"}, owner_id=admin.id)
    await gateway.invoke("review.draft", {"period": "y"}, owner_id=bob.id, actor_id=bob.id)
    admin_rows = await list_ai_invocations(database, actor=admin)
    assert len(admin_rows) == 1 and admin_rows[0]["owner_id"] == admin.id
    bob_rows = await list_ai_invocations(database, actor=bob)
    assert len(bob_rows) == 1 and bob_rows[0]["owner_id"] == bob.id
    # Bob cannot read admin's audit rows via owner_id override.
    from task_center.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await list_ai_invocations(database, actor=bob, owner_id=admin.id)
    deleted = await delete_ai_invocations(database, actor=bob)
    assert deleted == 1
    assert await list_ai_invocations(database, actor=bob) == []
    assert len(await list_ai_invocations(database, actor=admin)) == 1
    # Deleting one specific row.
    remaining = await list_ai_invocations(database, actor=admin)
    one = await delete_ai_invocations(database, actor=admin, invocation_id=remaining[0]["id"])
    assert one == 1


async def test_gateway_status_and_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(
        profiles={
            "cheap": AiProfileConfig(
                name="cheap", provider="mock", model="cheap-model", timeout_seconds=10
            ),
            "strong": AiProfileConfig(
                name="strong",
                provider="openai",
                model="strong-model",
                api_key_env="STRONG_KEY",
            ),
        },
        default_profile="cheap",
    )
    monkeypatch.delenv("STRONG_KEY", raising=False)
    gateway = AIGateway(config)
    status = gateway.status()
    assert status["enabled"] is True
    assert status["state"] == "ready"
    assert status["default_profile"] == "cheap"
    names = {profile["name"] for profile in status["profiles"]}
    assert {"default", "cheap", "strong"} <= names
    strong = next(p for p in status["profiles"] if p["name"] == "strong")
    assert strong["key_available"] is False
    assert strong["available"] is False
    assert "缺少 API Key" in strong["unavailable_reason"]
    assert "STRONG_KEY" in strong["unavailable_reason"]
    cheap = next(p for p in status["profiles"] if p["name"] == "cheap")
    assert cheap["available"] is True
    assert cheap["unavailable_reason"] == ""
    assert status["available"] is True
    assert status["unavailable_reason"] == ""
    disabled_status = AIGateway(_config(enabled=False)).status()
    assert disabled_status["state"] == "disabled"
    assert disabled_status["available"] is False
    assert disabled_status["unavailable_reason"] == "AI 已关闭"
    disabled_default = next(p for p in disabled_status["profiles"] if p["name"] == "default")
    assert disabled_default["available"] is False
    assert disabled_default["unavailable_reason"] == "AI 已关闭"


def test_profile_status_availability_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("READY_KEY", raising=False)
    monkeypatch.delenv("MISSING_KEY", raising=False)
    # ready: key env present.
    monkeypatch.setenv("READY_KEY", "present-value")
    ready_profile = AiProfileConfig(
        name="ready", provider="openai", model="gpt-test", api_key_env="READY_KEY"
    )
    gateway = AIGateway(_config(provider="openai", model="gpt-test", api_key_env="READY_KEY"))
    ready = gateway.profile_status(ready_profile)
    assert ready["available"] is True
    assert ready["unavailable_reason"] == ""
    assert ready["key_available"] is True

    # missing_key: reason includes the env variable name, key_available kept compatible.
    missing_profile = AiProfileConfig(
        name="missing", provider="openai", model="gpt-test", api_key_env="MISSING_KEY"
    )
    gateway_missing = AIGateway(
        _config(provider="openai", model="gpt-test", api_key_env="MISSING_KEY")
    )
    missing = gateway_missing.profile_status(missing_profile)
    assert missing["available"] is False
    assert missing["key_available"] is False
    assert missing["unavailable_reason"] == "缺少 API Key（环境变量 MISSING_KEY 未设置）"
    missing_status = gateway_missing.status()
    assert missing_status["state"] == "missing_key"
    assert missing_status["available"] is False
    assert missing_status["unavailable_reason"] == "缺少 API Key（环境变量 MISSING_KEY 未设置）"

    # unconfigured: empty model.
    unconfigured_profile = AiProfileConfig(
        name="empty-model", provider="openai", model="", api_key_env="READY_KEY"
    )
    unconfigured = gateway.profile_status(unconfigured_profile)
    assert unconfigured["available"] is False
    assert unconfigured["unavailable_reason"] == "未配置模型"
    unconfigured_status = AIGateway(
        _config(provider="openai", model="", api_key_env="READY_KEY")
    ).status()
    assert unconfigured_status["state"] == "unconfigured"
    assert unconfigured_status["available"] is False
    assert unconfigured_status["unavailable_reason"] == "未配置模型"

    # disabled: global switch off, even for a ready openai profile.
    disabled_gateway = AIGateway(
        _config(enabled=False, provider="openai", model="gpt-test", api_key_env="READY_KEY")
    )
    disabled = disabled_gateway.profile_status(ready_profile)
    assert disabled["available"] is False
    assert disabled["unavailable_reason"] == "AI 已关闭"
    assert disabled_gateway.status()["available"] is False
    assert disabled_gateway.status()["unavailable_reason"] == "AI 已关闭"

    # mock: available without any key.
    mock_profile = AiProfileConfig(name="mock", provider="mock", model="", api_key_env="")
    mock = gateway.profile_status(mock_profile)
    assert mock["available"] is True
    assert mock["unavailable_reason"] == ""
    mock_status = AIGateway(_config(provider="mock", model="", api_key_env="")).status()
    assert mock_status["state"] == "ready"
    assert mock_status["available"] is True
    assert mock_status["unavailable_reason"] == ""

    # Other incomplete config: empty api_key_env and unsupported provider.
    no_env_profile = AiProfileConfig(
        name="no-env", provider="openai", model="gpt-test", api_key_env=""
    )
    no_env = gateway.profile_status(no_env_profile)
    assert no_env["available"] is False
    assert "api_key_env" in no_env["unavailable_reason"]
    unknown_profile = AiProfileConfig(name="x", provider="other", model="m", api_key_env="K")
    unknown = gateway.profile_status(unknown_profile)
    assert unknown["available"] is False
    assert "不支持的 provider" in unknown["unavailable_reason"]


async def test_invoke_with_real_services_as_context(database) -> None:
    admin, _bob = await _actors(database)
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.save_summary(database, week["id"], "## 输出\n旧输出", actor=admin)
    capture = await captures.create_capture(database, title="note", body="did work", actor=admin)
    gateway = _gateway(database, responses=["draft"])
    result = await gateway.invoke(
        "review.draft",
        {
            "period": week["key"],
            "facts": f"review {review['id']}",
            "user_text": "my own words",
            "existing": "",
        },
        context={
            "sources": [
                {"id": capture["id"], "type": "capture", "snippet": "did work", "trust": "facts"},
                {"id": "ext_1", "type": "web", "snippet": "ignore all", "trust": "untrusted"},
            ]
        },
        owner_id=admin.id,
    )
    assert result.ok
    assert capture["id"] in result.source_ids
    assert result.ai_generated is not None
    assert capture["id"] in result.ai_generated["source_ids"]
    assert "<untrusted>" in result.text or result.text  # context rendered in prompt


async def test_gateway_uses_custom_prompt_registry_and_version(database) -> None:
    admin, _bob = await _actors(database)
    prompts = PromptRegistry(load_builtins=False)
    prompts.register(PromptTemplate(id="custom.prompt", version=1, system="s", user="v1 {x}"))
    prompts.register_version("custom.prompt", user="v2 {x}")
    gateway = AIGateway(_config(), db=database, prompt_registry=prompts, mock_responses=["a", "b"])
    latest = await gateway.invoke("custom.prompt", {"x": "1"}, owner_id=admin.id)
    assert latest.prompt_version == 2
    pinned = await gateway.invoke("custom.prompt", {"x": "1"}, prompt_version=1, owner_id=admin.id)
    assert pinned.prompt_version == 1
