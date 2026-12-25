"""First-run onboarding (issues #12/#17): /welcome, home banner, hot enable."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.api.app import create_app
from task_center.config import (
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
)
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _fresh_config(root: Path) -> Config:
    root = root.resolve()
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
        artifact_roots=(root / "var" / "radar",),
        artifact_upload_dir=root / "var" / "uploads",
        visuals=VisualsConfig(
            imagekit_path=root / "missing-imagekit",
            output_dir=root / "output" / "visuals",
        ),
        health=HealthConfig(data_dir=root / "var" / "health"),
        plugins=PluginsConfig(),
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_fresh_admin_home_shows_onboarding_banner_and_welcome_lists_plugins(
    tmp_path: Path,
) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as admin,
    ):
        home = await admin.get("/")
        assert home.status_code == 200
        assert "data-onboarding-banner" in home.text
        assert 'href="/welcome"' in home.text
        assert "默认禁用" in home.text
        # Empty core home offers next steps (no automation dashboard yet).
        assert 'href="/settings/plugins"' in home.text

        welcome = await admin.get("/welcome")
        assert welcome.status_code == 200
        assert "首次运行引导" in welcome.text
        for plugin_id in DEFAULT_PLUGINS:
            assert f'data-welcome-plugin="{plugin_id}"' in welcome.text
        for label in (
            "周期复盘",
            "自动化",
            "捕获收件箱",
            "AI 助手",
            "Garmin 健康",
            "雷达",
            "可视化",
            "链接代理",
        ):
            assert label in welcome.text
        # Checkboxes unchecked by default (opt-in only, no enable-all button).
        assert "checked" not in welcome.text.split('<input type="checkbox"')[1].split(">")[0]
        assert "启用全部" not in welcome.text and "全部启用" not in welcome.text

        # Plugins settings tab links to the onboarding page and states the policy.
        settings_plugins = await admin.get("/settings/plugins")
        assert settings_plugins.status_code == 200
        assert 'href="/welcome"' in settings_plugins.text
        assert "默认禁用" in settings_plugins.text


async def test_welcome_post_enables_selected_plugins_hot_and_preserves_others(
    tmp_path: Path,
) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as admin,
    ):
        runtime = application.state.plugin_runtime
        state_file = tmp_path / "var" / "plugins-state.json"
        assert not state_file.exists()

        response = await admin.post(
            "/welcome",
            data={"plugins": ["review", "capture"]},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/welcome?done=1"

        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state["plugins"] == {"capture": True, "review": True}
        # Unchecked plugins are neither disabled nor written as false.
        assert "automation" not in state["plugins"]
        assert "radar" not in state["plugins"]

        # Hot-loaded without restart.
        assert runtime.is_loaded("review") is True
        assert runtime.is_loaded("capture") is True
        assert runtime.is_loaded("automation") is False

        periods = await admin.get("/periods")
        assert periods.status_code == 200
        assert 'href="/periods" data-short="周期"' in periods.text
        capture = await admin.get("/capture")
        assert capture.status_code == 200
        # issue #28: 收件箱 is the 4th tab in the 智能体 group, not sidebar nav.
        assert 'href="/capture"' in capture.text
        assert 'class="tab active" data-agent-tab="capture"' in capture.text
        sidebar = (await admin.get("/")).text.split('id="app-sidebar"')[1].split("</aside>")[0]
        assert 'href="/periods"' in sidebar
        assert 'href="/capture"' not in sidebar
        assert 'href="/scripts"' not in sidebar

        done = await admin.get("/welcome?done=1")
        assert done.status_code == 200
        assert "data-welcome-done" in done.text
        assert "周期复盘" in done.text and "捕获收件箱" in done.text
        assert 'href="/periods"' in done.text

        # Home no longer shows the first-run banner once plugins are enabled.
        home = await admin.get("/")
        assert "data-onboarding-banner" not in home.text

        # Re-checking the same plugin is idempotent.
        again = await admin.post("/welcome", data={"plugins": ["review"]}, follow_redirects=False)
        assert again.status_code == 303
        state_again = json.loads(state_file.read_text(encoding="utf-8"))
        assert state_again["plugins"] == {"capture": True, "review": True}

        # /welcome now shows the completed state instead of first-run copy.
        complete = await admin.get("/welcome")
        assert complete.status_code == 200
        assert "data-welcome-complete" in complete.text


async def test_welcome_post_with_no_selection_and_skip_are_safe(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as admin,
    ):
        response = await admin.post("/welcome", data={}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/welcome?done=1"
        assert not (tmp_path / "var" / "plugins-state.json").exists()
        # Banner stays hidden after the explicit no-op submission.
        assert "data-onboarding-banner" not in (await admin.get("/")).text

    # Skip route hides the banner without touching plugin state.
    other_root = tmp_path / "skip"
    skip_config = _fresh_config(other_root)
    application2 = create_app(skip_config)
    async with (
        application2.router.lifespan_context(application2),
        authed_client(application2) as admin2,
    ):
        assert "data-onboarding-banner" in (await admin2.get("/")).text
        skipped = await admin2.post("/welcome/skip", follow_redirects=False)
        assert skipped.status_code == 303
        assert skipped.headers["location"] == "/"
        assert "data-onboarding-banner" not in (await admin2.get("/")).text
        assert not (other_root / "var" / "plugins-state.json").exists()


async def test_welcome_access_control_and_csrf(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        anon = _client(application)
        try:
            response = await anon.get("/welcome", follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login?next=")
            post = await anon.post("/welcome", data={"plugins": ["review"]}, follow_redirects=False)
            assert post.status_code in {303, 401}
        finally:
            await anon.aclose()

        database = application.state.tc.database
        await auth.create_user(database, name="member1", password="pw-member1")
        member = _client(application)
        await login(member, name="member1", password="pw-member1")
        try:
            assert (await member.get("/welcome")).status_code == 403
            assert (
                await member.post("/welcome", data={"plugins": ["review"]}, follow_redirects=False)
            ).status_code == 403
            home = await member.get("/")
            assert home.status_code == 200
            assert "data-onboarding-banner" not in home.text
            assert 'href="/welcome"' not in home.text
        finally:
            await member.aclose()

        async with authed_client(application) as admin:
            # Missing CSRF token on cookie session -> 403 (global CSRF).
            admin.headers.pop("X-CSRF-Token", None)
            rejected = await admin.post(
                "/welcome", data={"plugins": ["review"]}, follow_redirects=False
            )
            assert rejected.status_code == 403
            assert "CSRF" in rejected.text
            assert not (tmp_path / "var" / "plugins-state.json").exists()


async def test_welcome_preserves_explicit_state_and_isolates_errors(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)
    state_dir = root / "var"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path = state_dir / "plugins-state.json"
    state_path.write_text(
        json.dumps({"plugins": {"radar": True, "capture": False}}), encoding="utf-8"
    )
    config = _fresh_config(root)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as admin,
    ):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("radar") is True
        assert runtime.is_loaded("capture") is False
        # Existing enabled plugin means no first-run banner for this returning user.
        assert "data-onboarding-banner" not in (await admin.get("/")).text

        # Selecting weekly-visuals alone fails dependency isolation; review still loads.
        response = await admin.post(
            "/welcome",
            data={"plugins": ["weekly-visuals", "review"]},
            follow_redirects=False,
        )
        assert response.status_code == 303
        location = response.headers["location"]
        assert location.startswith("/welcome?done=1")
        assert "error=" in location

        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["plugins"]["radar"] is True
        assert state["plugins"]["capture"] is False
        assert state["plugins"]["review"] is True
        assert "weekly-visuals" not in state["plugins"]
        assert runtime.is_loaded("review") is True
        assert runtime.is_loaded("weekly-visuals") is False
        assert runtime.is_loaded("radar") is True
        assert runtime.is_loaded("capture") is False

        page = await admin.get(location)
        assert page.status_code == 200
        assert "依赖插件已被禁用" in page.text or "visuals" in page.text


def test_cli_init_mentions_welcome_and_default_disabled(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(cli.app, ["init", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "默认禁用" in result.output
    assert "/welcome" in result.output
    assert "plugin enable" in result.output
    assert "设置 → 插件" in result.output


@pytest.mark.parametrize("path", ["/welcome"])
async def test_welcome_requires_lifespan_state(tmp_path: Path, path: str) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as admin,
    ):
        assert (await admin.get(path)).status_code == 200
