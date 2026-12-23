"""Settings center "配置" tab + manifest config schema + plugins-state configs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import DEFAULT_PLUGINS, copy_bundled_plugin
from task_center.api.app import create_app
from task_center.api.settings_config import validate_plugin_config
from task_center.config import (
    Config,
    HealthConfig,
    PluginsConfig,
    VisualsConfig,
    init_project,
    load_config,
    read_plugin_configs,
    read_plugin_state,
)
from task_center.jobs import reset_job_handlers
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import (
    PluginManifest,
    PluginManifestError,
    _read_state_payload,
    set_plugin_config,
    set_plugins_enabled,
)
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _fresh_config(
    root: Path,
    *,
    plugins: PluginsConfig | None = None,
    copy_plugins: bool = True,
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


def _write_configurable_plugin(
    root: Path,
    plugin_id: str,
    *,
    schema: str,
    body: str | None = None,
    enabled: bool = False,
) -> Path:
    directory = root / "plugins" / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id} name"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        'entrypoint = "plugin.py:Plugin"\n'
        f"enabled = {'true' if enabled else 'false'}\n"
        "requires = []\n"
        f"{schema}",
        encoding="utf-8",
    )
    if body is None:
        body = (
            "class Plugin:\n"
            "    def __init__(self):\n"
            "        self.config = {}\n"
            "    def register(self, ctx):\n"
            "        self.config = dict(ctx.config)\n"
            "        async def _info():\n"
            f"            return {{'plugin': '{plugin_id}', 'config': dict(ctx.config)}}\n"
            f"        ctx.register_api_route('/api/v1/plugins/{plugin_id}/config', _info)\n"
        )
    (directory / "plugin.py").write_text(body, encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def _clean_jobs():
    reset_job_handlers()
    yield
    reset_job_handlers()


# -- manifest schema unit tests -------------------------------------------


def test_manifest_config_schema_parses_types_defaults_and_roundtrip() -> None:
    manifest = PluginManifest.from_mapping(
        {
            "plugin": {
                "id": "config-demo",
                "name": "Config Demo",
                "version": "0.1.0",
                "config_schema": {
                    "name": {"label": "名称", "type": "string", "default": "x", "required": True},
                    "notes": {"type": "text", "help": "多行"},
                    "enabled_flag": {"type": "boolean", "default": False},
                    "retries": {"type": "integer", "default": 3},
                    "ratio": {"type": "number", "default": 0.5},
                    "data_dir": {
                        "label": "目录",
                        "type": "path",
                        "default": "var/x",
                        "restart_required": True,
                        "placeholder": "var/x",
                    },
                    "mode": {"type": "select", "options": ["a", "b"], "default": "a"},
                },
            }
        }
    )
    schema = manifest.config_schema
    assert schema["name"]["label"] == "名称"
    assert schema["name"]["required"] is True
    assert schema["notes"]["label"] == "notes"
    assert schema["notes"]["type"] == "text"
    assert schema["retries"]["default"] == 3
    assert schema["ratio"]["default"] == 0.5
    assert schema["data_dir"]["restart_required"] is True
    assert schema["data_dir"]["placeholder"] == "var/x"
    assert schema["mode"]["options"] == ["a", "b"]
    data = manifest.to_dict()
    assert data["config_schema"]["mode"]["options"] == ["a", "b"]
    assert data["config_schema"]["name"]["required"] is True

    # Flat top-level config_schema table is accepted too.
    flat = PluginManifest.from_mapping(
        {
            "id": "flat-demo",
            "name": "Flat",
            "version": "0.1.0",
            "config_schema": {"key": {"type": "string"}},
        }
    )
    assert flat.config_schema == {
        "key": {"type": "string", "label": "key", "required": False, "restart_required": False}
    }

    # Legacy manifests without config_schema stay compatible.
    legacy = PluginManifest.from_mapping({"id": "legacy", "name": "L", "version": "0.1.0"})
    assert legacy.config_schema == {}
    assert legacy.to_dict()["config_schema"] == {}


@pytest.mark.parametrize(
    "bad_schema",
    [
        {"key": "not-a-table"},
        {"key": {"type": "unknown"}},
        {"key": {"type": "select", "options": []}},
        {"key": {"type": "integer", "default": "x"}},
        {"key": {"type": "boolean", "default": "yes"}},
        {"key": {"type": "select", "options": ["a"], "default": "b"}},
        {"key": {"required": "yes"}},
        "not-a-table",
    ],
)
def test_manifest_config_schema_rejects_invalid(bad_schema: Any) -> None:
    with pytest.raises(PluginManifestError):
        PluginManifest.from_mapping(
            {
                "id": "bad-schema",
                "name": "Bad",
                "version": "0.1.0",
                "config_schema": bad_schema,
            }
        )


def test_bundled_plugins_declare_expected_schemas() -> None:
    garmin = PluginManifest.from_mapping(
        {
            "id": "garmin",
            "name": "Garmin",
            "version": "0.1.0",
            "config_schema": {
                "data_dir": {
                    "label": "健康数据目录",
                    "type": "path",
                    "default": "var/health",
                    "restart_required": True,
                }
            },
        }
    )
    assert garmin.config_schema["data_dir"]["restart_required"] is True


# -- state file + config loading unit tests -------------------------------


def test_state_file_configs_roundtrip_and_legacy_compat(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    state_path = config.data_dir / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    # Legacy shape: plugins only.
    state_path.write_text(json.dumps({"plugins": {"review": True}}), encoding="utf-8")
    plugins, configs = _read_state_payload(state_path)
    assert plugins == {"review": True}
    assert configs == {}
    assert read_plugin_configs(config.data_dir) == {}
    assert read_plugin_state(config.data_dir) == {"review": True}

    # Saving config keeps existing plugin booleans.
    set_plugin_config(config, "garmin", {"data_dir": "data/health"})
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    assert raw["plugins"] == {"review": True}
    assert raw["configs"] == {"garmin": {"data_dir": "data/health"}}
    assert read_plugin_configs(config.data_dir) == {"garmin": {"data_dir": "data/health"}}

    # Saving a second plugin keeps the first config.
    set_plugin_config(config, "visuals", {"output_dir": "out"})
    assert read_plugin_configs(config.data_dir) == {
        "garmin": {"data_dir": "data/health"},
        "visuals": {"output_dir": "out"},
    }

    # Toggling plugin state keeps configs intact.
    set_plugins_enabled(config, {"garmin": True})
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    assert raw["plugins"] == {"garmin": True, "review": True}
    assert raw["configs"]["garmin"] == {"data_dir": "data/health"}

    # Replacing one plugin's config keeps other plugins + plugins map.
    set_plugin_config(config, "garmin", {"data_dir": "new/dir"})
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    assert raw["configs"]["garmin"] == {"data_dir": "new/dir"}
    assert raw["configs"]["visuals"] == {"output_dir": "out"}
    assert raw["plugins"] == {"garmin": True, "review": True}


def test_load_config_merges_state_configs_over_toml(tmp_path: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    config_path = init_project(tmp_path)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\n[plugins.garmin]\n"
        + 'data_dir = "toml/health"\n'
        + 'extra_key = "keep-me"\n',
        encoding="utf-8",
    )
    state_path = tmp_path / "var" / "plugins-state.json"
    state_path.write_text(
        json.dumps(
            {
                "plugins": {"garmin": True},
                "configs": {"garmin": {"data_dir": "state/health"}},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(config_path)
    assert loaded.plugins.configs["garmin"]["data_dir"] == "state/health"
    assert loaded.plugins.configs["garmin"]["extra_key"] == "keep-me"
    assert loaded.plugins.state_overrides == {"garmin": True}


def test_runtime_direct_config_loads_state_configs(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    state_path = config.data_dir / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"plugins": {"garmin": True}, "configs": {"garmin": {"data_dir": "x"}}}),
        encoding="utf-8",
    )
    runtime = PluginRuntime(config)
    assert runtime.config.plugins.configs["garmin"]["data_dir"] == "x"
    assert config.plugins.configs["garmin"]["data_dir"] == "x"
    assert runtime.config.plugins.state_overrides == {"garmin": True}


# -- validation unit tests ------------------------------------------------


def test_validate_plugin_config_types_and_errors() -> None:
    schema = {
        "name": {"type": "string", "label": "名称", "required": True},
        "count": {"type": "integer", "label": "数量"},
        "ratio": {"type": "number", "label": "比例"},
        "flag": {"type": "boolean", "label": "开关"},
        "mode": {"type": "select", "label": "模式", "options": ["fast", "slow"]},
        "dir": {"type": "path", "label": "目录", "required": True},
        "notes": {"type": "text", "label": "备注"},
    }
    values, errors = validate_plugin_config(
        schema,
        {
            "name": "demo",
            "count": "4",
            "ratio": "1.25",
            "flag": "on",
            "mode": "fast",
            "dir": "var/demo",
            "notes": "line1\nline2",
            "ignored": "x",
        },
    )
    assert errors == []
    assert values == {
        "name": "demo",
        "count": 4,
        "ratio": 1.25,
        "flag": True,
        "mode": "fast",
        "dir": "var/demo",
        "notes": "line1\nline2",
    }

    # Missing checkbox is false; missing required string/path errors.
    missing_values, missing_errors = validate_plugin_config(schema, {"name": "", "dir": ""})
    assert any("名称" in message for message in missing_errors)
    assert any("目录" in message for message in missing_errors)
    assert missing_values.get("flag") is False

    _v, bad_errors = validate_plugin_config(
        {**schema, "name": {"type": "string", "label": "名称"}},
        {
            "name": "demo",
            "count": "abc",
            "ratio": "nan",
            "flag": "maybe",
            "mode": "warp",
            "dir": "bad\x00path",
        },
    )
    joined = "\n".join(bad_errors)
    assert "必须是整数" in joined
    assert "必须是有限数字" in joined
    assert "布尔值无效" in joined
    assert "无效选项" in joined
    assert "控制字符" in joined


# -- API tests ------------------------------------------------------------


async def test_settings_config_tab_render_and_access_control(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path, plugins=PluginsConfig(enabled=("review",)))
    copy_bundled_plugin(tmp_path, "example")
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        anon = _client(application)
        try:
            response = await anon.get("/settings/config", follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login?next=")
            post = await anon.post(
                "/settings/config/garmin",
                data={"data_dir": "var/health"},
                follow_redirects=False,
            )
            assert post.status_code in {303, 401}
        finally:
            await anon.aclose()

        database = application.state.tc.database
        await auth.create_user(database, name="member1", password="pw-member1")
        member = _client(application)
        await login(member, name="member1", password="pw-member1")
        try:
            assert (await member.get("/settings/config")).status_code == 403
            assert (
                await member.post(
                    "/settings/config/garmin",
                    data={"data_dir": "var/health"},
                    follow_redirects=False,
                )
            ).status_code == 403
        finally:
            await member.aclose()

        async with authed_client(application) as admin:
            # Config tab present on settings/plugins/accounts pages too.
            for path in ("/settings", "/settings/plugins", "/settings/accounts"):
                page = await admin.get(path)
                assert 'data-settings-tab="配置"' in page.text, path
                assert 'href="/settings/config"' in page.text, path
            page = await admin.get("/settings/config")
            assert page.status_code == 200
            html = page.text
            assert 'class="tab active" href="/settings/config"' in html
            assert 'data-settings-tab="配置"' in html
            # Existing tabs retained.
            for tab in ("设置", "插件", "账号", "周期"):
                assert f'data-settings-tab="{tab}"' in html
            # Garmin card + restart badge.
            assert 'data-config-plugin="garmin"' in html
            assert "健康数据目录" in html
            assert "data-restart-required" in html
            assert "需重启生效" in html
            assert 'name="data_dir"' in html
            assert 'value="var/health"' in html
            # Visuals card fields.
            assert 'data-config-plugin="visuals"' in html
            assert 'data-config-field="engine"' in html
            assert 'data-config-field="imagekit_path"' in html
            assert 'data-config-field="output_dir"' in html
            assert 'value="output/visuals"' in html
            assert 'data-config-type="select"' in html
            # Example card has string + boolean controls.
            assert 'data-config-plugin="example"' in html
            assert 'data-config-type="boolean"' in html
            assert 'type="checkbox"' in html


async def test_settings_config_save_and_hot_reload(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    schema = (
        "[plugin.config_schema.greeting]\n"
        'label = "问候语"\n'
        'type = "string"\n'
        'default = "hello"\n'
        "required = true\n\n"
        "[plugin.config_schema.verbose]\n"
        'label = "详细"\n'
        'type = "boolean"\n'
        "default = false\n\n"
        "[plugin.config_schema.retries]\n"
        'label = "重试"\n'
        'type = "integer"\n'
        "default = 2\n\n"
        "[plugin.config_schema.mode]\n"
        'label = "模式"\n'
        'type = "select"\n'
        'options = ["fast", "slow"]\n'
        'default = "fast"\n'
    )
    body = (
        "LOADS = []\n"
        "class Plugin:\n"
        "    def __init__(self):\n"
        "        self.config = {}\n"
        "    def register(self, ctx):\n"
        "        self.config = dict(ctx.config)\n"
        "        LOADS.append(dict(ctx.config))\n"
        "        async def _info():\n"
        "            return {'greeting': ctx.config.get('greeting')}\n"
        "        ctx.register_api_route('/api/v1/plugins/tweak/config', _info)\n"
    )
    _write_configurable_plugin(tmp_path, "tweak", schema=schema, body=body, enabled=False)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        # Disabled by default: saved config does not enable/load it.
        assert (await client.get("/api/v1/plugins/tweak/config")).status_code == 404
        disabled_save = await client.post(
            "/settings/config/tweak",
            data={"greeting": "hi", "retries": "5", "mode": "slow"},
            follow_redirects=False,
        )
        assert disabled_save.status_code == 303
        assert "notice=" in disabled_save.headers["location"]
        page = await client.get(disabled_save.headers["location"])
        assert "已保存插件 tweak 的配置" in page.text
        state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
        assert state.get("plugins", {}).get("tweak") is not True
        assert state["configs"]["tweak"] == {
            "greeting": "hi",
            "verbose": False,
            "retries": 5,
            "mode": "slow",
        }
        assert application.state.plugin_runtime.is_loaded("tweak") is False

        # Enable it (hot), verify ctx.config came from saved state config.
        enabled = await client.post("/settings/plugins/tweak/enable", follow_redirects=False)
        assert enabled.status_code == 303
        info = await client.get("/api/v1/plugins/tweak/config")
        assert info.status_code == 200
        assert info.json()["greeting"] == "hi"
        assert application.state.tc.config.plugins.configs["tweak"]["greeting"] == "hi"

        # Save new values while enabled -> hot reload applies new ctx.config.
        saved = await client.post(
            "/settings/config/tweak",
            data={"greeting": "bonjour", "verbose": "on", "retries": "7", "mode": "fast"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert "notice=" in saved.headers["location"]
        page = await client.get(saved.headers["location"])
        assert "已保存并热应用插件 tweak 的配置" in page.text
        assert "bonjour" in page.text
        info_after = await client.get("/api/v1/plugins/tweak/config")
        assert info_after.status_code == 200
        assert info_after.json()["greeting"] == "bonjour"
        assert application.state.plugin_runtime.is_loaded("tweak") is True
        assert application.state.plugin_runtime.get("tweak").enabled is True
        state_after = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
        assert state_after["plugins"]["tweak"] is True
        assert state_after["configs"]["tweak"]["greeting"] == "bonjour"
        assert state_after["configs"]["tweak"]["verbose"] is True
        assert state_after["configs"]["tweak"]["retries"] == 7

        # Reload via fresh app reads persisted config and plugin stays enabled.
        fresh_config = _fresh_config(tmp_path)
        fresh_app = create_app(fresh_config)
        async with fresh_app.router.lifespan_context(fresh_app):
            runtime = fresh_app.state.plugin_runtime
            assert runtime.is_loaded("tweak") is True
            assert runtime.config.plugins.configs["tweak"]["greeting"] == "bonjour"
            async with authed_client(fresh_app) as fresh_client:
                info_fresh = await fresh_client.get("/api/v1/plugins/tweak/config")
                assert info_fresh.status_code == 200
                assert info_fresh.json()["greeting"] == "bonjour"


async def test_settings_config_validation_errors_do_not_persist(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    schema = (
        "[plugin.config_schema.label]\n"
        'label = "标签"\n'
        'type = "string"\n'
        "required = true\n\n"
        "[plugin.config_schema.count]\n"
        'label = "计数"\n'
        'type = "integer"\n\n'
        "[plugin.config_schema.flag]\n"
        'label = "开关"\n'
        'type = "boolean"\n\n'
        "[plugin.config_schema.mode]\n"
        'label = "模式"\n'
        'type = "select"\n'
        'options = ["a", "b"]\n'
    )
    _write_configurable_plugin(tmp_path, "strict", schema=schema, enabled=False)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        state_path = tmp_path / "var" / "plugins-state.json"
        assert not state_path.exists()

        cases = [
            {"label": "", "count": "1", "mode": "a"},  # required empty
            {"count": "1", "mode": "a"},  # required missing
            {"label": "x", "count": "abc", "mode": "a"},  # integer invalid
            {"label": "x", "count": "1", "mode": "nope"},  # select invalid
            {"label": "x", "count": "1", "mode": "a", "flag": "maybe"},  # boolean invalid
        ]
        for data in cases:
            response = await client.post(
                "/settings/config/strict", data=data, follow_redirects=True
            )
            assert response.status_code == 200
            assert "alert error" in response.text
            assert "已保存" not in response.text
        assert not state_path.exists()

        # Unknown plugin id and plugin without schema -> 404, not 500.
        assert (await client.get("/settings/config?plugin=no-such")).status_code == 200
        unknown = await client.post(
            "/settings/config/no-such-plugin", data={"label": "x"}, follow_redirects=False
        )
        assert unknown.status_code == 404
        no_schema = await client.post("/settings/config/review", data={}, follow_redirects=False)
        assert no_schema.status_code == 404


async def test_settings_config_csrf_required(tmp_path: Path) -> None:
    config = _fresh_config(tmp_path)
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        client = _client(application)
        await login(client)
        try:
            client.headers.pop("X-CSRF-Token", None)
            response = await client.post(
                "/settings/config/garmin",
                data={"data_dir": "var/health"},
                follow_redirects=False,
            )
            assert response.status_code == 403
            assert not (tmp_path / "var" / "plugins-state.json").exists()
        finally:
            await client.aclose()


async def test_settings_config_empty_state_when_no_schema_plugins(tmp_path: Path) -> None:
    root = tmp_path / "bare"
    root.mkdir()
    _write_configurable_plugin(root, "plain", schema="", enabled=False)
    config = _fresh_config(root, copy_plugins=False)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/settings/config")
        assert page.status_code == 200
        assert "暂无可配置插件" in page.text
        assert "data-config-empty" in page.text


async def test_settings_config_error_plugin_shows_error_after_save(tmp_path: Path) -> None:
    root = tmp_path / "err"
    config = _fresh_config(root)
    schema = '[plugin.config_schema.who]\nlabel = "谁"\ntype = "string"\ndefault = "ok"\n'
    body = (
        "class Plugin:\n"
        "    def register(self, ctx):\n"
        "        if ctx.config.get('who') == 'boom':\n"
        "            raise RuntimeError('bad config')\n"
    )
    _write_configurable_plugin(root, "flaky", schema=schema, body=body, enabled=True)
    state_path = root / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"plugins": {"flaky": True}}), encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert application.state.plugin_runtime.is_loaded("flaky") is True
        page = await client.get("/settings/config")
        assert 'data-config-plugin="flaky"' in page.text
        response = await client.post(
            "/settings/config/flaky", data={"who": "boom"}, follow_redirects=True
        )
        assert response.status_code == 200
        assert "重新加载失败" in response.text
        record = application.state.plugin_runtime.get("flaky")
        assert record is not None and record.status == "error"
        state = json.loads(state_path.read_text())
        assert state["configs"]["flaky"] == {"who": "boom"}
        # Enabled boolean persisted (not flipped to false).
        assert state["plugins"]["flaky"] is True


async def test_settings_config_override_toml_for_new_app(tmp_path: Path) -> None:
    root = tmp_path / "toml"
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(root, plugin_id)
    config_path = init_project(root)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[plugins.garmin]\ndata_dir = "toml/health"\nextra_key = "keep"\n',
        encoding="utf-8",
    )
    loaded = load_config(config_path)
    application = create_app(loaded)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/settings/config")
        assert 'value="toml/health"' in page.text
        saved = await client.post(
            "/settings/config/garmin",
            data={"data_dir": "state/health"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        state = json.loads((root / "var" / "plugins-state.json").read_text())
        assert state["configs"]["garmin"] == {"data_dir": "state/health"}

        reloaded = load_config(config_path)
        assert reloaded.plugins.configs["garmin"]["data_dir"] == "state/health"
        assert reloaded.plugins.configs["garmin"]["extra_key"] == "keep"
        fresh_app = create_app(reloaded)
        async with fresh_app.router.lifespan_context(fresh_app):
            assert (
                fresh_app.state.plugin_runtime.config.plugins.configs["garmin"]["data_dir"]
                == "state/health"
            )
