"""Settings plugin management tab + hot enable/disable (issue #3 chunk 1)."""

from __future__ import annotations

import json
from dataclasses import replace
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
    init_project,
    load_config,
)
from task_center.jobs import reset_job_handlers
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _fresh_config(root: Path, *, plugins: PluginsConfig | None = None) -> Config:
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


def _write_plugin(
    root: Path,
    plugin_id: str,
    *,
    requires: list[str] | None = None,
    enabled: bool = False,
    body: str | None = None,
) -> Path:
    directory = root / "plugins" / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    reqs = ", ".join(f'"{item}"' for item in (requires or []))
    (directory / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id} name"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        f'entrypoint = "plugin.py:Plugin"\n'
        f"enabled = {'true' if enabled else 'false'}\n"
        f"requires = [{reqs}]\n",
        encoding="utf-8",
    )
    if body is None:
        body = (
            "class Plugin:\n"
            "    def register(self, ctx):\n"
            "        async def _info():\n"
            f"            return {{'plugin': '{plugin_id}'}}\n"
            f"        ctx.register_api_route('/api/v1/plugins/{plugin_id}/info', _info)\n"
        )
    (directory / "plugin.py").write_text(body, encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def _clean_jobs():
    reset_job_handlers()
    yield
    reset_job_handlers()


async def test_fresh_install_all_bundled_plugins_disabled_and_core_works(
    tmp_path: Path,
) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        runtime = application.state.plugin_runtime
        for plugin_id in DEFAULT_PLUGINS:
            record = runtime.get(plugin_id)
            assert record is not None
            assert record.status == "disabled", plugin_id
            assert runtime.is_loaded(plugin_id) is False
        async with authed_client(application) as client:
            assert (await client.get("/health")).status_code == 200
            for path in ("/", "/settings", "/uploads", "/artifacts", "/agents"):
                response = await client.get(path)
                assert response.status_code == 200, path
            # No plugin pages/APIs when all are disabled.
            for path in (
                "/periods",
                "/scripts",
                "/tasks",
                "/capture",
                "/visuals",
                "/results",
                "/links",
                "/assistant",
                "/planner",
                "/summaries",
                "/settings/periods",
            ):
                response = await client.get(path, follow_redirects=False)
                assert response.status_code == 404, path
            sidebar = (await client.get("/")).text.split('id="app-sidebar"')[1].split("</aside>")[0]
            assert 'href="/" data-short="概览"' in sidebar
            assert 'href="/agents" data-short="智能体"' in sidebar
            assert 'href="/artifacts" data-short="文件"' in sidebar
            assert 'href="/settings"' in sidebar
            for plugin_nav in ("/periods", "/tasks", "/capture", "/visuals", "/results"):
                assert f'href="{plugin_nav}"' not in sidebar
            # No week card without review.
            assert "period-week-card" not in (await client.get("/")).text
        # CLI contribution cache: no plugin CLI commands loaded by default.
        assert runtime.cli_commands() == {}
        assert runtime.job_handlers() == {}


def test_cli_plugin_list_json_all_disabled_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    result = runner.invoke(cli.app, ["plugin", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    by_id = {row["id"]: row for row in payload["plugins"]}
    for plugin_id in DEFAULT_PLUGINS:
        assert by_id[plugin_id]["status"] == "disabled", plugin_id
    assert payload["default_disabled_policy"] is True
    assert payload["loaded"] == []

    plain = runner.invoke(cli.app, ["plugin", "list"])
    assert plain.exit_code == 0, plain.output
    assert "默认禁用" in plain.output
    assert "disabled" in plain.output

    doctor = runner.invoke(cli.app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "默认全部禁用" in doctor.output
    assert "设置 → 插件" in doctor.output


async def test_explicit_opt_in_via_state_and_config(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    (state_root / "var").mkdir(parents=True)
    (state_root / "var" / "plugins-state.json").write_text(
        json.dumps({"plugins": {"review": True}}), encoding="utf-8"
    )
    config = _fresh_config(state_root)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("review") is True
        assert runtime.is_loaded("automation") is False
        async with authed_client(application) as client:
            assert (await client.get("/periods")).status_code == 200
            assert (await client.get("/tasks")).status_code == 404

    whitelist_root = tmp_path / "whitelist"
    whitelist_root.mkdir()
    whitelist_config = _fresh_config(whitelist_root, plugins=PluginsConfig(enabled=("capture",)))
    application2 = create_app(whitelist_config)
    async with application2.router.lifespan_context(application2):
        runtime2 = application2.state.plugin_runtime
        assert runtime2.is_loaded("capture") is True
        assert runtime2.is_loaded("review") is False


async def test_settings_plugins_tab_admin_list_and_access_control(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        anon = _client(application)
        try:
            for path in ("/settings/plugins", "/settings/plugins/review"):
                response = await anon.get(path, follow_redirects=False)
                assert response.status_code == 303
                assert response.headers["location"].startswith("/login?next=")
            assert (
                await anon.post("/settings/plugins/review/enable", follow_redirects=False)
            ).status_code in {303, 401}
        finally:
            await anon.aclose()

        database = application.state.tc.database
        await auth.create_user(database, name="member1", password="pw-member1")
        member = _client(application)
        await login(member, name="member1", password="pw-member1")
        try:
            assert (await member.get("/settings/plugins")).status_code == 403
            assert (await member.get("/settings/plugins/review")).status_code == 403
            assert (
                await member.post("/settings/plugins/review/enable", follow_redirects=False)
            ).status_code == 403
        finally:
            await member.aclose()

        async with authed_client(application) as admin:
            page = await admin.get("/settings/plugins")
            assert page.status_code == 200
            html = page.text
            assert 'data-settings-tab="插件"' in html
            assert 'class="tab active" href="/settings/plugins"' in html
            for plugin_id in DEFAULT_PLUGINS:
                assert f'data-plugin-id="{plugin_id}"' in html
            # Default disabled; no one-click enable-all button.
            assert "启用全部" not in html
            assert "全部启用" not in html
            # Detail page exposes manifest info.
            detail = await admin.get("/settings/plugins/review")
            assert detail.status_code == 200
            assert "Manifest 详情" in detail.text
            assert "周期复盘" in detail.text
            # Unknown plugin id -> 404, not 500.
            missing = await admin.get("/settings/plugins/no-such-plugin")
            assert missing.status_code == 404
            missing_post = await admin.post(
                "/settings/plugins/no-such-plugin/enable", follow_redirects=False
            )
            assert missing_post.status_code == 404


async def test_hot_enable_disable_review_without_restart(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Initially: no /periods, no settings tab, no week card.
        assert (await client.get("/periods")).status_code == 404
        settings = await client.get("/settings")
        assert 'href="/settings/periods"' not in settings.text
        assert "period-week-card" not in (await client.get("/")).text

        enabled = await client.post("/settings/plugins/review/enable", follow_redirects=False)
        assert enabled.status_code == 303
        assert enabled.headers["location"].startswith("/settings/plugins")
        assert "notice=" in enabled.headers["location"]
        follow = await client.get(enabled.headers["location"])
        assert "已启用插件 review" in follow.text
        assert 'data-plugin-status="enabled"' in follow.text

        # Hot-loaded immediately: page, nav, settings tab, week card.
        periods = await client.get("/periods")
        assert periods.status_code == 200
        assert 'href="/periods" data-short="周期"' in periods.text
        settings_after = await client.get("/settings")
        assert "暂无插件设置" not in settings_after.text
        periods_settings = await client.get("/settings/periods")
        assert periods_settings.status_code == 200
        assert 'data-settings-tab="周期"' in periods_settings.text
        dashboard = await client.get("/")
        assert dashboard.status_code == 200
        assert "period-week-card" in dashboard.text
        # State persisted.
        state_file = tmp_path / "var" / "plugins-state.json"
        assert json.loads(state_file.read_text())["plugins"]["review"] is True

        # Disable hot: routes/nav/tab/week card gone, / still renders.
        disabled = await client.post("/settings/plugins/review/disable", follow_redirects=False)
        assert disabled.status_code == 303
        assert "notice=" in disabled.headers["location"]
        assert (await client.get("/periods")).status_code == 404
        assert (await client.get("/settings/periods")).status_code == 404
        settings_gone = await client.get("/settings")
        assert 'href="/settings/periods"' not in settings_gone.text
        dashboard_after = await client.get("/")
        assert dashboard_after.status_code == 200
        assert "period-week-card" not in dashboard_after.text
        assert json.loads(state_file.read_text())["plugins"]["review"] is False


async def test_hot_enable_disable_automation_owns_dashboard(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert (await client.get("/tasks")).status_code == 404
        assert (await client.get("/scripts")).status_code == 404
        enabled = await client.post("/settings/plugins/automation/enable", follow_redirects=False)
        assert enabled.status_code == 303
        assert (await client.get("/tasks")).status_code == 200
        assert (await client.get("/scripts")).status_code == 200
        page = await client.get("/")
        assert page.status_code == 200
        assert "最近运行" in page.text
        assert (
            application.state.plugin_runtime.job_handlers().get("automation.argv") == "automation"
        )
        disabled = await client.post("/settings/plugins/automation/disable", follow_redirects=False)
        assert disabled.status_code == 303
        assert (await client.get("/tasks")).status_code == 404
        assert (await client.get("/scripts")).status_code == 404
        home = await client.get("/")
        assert home.status_code == 200
        assert "核心服务运行中" in home.text


async def test_hot_enable_capture(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert (await client.get("/capture")).status_code == 404
        enabled = await client.post("/settings/plugins/capture/enable", follow_redirects=False)
        assert enabled.status_code == 303
        assert (await client.get("/capture")).status_code == 200
        assert (await client.get("/api/v1/plugins/capture/info")).status_code == 200
        assert "capture.poll" in application.state.plugin_runtime.job_handlers()
        disabled = await client.post("/settings/plugins/capture/disable", follow_redirects=False)
        assert disabled.status_code == 303
        assert (await client.get("/capture")).status_code == 404
        assert "capture.poll" not in application.state.plugin_runtime.job_handlers()


async def test_hot_enable_failure_is_isolated_and_shows_error(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    _write_plugin(
        tmp_path,
        "broken-hot",
        body=(
            "class Plugin:\n    def register(self, ctx):\n        raise RuntimeError('hot boom')\n"
        ),
    )
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        response = await client.post("/settings/plugins/broken-hot/enable", follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        page = await client.get(response.headers["location"])
        assert "hot boom" in page.text
        assert 'data-plugin-status="error"' in page.text
        # Core still healthy.
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/settings")).status_code == 200


async def test_hot_disable_dependency_unloads_dependents(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    _write_plugin(tmp_path, "base-plugin")
    _write_plugin(tmp_path, "child-plugin", requires=["base-plugin"])
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Child cannot be enabled while base is disabled.
        failed = await client.post("/settings/plugins/child-plugin/enable", follow_redirects=False)
        assert failed.status_code == 303
        assert "error=" in failed.headers["location"]
        failed_page = await client.get(failed.headers["location"])
        assert "依赖插件已被禁用" in failed_page.text
        assert application.state.plugin_runtime.is_loaded("child-plugin") is False

        assert (
            await client.post("/settings/plugins/base-plugin/enable", follow_redirects=False)
        ).status_code == 303
        assert (
            await client.post("/settings/plugins/child-plugin/enable", follow_redirects=False)
        ).status_code == 303
        assert (await client.get("/api/v1/plugins/base-plugin/info")).status_code == 200
        assert (await client.get("/api/v1/plugins/child-plugin/info")).status_code == 200

        # Disabling base also unloads child and warns.
        disabled = await client.post(
            "/settings/plugins/base-plugin/disable", follow_redirects=False
        )
        assert disabled.status_code == 303
        assert "warn=" in disabled.headers["location"]
        page = await client.get(disabled.headers["location"])
        assert "child-plugin" in page.text
        assert (await client.get("/api/v1/plugins/base-plugin/info")).status_code == 404
        assert (await client.get("/api/v1/plugins/child-plugin/info")).status_code == 404
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("base-plugin") is False
        assert runtime.is_loaded("child-plugin") is False
        state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
        assert state["plugins"]["base-plugin"] is False
        assert state["plugins"]["child-plugin"] is False

        # Re-enabling base allows child to be enabled again.
        assert (
            await client.post("/settings/plugins/base-plugin/enable", follow_redirects=False)
        ).status_code == 303
        assert (
            await client.post("/settings/plugins/child-plugin/enable", follow_redirects=False)
        ).status_code == 303
        assert (await client.get("/api/v1/plugins/child-plugin/info")).status_code == 200


async def test_plugin_toggle_requires_csrf(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        client = _client(application)
        await login(client)
        try:
            client.headers.pop("X-CSRF-Token", None)
            missing = await client.post("/settings/plugins/review/enable")
            assert missing.status_code == 403
            missing_disable = await client.post("/settings/plugins/review/disable")
            assert missing_disable.status_code == 403
        finally:
            await client.aclose()


async def test_hot_enabled_plugin_persists_across_new_app(tmp_path: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), scheduler_enabled=False, host="127.0.0.1")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        response = await client.post("/settings/plugins/review/enable", follow_redirects=False)
        assert response.status_code == 303

    # New app reading persisted plugins-state.json starts with review loaded.
    reloaded = load_config(config_path)
    reloaded = replace(reloaded, scheduler_enabled=False, host="127.0.0.1")
    assert reloaded.plugins.state_overrides.get("review") is True
    application2 = create_app(reloaded)
    async with application2.router.lifespan_context(application2):
        runtime2 = application2.state.plugin_runtime
        assert runtime2.is_loaded("review") is True
        assert runtime2.is_loaded("automation") is False
        async with authed_client(application2) as client:
            assert (await client.get("/periods")).status_code == 200
            assert (await client.get("/tasks")).status_code == 404


async def test_hot_enable_and_disable_with_priority_chain(tmp_path: Path) -> None:
    """state override (hot toggle) wins over config disabled list."""

    config = _fresh_config(tmp_path, plugins=PluginsConfig(disabled=("review",)))
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert (await client.get("/periods")).status_code == 404
        enabled = await client.post("/settings/plugins/review/enable", follow_redirects=False)
        assert enabled.status_code == 303
        assert (await client.get("/periods")).status_code == 200


async def test_settings_detail_shows_relationships_and_conflict_summary(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path, plugins=PluginsConfig(enabled=DEFAULT_PLUGINS))
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        detail = await client.get("/settings/plugins/garmin")
        assert detail.status_code == 200
        html = detail.text
        assert "review_section:garmin.health" in html
        assert "cli:health" in html
        assert "plugin garmin" in html
        assert "provides" in html
        assert "被依赖（required_by）" in html
        # Detail page keeps source/path and the relationship graph.
        assert "<th>来源</th>" in html
        assert "local" in html
        assert str(tmp_path / "plugins" / "garmin") in html
        assert "依赖（requires）" in html
        assert "提供（provides）" in html
        assert "data-plugin-graph" in html

        shadowed = await client.get("/settings/plugins/health-review")
        assert shadowed.status_code == 200
        assert "conflict_with:garmin" in shadowed.text
        assert "garmin" in shadowed.text
        assert "<th>来源</th>" in shadowed.text
        assert "data-plugin-graph" in shadowed.text

        listing = await client.get("/settings/plugins")
        assert listing.status_code == 200
        list_html = listing.text
        assert 'class="table compact plugins-table"' in list_html
        table_html = list_html.split('class="table compact plugins-table"', 1)[1].split(
            "</table>", 1
        )[0]
        # List only keeps ID/name/version/API/status/actions columns.
        for header in ("ID", "名称", "版本", "API", "状态", "操作"):
            assert f"<th>{header}</th>" in table_html, header
        assert "<th>依赖 / 提供</th>" not in table_html
        assert "<th>来源</th>" not in table_html
        assert table_html.count("<th>") == 6
        assert table_html.count("<td>") == 6 * len(DEFAULT_PLUGINS)
        # List no longer displays requires/provides/consumes/conflicts or source/path.
        for hidden in (
            "review_section:garmin.health",
            "cli:health",
            "requires:",
            "provides:",
            "consumes:",
            "conflicts_with:",
            "conflict_with:garmin",
            "让位",
            "data-plugin-issues",
            "依赖/加载问题",
            str(tmp_path / "plugins"),
        ):
            assert hidden not in table_html, hidden
        assert "<th>依赖 / 提供</th>" not in list_html
        assert "<th>来源</th>" not in list_html
        assert "冲突诊断" not in list_html


async def test_settings_garmin_disable_hands_section_to_health_review(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path, plugins=PluginsConfig(enabled=DEFAULT_PLUGINS))
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("health-review") is False
        response = await client.post("/settings/plugins/garmin/disable", follow_redirects=False)
        assert response.status_code == 303
        assert runtime.is_loaded("garmin") is False
        assert runtime.is_loaded("health-review") is True
        assert "health-review" in runtime.review_providers()
        assert "garmin" not in runtime.review_providers()
        response2 = await client.post("/settings/plugins/garmin/enable", follow_redirects=False)
        assert response2.status_code == 303
        assert runtime.is_loaded("garmin") is True
        assert runtime.is_loaded("health-review") is False
        assert "garmin" in runtime.review_providers()
        assert "health-review" not in runtime.review_providers()
