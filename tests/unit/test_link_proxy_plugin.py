"""Issue #10: link-proxy extracted from tech-radar into its own plugin."""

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
from plugin_helpers import (
    DEFAULT_PLUGINS,
    REPO_PLUGINS_DIR,
    copy_bundled_plugin,
    enable_bundled_plugins,
)
from task_center.api.app import create_app
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import STATUS_DISABLED, PluginRegistry
from task_center.services import auth


def _disabled(config: Any, *plugin_ids: str) -> Any:
    return replace(config, plugins=replace(config.plugins, disabled=tuple(plugin_ids)))


def _enabled_only(config: Any, *plugin_ids: str) -> Any:
    return replace(config, plugins=replace(config.plugins, enabled=tuple(plugin_ids)))


def test_link_proxy_manifest_and_contributions() -> None:
    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    assert registry.errors() == {}
    record = records["link-proxy"]
    assert record.manifest is not None
    assert record.manifest.enabled is False
    assert record.manifest.name == "链接代理"
    assert record.manifest.requires == ()
    assert record.manifest.capabilities.get("ui") is True
    assert record.manifest.contributions["api_routes"] == [
        "/links",
        "/l/{link_id}",
        "/api/v1/links",
    ]
    assert record.manifest.contributions["ui_slots"] == ["nav"]
    assert record.status == STATUS_DISABLED

    # tech-radar slims down: only /results + CLI + nav.
    tech = records["tech-radar"].manifest
    assert tech is not None
    assert tech.contributions["api_routes"] == ["/results"]
    assert tech.contributions["ui_slots"] == ["nav"]
    assert tech.contributions["cli_commands"] == ["tech-radar"]

    # link-proxy does not require tech-radar and vice versa.
    assert "tech-radar" not in record.manifest.requires
    assert "link-proxy" not in tech.requires


def test_link_proxy_is_ninth_bundled_default_plugin() -> None:
    assert len(DEFAULT_PLUGINS) == 9
    assert "link-proxy" in DEFAULT_PLUGINS


def test_link_proxy_loads_and_contributes_nav(tmp_path: Path) -> None:
    copy_bundled_plugin(tmp_path, "link-proxy")
    config_path = init_project(tmp_path)
    config = replace(
        load_config(config_path),
        project_root=tmp_path,
        plugins=replace(load_config(config_path).plugins, enabled=("link-proxy",)),
    )
    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        assert runtime.is_loaded("link-proxy"), runtime.errors()
        nav = runtime.ui_slot_entries("nav")
        assert {entry["href"]: entry["plugin_id"] for entry in nav} == {"/links": "link-proxy"}
        assert nav[0]["title"] == "链接"
        assert "link-proxy" not in runtime.cli_commands()
    finally:
        runtime.unload_all()


async def test_link_proxy_routes_work_independently_of_tech_radar(
    config: Any, tmp_path: Path
) -> None:
    # Only link-proxy enabled; tech-radar disabled.
    only_link = _enabled_only(config, "link-proxy")
    application = create_app(only_link)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            assert application.state.plugin_runtime.is_loaded("link-proxy") is True
            assert application.state.plugin_runtime.is_loaded("tech-radar") is False
            assert (await client.get("/results")).status_code == 404

            created = await client.post(
                "/api/v1/links",
                json={
                    "url": "https://example.com/independent",
                    "title": "Independent",
                    "source": "manual",
                },
            )
            assert created.status_code == 201, created.text
            link = created.json()
            assert link["proxy_path"].startswith("/l/l_")

            redirected = await client.get(link["proxy_path"], follow_redirects=False)
            assert redirected.status_code == 302
            assert redirected.headers["location"] == "https://example.com/independent"

            listed = await client.get("/api/v1/links")
            assert listed.status_code == 200
            assert listed.json()["items"][0]["click_count"] == 1

            page = await client.get("/links")
            assert page.status_code == 200
            assert "Independent" in page.text
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_disabling_link_proxy_keeps_tech_radar_results(config: Any) -> None:
    disabled_link = _disabled(config, "link-proxy")
    application = create_app(disabled_link)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            assert application.state.plugin_runtime.is_loaded("link-proxy") is False
            assert application.state.plugin_runtime.is_loaded("tech-radar") is True
            for path in ("/links", "/l/l_missing"):
                response = await client.get(path, follow_redirects=False)
                assert response.status_code == 404, (path, response.status_code)
            assert (await client.get("/api/v1/links")).status_code == 404
            assert (await client.get("/results")).status_code == 200
            nav = {
                entry["href"] for entry in application.state.plugin_runtime.ui_slot_entries("nav")
            }
            assert "/links" not in nav
            assert "/results" in nav
    finally:
        cli._invalidate_plugin_cli_cache()


