"""Issue #11: tech-radar plugin renamed to radar with legacy aliases."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from auth_helpers import authed_client
from plugin_helpers import (
    DEFAULT_PLUGINS,
    REPO_PLUGINS_DIR,
    copy_bundled_plugin,
)
from task_center.api.app import create_app
from task_center.config import PluginsConfig, init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import (
    PluginRegistry,
    _read_state_payload,
    set_plugin_enabled,
)
from task_center.services import results

REPO_ROOT = Path(__file__).resolve().parents[2]


def _copy_all(root: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)


def test_radar_manifest_and_contributions() -> None:
    assert not (REPO_PLUGINS_DIR / "tech-radar").exists()
    assert (REPO_PLUGINS_DIR / "radar" / "plugin.toml").is_file()
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    assert "tech-radar" not in records
    record = records["radar"]
    assert record.manifest is not None
    manifest = record.manifest
    assert manifest.id == "radar"
    assert manifest.name == "雷达"
    assert manifest.enabled is False
    assert record.status == "disabled"
    assert manifest.contributions["api_routes"] == ["/results"]
    assert manifest.contributions["cli_commands"] == ["radar", "tech-radar"]
    assert manifest.contributions["ui_slots"] == ["nav"]
    assert manifest.capabilities.get("ui") is True
    assert "rules_file" in manifest.config_schema
    assert manifest.config_schema["rules_file"]["type"] == "path"
    assert manifest.config_schema["rules_file"]["default"] == "radar.toml"
    assert record.path is not None and record.path.endswith("plugins/radar/plugin.toml")


def test_plugin_list_and_info_show_radar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _copy_all(tmp_path)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    listing = runner.invoke(cli.app, ["plugin", "list", "--json"])
    assert listing.exit_code == 0, listing.output
    payload = json.loads(listing.output)
    ids = [row["id"] for row in payload["plugins"]]
    assert "radar" in ids
    assert "tech-radar" not in ids
    assert "link-proxy" in ids

    info = runner.invoke(cli.app, ["plugin", "info", "radar", "--json"])
    assert info.exit_code == 0, info.output
    data = json.loads(info.output)
    assert data["id"] == "radar"
    assert data["name"] == "雷达"


def test_radar_loads_and_contributes_results_and_cli(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(
        load_config(config_path),
        project_root=tmp_path,
        plugins=replace(load_config(config_path).plugins, enabled=("radar",)),
    )
    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        assert runtime.is_loaded("radar"), runtime.errors()
        commands = runtime.cli_commands()
        assert commands["radar"]["plugin_id"] == "radar"
        assert commands["tech-radar"]["plugin_id"] == "radar"
        nav = {entry["href"]: entry["plugin_id"] for entry in runtime.ui_slot_entries("nav")}
        assert nav == {"/results": "radar"}
    finally:
        runtime.unload_all()


def test_legacy_plugins_tech_radar_table_maps_to_radar(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        base + "\n[plugins.tech-radar]\nenabled = true\n" + 'rules_file = "custom-radar.toml"\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.plugins.overrides == {"radar": True}
    assert config.plugins.configs["radar"]["rules_file"] == "custom-radar.toml"
    assert "tech-radar" not in config.plugins.configs

    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        assert runtime.is_loaded("radar"), runtime.errors()
    finally:
        runtime.unload_all()


def test_canonical_radar_table_wins_over_legacy_alias(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        base
        + "\n[plugins.tech-radar]\nenabled = true\n"
        + 'rules_file = "legacy.toml"\n'
        + "\n[plugins.radar]\nenabled = false\n"
        + 'rules_file = "canonical.toml"\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.plugins.overrides == {"radar": False}
    assert config.plugins.configs["radar"]["rules_file"] == "canonical.toml"


def test_legacy_enabled_and_disabled_lists_alias(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    base = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        base.replace(
            "[plugins]\n",
            '[plugins]\nenabled = ["radar"]\ndisabled = ["tech-radar"]\n',
        ),
        encoding="utf-8",
    )
    # Also check the parsing helper directly via PluginsConfig-like loading.
    config = load_config(config_path)
    assert "radar" in config.plugins.enabled
    assert "tech-radar" not in config.plugins.enabled
    assert "radar" in config.plugins.disabled
    assert "tech-radar" not in config.plugins.disabled


def test_legacy_state_key_tech_radar_is_read_as_radar(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "plugins": {"tech-radar": True},
                "configs": {"tech-radar": {"rules_file": "legacy.toml"}},
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.plugins.state_overrides == {"radar": True}
    assert config.plugins.configs["radar"]["rules_file"] == "legacy.toml"

    plugins_map, configs_map = _read_state_payload(state_path)
    assert plugins_map == {"radar": True}
    assert configs_map == {"radar": {"rules_file": "legacy.toml"}}

    runtime = PluginRuntime(config, plugins_dir=tmp_path / "plugins")
    runtime.load_all()
    try:
        assert runtime.is_loaded("radar"), runtime.errors()
    finally:
        runtime.unload_all()


def test_state_radar_key_wins_over_legacy_state_key(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "plugins": {"tech-radar": True, "radar": False},
                "configs": {
                    "tech-radar": {"rules_file": "legacy.toml"},
                    "radar": {"rules_file": "canonical.toml"},
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.plugins.state_overrides == {"radar": False}
    assert config.plugins.configs["radar"]["rules_file"] == "canonical.toml"


def test_plugin_enable_disable_radar_persists_canonical_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copy_all(tmp_path)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    enabled = runner.invoke(cli.app, ["plugin", "enable", "radar"])
    assert enabled.exit_code == 0, enabled.output
    state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state["plugins"]["radar"] is True
    assert "tech-radar" not in state["plugins"]

    # Enabling through the legacy alias still targets radar.
    disabled = runner.invoke(cli.app, ["plugin", "disable", "tech-radar"])
    assert disabled.exit_code == 0, disabled.output
    state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state["plugins"]["radar"] is False
    assert "tech-radar" not in state["plugins"]


def test_set_plugin_enabled_legacy_alias_writes_radar(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config = load_config(init_project(tmp_path))
    set_plugin_enabled(config, "tech-radar", True)
    state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state["plugins"] == {"radar": True}


async def test_results_page_and_artifacts_links_logic(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), scheduler_enabled=False, host="127.0.0.1")
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"plugins": {"radar": True}}), encoding="utf-8")
    config = replace(config, plugins=replace(config.plugins, state_overrides={"radar": True}))
    # Enable radar only (plugin manifest default is disabled).
    application = create_app(
        replace(
            config,
            plugins=PluginsConfig(enabled=("radar",)),
            project_root=tmp_path,
        )
    )
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            runtime = application.state.plugin_runtime
            assert runtime.is_loaded("radar") is True
            assert runtime.is_loaded("link-proxy") is False
            assert (await client.get("/results")).status_code == 200
            assert (await client.get("/links")).status_code == 404

            dashboard = await client.get("/")
            assert "最新结果" in dashboard.text
            assert 'href="/links"' not in dashboard.text
            # Artifacts /links button follows link-proxy, not radar.
            artifacts = await client.get("/artifacts")
            assert artifacts.status_code == 200
            assert 'href="/links"' not in artifacts.text

            # Hot enable link-proxy adds the link button while radar stays loaded.
            enabled = await client.post(
                "/settings/plugins/link-proxy/enable", follow_redirects=False
            )
            assert enabled.status_code == 303
            assert (await client.get("/links")).status_code == 200
            artifacts = await client.get("/artifacts")
            assert 'href="/links"' in artifacts.text
            assert (await client.get("/results")).status_code == 200
            dashboard = await client.get("/")
            assert "最新结果" in dashboard.text
            assert ">链接<" in dashboard.text or 'href="/links"' in dashboard.text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_radar_hot_disable_hides_results_and_nav(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), scheduler_enabled=False, host="127.0.0.1")
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"plugins": {"radar": True}}), encoding="utf-8")
    application = create_app(
        replace(config, plugins=PluginsConfig(enabled=("radar", "link-proxy")))
    )
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            assert (await client.get("/results")).status_code == 200
            disabled = await client.post("/settings/plugins/radar/disable", follow_redirects=False)
            assert disabled.status_code == 303
            assert (await client.get("/results")).status_code == 404
            nav = {
                entry["href"] for entry in application.state.plugin_runtime.ui_slot_entries("nav")
            }
            assert "/results" not in nav
            assert "/links" in nav
            assert (await client.get("/links")).status_code == 200

            enabled = await client.post("/settings/plugins/radar/enable", follow_redirects=False)
            assert enabled.status_code == 303
            assert (await client.get("/results")).status_code == 200
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_radar_rules_file_schema_display_and_save(tmp_path: Path) -> None:
    _copy_all(tmp_path)
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), scheduler_enabled=False, host="127.0.0.1")
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            page = await client.get("/settings/config?plugin=radar")
            assert page.status_code == 200
            assert 'data-config-plugin="radar"' in page.text
            assert 'data-config-field="rules_file"' in page.text
            assert 'value="radar.toml"' in page.text

            saved = await client.post(
                "/settings/config/radar",
                data={"rules_file": "custom/radar.toml"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
            assert state["configs"]["radar"]["rules_file"] == "custom/radar.toml"
    finally:
        cli._invalidate_plugin_cli_cache()


def test_radar_plugin_config_does_not_affect_results_service(tmp_path: Path) -> None:
    # The kernel read-only results service stays independent of the plugin id.
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), project_root=tmp_path)
    data = results.latest_result(config)
    assert "current_week" in data
