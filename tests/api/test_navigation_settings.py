"""Settings center 「导航」 tab + sidebar preferences tests (issue #15)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import DEFAULT_PLUGINS
from task_center.api.app import create_app
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


def _sidebar(html: str) -> str:
    return html.split('id="app-sidebar"')[1].split("</aside>")[0]


def _state_path(config) -> Path:
    return config.data_dir / "plugins-state.json"


async def test_settings_nav_admin_lists_core_and_plugin_entries(
    client: httpx.AsyncClient,
) -> None:
    page = await client.get("/settings/nav")
    assert page.status_code == 200
    html = page.text
    assert 'data-settings-tab="导航"' in html
    assert 'class="tab active" href="/settings/nav"' in html
    # Existing settings tabs remain.
    for tab in ("设置", "插件", "账号", "配置", "模型", "周期"):
        assert f'data-settings-tab="{tab}"' in html, tab
    for href in ("/", "/agents", "/artifacts"):
        assert f'data-nav-key="{href}"' in html
        assert f'name="visible:{href}"' in html
    # Plugin nav entries from enabled plugins (review 周期, assistant 助手, ...).
    for href in ("/periods", "/automation", "/assistant"):
        assert f'data-nav-key="{href}"' in html, href
    for href in ("/scripts", "/tasks", "/runs"):
        assert f'data-nav-key="{href}"' not in html, href
    # issue #28: capture no longer has a standalone sidebar nav entry.
    assert 'data-nav-key="/capture"' not in html
    assert 'data-nav-key="/settings"' in html
    assert "固定显示" in html
    # Plugin group names come from plugin manifests.
    assert "周期复盘" in html or "review" in html


async def test_settings_nav_access_control(config) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        anon = _client(application)
        try:
            response = await anon.get("/settings/nav", follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login?next=")
            post = await anon.post("/settings/nav", follow_redirects=False)
            assert post.status_code in {303, 401}
        finally:
            await anon.aclose()
        database = application.state.tc.database
        await auth.create_user(database, name="member-nav", password="pw-member-nav")
        member = _client(application)
        await login(member, name="member-nav", password="pw-member-nav")
        try:
            assert (await member.get("/settings/nav")).status_code == 403
            hidden = await member.post(
                "/settings/nav",
                data={"visible:/agents": "0"},
                follow_redirects=False,
            )
            assert hidden.status_code == 403
            assert (
                await member.post("/settings/nav/reset", follow_redirects=False)
            ).status_code == 403
        finally:
            await member.aclose()


def _all_visible_form(extra: dict[str, str] | None = None) -> dict[str, str]:
    hrefs = [
        "/",
        "/agents",
        "/artifacts",
        "/periods",
        "/automation",
        "/assistant",
        "/results",
        "/links",
        "/visuals",
    ]
    data: dict[str, str] = {}
    for index, href in enumerate(hrefs, start=1):
        data[f"visible:{href}"] = "1"
        data[f"order:{href}"] = str(index)
    if extra:
        data.update(extra)
    return data


async def test_hide_and_restore_core_and_plugin_nav(client: httpx.AsyncClient, app) -> None:
    # Hide the core 智能体 entry and the review plugin 周期 entry.
    form = _all_visible_form()
    form["visible:/agents"] = "0"
    form["visible:/periods"] = "0"
    response = await client.post("/settings/nav", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings/nav")
    page = await client.get(response.headers["location"])
    assert "已保存导航偏好" in page.text
    assert 'data-nav-key="/agents" data-nav-kind="core" data-nav-hidden="true"' in page.text
    assert 'data-nav-key="/periods" data-nav-kind="plugin" data-nav-hidden="true"' in page.text

    home = await client.get("/")
    assert home.status_code == 200
    sidebar = _sidebar(home.text)
    assert 'href="/agents"' not in sidebar
    assert 'href="/periods"' not in sidebar
    assert 'href="/"' in sidebar
    assert 'href="/artifacts"' in sidebar
    assert 'href="/settings"' in sidebar

    # Hidden != disabled: pages and plugin still work.
    assert (await client.get("/agents")).status_code == 200
    periods = await client.get("/periods")
    assert periods.status_code == 200
    assert 'href="/periods"' not in _sidebar(periods.text)
    runtime = app.state.plugin_runtime
    assert runtime.is_loaded("review") is True

    # The nav management page itself is unaffected and can restore.
    manage = await client.get("/settings/nav")
    assert manage.status_code == 200
    assert 'data-nav-key="/periods"' in manage.text
    assert 'data-nav-key="/agents"' in manage.text
    restore = await client.post(
        "/settings/nav",
        data=_all_visible_form(),
        follow_redirects=False,
    )
    assert restore.status_code == 303
    home_after = await client.get("/")
    sidebar_after = _sidebar(home_after.text)
    assert 'href="/agents"' in sidebar_after
    assert 'href="/periods"' in sidebar_after


async def test_hide_core_entry_affects_other_pages(client: httpx.AsyncClient) -> None:
    form = _all_visible_form()
    form["visible:/"] = "0"
    form["visible:/artifacts"] = "0"
    response = await client.post("/settings/nav", data=form, follow_redirects=False)
    assert response.status_code == 303
    for path in ("/agents", "/artifacts", "/settings"):
        page = await client.get(path)
        assert page.status_code == 200, path
        sidebar = _sidebar(page.text)
        assert 'data-short="概览"' not in sidebar
        assert 'href="/artifacts"' not in sidebar
    # Hidden pages still render/return 200.
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/artifacts")).status_code == 200


async def test_nav_preferences_preserve_plugins_configs_and_persist_across_apps(
    config,
) -> None:
    state_path = _state_path(config)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "plugins": {"review": True, "automation": False},
                "configs": {"garmin": {"data_dir": "var/health"}},
            }
        ),
        encoding="utf-8",
    )
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        form = _all_visible_form()
        form["visible:/links"] = "0"
        response = await client.post("/settings/nav", data=form, follow_redirects=False)
        assert response.status_code == 303
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        assert stored["plugins"]["review"] is True
        assert stored["plugins"]["automation"] is False
        assert stored["configs"]["garmin"] == {"data_dir": "var/health"}
        assert "/links" in stored["nav"]["hidden"]
        assert stored["nav"]["order"]

        # Plugin enable/disable after saving nav must keep nav preferences.
        assert (
            await client.post("/settings/plugins/capture/enable", follow_redirects=False)
        ).status_code == 303
        stored_after = json.loads(state_path.read_text(encoding="utf-8"))
        assert "/links" in stored_after["nav"]["hidden"]
        assert stored_after["configs"]["garmin"] == {"data_dir": "var/health"}
        assert stored_after["plugins"]["capture"] is True

    # A brand new app on the same data dir keeps the preferences.
    application2 = create_app(config)
    async with (
        application2.router.lifespan_context(application2),
        authed_client(application2) as client,
    ):
        home = await client.get("/")
        assert home.status_code == 200
        assert 'href="/links"' not in _sidebar(home.text)
        nav_page = await client.get("/settings/nav")
        assert (
            'data-nav-key="/links" data-nav-kind="plugin" data-nav-hidden="true"' in nav_page.text
        )


async def test_nav_order_is_applied_and_old_state_format_tolerated(
    client: httpx.AsyncClient, config
) -> None:
    # Legacy plugins-state.json without "nav" -> all entries shown by default.
    state_path = _state_path(config)
    state_path.write_text(json.dumps({"plugins": {"review": True}}), encoding="utf-8")
    home = await client.get("/")
    assert 'href="/periods"' in _sidebar(home.text)

    form = _all_visible_form()
    form["order:/agents"] = "1"
    form["order:/artifacts"] = "2"
    form["order:/"] = "3"
    response = await client.post("/settings/nav", data=form, follow_redirects=False)
    assert response.status_code == 303
    sidebar = _sidebar((await client.get("/")).text)
    nav = sidebar.split('<nav class="nav">')[1]
    assert nav.index('href="/agents"') < nav.index('href="/artifacts"')
    assert nav.index('href="/artifacts"') < nav.index('data-short="概览"')

    # Invalid order -> error notice, nothing crashes.
    bad = _all_visible_form({"order:/agents": "abc"})
    bad_response = await client.post("/settings/nav", data=bad, follow_redirects=False)
    assert bad_response.status_code == 303
    assert "error=" in bad_response.headers["location"]


async def test_nav_state_with_plugin_disable_and_enable(client: httpx.AsyncClient) -> None:
    form = _all_visible_form()
    form["visible:/periods"] = "0"
    assert (
        await client.post("/settings/nav", data=form, follow_redirects=False)
    ).status_code == 303
    # Disabling review removes its nav entry cleanly.
    assert (
        await client.post("/settings/plugins/review/disable", follow_redirects=False)
    ).status_code == 303
    home = await client.get("/")
    assert home.status_code == 200
    assert 'href="/periods"' not in _sidebar(home.text)
    manage = await client.get("/settings/nav")
    assert manage.status_code == 200
    assert 'data-nav-key="/periods"' not in manage.text
    # Re-enabling brings it back as hidden (preference preserved).
    assert (
        await client.post("/settings/plugins/review/enable", follow_redirects=False)
    ).status_code == 303
    home2 = await client.get("/")
    assert 'href="/periods"' not in _sidebar(home2.text)
    manage2 = await client.get("/settings/nav")
    assert 'data-nav-key="/periods" data-nav-kind="plugin" data-nav-hidden="true"' in manage2.text
    # Un-hiding an unrelated entry then disabling/enabling plugin keeps it visible.
    form2 = _all_visible_form()
    assert (
        await client.post("/settings/nav", data=form2, follow_redirects=False)
    ).status_code == 303
    assert 'href="/periods"' in _sidebar((await client.get("/")).text)


async def test_settings_nav_post_requires_csrf(app) -> None:
    await ensure_admin(app)
    client = _client(app)
    await login(client)
    try:
        client.headers.pop("X-CSRF-Token", None)
        missing = await client.post(
            "/settings/nav",
            data={"visible:/agents": "0"},
            follow_redirects=False,
        )
        assert missing.status_code == 403
        missing_reset = await client.post("/settings/nav/reset", follow_redirects=False)
        assert missing_reset.status_code == 403
    finally:
        await client.aclose()


async def test_nav_reset_restores_defaults(client: httpx.AsyncClient) -> None:
    form = _all_visible_form()
    form["visible:/agents"] = "0"
    assert (
        await client.post("/settings/nav", data=form, follow_redirects=False)
    ).status_code == 303
    assert 'href="/agents"' not in _sidebar((await client.get("/")).text)
    reset = await client.post("/settings/nav/reset", follow_redirects=False)
    assert reset.status_code == 303
    assert "已恢复默认导航" in (await client.get(reset.headers["location"])).text
    sidebar = _sidebar((await client.get("/")).text)
    assert 'href="/agents"' in sidebar
    assert 'href="/periods"' in sidebar


async def test_nav_default_all_visible_for_member(client: httpx.AsyncClient, app) -> None:
    database = app.state.tc.database
    await auth.create_user(database, name="member-sidebar", password="pw-member-sidebar")
    member = _client(app)
    await login(member, name="member-sidebar", password="pw-member-sidebar")
    try:
        home = await member.get("/")
        assert home.status_code == 200
        sidebar = _sidebar(home.text)
        assert 'href="/agents"' in sidebar
        assert 'href="/artifacts"' in sidebar
        # Plugin nav entries are shared; admin settings entry is not.
        assert 'href="/periods"' in sidebar
        assert 'href="/settings"' not in sidebar
    finally:
        await member.aclose()
    assert set(DEFAULT_PLUGINS)  # keep helper import explicit
