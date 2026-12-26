"""Settings center "模型" tab (issue #5): AI config persistence + hot apply."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.ai_gateway import AIGateway
from task_center.api.app import create_app
from task_center.config import (
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
    init_project,
    load_config,
)
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"
SECRET = "test-secret-value-should-never-leak-anywhere"


def _fresh_config(
    root: Path, *, plugins: PluginsConfig | None = None, copy_plugins: bool = True
) -> Config:
    root = root.resolve()
    if copy_plugins:
        for plugin_id in DEFAULT_PLUGINS:
            copy_bundled_plugin(root, plugin_id)
    return Config(
        project_root=root,
        config_path=None,
        data_dir=root / "var",
        database_path=root / "var" / "task-center.db",
        logs_dir=root / "var" / "logs",
        allowed_roots=(root, Path.home().resolve()),
        max_parallel=2,
        max_queue=50,
        default_timeout=60,
        open_browser=False,
        scheduler_enabled=False,
        artifact_roots=(root / "var" / "radar", root / "var" / "tech-radar"),
        artifact_upload_dir=root / "var" / "uploads",
        visuals=VisualsConfig(
            imagekit_path=root / "missing-imagekit",
            output_dir=root / "output" / "visuals",
        ),
        health=HealthConfig(data_dir=root / "var" / "health"),
        plugins=plugins or PluginsConfig(),
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


def _profile_payload(**overrides: Any) -> dict[str, str]:
    data = {
        "provider": "openai",
        "base_url": "https://api.example.com/v1",
        "model": "test-model",
        "api_key_env": "MY_TEST_KEY",
        "timeout_seconds": "30",
        "max_input_chars": "48000",
        "max_output_tokens": "2000",
        "temperature": "0.2",
        "max_retries": "1",
        "input_cost_per_1k": "0.001",
        "output_cost_per_1k": "0.002",
        "budget_usd": "",
    }
    data.update({key: str(value) for key, value in overrides.items()})
    return data


def _state_file(root: Path) -> Path:
    return root / "var" / "ai-config.json"


async def test_models_tab_permissions_and_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("TASK_CENTER_AI_API_KEY", raising=False)
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        database = application.state.tc.database
        await auth.create_user(database, name="member1", password="pw-member1")

        anon = _client(application)
        try:
            page = await anon.get("/settings/models", follow_redirects=False)
            assert page.status_code in {302, 303}
            assert page.headers["location"].startswith("/login?next=")
            for path in (
                "/settings/models/global",
                "/settings/models/profiles",
                "/settings/models/default",
                "/settings/models/profiles/default/delete",
            ):
                post = await anon.post(path, data={}, follow_redirects=False)
                assert post.status_code in {302, 303, 401}, path
        finally:
            await anon.aclose()

        member = _client(application)
        await login(member, name="member1", password="pw-member1")
        try:
            assert (await member.get("/settings/models")).status_code == 403
            for path, data in (
                ("/settings/models/global", {"default_profile": "default"}),
                ("/settings/models/profiles", _profile_payload(name="x")),
                ("/settings/models/profiles/default", _profile_payload()),
                ("/settings/models/profiles/default/delete", {}),
                ("/settings/models/default", {"name": "default"}),
            ):
                response = await member.post(path, data=data, follow_redirects=False)
                assert response.status_code == 403, path
        finally:
            await member.aclose()

        agent_row = await auth.create_user(
            database, name="agent1", user_type="agent", created_by="admin"
        )
        _record, agent_plain = await auth.create_api_token(
            database, user=str(agent_row["id"]), name="bearer"
        )
        agent = _client(application)
        try:
            headers = {"Authorization": f"Bearer {agent_plain}"}
            assert (await agent.get("/settings/models", headers=headers)).status_code == 403
            assert (
                await agent.post(
                    "/settings/models/profiles",
                    headers=headers,
                    data=_profile_payload(name="x"),
                )
            ).status_code == 403
        finally:
            await agent.aclose()

        async with authed_client(application) as admin:
            page = await admin.get("/settings/models")
            assert page.status_code == 200
            html = page.text
            assert 'class="tab active" href="/settings/models"' in html
            assert 'data-settings-tab="模型"' in html
            for tab in ("设置", "插件", "账号", "配置"):
                assert f'data-settings-tab="{tab}"' in html
            assert "AI 模型状态" in html
            assert 'data-model-profile="default"' in html
            assert "密钥只从环境变量读取" in html
            assert 'id="models-profile-form"' in html
            assert 'action="/settings/models/global"' in html
            # Models tab present on other settings pages too.
            settings_page = await admin.get("/settings")
            assert 'href="/settings/models"' in settings_page.text
            assert 'data-settings-tab="模型"' in settings_page.text
            assert 'class="tab active" href="/settings/models"' not in settings_page.text

            # CSRF missing -> 403, no state file written.
            saved_csrf = admin.headers.pop("X-CSRF-Token")
            for path, data in (
                ("/settings/models/global", {"default_profile": "default", "enabled": "on"}),
                ("/settings/models/profiles", _profile_payload(name="nosrf")),
                ("/settings/models/default", {"name": "default"}),
            ):
                missing = await admin.post(path, data=data, follow_redirects=False)
                assert missing.status_code == 403, path
            admin.headers["X-CSRF-Token"] = saved_csrf
            assert not _state_file(tmp_path).exists()


async def test_models_status_states_and_no_secret_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("TASK_CENTER_AI_API_KEY", raising=False)
    monkeypatch.delenv("MY_TEST_KEY", raising=False)
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Default: enabled but no model -> unconfigured.
        page = await client.get("/settings/models")
        assert page.status_code == 200
        assert 'data-models-state="unconfigured"' in page.text
        assert "未配置模型" in page.text
        assert "可用状态" in page.text
        assert 'data-models-available="false"' in page.text
        assert 'data-model-available="false"' in page.text
        assert 'data-model-unavailable-reason="未配置模型"' in page.text
        assert "data-models-unavailable-hint" in page.text
        assert "data-models-fix-hint" in page.text
        assert "不可用" in page.text

        # Configure model but key missing -> missing_key.
        saved = await client.post(
            "/settings/models/profiles/default",
            data=_profile_payload(model="gpt-test", api_key_env="MY_TEST_KEY"),
            follow_redirects=False,
        )
        assert saved.status_code == 303, saved.text
        page = await client.get("/settings/models")
        assert 'data-models-state="missing_key"' in page.text
        assert "缺少 API Key" in page.text
        assert 'data-model-key-available="false"' in page.text
        assert 'data-model-available="false"' in page.text
        assert 'data-model-unavailable-reason="缺少 API Key（环境变量 MY_TEST_KEY 未设置）"' in (
            page.text
        )
        assert "data-models-unavailable-hint" in page.text
        assert "MY_TEST_KEY" in page.text
        assert "未设置" in page.text

        status = await client.get("/api/v1/ai/status")
        assert status.status_code == 200
        assert status.json()["state"] == "missing_key"
        assert status.json()["available"] is False
        assert "MY_TEST_KEY" in status.json()["unavailable_reason"]
        default_profile = next(p for p in status.json()["profiles"] if p["name"] == "default")
        assert default_profile["available"] is False
        assert (
            default_profile["unavailable_reason"] == "缺少 API Key（环境变量 MY_TEST_KEY 未设置）"
        )
        assert default_profile["key_available"] is False

        # Key env set -> ready, status shows available, secret never echoed.
        monkeypatch.setenv("MY_TEST_KEY", SECRET)
        page = await client.get("/settings/models")
        assert 'data-models-state="ready"' in page.text
        assert 'data-models-available="true"' in page.text
        assert 'data-model-available="true"' in page.text
        assert 'data-model-unavailable-reason=""' in page.text
        assert "data-models-unavailable-hint" not in page.text
        assert 'data-model-key-available="true"' in page.text
        assert "已设置" in page.text
        assert SECRET not in page.text
        assert "MY_TEST_KEY" in page.text

        status = await client.get("/api/v1/ai/status")
        assert status.json()["state"] == "ready"
        assert status.json()["available"] is True
        assert status.json()["unavailable_reason"] == ""
        assert status.json()["key_available"] is True
        default_profile = next(p for p in status.json()["profiles"] if p["name"] == "default")
        assert default_profile["available"] is True
        assert default_profile["unavailable_reason"] == ""
        assert default_profile["key_available"] is True
        assert SECRET not in status.text
        profiles = await client.get("/api/v1/ai/profiles")
        assert profiles.status_code == 200
        assert profiles.json()["state"] == "ready"
        assert profiles.json()["profiles"][0]["available"] is True
        assert SECRET not in profiles.text
        state_file = _state_file(tmp_path)
        assert state_file.exists()
        assert SECRET not in state_file.read_text(encoding="utf-8")

        # Disable via global form -> disabled.
        disabled = await client.post(
            "/settings/models/global",
            data={
                "default_profile": "default",
                "budget_usd": "10",
                "rate_limit_per_minute": "60",
            },
            follow_redirects=False,
        )
        assert disabled.status_code == 303
        page = await client.get("/settings/models")
        assert 'data-models-state="disabled"' in page.text
        assert 'data-models-available="false"' in page.text
        assert 'data-model-unavailable-reason="AI 已关闭"' in page.text
        assert "data-models-unavailable-hint" in page.text
        assert "已关闭" in page.text
        disabled_status = (await client.get("/api/v1/ai/status")).json()
        assert disabled_status["state"] == "disabled"
        assert disabled_status["available"] is False
        assert disabled_status["unavailable_reason"] == "AI 已关闭"
        assert all(p["available"] is False for p in disabled_status["profiles"])
        assert all(p["unavailable_reason"] == "AI 已关闭" for p in disabled_status["profiles"])

        # Env emergency switch overrides enabled=true saved via UI (hot apply
        # respects env at save time; new processes via load_config too).
        monkeypatch.setenv("TASK_CENTER_AI_ENABLED", "false")
        enabled = await client.post(
            "/settings/models/global",
            data={
                "enabled": "on",
                "default_profile": "default",
                "budget_usd": "10",
                "rate_limit_per_minute": "60",
            },
            follow_redirects=False,
        )
        assert enabled.status_code == 303
        status = await client.get("/api/v1/ai/status")
        assert status.json()["enabled"] is False
        assert status.json()["state"] == "disabled"
        assert application.state.tc.config.ai.enabled is False
        assert SECRET not in status.text


async def test_models_profile_crud_default_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("MY_TEST_KEY", raising=False)
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Create a named profile (mock provider needs no model/key).
        created = await client.post(
            "/settings/models/profiles",
            data=_profile_payload(
                name="mockfast",
                provider="mock",
                model="mock-model",
                base_url="",
                api_key_env="",
            ),
            follow_redirects=False,
        )
        assert created.status_code == 303, created.text
        assert "notice=" in created.headers["location"]
        page = await client.get(created.headers["location"])
        assert "已创建 profile mockfast" in page.text
        assert 'data-model-profile="mockfast"' in page.text
        assert 'data-model-provider="mock"' in page.text
        assert 'data-model-available="true"' in page.text
        assert 'data-model-unavailable-reason=""' in page.text
        assert "无需 Key（mock）" in page.text
        state_file = _state_file(tmp_path)
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert "mockfast" in raw["profiles"]
        assert raw["profiles"]["mockfast"]["provider"] == "mock"
        assert raw["profiles"]["mockfast"]["budget_usd"] is None
        assert "api_key" not in json.dumps(raw).replace("api_key_env", "")
        # Other top-level keys preserved.
        assert raw["prompt_version"]
        assert raw["default_profile"] == "default"

        # Duplicate name -> 400, no overwrite.
        dup = await client.post(
            "/settings/models/profiles",
            data=_profile_payload(name="mockfast", model="other-model"),
            follow_redirects=False,
        )
        assert dup.status_code == 400
        assert "已存在" in dup.text
        assert json.loads(state_file.read_text())["profiles"]["mockfast"]["model"] == "mock-model"

        # Unknown profile edit -> 404, not 500.
        unknown = await client.post(
            "/settings/models/profiles/ghost",
            data=_profile_payload(),
            follow_redirects=False,
        )
        assert unknown.status_code == 404

        # Set default -> mockfast; API reflects it immediately.
        set_def = await client.post(
            "/settings/models/default", data={"name": "mockfast"}, follow_redirects=False
        )
        assert set_def.status_code == 303
        assert "notice=" in set_def.headers["location"]
        status = await client.get("/api/v1/ai/status")
        assert status.status_code == 200
        assert status.json()["default_profile"] == "mockfast"
        assert status.json()["state"] == "ready"
        assert status.json()["enabled"] is True
        page = await client.get(set_def.headers["location"])
        assert "已将默认 profile 设为 mockfast" in page.text
        assert application.state.tc.config.ai.default_profile == "mockfast"
        # Rebuilt gateway status matches.
        rebuilt = AIGateway(application.state.tc.config.ai)
        assert rebuilt.status()["default_profile"] == "mockfast"
        assert rebuilt.status()["state"] == "ready"

        # Cannot set unknown default.
        bad_default = await client.post(
            "/settings/models/default", data={"name": "nope"}, follow_redirects=False
        )
        assert bad_default.status_code == 400
        assert "未知 profile" in bad_default.text
        assert json.loads(state_file.read_text())["default_profile"] == "mockfast"

        # Edit named profile.
        edited = await client.post(
            "/settings/models/profiles/mockfast",
            data=_profile_payload(
                provider="mock",
                model="mock-model-2",
                base_url="",
                api_key_env="",
                timeout_seconds="45",
                budget_usd="2.5",
            ),
            follow_redirects=False,
        )
        assert edited.status_code == 303, edited.text
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert raw["profiles"]["mockfast"]["model"] == "mock-model-2"
        assert raw["profiles"]["mockfast"]["timeout_seconds"] == 45.0
        assert raw["profiles"]["mockfast"]["budget_usd"] == 2.5
        assert application.state.tc.config.ai.get_profile("mockfast").model == "mock-model-2"  # type: ignore[union-attr]

        # Edit default profile updates legacy fields + snapshot.
        edited_default = await client.post(
            "/settings/models/profiles/default",
            data=_profile_payload(
                model="gpt-default",
                api_key_env="MY_TEST_KEY",
                base_url="https://api.openai.com/v1",
            ),
            follow_redirects=False,
        )
        assert edited_default.status_code == 303, edited_default.text
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert raw["model"] == "gpt-default"
        assert raw["api_key_env"] == "MY_TEST_KEY"
        assert raw["profiles"]["default"]["model"] == "gpt-default"
        assert application.state.tc.config.ai.model == "gpt-default"
        assert application.state.tc.config.ai.get_profile("default").model == "gpt-default"  # type: ignore[union-attr]

        # Deleting the built-in default is refused (400), state unchanged.
        del_default = await client.post(
            "/settings/models/profiles/default/delete", follow_redirects=False
        )
        assert del_default.status_code == 400
        assert "不可删除" in del_default.text
        assert "default" in json.loads(state_file.read_text())["profiles"]

        # Deleting the active default_profile is refused (400) until switched.
        del_active = await client.post(
            "/settings/models/profiles/mockfast/delete", follow_redirects=False
        )
        assert del_active.status_code == 400
        assert "默认 profile" in del_active.text
        assert "mockfast" in json.loads(state_file.read_text())["profiles"]

        # Switch default back to default, then delete mockfast.
        await client.post("/settings/models/default", data={"name": "default"})
        deleted = await client.post(
            "/settings/models/profiles/mockfast/delete", follow_redirects=False
        )
        assert deleted.status_code == 303
        page = await client.get(deleted.headers["location"])
        assert "已删除 profile mockfast" in page.text
        assert 'data-model-profile="mockfast"' not in page.text
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        assert "mockfast" not in raw["profiles"]
        assert "mockfast" not in application.state.tc.config.ai.resolved_profiles()

        # Unknown delete -> 404.
        missing = await client.post(
            "/settings/models/profiles/ghost/delete", follow_redirects=False
        )
        assert missing.status_code == 404


async def test_models_validation_errors_do_not_persist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("MY_TEST_KEY", raising=False)
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        state_file = _state_file(tmp_path)
        assert not state_file.exists()
        before_ai = application.state.tc.config.ai

        bad_cases: list[tuple[str, dict[str, str], str]] = [
            ("/settings/models/profiles", _profile_payload(name="", model="m"), "名称不能为空"),
            (
                "/settings/models/profiles",
                _profile_payload(name="bad name!"),
                "只能包含",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badprov", provider="anthropic"),
                "只支持 openai",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badurl", base_url="ftp://example.com"),
                "http(s)",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="nourl", base_url="not-a-url"),
                "http(s)",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="nokey", api_key_env=""),
                "api_key_env 不能为空",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="nomodel", model=""),
                "model 不能为空",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badtimeout", timeout_seconds="999"),
                "timeout_seconds",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badout", max_output_tokens="5"),
                "max_output_tokens",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badtemp", temperature="3"),
                "temperature",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badbudget", budget_usd="-1"),
                "budget_usd",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="badcost", input_cost_per_1k="-0.1"),
                "input_cost_per_1k",
            ),
            (
                "/settings/models/profiles",
                _profile_payload(name="nonnum", timeout_seconds="abc"),
                "必须是数字",
            ),
        ]
        for path, data, expected in bad_cases:
            response = await client.post(path, data=data, follow_redirects=False)
            assert response.status_code == 400, (data, response.text)
            assert expected in response.text, (data, expected)
            assert "alert error" in response.text
        # Unknown default_profile on global form.
        bad_global = await client.post(
            "/settings/models/global",
            data={
                "enabled": "on",
                "default_profile": "ghost",
                "budget_usd": "10",
                "rate_limit_per_minute": "60",
            },
            follow_redirects=False,
        )
        assert bad_global.status_code == 400
        assert "未知 profile" in bad_global.text
        # Negative budget/rate limit on global form.
        bad_budget = await client.post(
            "/settings/models/global",
            data={
                "enabled": "on",
                "default_profile": "default",
                "budget_usd": "-5",
                "rate_limit_per_minute": "-1",
            },
            follow_redirects=False,
        )
        assert bad_budget.status_code == 400
        assert "budget_usd" in bad_budget.text
        assert "rate_limit_per_minute" in bad_budget.text

        assert not state_file.exists()
        assert application.state.tc.config.ai == before_ai


async def test_models_hot_apply_updates_runtime_and_injected_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("MY_TEST_KEY", raising=False)
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        injected = AIGateway(application.state.tc.config.ai, db=application.state.tc.database)
        application.state.tc.ai_gateway = injected
        assert (await client.get("/api/v1/ai/status")).json()["state"] == "unconfigured"

        saved = await client.post(
            "/settings/models/profiles",
            data=_profile_payload(
                name="mockprof",
                provider="mock",
                model="mock-model",
                base_url="",
                api_key_env="",
            ),
            follow_redirects=False,
        )
        assert saved.status_code == 303
        # Runtime config updated.
        assert "mockprof" in application.state.tc.config.ai.resolved_profiles()
        assert application.state.plugin_runtime.config.ai is application.state.tc.config.ai
        # Injected gateway rebuilt from the new config (not None).
        assert application.state.tc.ai_gateway is not None
        assert application.state.tc.ai_gateway is not injected
        assert application.state.tc.ai_gateway.ai_config == application.state.tc.config.ai

        set_default = await client.post(
            "/settings/models/default", data={"name": "mockprof"}, follow_redirects=False
        )
        assert set_default.status_code == 303
        status = await client.get("/api/v1/ai/status")
        assert status.status_code == 200
        data = status.json()
        assert data["state"] == "ready"
        assert data["default_profile"] == "mockprof"
        names = {profile["name"] for profile in data["profiles"]}
        assert {"default", "mockprof"} <= names
        mock_row = next(p for p in data["profiles"] if p["name"] == "mockprof")
        assert mock_row["available"] is True
        assert mock_row["unavailable_reason"] == ""
        assert AIGateway(application.state.tc.config.ai).status()["state"] == "ready"

        # Global settings hot-apply: budget/rate limit reflected immediately.
        global_saved = await client.post(
            "/settings/models/global",
            data={
                "enabled": "on",
                "default_profile": "mockprof",
                "budget_usd": "3.5",
                "rate_limit_per_minute": "12",
            },
            follow_redirects=False,
        )
        assert global_saved.status_code == 303
        data = (await client.get("/api/v1/ai/status")).json()
        assert data["budget_usd"] == 3.5
        assert data["rate_limit_per_minute"] == 12
        assert application.state.tc.config.ai.budget_usd == 3.5


async def test_models_state_priority_toml_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("TASK_CENTER_AI_MODEL", raising=False)
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    config_path = init_project(tmp_path)
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace('model = ""', 'model = "toml-model"')
        + '\n[ai.profiles.tomlonly]\nprovider = "mock"\nmodel = "toml-mock"\n',
        encoding="utf-8",
    )
    loaded = load_config(config_path)
    assert loaded.ai.model == "toml-model"
    assert "tomlonly" in loaded.ai.profiles

    config = replace(loaded, scheduler_enabled=False)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/settings/models")
        assert 'data-model-profile="tomlonly"' in page.text
        assert "toml-model" in page.text

        # Save a profile through the UI -> state file wins over toml on reload.
        saved = await client.post(
            "/settings/models/profiles",
            data=_profile_payload(
                name="uiprof",
                provider="mock",
                model="ui-mock",
                base_url="",
                api_key_env="",
            ),
            follow_redirects=False,
        )
        assert saved.status_code == 303
        # Delete tomlonly through UI to verify state profiles table is complete.
        deleted = await client.post(
            "/settings/models/profiles/tomlonly/delete", follow_redirects=False
        )
        assert deleted.status_code == 303

    reloaded = load_config(config_path)
    assert reloaded.ai.model == "toml-model"
    assert "uiprof" in reloaded.ai.profiles
    assert reloaded.ai.profiles["uiprof"].model == "ui-mock"
    assert "tomlonly" not in reloaded.ai.profiles

    # New app sees the persisted state.
    fresh = create_app(replace(reloaded, scheduler_enabled=False))
    async with fresh.router.lifespan_context(fresh), authed_client(fresh) as client:
        data = (await client.get("/api/v1/ai/status")).json()
        assert "uiprof" in {profile["name"] for profile in data["profiles"]}
        assert "tomlonly" not in {profile["name"] for profile in data["profiles"]}

    # TASK_CENTER_AI_MODEL env override still wins over state/toml.
    monkeypatch.setenv("TASK_CENTER_AI_MODEL", "env-model")
    assert load_config(config_path).ai.model == "env-model"
    monkeypatch.delenv("TASK_CENTER_AI_MODEL")

    # Emergency env switch still disables everything.
    monkeypatch.setenv("TASK_CENTER_AI_ENABLED", "false")
    disabled = load_config(config_path).ai
    assert disabled.enabled is False
    assert AIGateway(disabled).status()["state"] == "disabled"
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED")

    # Corrupt state file is tolerated (falls back to toml, no startup crash).
    state_file = tmp_path / "var" / "ai-config.json"
    state_file.write_text("{not valid json", encoding="utf-8")
    tolerated = load_config(config_path)
    assert tolerated.ai.model == "toml-model"
    state_file.write_text('["not", "a", "dict"]', encoding="utf-8")
    assert load_config(config_path).ai.model == "toml-model"
    # Non-dict profile snapshot in state falls back gracefully too.
    state_file.write_text(json.dumps({"profiles": "bad"}), encoding="utf-8")
    assert load_config(config_path).ai.model == "toml-model"


def test_cli_ai_status_reads_ai_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import task_center.cli.main as cli
    from task_center.config import save_ai_state_file

    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    monkeypatch.delenv("TASK_CENTER_AI_MODEL", raising=False)
    init_project(tmp_path)
    save_ai_state_file(
        tmp_path / "var",
        {
            "enabled": True,
            "provider": "openai",
            "base_url": "https://state.example.com/v1",
            "model": "state-model",
            "api_key_env": "CLI_STATE_KEY",
            "default_profile": "cli-prof",
            "profiles": {
                "default": {"provider": "mock", "model": "mock-default"},
                "cli-prof": {
                    "provider": "openai",
                    "base_url": "https://state.example.com/v1",
                    "model": "state-model",
                    "api_key_env": "CLI_STATE_KEY",
                },
            },
        },
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli.app, ["ai", "status", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["default_profile"] == "cli-prof"
    assert payload["state"] == "missing_key"
    names = {profile["name"] for profile in payload["profiles"]}
    assert {"default", "cli-prof"} <= names
    assert "CLI_STATE_KEY" in result.output


async def test_models_edit_route_get_preselects_profile(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/settings/models?edit=default")
        assert page.status_code == 200
        assert 'data-models-editing="default"' in page.text
        assert "编辑 Profile：default" in page.text
        # Unknown edit query param is ignored (no 500).
        page = await client.get("/settings/models?edit=ghost")
        assert page.status_code == 200
        assert 'data-models-editing=""' in page.text
