"""Tests for the minimal kernel plugin manifest/registry skeleton."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import ConfigError, PluginsConfig, init_project, load_config
from task_center.plugins import (
    ENTRY_POINT_GROUP,
    STATUS_DISABLED,
    STATUS_ENABLED,
    STATUS_ERROR,
    PluginManifest,
    PluginManifestError,
    PluginRegistry,
    load_plugins,
    parse_requirement,
)


def _write_plugin(root: Path, plugin_id: str, body: str) -> Path:
    path = root / plugin_id / "plugin.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _manifest_toml(
    plugin_id: str,
    *,
    version: str = "0.1.0",
    api_version: str = "1",
    requires: list[str] | None = None,
    enabled: bool = True,
    extra: str = "",
) -> str:
    requires_text = ", ".join(f'"{item}"' for item in (requires or []))
    return (
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id} name"\n'
        f'version = "{version}"\n'
        f'api_version = "{api_version}"\n'
        f"requires = [{requires_text}]\n"
        f"enabled = {'true' if enabled else 'false'}\n"
        f"{extra}"
    )


class _FakeEntryPoint:
    def __init__(self, name: str, value: Any, *, error: Exception | None = None) -> None:
        self.name = name
        self._value = value
        self._error = error

    def load(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._value


def test_manifest_valid_flat_and_adr_shape() -> None:
    manifest = PluginManifest.from_mapping(
        {
            "id": "tech-radar",
            "name": "技术雷达",
            "version": "0.1.0",
            "api_version": "1",
            "description": "demo",
            "entrypoint": "tech_radar.plugin:Plugin",
            "requires": ["capture>=1.0"],
            "capabilities": {"storage": True, "ui": True, "ai": {"enabled": False}},
            "contributions": {"job_handlers": ["radar.fetch"]},
            "enabled": True,
        }
    )
    assert manifest.id == "tech-radar"
    assert manifest.capabilities["storage"] is True
    assert manifest.requires == ("capture>=1.0",)

    adr = PluginManifest.from_mapping(
        {
            "plugin": {
                "id": "review",
                "name": "周期复盘",
                "version": "0.1.0",
                "api_version": "1",
                "entrypoint": "task_center_review.plugin:Plugin",
                "requires": ["capture>=1.0", "ai"],
            },
            "plugin.capabilities": {"storage": True, "ui": True, "ai": True},
        }
    )
    assert adr.id == "review"


def test_manifest_rejects_bad_fields() -> None:
    base: dict[str, Any] = {
        "id": "good-id",
        "name": "Good",
        "version": "0.1.0",
        "api_version": "1",
    }
    for field_name, value in (
        ("id", "Bad_ID"),
        ("id", "has space"),
        ("id", ""),
        ("version", "1.0"),
        ("version", "v1.0.0"),
        ("api_version", "2"),
        ("api_version", "abc"),
        ("requires", "capture>=1.0"),
        ("requires", ["capture>>1.0"]),
        ("capabilities", "storage"),
        ("capabilities", {"storage": 1}),
        ("contributions", "nope"),
        ("entrypoint", "bad entrypoint!"),
        ("enabled", "yes"),
    ):
        broken = dict(base)
        broken[field_name] = value
        with pytest.raises(PluginManifestError):
            PluginManifest.from_mapping(broken)


def test_requirement_parsing_and_comparison() -> None:
    req = parse_requirement("capture>=1.2")
    assert req.plugin_id == "capture"
    assert req.satisfied_by("1.2.0")
    assert req.satisfied_by("1.10.0")
    assert not req.satisfied_by("1.1.9")
    assert parse_requirement("ai").satisfied_by("0.0.1")


def test_discover_local_directory_and_dependency_order(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "base", _manifest_toml("base", version="1.2.0"))
    _write_plugin(
        plugins_dir,
        "consumer",
        _manifest_toml("consumer", requires=["base>=1.0"]),
    )
    (plugins_dir / "afile.toml").write_text(
        _manifest_toml("single-file") + "[plugin.contributions]\nui_slots = ['nav.x']\n",
        encoding="utf-8",
    )

    registry = PluginRegistry(plugins_dir=plugins_dir)
    records = registry.discover(entry_points=[])
    ids = [record.id for record in records]
    assert ids.index("base") < ids.index("consumer")
    assert "single-file" in ids
    assert all(record.status == STATUS_ENABLED for record in records)
    assert registry.errors() == {}
    assert registry.get("base") is not None
    assert registry.get("missing") is None
    assert registry.get("single-file").to_dict()["contributions"] == {"ui_slots": ["nav.x"]}


def test_discover_entry_points_and_failure_isolation(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "local-one", _manifest_toml("local-one"))

    entry_points = [
        _FakeEntryPoint(
            "via-callable",
            lambda: {
                "id": "ep-plugin",
                "name": "EP",
                "version": "0.2.0",
                "api_version": "1",
                "requires": ["local-one"],
            },
        ),
        _FakeEntryPoint("broken-import", None, error=ImportError("boom")),
        _FakeEntryPoint("bad-shape", 123),
    ]
    registry = PluginRegistry(plugins_dir=plugins_dir)
    records = registry.discover(entry_points=entry_points)
    statuses = {record.id: record.status for record in records}
    assert statuses["local-one"] == STATUS_ENABLED
    assert statuses["ep-plugin"] == STATUS_ENABLED
    assert STATUS_ERROR in statuses.values()
    errors = registry.errors()
    assert any("boom" in message for message in errors.values())
    assert any("PluginManifest" in message for message in errors.values())
    # The plugin from the entry point did not block the local one and vice versa.
    enabled_ids = [r.id for r in records if r.status == STATUS_ENABLED]
    assert "local-one" in enabled_ids
    assert "ep-plugin" in enabled_ids


def test_invalid_manifest_isolated(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "good", _manifest_toml("good"))
    _write_plugin(plugins_dir, "bad", "[plugin]\nid = 'Bad_ID'\nversion = 'x'\n")
    broken_toml = plugins_dir / "broken" / "plugin.toml"
    broken_toml.parent.mkdir(parents=True)
    broken_toml.write_text("not = [valid", encoding="utf-8")

    registry = PluginRegistry(plugins_dir=plugins_dir)
    records = registry.discover(entry_points=[])
    by_id = {record.id: record for record in records}
    assert any(record.id == "good" and record.status == STATUS_ENABLED for record in records)
    assert len(registry.errors()) == 2
    assert any("bad" in key for key in registry.errors())
    assert any(key.startswith("local:") and "broken" in key for key in registry.errors())
    assert by_id["good"].manifest is not None


def test_missing_dependency_and_version_mismatch(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "consumer", _manifest_toml("consumer", requires=["missing>=1.0"]))
    _write_plugin(plugins_dir, "base", _manifest_toml("base", version="1.0.0"))
    _write_plugin(
        plugins_dir,
        "needs-newer",
        _manifest_toml("needs-newer", requires=["base>=2.0"]),
    )
    _write_plugin(
        plugins_dir,
        "chain",
        _manifest_toml("chain", requires=["needs-newer"]),
    )

    registry = PluginRegistry(plugins_dir=plugins_dir)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert records["base"].status == STATUS_ENABLED
    for plugin_id in ("consumer", "needs-newer", "chain"):
        assert records[plugin_id].status == STATUS_ERROR
        assert records[plugin_id].error is not None
    assert "缺少依赖" in (records["consumer"].error or "")
    assert "版本不满足" in (records["needs-newer"].error or "")
    assert "加载失败" in (records["chain"].error or "")
    assert len(registry.errors()) == 3


def test_dependency_cycle_detected(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "a", _manifest_toml("a", requires=["b"]))
    _write_plugin(plugins_dir, "b", _manifest_toml("b", requires=["a"]))
    _write_plugin(plugins_dir, "solo", _manifest_toml("solo"))

    registry = PluginRegistry(plugins_dir=plugins_dir)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert records["solo"].status == STATUS_ENABLED
    assert records["a"].status == STATUS_ERROR
    assert records["b"].status == STATUS_ERROR
    assert "循环" in (records["a"].error or "")


def test_enable_disable_via_config_and_manifest(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "enabled-one", _manifest_toml("enabled-one"))
    _write_plugin(plugins_dir, "disabled-one", _manifest_toml("disabled-one", enabled=False))
    _write_plugin(plugins_dir, "config-off", _manifest_toml("config-off"))
    _write_plugin(
        plugins_dir,
        "dependent",
        _manifest_toml("dependent", requires=["config-off"]),
    )

    config = PluginsConfig(overrides={"config-off": False})
    registry = PluginRegistry(plugins_dir=plugins_dir, config=config)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert records["enabled-one"].status == STATUS_ENABLED
    assert records["disabled-one"].status == STATUS_DISABLED
    assert records["config-off"].status == STATUS_DISABLED
    # An enabled plugin depending on a disabled one is reported as an error.
    assert records["dependent"].status == STATUS_ERROR
    assert "禁用" in (records["dependent"].error or "")

    # Explicit enabled list only enables listed plugins.
    only = PluginRegistry(plugins_dir=plugins_dir, config=PluginsConfig(enabled=("config-off",)))
    only_records = {record.id: record for record in only.discover(entry_points=[])}
    assert only_records["config-off"].status == STATUS_ENABLED
    assert only_records["enabled-one"].status == STATUS_DISABLED
    assert only_records["dependent"].status == STATUS_DISABLED

    # disabled list wins over manifest default.
    disabled = PluginRegistry(
        plugins_dir=plugins_dir, config=PluginsConfig(disabled=("enabled-one",))
    )
    disabled_records = {record.id: record for record in disabled.discover(entry_points=[])}
    assert disabled_records["enabled-one"].status == STATUS_DISABLED


def test_registry_register_and_set_enabled(tmp_path: Path) -> None:
    registry = PluginRegistry(plugins_dir=tmp_path / "missing")
    assert registry.discover(entry_points=[]) == []
    assert registry.errors() == {}

    manifest = PluginManifest.from_mapping({"id": "manual", "name": "Manual", "version": "0.1.0"})
    record = registry.register(manifest)
    assert record.status == STATUS_ENABLED
    assert registry.get("manual") is record
    disabled = registry.set_enabled("manual", False)
    assert disabled.status == STATUS_DISABLED
    with pytest.raises(KeyError):
        registry.set_enabled("nope", True)


def test_plugins_config_optional_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old.toml"
    old.write_text('[core]\ndata_dir = "data"\n', encoding="utf-8")
    config = load_config(old)
    assert config.plugins.enabled == ()
    assert config.plugins.disabled == ()
    assert config.plugins.overrides == {}
    assert config.plugins.configs == {}

    configured = tmp_path / "configured.toml"
    configured.write_text(
        '[plugins]\nenabled = ["a"]\ndisabled = ["b"]\n\n[plugins.c]\nenabled = false\n',
        encoding="utf-8",
    )
    loaded = load_config(configured)
    assert loaded.plugins.enabled == ("a",)
    assert loaded.plugins.disabled == ("b",)
    assert loaded.plugins.overrides == {"c": False}
    assert loaded.plugins.configs["c"] == {"enabled": False}

    monkeypatch.setenv("TASK_CENTER_PLUGINS_ENABLED", "x, y")
    monkeypatch.setenv("TASK_CENTER_PLUGINS_DISABLED", "b, z")
    env_loaded = load_config(configured)
    assert env_loaded.plugins.enabled == ("x", "y")
    assert env_loaded.plugins.disabled == ("b", "z")

    bad = tmp_path / "bad.toml"
    bad.write_text('[plugins]\nenabled = "a"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)
    bad_enabled = tmp_path / "bad-enabled.toml"
    bad_enabled.write_text('[plugins.c]\nenabled = "no"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_enabled)


def test_init_config_includes_commented_plugins_section(tmp_path: Path) -> None:
    path = init_project(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert "[plugins]" in text
    config = load_config(path)
    assert config.plugins.disabled == ()


def test_load_plugins_from_config(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "plugins", "local-demo", _manifest_toml("local-demo"))
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    registry = load_plugins(config)
    assert [record.id for record in registry.list()] == ["local-demo"]
    assert registry.errors() == {}


def test_bundled_health_review_manifest_discovered() -> None:
    """The repository's bundled plugins pass manifest validation.

    All bundled manifests default to ``enabled = false`` (opt-in policy).
    """

    from plugin_helpers import REPO_PLUGINS_DIR

    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    assert records["health-review"].status == STATUS_DISABLED
    assert records["health-review"].manifest is not None
    assert records["health-review"].manifest.version == "0.1.0"
    # Example/template are opt-in and disabled by default.
    assert records["example"].status == STATUS_DISABLED
    assert records["template"].status == STATUS_DISABLED

    enabled_registry = PluginRegistry(
        plugins_dir=REPO_PLUGINS_DIR,
        config=PluginsConfig(enabled=("health-review",)),
    )
    enabled_records = {record.id: record for record in enabled_registry.discover(entry_points=[])}
    assert enabled_records["health-review"].status == STATUS_ENABLED


def test_empty_plugins_dir_does_not_crash(tmp_path: Path) -> None:
    (tmp_path / "plugins").mkdir()
    registry = PluginRegistry(plugins_dir=tmp_path / "plugins")
    assert registry.discover(entry_points=[]) == []
    assert registry.errors() == {}
    registry_none = PluginRegistry(plugins_dir=tmp_path / "absent")
    assert registry_none.discover(entry_points=[]) == []


def _prepare_cli_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _write_plugin(tmp_path / "plugins", "demo", _manifest_toml("demo", version="0.3.0"))
    _write_plugin(
        tmp_path / "plugins",
        "off",
        _manifest_toml("off", requires=["missing"], enabled=True),
    )
    config_path = init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    return config_path


def test_cli_plugin_list_and_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_cli_project(tmp_path, monkeypatch)
    runner = CliRunner()

    listing = runner.invoke(cli.app, ["plugin", "list"])
    assert listing.exit_code == 0, listing.output
    assert "demo" in listing.output
    assert "0.3.0" in listing.output
    assert "enabled" in listing.output
    assert "error" in listing.output
    assert "off" in listing.output

    as_json = runner.invoke(cli.app, ["plugin", "list", "--json"])
    assert as_json.exit_code == 0, as_json.output
    assert '"plugins"' in as_json.output
    assert '"demo"' in as_json.output

    info = runner.invoke(cli.app, ["plugin", "info", "demo"])
    assert info.exit_code == 0, info.output
    assert "id: demo" in info.output
    assert "status: enabled" in info.output

    missing = runner.invoke(cli.app, ["plugin", "info", "nope"])
    assert missing.exit_code == 1
    assert "未找到插件" in missing.output

    disabled = runner.invoke(cli.app, ["plugin", "disable", "demo"])
    assert disabled.exit_code == 0, disabled.output
    assert "disabled" in disabled.output
    enabled = runner.invoke(cli.app, ["plugin", "enable", "demo"])
    assert enabled.exit_code == 0, enabled.output
    assert "enabled" in enabled.output
    bad_toggle = runner.invoke(cli.app, ["plugin", "disable", "off"])
    assert bad_toggle.exit_code == 1


def test_cli_plugin_list_empty_and_doctor_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    listing = runner.invoke(cli.app, ["plugin", "list"])
    assert listing.exit_code == 0, listing.output
    assert "未发现插件" in listing.output

    doctor = runner.invoke(cli.app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "插件" in doctor.output
    assert "未发现插件" in doctor.output


def test_cli_doctor_reports_plugin_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_cli_project(tmp_path, monkeypatch)
    runner = CliRunner()
    doctor = runner.invoke(cli.app, ["doctor"])
    # Plugin failures are warnings; the service/CLI remains usable.
    assert "插件" in doctor.output
    assert "missing" in doctor.output.lower() or "缺少依赖" in doctor.output


def test_entry_point_group_constant() -> None:
    assert ENTRY_POINT_GROUP == "task_center.plugins"


def test_discover_accepts_real_entrypoint_returning_manifest(tmp_path: Path) -> None:
    manifest = PluginManifest.from_mapping(
        {"id": "ep-direct", "name": "EP Direct", "version": "1.0.0"}
    )

    class _EP:
        name = "ep-direct"

        def load(self) -> Mapping[str, Any] | PluginManifest:
            return manifest

    registry = PluginRegistry(plugins_dir=tmp_path / "none")
    records = registry.discover(entry_points=[_EP()])  # type: ignore[list-item]
    assert [record.id for record in records] == ["ep-direct"]
    assert records[0].source == "entry_point"
