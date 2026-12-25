"""P5A: personal/integration plugins (garmin / visuals / radar / link-proxy).

Verifies that disabling the personal plugins keeps the kernel, auth, review,
AI and automation working, hides their pages/API/CLI/nav, and that re-enabling
restores the legacy behavior.  Also guards that the kernel app/CLI no longer
import personal route/service modules directly.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from auth_helpers import authed_client
from plugin_helpers import REPO_PLUGINS_DIR, copy_bundled_plugin, enable_bundled_plugins
from task_center.api.app import create_app
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import STATUS_DISABLED, PluginRegistry
from task_center.review_sections import reset_review_section_providers
from task_center.services import planner, planner_summaries

PERSONAL_PLUGINS = ("garmin", "visuals", "weekly-visuals", "radar", "link-proxy")
DEFAULT_PLUGINS = ("automation", "review", "capture", "assistant", *PERSONAL_PLUGINS)
SRC = Path(__file__).resolve().parents[2] / "src" / "task_center"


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


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            for alias in node.names:
                modules.add(f"{node.module}.{alias.name}")
    return modules


def test_personal_manifests_discovered_and_default_disabled() -> None:
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    for plugin_id in PERSONAL_PLUGINS:
        assert plugin_id in records, plugin_id
        assert records[plugin_id].manifest is not None
        assert records[plugin_id].manifest.enabled is False, plugin_id
        assert records[plugin_id].status == STATUS_DISABLED, plugin_id
    assert records["garmin"].manifest.capabilities.get("ui") is False
    assert records["visuals"].manifest.capabilities.get("ui") is True
    assert records["weekly-visuals"].manifest.requires == ("visuals",)
    assert records["visuals"].manifest.requires == ()
    assert records["radar"].manifest.capabilities.get("ui") is True
    assert records["link-proxy"].manifest.capabilities.get("ui") is True


def test_personal_plugins_load_and_contribute(tmp_path: Path) -> None:
    _copy_defaults(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), project_root=tmp_path)
    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        for plugin_id in PERSONAL_PLUGINS:
            assert runtime.is_loaded(plugin_id), (plugin_id, runtime.errors())
        commands = runtime.cli_commands()
        assert commands["health"]["plugin_id"] == "garmin"
        assert commands["radar"]["plugin_id"] == "radar"
        assert commands["tech-radar"]["plugin_id"] == "radar"
        assert "garmin" in runtime.review_providers()
        nav = {entry["href"]: entry["plugin_id"] for entry in runtime.ui_slot_entries("nav")}
        assert nav["/visuals"] == "visuals"
        assert "/visuals/weekly" not in nav
        assert nav["/results"] == "radar"
        assert nav["/links"] == "link-proxy"
    finally:
        runtime.unload_all()


async def test_disabled_personal_plugins_core_pages_404_nav_hidden(config) -> None:
    disabled = _disabled(config, *PERSONAL_PLUGINS)
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            for plugin_id in PERSONAL_PLUGINS:
                assert application.state.plugin_runtime.is_loaded(plugin_id) is False
            async with authed_client(application) as client:
                for path in (
                    "/visuals",
                    "/visuals/weekly",
                    "/visuals/refresh",
                    "/results",
                    "/links",
                    "/l/l_missing",
                ):
                    response = await client.get(path, follow_redirects=False)
                    assert response.status_code == 404, (path, response.status_code)
                assert (await client.get("/api/v1/links")).status_code == 404
                # Core, auth, review, AI, automation still work.
                assert (await client.get("/health")).status_code == 200
                for path in (
                    "/",
                    "/tasks",
                    "/scripts",
                    "/runs",
                    "/planner",
                    "/summaries",
                    "/capture",
                    "/assistant",
                    "/agents",
                    "/requests",
                    "/deliveries",
                    "/uploads",
                    "/artifacts",
                ):
                    assert (await client.get(path)).status_code == 200, path
                dashboard = await client.get("/")
                assert "最新结果" not in dashboard.text
                assert "可视化" not in dashboard.text
                artifacts_page = await client.get("/artifacts")
                assert 'href="/links"' not in artifacts_page.text
                page = await client.get("/tasks")
                assert "可视化" not in page.text
                assert "最新结果" not in page.text
                nav = {
                    entry["href"]
                    for entry in application.state.plugin_runtime.ui_slot_entries("nav")
                }
                assert "/visuals" not in nav
                assert "/results" not in nav
                assert "/links" not in nav
                assert "最新结果" not in (await client.get("/")).text
                assert "可视化" not in (await client.get("/tasks")).text
                assert "/automation" in nav
                assert "/periods" in nav
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_reenabling_personal_plugins_restores_routes_and_nav(config) -> None:
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            for path in ("/visuals", "/visuals/weekly", "/results", "/links"):
                assert (await client.get(path)).status_code == 200, path
            nav = {
                entry["href"] for entry in application.state.plugin_runtime.ui_slot_entries("nav")
            }
            assert {"/visuals", "/results", "/links"} <= nav
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_disabled_garmin_hands_health_section_to_health_review(config) -> None:
    """With garmin disabled, health-review (still enabled) owns the health section."""

    disabled = _disabled(config, "garmin")
    reset_review_section_providers()
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            runtime = application.state.plugin_runtime
            assert "garmin" not in runtime.review_providers()
            assert "health-review" in runtime.review_providers()
            assert runtime.is_loaded("health-review")
            database = application.state.tc.database
            start = planner.week_start(planner.local_today(disabled))
            await planner.create_entry(
                database,
                entry_date=start.isoformat(),
                tag="work/项目A",
                start_time="09:00",
                end_time="10:00",
                content="完成一件事",
            )
            summary = await planner_summaries.generate_weekly_summary(
                database, disabled, start, force=True
            )
            assert "## 本周数据" in summary["content"]
    finally:
        reset_review_section_providers()
        cli._invalidate_plugin_cli_cache()


async def test_disabled_garmin_and_health_review_hides_health_section(config) -> None:
    disabled = _disabled(config, "garmin", "health-review")
    reset_review_section_providers()
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            assert "garmin" not in application.state.plugin_runtime.review_providers()
            assert "health-review" not in application.state.plugin_runtime.review_providers()
            database = application.state.tc.database
            start = planner.week_start(planner.local_today(disabled))
            await planner.create_entry(
                database,
                entry_date=start.isoformat(),
                tag="work/项目A",
                start_time="09:00",
                end_time="10:00",
                content="完成一件事",
            )
            summary = await planner_summaries.generate_weekly_summary(
                database, disabled, start, force=True
            )
            assert "## 本周数据" in summary["content"]
            assert "- 健康数据:" not in summary["content"]
    finally:
        reset_review_section_providers()
        cli._invalidate_plugin_cli_cache()


def test_cli_health_and_radar_disappear_when_plugins_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _cli_project(tmp_path, monkeypatch)
    runner = CliRunner()
    enabled_help = runner.invoke(cli.app, ["--help"])
    assert enabled_help.exit_code == 0, enabled_help.output
    assert "health" in enabled_help.output
    assert "radar" in enabled_help.output
    assert "tech-radar" in enabled_help.output
    assert runner.invoke(cli.app, ["health", "--help"]).exit_code == 0
    assert runner.invoke(cli.app, ["radar", "results"]).exit_code == 0
    assert runner.invoke(cli.app, ["tech-radar", "results"]).exit_code == 0

    for plugin_id in PERSONAL_PLUGINS:
        cli.set_plugin_enabled(config, plugin_id, False)
    cli._invalidate_plugin_cli_cache()
    disabled_help = runner.invoke(cli.app, ["--help"])
    assert disabled_help.exit_code == 0, disabled_help.output
    assert "health" not in disabled_help.output
    assert "radar" not in disabled_help.output
    assert "tech-radar" not in disabled_help.output
    assert runner.invoke(cli.app, ["health", "append", "2026-W49"]).exit_code != 0
    assert runner.invoke(cli.app, ["radar", "results"]).exit_code != 0
    assert runner.invoke(cli.app, ["tech-radar", "results"]).exit_code != 0

    for plugin_id in PERSONAL_PLUGINS:
        cli.set_plugin_enabled(config, plugin_id, True)
    cli._invalidate_plugin_cli_cache()
    restored_help = runner.invoke(cli.app, ["--help"])
    assert restored_help.exit_code == 0, restored_help.output
    assert "health" in restored_help.output
    assert "radar" in restored_help.output
    assert "tech-radar" in restored_help.output


async def test_personal_plugins_failure_isolation(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "garmin")
    copy_bundled_plugin(tmp_path, "radar")
    enable_bundled_plugins(tmp_path, "garmin", "radar")
    broken = plugins_dir / "broken"
    broken.mkdir(parents=True)
    (broken / "plugin.toml").write_text(
        '[plugin]\nid = "broken"\nname = "Broken"\nversion = "0.1.0"\n'
        'entrypoint = "plugin.py:Plugin"\nenabled = true\nrequires = []\n',
        encoding="utf-8",
    )
    (broken / "plugin.py").write_text("raise RuntimeError('broken plugin')\n", encoding="utf-8")
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), project_root=tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    try:
        assert runtime.get("broken").status == "error"
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("radar")
    finally:
        runtime.unload_all()


def test_core_app_cli_do_not_import_personal_modules() -> None:
    forbidden = (
        "task_center.services.health",
        "task_center.services.health_runs",
        "task_center.services.review_health",
        "task_center.services.visuals_scenes",
        "task_center.services.weekly_visuals",
        "task_center.services.results",
        "task_center.services.links",
    )
    for relative in ("api/app.py", "api/routes.py", "cli/main.py"):
        modules = _imported_modules(SRC / relative)
        for target in forbidden:
            assert target not in modules, (relative, target)
            assert not any(item.startswith(f"{target}.") for item in modules), (relative, target)
        text = (SRC / relative).read_text(encoding="utf-8")
        for route in (
            '@app.get("/visuals',
            '@app.post("/visuals',
            '@app.get("/results',
            '@app.get("/links',
            '@app.get("/l/',
            '@router.get("/links',
            '@router.post("/links',
            "@health_app",
        ):
            assert route not in text, (relative, route)
