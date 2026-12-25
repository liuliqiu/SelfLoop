"""Tests for the bundled review / capture / assistant first-party plugins (P2D)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from auth_helpers import authed_client
from plugin_helpers import copy_bundled_plugin, enable_bundled_plugins
from task_center.api.app import create_app
from task_center.config import PluginsConfig, init_project, load_config
from task_center.jobs import get_job_handler, reset_job_handlers
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import STATUS_DISABLED, STATUS_ENABLED, PluginRegistry

DEFAULT_PLUGINS = (
    "automation",
    "review",
    "capture",
    "assistant",
    "health-review",
    "garmin",
    "visuals",
    "weekly-visuals",
    "radar",
    "link-proxy",
)


def _copy_defaults(root: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)
    enable_bundled_plugins(root, *DEFAULT_PLUGINS)


def _disabled(config, *plugin_ids: str):
    return replace(config, plugins=replace(config.plugins, disabled=tuple(plugin_ids)))


def _cli_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _copy_defaults(tmp_path)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli._invalidate_plugin_cli_cache()
    return load_config()


def test_builtin_manifests_discovered_and_default_disabled() -> None:
    from plugin_helpers import REPO_PLUGINS_DIR

    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    for plugin_id in DEFAULT_PLUGINS:
        assert plugin_id in records, plugin_id
        assert records[plugin_id].manifest is not None
        # All bundled plugins are opt-in: manifest enabled = false -> disabled.
        assert records[plugin_id].manifest.enabled is False, plugin_id
        assert records[plugin_id].status == STATUS_DISABLED, plugin_id
    assert records["review"].manifest.capabilities.get("ui") is True
    assert records["capture"].manifest.capabilities.get("ui") is True
    assert records["assistant"].manifest.capabilities.get("ai") is True

    # Explicit opt-in via [plugins] enabled whitelist restores the legacy set.
    opted_in = PluginRegistry(
        plugins_dir=REPO_PLUGINS_DIR,
        config=PluginsConfig(enabled=DEFAULT_PLUGINS),
    )
    opted_records = {record.id: record for record in opted_in.discover(entry_points=[])}
    for plugin_id in DEFAULT_PLUGINS:
        if plugin_id == "health-review":
            # Conflicts with enabled garmin -> declaratively shadowed.
            assert opted_records[plugin_id].status == STATUS_DISABLED, plugin_id
            assert opted_records[plugin_id].conflict_reason == "conflict_with:garmin"
            continue
        assert opted_records[plugin_id].status == STATUS_ENABLED, plugin_id
    assert any(
        item["kind"] == "conflict_shadowed" and item["plugin"] == "health-review"
        for item in opted_in.conflicts()
    )


def test_review_capture_assistant_load_and_contribute(tmp_path: Path) -> None:
    _copy_defaults(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), project_root=tmp_path)
    reset_job_handlers()

    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        for plugin_id in DEFAULT_PLUGINS:
            if plugin_id == "health-review":
                # Shadowed by enabled garmin (declarative conflicts_with).
                assert runtime.is_loaded(plugin_id) is False
                assert runtime.get(plugin_id).conflict_reason == "conflict_with:garmin"
                continue
            assert runtime.is_loaded(plugin_id), (plugin_id, runtime.errors())
        assert runtime.is_loaded("garmin")
        assert "garmin" in runtime.review_providers()
        assert "health-review" not in runtime.review_providers()
        assert runtime.get("review").status == "enabled"
        assert runtime.get("capture").status == "enabled"
        assert runtime.get("assistant").status == "enabled"

        commands = runtime.cli_commands()
        assert "metrics" in commands and "verify-week" in commands
        assert commands["metrics"]["plugin_id"] == "review"
        assert commands["verify-week"]["plugin_id"] == "review"

        nav = {entry["href"]: entry["plugin_id"] for entry in runtime.ui_slot_entries("nav")}
        review_nav = [
            entry for entry in runtime.ui_slot_entries("nav") if entry["plugin_id"] == "review"
        ]
        assert [entry["href"] for entry in review_nav] == ["/periods"]
        assert review_nav[0]["title"] == "周期"
        assert nav["/periods"] == "review"
        # capture no longer registers a standalone sidebar nav slot (issue #28).
        assert "/capture" not in nav
        assert nav["/assistant"] == "assistant"
        assert nav["/automation"] == "automation"
        assert "/tasks" not in nav
        assert "/scripts" not in nav
        assert "/runs" not in nav
        settings = {entry["href"]: entry for entry in runtime.ui_slot_entries("settings_section")}
        assert settings["/settings/periods"]["plugin_id"] == "review"
        assert settings["/settings/periods"]["title"] == "周期"

        assert runtime.job_handlers()["capture.poll"] == "capture"
        assert get_job_handler("capture.poll") is not None
    finally:
        runtime.unload_all()

    # Unload revokes plugin-owned contributions.
    assert "metrics" not in runtime.cli_commands()
    assert "verify-week" not in runtime.cli_commands()
    assert runtime.ui_slot_entries("nav") == []
    assert runtime.ui_slot_entries("settings_section") == []
    assert get_job_handler("capture.poll") is None


async def test_capture_and_assistant_routes(tmp_path: Path) -> None:
    _copy_defaults(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(
        load_config(config_path),
        project_root=tmp_path,
        scheduler_enabled=False,
        host="127.0.0.1",
    )
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            capture = await client.get("/capture")
            assert capture.status_code == 200
            # P3B: /capture is the real inbox page (not the P2D placeholder shell).
            assert "收件箱" in capture.text
            assert "新建捕获" in capture.text
            assert "捕获列表" in capture.text
            assert "capture 模型将在 P3 提供" not in capture.text
            # issue #28: inbox is the 4th tab of the 智能体 group, active here.
            assert "agent-tabs" in capture.text
            assert 'data-agent-tab="capture"' in capture.text
            assert 'class="tab active" data-agent-tab="capture"' in capture.text
            sidebar = capture.text.split('id="app-sidebar"')[1].split("</aside>")[0]
            assert 'href="/capture"' not in sidebar
            assert 'href="/agents"' in sidebar
            info = await client.get("/api/v1/plugins/capture/info")
            assert info.status_code == 200
            assert info.json()["plugin"] == "capture"

            assistant = await client.get("/assistant")
            assert assistant.status_code == 200
            # issue #20 part B: /assistant is the real AI chat page.
            assert "历史会话" in assistant.text
            assert "输入消息" in assistant.text
            assert "P4" not in assistant.text
            ainfo = await client.get("/api/v1/plugins/assistant/info")
            assert ainfo.status_code == 200
            assert ainfo.json()["plugin"] == "assistant"

            dashboard = await client.get("/")
            assert "收件箱" in dashboard.text
            assert "助手" in dashboard.text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_disabled_review_core_starts_pages_404_and_nav_hidden(config) -> None:
    disabled = _disabled(config, "review")
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            assert application.state.plugin_runtime.is_loaded("review") is False
            async with authed_client(application) as client:
                for path in ("/planner", "/planner/entries/new", "/summaries", "/summaries/new"):
                    response = await client.get(path, follow_redirects=False)
                    assert response.status_code == 404, (path, response.status_code)
                created = await client.post(
                    "/planner/entries",
                    data={
                        "entry_date": "2026-12-01",
                        "tag_input": "工作",
                        "start_time": "09:00",
                        "end_time": "10:00",
                        "content": "x",
                    },
                )
                assert created.status_code == 404
                # Core pages / automation / other plugins work.
                assert (await client.get("/health")).status_code == 200
                for path in ("/", "/tasks", "/scripts", "/runs", "/capture", "/assistant"):
                    assert (await client.get(path)).status_code == 200, path
                page = await client.get("/tasks")
                assert "周计划" not in page.text
                assert "周总结" not in page.text
                assert "任务" in page.text
                # Review nav entries gone, automation still there.
                nav = {
                    entry["href"]
                    for entry in application.state.plugin_runtime.ui_slot_entries("nav")
                }
                assert "/periods" not in nav
                assert "/planner" not in nav and "/summaries" not in nav
                assert "/automation" in nav
                assert application.state.plugin_runtime.ui_slot_entries("settings_section") == []
                # Settings center remains accessible with empty state; review settings 404.
                settings = await client.get("/settings")
                assert settings.status_code == 200
                assert "/settings/periods" not in settings.text
                assert "暂无插件设置" in settings.text
                assert (await client.get("/settings/periods")).status_code == 404
                periods_page = await client.get("/tasks")
                assert 'href="/periods"' not in periods_page.text
                assert (await client.get("/periods")).status_code == 404
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_reenabling_review_restores_pages_and_nav(config) -> None:
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            assert (await client.get("/planner")).status_code == 200
            assert (await client.get("/summaries")).status_code == 200
            page = await client.get("/planner")
            assert "周计划" in page.text
            nav = {
                entry["href"] for entry in application.state.plugin_runtime.ui_slot_entries("nav")
            }
            assert "/periods" in nav
            assert "/settings/periods" in {
                entry["href"]
                for entry in application.state.plugin_runtime.ui_slot_entries("settings_section")
            }
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_disabled_capture_and_assistant_core_still_starts(config) -> None:
    disabled = _disabled(config, "capture", "assistant")
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            assert application.state.plugin_runtime.is_loaded("capture") is False
            assert application.state.plugin_runtime.is_loaded("assistant") is False
            async with authed_client(application) as client:
                assert (await client.get("/capture")).status_code == 404
                assert (await client.get("/assistant")).status_code == 404
                for path in ("/", "/tasks", "/planner", "/summaries", "/health"):
                    assert (await client.get(path)).status_code == 200, path
                # Agent tabs stay visible without the 收件箱 tab.
                agents = await client.get("/agents")
                assert agents.status_code == 200
                assert "agent-tabs" in agents.text
                assert 'data-agent-tab="capture"' not in agents.text
                assert (
                    "收件箱"
                    not in agents.text.split('class="tabs agent-tabs"')[1].split("</nav>")[0]
                )
    finally:
        cli._invalidate_plugin_cli_cache()


def test_broken_review_plugin_isolated_core_still_loads(tmp_path: Path) -> None:
    _copy_defaults(tmp_path)
    broken = tmp_path / "plugins" / "broken"
    broken.mkdir(parents=True)
    (broken / "plugin.toml").write_text(
        '[plugin]\nid = "broken"\nname = "Broken"\nversion = "0.1.0"\n'
        'entrypoint = "plugin.py:Plugin"\n',
        encoding="utf-8",
    )
    (broken / "plugin.py").write_text(
        "class Plugin:\n    def register(self, ctx):\n        raise RuntimeError('review boom')\n",
        encoding="utf-8",
    )
    # Also make review itself fail registration to verify isolation of a
    # first-party plugin failure.
    review_plugin = tmp_path / "plugins" / "review" / "plugin.py"
    review_plugin.write_text("raise RuntimeError('review import boom')\n", encoding="utf-8")
    config_path = init_project(tmp_path)
    config = replace(
        load_config(config_path),
        project_root=tmp_path,
        scheduler_enabled=False,
        host="127.0.0.1",
    )
    application = create_app(config)
    try:
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("review") is False
        assert runtime.get("review").status == "error"
        assert "review import boom" in (runtime.errors().get("review") or "")
        assert runtime.is_loaded("capture") is True
        assert runtime.is_loaded("assistant") is True
        assert runtime.is_loaded("automation") is True
    finally:
        cli._invalidate_plugin_cli_cache()


def test_cli_plugin_list_includes_builtin_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_project(tmp_path, monkeypatch)
    runner = CliRunner()
    listing = runner.invoke(cli.app, ["plugin", "list"])
    assert listing.exit_code == 0, listing.output
    for plugin_id in DEFAULT_PLUGINS:
        assert plugin_id in listing.output, plugin_id
    info = runner.invoke(cli.app, ["plugin", "info", "review"])
    assert info.exit_code == 0, info.output
    assert "loaded: yes" in info.output
    assert "metrics" in info.output
    doctor = runner.invoke(cli.app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "review" in doctor.output
    assert "capture" in doctor.output
    assert "assistant" in doctor.output


def test_cli_metrics_and_verify_week_available_when_review_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_project(tmp_path, monkeypatch)
    runner = CliRunner()
    help_result = runner.invoke(cli.app, ["--help"])
    assert help_result.exit_code == 0, help_result.output
    assert "metrics" in help_result.output
    assert "verify-week" in help_result.output
    verified = runner.invoke(cli.app, ["verify-week", "2026-W45"])
    assert verified.exit_code == 0, verified.output
    assert "2026-W45" in verified.output


def test_cli_metrics_and_verify_week_disappear_when_review_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _cli_project(tmp_path, monkeypatch)
    cli.set_plugin_enabled(config, "review", False)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    help_disabled = runner.invoke(cli.app, ["--help"])
    assert help_disabled.exit_code == 0, help_disabled.output
    assert "verify-week" not in help_disabled.output
    assert "metrics" not in help_disabled.output

    verify_disabled = runner.invoke(cli.app, ["verify-week", "2026-W45"])
    assert verify_disabled.exit_code != 0
    metrics_disabled = runner.invoke(
        cli.app, ["metrics", "set", "--week", "2026-W45", "--workdays", "5"]
    )
    assert metrics_disabled.exit_code != 0

    listing = runner.invoke(cli.app, ["plugin", "list"])
    row = next(line for line in listing.output.splitlines() if line.startswith("review"))
    assert "disabled" in row

    cli.set_plugin_enabled(config, "review", True)
    cli._invalidate_plugin_cli_cache()
    restored = runner.invoke(cli.app, ["verify-week", "2026-W45"])
    assert restored.exit_code == 0, restored.output


def test_app_module_has_no_review_routes_or_imports() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "task_center"
    app_text = (src / "api" / "app.py").read_text(encoding="utf-8")
    assert '@app.get("/planner' not in app_text
    assert '@app.post("/planner' not in app_text
    assert '@app.get("/summaries' not in app_text
    assert '@app.post("/summaries' not in app_text
    assert "plugins.review" not in app_text
    assert "plugin_runtime.load_all()" in app_text

    cli_text = (src / "cli" / "main.py").read_text(encoding="utf-8")
    assert "metrics_app" not in cli_text
    assert "def verify_week" not in cli_text
    assert "planner_metrics" not in cli_text