async def test_anonymous_link_redirect_and_click_tracking(config: Any) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as creds:
            await login(creds)
            created = await creds.post(
                "/api/v1/links",
                json={"url": "https://example.com/report-link", "title": "R", "source": "s"},
            )
            assert created.status_code == 201, created.text
            proxy_path = created.json()["proxy_path"]
        # Anonymous client can still follow the public redirect (system=True).
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as anon:
            first = await anon.get(proxy_path, follow_redirects=False)
            assert first.status_code == 302
            assert first.headers["location"] == "https://example.com/report-link"
            second = await anon.get(proxy_path, follow_redirects=False)
            assert second.status_code == 302
            # Missing link returns 404 (not a login redirect) anonymously too.
            missing = await anon.get("/l/l_missing", follow_redirects=False)
            assert missing.status_code == 404
            # Listing/managing still requires auth.
            assert (await anon.get("/links", follow_redirects=False)).status_code == 303
            assert (await anon.get("/api/v1/links")).status_code == 401
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as creds2:
            await login(creds2)
            listed = await creds2.get("/api/v1/links")
            assert listed.json()["items"][0]["click_count"] == 2


async def test_link_listing_owner_isolation(config: Any) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        database = application.state.tc.database
        await auth.create_user(database, name="member-links", password="pw-member-links")
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as admin_client:
            await login(admin_client)
            admin_created = await admin_client.post(
                "/api/v1/links",
                json={"url": "https://example.com/admin", "title": "AdminLink", "source": "s"},
            )
            assert admin_created.status_code == 201, admin_created.text
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as member:
            await login(member, name="member-links", password="pw-member-links")
            member_created = await member.post(
                "/api/v1/links",
                json={"url": "https://example.com/member", "title": "MemberLink", "source": "s"},
            )
            assert member_created.status_code == 201, member_created.text
            listed = await member.get("/api/v1/links")
            items = listed.json()["items"]
            assert [item["url"] for item in items] == ["https://example.com/member"]
            page = await member.get("/links")
            assert "MemberLink" in page.text
            assert "AdminLink" not in page.text


async def test_link_proxy_hot_enable_disable(tmp_path: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    enable_bundled_plugins(tmp_path, "tech-radar")
    config_path = init_project(tmp_path)
    config = replace(load_config(config_path), scheduler_enabled=False, host="127.0.0.1")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        assert application.state.plugin_runtime.is_loaded("tech-radar") is True
        assert (await client.get("/links")).status_code == 404
        assert (await client.get("/api/v1/links")).status_code == 404
        enabled = await client.post("/settings/plugins/link-proxy/enable", follow_redirects=False)
        assert enabled.status_code == 303
        assert (await client.get("/links")).status_code == 200
        assert (await client.get("/api/v1/links")).status_code == 200
        nav = {entry["href"] for entry in application.state.plugin_runtime.ui_slot_entries("nav")}
        assert "/links" in nav
        state_file = tmp_path / "var" / "plugins-state.json"
        assert json.loads(state_file.read_text())["plugins"]["link-proxy"] is True

        disabled = await client.post("/settings/plugins/link-proxy/disable", follow_redirects=False)
        assert disabled.status_code == 303
        assert (await client.get("/links")).status_code == 404
        assert (await client.get("/api/v1/links")).status_code == 404
        # tech-radar remains loaded and serves /results.
        assert (await client.get("/results")).status_code == 200
        assert json.loads(state_file.read_text())["plugins"]["link-proxy"] is False
    cli._invalidate_plugin_cli_cache()


def test_enable_bundled_plugins_includes_link_proxy(tmp_path: Path) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    enable_bundled_plugins(tmp_path)
    state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state["plugins"]["link-proxy"] is True
    assert "tech-radar" in state["plugins"]


def test_cli_plugin_list_includes_link_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for plugin_id in DEFAULT_PLUGINS:
        copy_bundled_plugin(tmp_path, plugin_id)
    enable_bundled_plugins(tmp_path)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    cli._invalidate_plugin_cli_cache()
    runner = CliRunner()
    listing = runner.invoke(cli.app, ["plugin", "list", "--json"])
    assert listing.exit_code == 0, listing.output
    payload = json.loads(listing.output)
    by_id = {row["id"]: row for row in payload["plugins"]}
    assert by_id["link-proxy"]["status"] == "enabled"
    assert by_id["tech-radar"]["status"] == "enabled"
