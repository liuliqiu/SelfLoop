"""Assistant service: conversation storage, bounded tool loop, action adoption."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import pytest
import pytest_asyncio

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import AIProviderError, AIRequest, AIResponse, MockProvider
from task_center.config import AiConfig, AiProfileConfig
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access, assistant, auth, captures, periods, reviews
from task_center.storage.db import Database
from task_center.tool_registry import reset_tool_registry


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def actors(database):
    admin = await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    return admin, bob


@pytest.fixture(autouse=True)
def _clean_tools():
    reset_tool_registry()
    yield
    reset_tool_registry()


def _ai_config(**overrides: Any) -> AiConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "provider": "mock",
        "model": "mock-model",
        "budget_usd": 10.0,
        "rate_limit_per_minute": 120,
    }
    values.update(overrides)
    return AiConfig(**values)


def _gateway(db, responses, **config_overrides: Any) -> AIGateway:
    # Share one provider instance across model steps so scripted responses advance.
    provider = MockProvider(list(responses))
    return AIGateway(
        _ai_config(**config_overrides),
        db=db,
        provider_factory=lambda profile: provider,
    )


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Conversation storage


def test_conversation_crud_and_owner_isolation(config, actors) -> None:
    admin, bob = actors
    created = assistant.create_conversation(config, admin)
    assert created["id"].startswith("conv_")
    assert created["owner_id"] == admin.id
    assert created["messages"] == []
    # Directory is private and lives under spaces/<owner>/assistant.
    directory = config.data_dir / "spaces" / admin.id / "assistant"
    assert directory.is_dir()
    assert os.stat(directory).st_mode & 0o777 == 0o700
    path = directory / f"{created['id']}.json"
    assert path.is_file()

    updated = assistant.append_message(
        config,
        admin,
        created["id"],
        {"role": "user", "content": "第一个问题，关于本周复盘"},
    )
    assert updated["title"].startswith("第一个问题")
    assert len(updated["messages"]) == 1
    fetched = assistant.get_conversation(config, admin, created["id"])
    assert fetched["messages"][0]["content"] == "第一个问题，关于本周复盘"

    # Bob cannot read/delete admin's conversation.
    with pytest.raises(NotFoundError):
        assistant.get_conversation(config, bob, created["id"])
    with pytest.raises(NotFoundError):
        assistant.delete_conversation(config, bob, created["id"])
    with pytest.raises(NotFoundError):
        assistant.append_message(config, bob, created["id"], {"role": "user", "content": "x"})
    assert assistant.list_conversations(config, bob) == []
    # Bob's file cannot be placed in admin's space by id crafting.
    with pytest.raises(ValidationError):
        assistant.get_conversation(config, bob, "../" + admin.id)

    assistant.delete_conversation(config, admin, created["id"])
    assert not path.exists()
    with pytest.raises(NotFoundError):
        assistant.get_conversation(config, admin, created["id"])
    # Deleting again is NotFound.
    with pytest.raises(NotFoundError):
        assistant.delete_conversation(config, admin, created["id"])


def test_conversation_id_validation_blocks_traversal(config, actors) -> None:
    admin, _bob = actors
    for bad in ("../escape", "..", "conv_../x", "conv_ok/../../x", "", "abc", "conv_" + "a" * 50):
        with pytest.raises(ValidationError):
            assistant.get_conversation(config, admin, bad)
    # Direct file with another owner's id is rejected even if placed in owner dir.
    directory = config.data_dir / "spaces" / admin.id / "assistant"
    directory.mkdir(parents=True, exist_ok=True)
    forged = directory / "conv_forged123.json"
    forged.write_text(
        json.dumps({"id": "conv_forged123", "owner_id": "u_someone_else", "messages": []}),
        encoding="utf-8",
    )
    with pytest.raises(NotFoundError):
        assistant.get_conversation(config, admin, "conv_forged123")


def test_conversation_list_sorted_by_updated_at_and_persisted(config, actors) -> None:
    admin, bob = actors
    first = assistant.create_conversation(config, admin, title="first")
    second = assistant.create_conversation(config, admin, title="second")
    # Force distinct updated_at timestamps deterministically by rewriting files.
    stamps = (
        (first, "2026-12-01T00:00:00+00:00"),
        (second, "2026-12-02T00:00:00+00:00"),
    )
    for conversation, stamp in stamps:
        data = assistant.get_conversation(config, admin, conversation["id"])
        data["updated_at"] = stamp
        path = config.data_dir / "spaces" / admin.id / "assistant" / f"{conversation['id']}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
    listed = assistant.list_conversations(config, admin)
    assert [item["id"] for item in listed] == [second["id"], first["id"]]
    assert listed[0]["title"] == "second"

    assistant.create_conversation(config, bob, title="bob-only")
    assert [item["title"] for item in assistant.list_conversations(config, bob)] == ["bob-only"]
    assert len(assistant.list_conversations(config, admin)) == 2

    # A fresh Config pointing at the same data_dir reads persisted conversations.
    from task_center.config import Config

    fresh = Config(
        project_root=config.project_root,
        config_path=config.config_path,
        data_dir=config.data_dir,
        database_path=config.database_path,
        logs_dir=config.logs_dir,
    )
    reloaded = assistant.get_conversation(fresh, admin, second["id"])
    assert reloaded["title"] == "second"


def test_history_trimming_bounds_context(config, actors) -> None:
    admin, _bob = actors
    conversation = assistant.create_conversation(config, admin)
    for index in range(40):
        conversation = assistant.append_message(
            config,
            admin,
            conversation["id"],
            {"role": "user" if index % 2 == 0 else "assistant", "content": f"message-{index}"},
        )
    history = assistant._history_context(conversation)
    lines = history.splitlines()
    assert len(lines) <= assistant.MAX_HISTORY_MESSAGES
    assert len(history) <= assistant.MAX_HISTORY_CHARS + 500
    assert "message-0" not in history
    assert "message-39" in history


# ---------------------------------------------------------------------------
# run_turn: happy path, tool loop, audit


async def test_run_turn_tool_loop_executes_read_tools_and_persists(
    database, config, actors
) -> None:
    admin, _bob = actors
    await captures.create_capture(database, title="读书笔记", body="内容", actor=admin)
    gateway = _gateway(
        database,
        responses=[
            _json(
                {
                    "tool_calls": [
                        {"name": "get_captures", "arguments": {"limit": 5}},
                        {"name": "list_periods", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "你最近有一条捕获：读书笔记。"}),
        ],
    )
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "我最近有哪些捕获？",
        gateway=gateway,
    )
    assert result["ok"] and result["status"] == "ok"
    assert result["steps"] == 2
    assert result["message"]["content"] == "你最近有一条捕获：读书笔记。"
    assert len(result["tools"]) == 2
    names = [tool["name"] for tool in result["tools"]]
    assert names == ["get_captures", "list_periods"]
    assert all(tool["status"] == "ok" and tool["ok"] for tool in result["tools"])
    assert result["tools"][0]["result"]["captures"][0]["title"] == "读书笔记"
    assert result["pending_actions"] == []

    conversation = result["conversation"]
    assert conversation["owner_id"] == admin.id
    assert conversation["title"].startswith("我最近有哪些捕获")
    assert [message["role"] for message in conversation["messages"]] == ["user", "assistant"]
    assistant_message = conversation["messages"][1]
    assert assistant_message["ai_generated"]["prompt_id"] == "assistant.chat"
    assert assistant_message["ai_generated"]["model"] == "mock-model"
    assert assistant_message["ai_generated"]["invocation_id"]
    assert assistant_message["ai_generated"]["usage"]
    assert assistant_message["ai_generated"]["costUsd"] >= 0
    assert len(assistant_message["tools"]) == 2
    assert assistant_message["actions"] == []

    # Each invoke created an ai_invocations audit row (2 model calls).
    rows = await _invocations(database, admin)
    assert len(rows) == 2
    assert all(row["prompt_id"] == "assistant.chat" for row in rows)
    assert rows[0]["status"] == "ok"

    # Continue same conversation: history included, conversation persisted.
    gateway2 = _gateway(database, responses=[_json({"answer": "继续回答"})])
    followup = await assistant.run_turn(
        database,
        config,
        admin,
        "继续",
        conversation["id"],
        gateway=gateway2,
    )
    assert followup["conversation"]["id"] == conversation["id"]
    assert len(followup["conversation"]["messages"]) == 4
    stored = assistant.get_conversation(config, admin, conversation["id"])
    assert len(stored["messages"]) == 4


async def _invocations(database, actor):
    from task_center.ai_gateway import list_ai_invocations

    return await list_ai_invocations(database, actor=actor, owner_id=actor.id)


async def test_run_turn_feedback_includes_tool_results(database, config, actors) -> None:
    admin, _bob = actors
    await captures.create_capture(database, title="alpha", actor=admin)
    captured_requests: list[AIRequest] = []

    class RecordingProvider:
        name = "mock"

        def __init__(self) -> None:
            self._responses = [
                _json({"tool_calls": [{"name": "get_captures", "arguments": {"limit": 3}}]}),
                _json({"answer": "done"}),
            ]

        async def complete(self, request: AIRequest) -> AIResponse:
            captured_requests.append(request)
            text = self._responses.pop(0)
            return AIResponse(text=text, model=request.model, provider="mock")

    shared = RecordingProvider()
    gateway = AIGateway(
        _ai_config(),
        db=database,
        provider_factory=lambda profile: shared,
    )
    result = await assistant.run_turn(database, config, admin, "看看捕获", gateway=gateway)
    assert result["ok"]
    assert len(captured_requests) == 2
    assert "alpha" not in captured_requests[0].user
    assert "alpha" in captured_requests[1].user
    assert "tool_results" not in result["conversation"]["messages"][1]["content"]


async def test_run_turn_stops_at_max_steps(database, config, actors) -> None:
    admin, _bob = actors
    calls = [_json({"tool_calls": [{"name": "list_periods", "arguments": {}}]}) for _ in range(5)]
    gateway = _gateway(database, responses=calls)
    result = await assistant.run_turn(database, config, admin, "循环", gateway=gateway, max_steps=2)
    assert result["status"] == "ok"
    assert result["steps"] == 2
    assert len(result["tools"]) == 1  # step 1 executed; step 2 hit max_steps
    assert "最大工具调用步数" in result["message"]["content"]
    rows = await _invocations(database, admin)
    assert len(rows) == 2


async def test_run_turn_rejects_write_and_unknown_tool_calls(database, config, actors) -> None:
    admin, _bob = actors
    gateway = _gateway(
        database,
        responses=[
            _json(
                {
                    "tool_calls": [
                        {"name": "create_capture", "arguments": {"title": "should not run"}},
                        {"name": "delete_everything", "arguments": {}},
                    ]
                }
            ),
            _json({"answer": "无法直接执行写操作，请确认建议。"}),
        ],
    )
    result = await assistant.run_turn(database, config, admin, "帮我建一条捕获", gateway=gateway)
    assert result["ok"]
    statuses = {(tool["name"], tool["status"]) for tool in result["tools"]}
    assert ("create_capture", "rejected") in statuses
    assert ("delete_everything", "rejected") in statuses
    assert result["tools"][0]["result"] is None
    assert any("写操作" in (tool["error"] or "") for tool in result["tools"])
    assert await captures.list_captures(database, actor=admin) == []


async def test_run_turn_proposed_actions_are_pending_not_executed(database, config, actors) -> None:
    admin, _bob = actors
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.save_summary(database, week["id"], "## 输出\n内容", actor=admin)
    gateway = _gateway(
        database,
        responses=[
            _json(
                {
                    "answer": "建议如下",
                    "proposed_actions": [
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "AI 建议捕获", "body": "内容"},
                            "summary": "创建一条捕获",
                        },
                        {
                            "tool": "create_plan_item",
                            "arguments": {"title": "AI 建议计划"},
                            "summary": "创建计划项",
                        },
                        {
                            "tool": "update_review_intent",
                            "arguments": {"review_id": review["id"], "intent": "AI 意图建议"},
                            "summary": "更新复盘意图",
                        },
                        {
                            "tool": "drop_database",
                            "arguments": {},
                            "summary": "bad",
                        },
                        {
                            "tool": "create_capture",
                            "arguments": {"bogus": 1},
                            "summary": "bad args",
                        },
                    ],
                }
            )
        ],
    )
    result = await assistant.run_turn(database, config, admin, "给我建议", gateway=gateway)
    assert result["ok"]
    actions = result["pending_actions"]
    assert len(actions) == 3
    assert all(action["status"] == "pending" for action in actions)
    assert {action["tool"] for action in actions} == {
        "create_capture",
        "create_plan_item",
        "update_review_intent",
    }
    assert all(action["id"].startswith("act_") for action in actions)
    # Invalid / unknown proposals recorded in tools but not as actions.
    rejected = [tool for tool in result["tools"] if tool["status"] in {"rejected", "invalid_args"}]
    assert len(rejected) == 2
    # No business data was written automatically.
    assert await captures.list_captures(database, actor=admin) == []
    assert await captures.list_plan_items(database, actor=admin) == []
    untouched = await reviews.get_review(database, review["id"], actor=admin)
    assert untouched["intent"] == ""
    # Stored on the assistant message.
    stored_actions = result["message"]["actions"]
    assert [action["id"] for action in stored_actions] == [action["id"] for action in actions]


async def test_run_turn_ai_disabled_unavailable_and_provider_errors(
    database, config, actors, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, _bob = actors
    # Disabled via config.
    disabled_config = _replace_ai(config, _ai_config(enabled=False))
    gateway = AIGateway(disabled_config.ai, db=database)
    result = await assistant.run_turn(database, disabled_config, admin, "你好", gateway=gateway)
    assert result["ok"] is False
    assert result["status"] == "disabled"
    assert "关闭" in result["error"]
    assert result["conversation"]["messages"][-1]["role"] == "assistant"
    # Gateway itself short-circuits without provider access and records audit.
    assert result["message"]["ai_generated"]["status"] == "disabled"

    # Missing key -> unavailable via gateway.
    monkeypatch.delenv("ASSISTANT_MISSING_KEY", raising=False)
    missing_key_ai = _ai_config(provider="openai", model="m", api_key_env="ASSISTANT_MISSING_KEY")
    missing_key_config = _replace_ai(config, missing_key_ai)
    gateway_missing = AIGateway(missing_key_ai, db=database)
    unavailable = await assistant.run_turn(
        database, missing_key_config, admin, "你好", gateway=gateway_missing
    )
    assert unavailable["status"] == "unavailable"
    assert unavailable["error_kind"] == "missing_key"
    assert "ASSISTANT_MISSING_KEY" in unavailable["error"]

    # Provider error -> structured error.
    gateway_error = _gateway(
        database,
        responses=[AIProviderError("rate limited", kind="rate_limit", retryable=False)],
    )
    errored = await assistant.run_turn(database, config, admin, "你好", gateway=gateway_error)
    assert errored["ok"] is False
    assert errored["status"] == "error"
    assert "rate limited" in errored["error"]


def _replace_ai(config, ai_config: AiConfig):
    from dataclasses import replace

    return replace(config, ai=ai_config)


async def test_run_turn_timeout_returns_structured_error(database, config, actors) -> None:
    admin, _bob = actors
    gateway = _gateway(database, responses=[{"text": "slow", "delay": 0.3}])
    result = await assistant.run_turn(
        database,
        config,
        admin,
        "慢请求",
        gateway=gateway,
        timeout_seconds=0.05,
    )
    assert result["ok"] is False
    assert result["status"] == "timeout"
    assert "超时" in result["error"]
    assert result["conversation"]["messages"][-1]["role"] == "assistant"


async def test_run_turn_validates_message_and_owner(database, config, actors) -> None:
    admin, bob = actors
    gateway = _gateway(database, responses=[_json({"answer": "ok"})])
    with pytest.raises(ValidationError):
        await assistant.run_turn(database, config, admin, "   ", gateway=gateway)
    with pytest.raises(ValidationError):
        await assistant.run_turn(database, config, admin, "x" * 9000, gateway=gateway)
    # Bob cannot run a turn in admin's conversation.
    admin_conv = assistant.create_conversation(config, admin)
    with pytest.raises(NotFoundError):
        await assistant.run_turn(database, config, bob, "hi", admin_conv["id"], gateway=gateway)


# ---------------------------------------------------------------------------
# adopt / reject actions


async def _turn_with_actions(database, config, admin, proposals: list[dict[str, Any]]):
    gateway = _gateway(
        database,
        responses=[_json({"answer": "建议", "proposed_actions": proposals})],
    )
    return await assistant.run_turn(database, config, admin, "给建议", gateway=gateway)


async def test_adopt_capture_and_plan_item_and_reject(database, config, actors) -> None:
    admin, bob = actors
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    result = await _turn_with_actions(
        database,
        config,
        admin,
        [
            {
                "tool": "create_capture",
                "arguments": {"title": "采纳的捕获", "body": "正文"},
                "summary": "创建捕获",
            },
            {
                "tool": "create_plan_item",
                "arguments": {"title": "采纳的计划", "detail": "细节", "period_id": week["id"]},
                "summary": "创建计划项",
            },
            {
                "tool": "create_capture",
                "arguments": {"title": "被拒绝的捕获"},
                "summary": "稍后再说",
            },
        ],
    )
    conversation_id = result["conversation"]["id"]
    capture_action, plan_action, reject_me = result["pending_actions"]

    # Bob cannot adopt admin's actions.
    with pytest.raises(NotFoundError):
        await assistant.adopt_action(database, config, bob, conversation_id, capture_action["id"])
    with pytest.raises(NotFoundError):
        assistant.reject_action(config, bob, conversation_id, capture_action["id"])
    # Unknown action id.
    with pytest.raises(NotFoundError):
        await assistant.adopt_action(database, config, admin, conversation_id, "act_missing")

    adopted_capture = await assistant.adopt_action(
        database, config, admin, conversation_id, capture_action["id"]
    )
    assert adopted_capture["ok"]
    assert adopted_capture["status"] == "adopted"
    assert adopted_capture["action"]["status"] == "adopted"
    assert adopted_capture["action"]["result"]["title"] == "采纳的捕获"
    caps = await captures.list_captures(database, actor=admin)
    assert [c["title"] for c in caps] == ["采纳的捕获"]

    # Repeated adoption is idempotent: no duplicate capture.
    again = await assistant.adopt_action(
        database, config, admin, conversation_id, capture_action["id"]
    )
    assert again["status"] == "already_adopted"
    assert len(await captures.list_captures(database, actor=admin)) == 1

    adopted_plan = await assistant.adopt_action(
        database, config, admin, conversation_id, plan_action["id"]
    )
    assert adopted_plan["ok"]
    items = await captures.list_plan_items(database, actor=admin)
    assert [item["title"] for item in items] == ["采纳的计划"]
    assert items[0]["period_id"] == week["id"]

    # Reject does not write anything and cannot be adopted afterwards.
    rejected = assistant.reject_action(config, admin, conversation_id, reject_me["id"])
    assert rejected["ok"] and rejected["status"] == "rejected"
    assert rejected["action"]["status"] == "rejected"
    assert len(await captures.list_captures(database, actor=admin)) == 1
    rejected_again = assistant.reject_action(config, admin, conversation_id, reject_me["id"])
    assert rejected_again["status"] == "already_rejected"
    with pytest.raises(ConflictError):
        await assistant.adopt_action(database, config, admin, conversation_id, reject_me["id"])
    assert len(await captures.list_captures(database, actor=admin)) == 1
    # Adopted action cannot be rejected.
    with pytest.raises(ConflictError):
        assistant.reject_action(config, admin, conversation_id, capture_action["id"])

    # Persisted state reflects decisions.
    stored = assistant.get_conversation(config, admin, conversation_id)
    statuses = {
        action["id"]: action["status"]
        for message in stored["messages"]
        for action in message.get("actions") or []
    }
    assert statuses[capture_action["id"]] == "adopted"
    assert statuses[plan_action["id"]] == "adopted"
    assert statuses[reject_me["id"]] == "rejected"


async def test_adopt_update_review_intent_preserves_other_fields(database, config, actors) -> None:
    admin, _bob = actors
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    review = await reviews.save_summary(database, week["id"], "## 输出\n内容", actor=admin)
    await reviews.save_review(
        database,
        review["id"],
        fields={"output_text": "keep me", "input_summary": "input"},
        actor=admin,
    )
    result = await _turn_with_actions(
        database,
        config,
        admin,
        [
            {
                "tool": "update_review_intent",
                "arguments": {"review_id": review["id"], "intent": "AI 建议的意图"},
                "summary": "更新意图",
            }
        ],
    )
    action = result["pending_actions"][0]
    before = await reviews.get_review(database, review["id"], actor=admin)
    assert before["intent"] == ""
    adopted = await assistant.adopt_action(
        database, config, admin, result["conversation"]["id"], action["id"]
    )
    assert adopted["ok"] and adopted["status"] == "adopted"
    after = await reviews.get_review(database, review["id"], actor=admin)
    assert after["intent"] == "AI 建议的意图"
    assert after["output_text"] == "keep me"
    assert after["input_summary"] == "input"


async def test_adopt_failure_does_not_mark_adopted(database, config, actors) -> None:
    admin, _bob = actors
    result = await _turn_with_actions(
        database,
        config,
        admin,
        [
            {
                "tool": "create_plan_item",
                "arguments": {"title": "孤儿计划", "period_id": "per_missing"},
                "summary": "引用不存在周期",
            }
        ],
    )
    action = result["pending_actions"][0]
    failed = await assistant.adopt_action(
        database, config, admin, result["conversation"]["id"], action["id"]
    )
    assert failed["ok"] is False
    assert failed["action"]["status"] == "pending"
    assert "period" in failed["action"]["error"] or "NotFound" in failed["action"]["error"]
    assert await captures.list_plan_items(database, actor=admin) == []


async def test_run_turn_uses_injected_provider_factory_and_max_steps_bound(
    database, config, actors
) -> None:
    admin, _bob = actors
    calls: list[AIRequest] = []

    class ScriptedProvider:
        name = "mock"

        def __init__(self) -> None:
            self._responses = [
                _json({"tool_calls": [{"name": "list_requests", "arguments": {}}]}),
                _json({"tool_calls": [{"name": "list_deliveries", "arguments": {}}]}),
                _json({"answer": "完成"}),
            ]

        async def complete(self, request: AIRequest) -> AIResponse:
            calls.append(request)
            return AIResponse(text=self._responses.pop(0), model=request.model, provider="mock")

    shared = ScriptedProvider()
    gateway = AIGateway(
        _ai_config(
            profiles={
                "assistant": AiProfileConfig(
                    name="assistant", provider="mock", model="assistant-model"
                )
            }
        ),
        db=database,
        provider_factory=lambda profile: shared,
    )
    result = await assistant.run_turn(
        database, config, admin, "状态查询", gateway=gateway, profile="assistant", max_steps=3
    )
    assert result["ok"]
    assert result["steps"] == 3
    assert len(calls) == 3
    assert result["message"]["content"] == "完成"
    assert [tool["name"] for tool in result["tools"]] == ["list_requests", "list_deliveries"]
    # The system prompt (first request) instructs read-only tool use.
    system_messages = [call.system for call in calls]
    assert all("SelfLoop 助手" in system for system in system_messages)
    assert all("shell" in system for system in system_messages)


async def test_concurrent_turn_timeout_cancels_cleanly(database, config, actors) -> None:
    admin, _bob = actors

    class HangingProvider:
        name = "mock"

        async def complete(self, request: AIRequest) -> AIResponse:
            await asyncio.sleep(5)
            return AIResponse(text="never", model=request.model, provider="mock")

    hanging = HangingProvider()
    gateway = AIGateway(_ai_config(), db=database, provider_factory=lambda profile: hanging)
    result = await assistant.run_turn(
        database, config, admin, "hang", gateway=gateway, timeout_seconds=0.05
    )
    assert result["status"] == "timeout"
    assert result["ok"] is False
