"""Assistant plugin page/routes tests (issue #20 part B, mock provider only)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import copy_bundled_plugin, enable_bundled_plugins
from task_center.ai_gateway import AIGateway, list_ai_invocations
from task_center.ai_provider import MockProvider
from task_center.api.app import create_app
from task_center.config import AiConfig, init_project, load_config
from task_center.services import access, assistant, auth, captures

BASE_URL = "http://127.0.0.1:8765"


def _json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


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


def _gateway(db: Any, responses: list[Any], **config_overrides: Any) -> AIGateway:
    provider = MockProvider(list(responses))
    return AIGateway(
        _ai_config(**config_overrides),
        db=db,
        provider_factory=lambda profile: provider,
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def _admin_actor(state: Any) -> Any:
    return await access.ensure_default_admin(state.database)


async def _create_user_actor(state: Any, name: str, password: str) -> Any:
    row = await auth.create_user(state.database, name=name, password=password)
    return auth.auth_user(await auth.get_user(state.database, row["id"]))


@pytest.fixture(autouse=True)
def _copied_assistant_plugin(config: Any) -> None:
    copy_bundled_plugin(Path(config.project_root), "assistant")


async def test_anonymous_redirects_to_login(app: Any) -> None:
    await ensure_admin(app)
    client = _client(app)
    try:
        response = await client.get("/assistant", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login?next=")
        post = await client.post(
            "/assistant/messages", data={"message": "hi"}, follow_redirects=False
        )
        assert post.status_code in {303, 401}
    finally:
        await client.aclose()


async def test_empty_chat_page_has_input_history_and_empty_state(
    client: httpx.AsyncClient,
) -> None:
    page = await client.get("/assistant")
    assert page.status_code == 200
    html = page.text
    assert "历史会话" in html
    assert "输入消息" in html
    assert 'action="/assistant/messages"' in html
    assert "data-assistant-form" in html
    assert "data-assistant-empty" in html
    assert "data-assistant-conversations-empty" in html
    assert "开始对话" in html
    assert 'href="/assistant"' in html  # 新建对话
    info = await client.get("/api/v1/plugins/assistant/info")
    assert info.status_code == 200
    assert info.json()["plugin"] == "assistant"


async def test_chat_turn_tool_loop_and_audit_rows(client: httpx.AsyncClient, app: Any) -> None:
    state = app.state.tc
    state.ai_gateway = _gateway(
        state.database,
        [
            _json({"tool_calls": [{"name": "list_periods", "arguments": {}}]}),
            _json({"answer": "你还没有任何周期记录。"}),
        ],
    )
    response = await client.post(
        "/assistant/messages",
        data={"message": "我有哪些周期？"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/assistant?c=conv_")
    conversation_id = location.split("c=")[1].split("&")[0]

    page = await client.get(location)
    assert page.status_code == 200
    html = page.text
    assert "我有哪些周期？" in html
    assert "你还没有任何周期记录。" in html
    assert "AI 生成" in html
    assert "data-ai-generated-badge" in html
    assert 'data-tool-name="list_periods"' in html
    assert "prompt=assistant.chat" in html
    assert "mock-model" in html
    assert conversation_id in html
    # 会话持久化到 owner 目录。
    admin = await _admin_actor(state)
    files = list((state.config.data_dir / "spaces" / admin.id / "assistant").glob("*.json"))
    assert len(files) == 1
    # ai_invocations 审计记录（两次模型调用）。
    rows = await list_ai_invocations(state.database, owner_id=admin.id)
    assert len(rows) == 2
    assert all(row["prompt_id"] == "assistant.chat" for row in rows)

    # 多轮对话追加到同一会话。
    state.ai_gateway = _gateway(state.database, [_json({"answer": "这是续答。"})])
    followup = await client.post(
        "/assistant/messages",
        data={"message": "继续说说", "conversation_id": conversation_id},
        follow_redirects=False,
    )
    assert followup.status_code == 303
    assert conversation_id in followup.headers["location"]
    page2 = await client.get(followup.headers["location"])
    assert "继续说说" in page2.text
    assert "这是续答。" in page2.text
    stored = assistant.get_conversation(state.config, admin, conversation_id)
    assert len(stored["messages"]) == 4


async def test_proposed_actions_adopt_reject_and_owner_isolation(
    client: httpx.AsyncClient, app: Any
) -> None:
    state = app.state.tc
    admin = await _admin_actor(state)
    state.ai_gateway = _gateway(
        state.database,
        [
            _json(
                {
                    "answer": "建议创建一条捕获。",
                    "proposed_actions": [
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "AI 建议捕获", "body": "正文"},
                            "summary": "创建一条捕获",
                        },
                        {
                            "tool": "create_capture",
                            "arguments": {"title": "被忽略的捕获"},
                            "summary": "稍后再捕获",
                        },
                    ],
                }
            )
        ],
    )
    response = await client.post(
        "/assistant/messages", data={"message": "帮我记下来"}, follow_redirects=False
    )
    assert response.status_code == 303
    location = response.headers["location"]
    conversation_id = location.split("c=")[1].split("&")[0]

    page = await client.get(location)
    assert page.status_code == 200
    html = page.text
    assert "AI 建议捕获" in html
    assert "创建一条捕获" in html
    assert "待确认" in html
    assert "确认执行" in html
    assert "忽略" in html
    # 未确认前业务表无新增。
    assert await captures.list_captures(state.database, actor=admin) == []

    stored = assistant.get_conversation(state.config, admin, conversation_id)
    actions = stored["messages"][-1]["actions"]
    adopt_id, reject_id = actions[0]["id"], actions[1]["id"]

    # 其他用户不能查看/采纳/忽略/删除 admin 的会话。
    bob_actor = await _create_user_actor(state, "bob-assistant", "pw-bob-assistant")
    bob = _client(app)
    await login(bob, name="bob-assistant", password="pw-bob-assistant")
    try:
        assert (
            await bob.get(f"/assistant?c={conversation_id}", follow_redirects=False)
        ).status_code == 404
        assert (
            await bob.post(
                f"/assistant/actions/{conversation_id}/{adopt_id}/adopt", follow_redirects=False
            )
        ).status_code == 404
        assert (
            await bob.post(
                f"/assistant/actions/{conversation_id}/{reject_id}/reject", follow_redirects=False
            )
        ).status_code == 404
        assert (
            await bob.post(
                f"/assistant/conversations/{conversation_id}/delete", follow_redirects=False
            )
        ).status_code == 404
        assert assistant.list_conversations(state.config, bob_actor) == []
    finally:
        await bob.aclose()

    # admin 采纳：业务数据创建成功，action 状态 adopted。
    adopted = await client.post(
        f"/assistant/actions/{conversation_id}/{adopt_id}/adopt", follow_redirects=False
    )
    assert adopted.status_code == 303
    assert "notice=" in adopted.headers["location"]
    page_after = await client.get(adopted.headers["location"])
    assert "已采纳" in page_after.text
    rows = await captures.list_captures(state.database, actor=admin)
    assert [row["title"] for row in rows] == ["AI 建议捕获"]

    # 重复采纳不重复创建。
    again = await client.post(
        f"/assistant/actions/{conversation_id}/{adopt_id}/adopt", follow_redirects=False
    )
    assert again.status_code == 303
    rows_again = await captures.list_captures(state.database, actor=admin)
    assert len(rows_again) == 1

    # admin 拒绝：不落库。
    rejected = await client.post(
        f"/assistant/actions/{conversation_id}/{reject_id}/reject", follow_redirects=False
    )
    assert rejected.status_code == 303
    page_rejected = await client.get(rejected.headers["location"])
    assert "已忽略" in page_rejected.text
    rows_rejected = await captures.list_captures(state.database, actor=admin)
    assert [row["title"] for row in rows_rejected] == ["AI 建议捕获"]

    # 删除会话后列表消失、文件删除。
    directory = state.config.data_dir / "spaces" / admin.id / "assistant"
    assert (directory / f"{conversation_id}.json").is_file()
    deleted = await client.post(
        f"/assistant/conversations/{conversation_id}/delete", follow_redirects=False
    )
    assert deleted.status_code == 303
    assert deleted.headers["location"].startswith("/assistant?notice=")
    assert not (directory / f"{conversation_id}.json").exists()
    listing = await client.get("/assistant")
    assert conversation_id not in listing.text
    assert "还没有历史会话" in listing.text


async def test_ai_disabled_and_missing_key_show_clear_errors(
    client: httpx.AsyncClient, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = app.state.tc
    # disabled：页面提示 + 提交返回 303 带错误，不 500。
    state.ai_gateway = AIGateway(_ai_config(enabled=False), db=state.database)
    page = await client.get("/assistant")
    assert page.status_code == 200
    assert "data-assistant-ai-hint" in page.text
    assert "已关闭" in page.text
    assert 'href="/settings/models"' in page.text
    response = await client.post(
        "/assistant/messages", data={"message": "你好"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    follow = await client.get(response.headers["location"], follow_redirects=False)
    assert follow.status_code == 200
    assert "data-assistant-error" in follow.text
    assert "AI 暂时不可用" in follow.text or "AI 已关闭" in follow.text

    # missing_key：页面提示缺 key。
    monkeypatch.delenv("ASSISTANT_PAGE_MISSING_KEY", raising=False)
    state.ai_gateway = AIGateway(
        _ai_config(
            enabled=True,
            provider="openai",
            model="gpt-test",
            api_key_env="ASSISTANT_PAGE_MISSING_KEY",
        ),
        db=state.database,
    )
    page2 = await client.get("/assistant")
    assert page2.status_code == 200
    assert "data-assistant-ai-hint" in page2.text
    assert "缺少 API Key" in page2.text
    response2 = await client.post(
        "/assistant/messages", data={"message": "你好"}, follow_redirects=False
    )
    assert response2.status_code == 303
    assert "error=" in response2.headers["location"]
    follow2 = await client.get(response2.headers["location"])
    assert follow2.status_code == 200
    assert "ASSISTANT_PAGE_MISSING_KEY" in follow2.text or "AI 暂时不可用" in follow2.text


async def test_csrf_required_for_assistant_posts(client: httpx.AsyncClient, app: Any) -> None:
    state = app.state.tc
    admin = await _admin_actor(state)
    conversation = assistant.create_conversation(state.config, admin)
    action_id = "act_missing"
    client.headers.pop("X-CSRF-Token", None)
    missing_message = await client.post(
        "/assistant/messages", data={"message": "hi"}, follow_redirects=False
    )
    assert missing_message.status_code == 403
    missing_adopt = await client.post(
        f"/assistant/actions/{conversation['id']}/{action_id}/adopt", follow_redirects=False
    )
    assert missing_adopt.status_code == 403
    missing_reject = await client.post(
        f"/assistant/actions/{conversation['id']}/{action_id}/reject", follow_redirects=False
    )
    assert missing_reject.status_code == 403
    missing_delete = await client.post(
        f"/assistant/conversations/{conversation['id']}/delete", follow_redirects=False
    )
    assert missing_delete.status_code == 403
    stored = assistant.get_conversation(state.config, admin, conversation["id"])
    assert stored["messages"] == []


async def test_message_content_is_html_escaped(client: httpx.AsyncClient, app: Any) -> None:
    state = app.state.tc
    state.ai_gateway = _gateway(state.database, [_json({"answer": "<script>alert('ai')</script>"})])
    response = await client.post(
        "/assistant/messages",
        data={"message": "<script>alert('user')</script>"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = await client.get(response.headers["location"])
    assert page.status_code == 200
    assert "<script>alert('user')</script>" not in page.text
    assert "<script>alert('ai')</script>" not in page.text
    assert "&lt;script&gt;" in page.text


async def test_unknown_or_invalid_conversation_id_is_404(
    client: httpx.AsyncClient, app: Any
) -> None:
    state = app.state.tc
    assert (await client.get("/assistant?c=conv_missing")).status_code == 404
    assert (await client.get("/assistant?c=../bad")).status_code == 404
    missing_action = await client.post(
        "/assistant/actions/conv_missing/act_missing/adopt", follow_redirects=False
    )
    assert missing_action.status_code == 404
    missing_delete = await client.post(
        "/assistant/conversations/conv_missing/delete", follow_redirects=False
    )
    assert missing_delete.status_code == 404
    # 无效消息（空）不 500，回跳带错误。
    state.ai_gateway = _gateway(state.database, [])
    empty = await client.post(
        "/assistant/messages", data={"message": "   "}, follow_redirects=False
    )
    assert empty.status_code == 303
    assert "error=" in empty.headers["location"]


async def test_plugin_disabled_returns_404(tmp_path: Path) -> None:
    copy_bundled_plugin(tmp_path, "assistant")
    enable_bundled_plugins(tmp_path, "assistant")
    config_path = init_project(tmp_path)
    enabled = replace(
        load_config(config_path), project_root=tmp_path, scheduler_enabled=False, host="127.0.0.1"
    )
    app_enabled = create_app(enabled)
    async with (
        app_enabled.router.lifespan_context(app_enabled),
        authed_client(app_enabled) as client,
    ):
        assert (await client.get("/assistant")).status_code == 200

    state_file = tmp_path / "var" / "plugins-state.json"
    state_file.write_text(json.dumps({"plugins": {"assistant": False}}), encoding="utf-8")
    disabled = replace(enabled, plugins=replace(enabled.plugins, disabled=("assistant",)))
    app_disabled = create_app(disabled)
    async with (
        app_disabled.router.lifespan_context(app_disabled),
        authed_client(app_disabled) as client,
    ):
        assert (await client.get("/assistant", follow_redirects=False)).status_code == 404
        assert (
            await client.post("/assistant/messages", data={"message": "hi"}, follow_redirects=False)
        ).status_code == 404
