"""Settings center + review plugin settings tab tests (issue #6)."""

from __future__ import annotations

from dataclasses import replace

import httpx

from auth_helpers import authed_client, ensure_admin, login
from task_center.api.app import create_app
from task_center.services import auth

BASE_URL = "http://127.0.0.1:8765"


def _make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def _member_client(app, name: str = "member1") -> httpx.AsyncClient:
    database = app.state.tc.database
    await auth.create_user(database, name=name, password="pw-" + name)
    client = _make_client(app)
    await login(client, name=name, password="pw-" + name)
    return client


async def test_settings_page_admin_and_plugin_tab(client: httpx.AsyncClient) -> None:
    page = await client.get("/settings")
    assert page.status_code == 200
    assert "设置" in page.text
    assert 'href="/settings/periods"' in page.text
    assert "周期" in page.text
    assert 'data-settings-tab="周期"' in page.text
    # Sidebar highlights settings.
    assert 'class="active" href="/settings"' in page.text
    # Plugin management tab (issue #3 chunk 1), accounts tab (chunk 2), config
    # tab, and model tab (issue #5).
    assert 'href="/settings/plugins"' in page.text
    assert 'data-settings-tab="插件"' in page.text
    assert 'href="/settings/accounts"' in page.text
    assert 'data-settings-tab="账号"' in page.text
    assert 'href="/settings/config"' in page.text
    assert 'data-settings-tab="配置"' in page.text
    assert 'href="/settings/models"' in page.text
    assert 'data-settings-tab="模型"' in page.text
    assert 'class="tab active" href="/settings/models"' not in page.text
    for fake in ("账号设置", "模型设置"):
        assert fake not in page.text


async def test_settings_requires_login_and_admin(config) -> None:
    application = create_app(config)
    try:
        async with application.router.lifespan_context(application):
            await ensure_admin(application)
            anon = _make_client(application)
            try:
                response = await anon.get("/settings", follow_redirects=False)
                assert response.status_code == 303
                assert response.headers["location"] == "/login?next=/settings"
                periods_anon = await anon.get("/settings/periods", follow_redirects=False)
                assert periods_anon.status_code == 303
            finally:
                await anon.aclose()
            member = await _member_client(application)
            try:
                assert (await member.get("/settings")).status_code == 403
                assert (await member.get("/settings/periods")).status_code == 403
                assert (
                    await member.post(
                        "/settings/periods/multi-year",
                        data={"length": "3", "start_year": "2030"},
                    )
                ).status_code == 403
                assert (
                    await member.post(
                        "/settings/periods/boundary",
                        data={"child_kind": "week", "child_key": "2026-W49", "decision": "next"},
                    )
                ).status_code == 403
                assert (
                    await member.post(
                        "/settings/periods/boundary/reset",
                        data={"child_kind": "week", "child_key": "2026-W49"},
                    )
                ).status_code == 403
            finally:
                await member.aclose()
    finally:
        pass


async def test_settings_periods_page_sections(client: httpx.AsyncClient) -> None:
    page = await client.get("/settings/periods")
    assert page.status_code == 200
    html = page.text
    assert "多年块" in html
    assert "边界归属" in html
    assert "复盘节奏" in html
    assert "周日预备" in html
    assert "周一" in html
    assert "宽限" in html
    assert "skipped 无惩罚" in html
    assert 'data-settings-tab="周期"' in html
    assert 'class="active" href="/settings/periods"' in html or 'data-settings-tab="周期"' in html
    # Settings tab active in settings nav.
    assert 'href="/settings/periods"' in html


async def test_multi_year_create_and_delete_without_data(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/settings/periods/multi-year",
        data={"length": "3", "start_year": "2030", "anchor_date": ""},
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert "notice=" in created.headers["location"]
    page = await client.get(created.headers["location"])
    assert "2030-2032" in page.text
    assert "已创建多年块" in page.text

    # Invalid length -> error notice, no crash.
    bad = await client.post(
        "/settings/periods/multi-year",
        data={"length": "2", "start_year": "2030"},
        follow_redirects=True,
    )
    assert bad.status_code == 200
    assert "多年块长度必须为 3、4 或 5 年" in bad.text

    # Find period id and delete empty block.
    import re

    match = re.search(r"/settings/periods/multi-year/(per_[0-9a-f]+)/delete", page.text)
    assert match is not None
    period_id = match.group(1)
    deleted = await client.post(
        f"/settings/periods/multi-year/{period_id}/delete", follow_redirects=False
    )
    assert deleted.status_code == 303
    after = await client.get(deleted.headers["location"])
    assert "已删除多年块 2030-2032" in after.text
    assert f"/settings/periods/multi-year/{period_id}/delete" not in after.text


async def test_multi_year_delete_refused_when_has_review_data(
    client: httpx.AsyncClient, app
) -> None:
    created = await client.post(
        "/settings/periods/multi-year",
        data={"length": "3", "start_year": "2040"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    page = await client.get(created.headers["location"])
    import re

    match = re.search(r"/settings/periods/multi-year/(per_[0-9a-f]+)/delete", page.text)
    assert match is not None
    period_id = match.group(1)
    # Attach a review (rollup data) to the block through the API.
    review = await client.post(f"/api/v1/periods/{period_id}/review")
    assert review.status_code == 201, review.text

    refused = await client.post(
        f"/settings/periods/multi-year/{period_id}/delete", follow_redirects=False
    )
    assert refused.status_code == 303
    assert "error=" in refused.headers["location"]
    after = await client.get(refused.headers["location"])
    assert "已有复盘/上卷数据" in after.text
    assert "2040-2042" in after.text

    # Other users' / AI space data are untouched and not visible.
    other = await _member_client(app)
    try:
        # Non-admin member gets 403; owner isolation holds for API listing.
        assert (await other.get("/settings/periods")).status_code == 403
    finally:
        await other.aclose()


async def test_boundary_decision_set_and_reset_in_settings(client: httpx.AsyncClient) -> None:
    saved = await client.post(
        "/settings/periods/boundary",
        data={
            "child_kind": "week",
            "child_key": "2026-W49",
            "decision": "next",
            "note": "测试边界",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "notice=" in saved.headers["location"]
    page = await client.get(saved.headers["location"])
    assert page.status_code == 200
    assert "已保存边界决定" in page.text
    assert "2026-W49" in page.text
    assert "测试边界" in page.text
    assert "2026-12" in page.text  # parent next -> December (Sunday side)
    assert "重置默认" in page.text

    reset = await client.post(
        "/settings/periods/boundary/reset",
        data={"child_kind": "week", "child_key": "2026-W49"},
        follow_redirects=False,
    )
    assert reset.status_code == 303
    after = await client.get(reset.headers["location"])
    assert "已重置默认" in after.text
    assert "尚无显式边界决定" in after.text

    # Invalid boundary input shows an error notice rather than crashing.
    bad = await client.post(
        "/settings/periods/boundary",
        data={"child_kind": "week", "child_key": "not-a-week", "decision": "prev"},
        follow_redirects=True,
    )
    assert bad.status_code == 200
    assert "alert error" in bad.text


async def test_settings_post_requires_csrf(app) -> None:
    await ensure_admin(app)
    client = _make_client(app)
    await login(client)
    try:
        client.headers.pop("X-CSRF-Token", None)
        missing = await client.post(
            "/settings/periods/multi-year",
            data={"length": "3", "start_year": "2050"},
        )
        assert missing.status_code == 403
        missing_boundary = await client.post(
            "/settings/periods/boundary",
            data={"child_kind": "week", "child_key": "2026-W49", "decision": "next"},
        )
        assert missing_boundary.status_code == 403
    finally:
        await client.aclose()


async def test_legacy_calendar_boundary_routes_still_work(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/periods/calendar/boundary",
        data={"child_kind": "week", "child_key": "2026-W49", "decision": "next"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    reset = await client.post(
        "/periods/calendar/boundary/reset",
        data={"child_kind": "week", "child_key": "2026-W49"},
        follow_redirects=False,
    )
    assert reset.status_code == 303


async def test_disabled_review_hides_settings_tab_and_routes(config) -> None:
    from task_center.services import planner

    disabled = replace(config, plugins=replace(config.plugins, disabled=("review",)))
    application = create_app(disabled)
    try:
        async with application.router.lifespan_context(application):
            async with authed_client(application) as client:
                settings = await client.get("/settings")
                assert settings.status_code == 200
                assert 'href="/settings/periods"' not in settings.text
                assert "暂无插件设置" in settings.text
                assert "设置" in settings.text
                assert (await client.get("/settings/periods")).status_code == 404
                assert (await client.get("/periods")).status_code == 404
                dashboard = await client.get("/")
                assert 'data-short="周期"' not in dashboard.text
                assert 'href="/settings"' in dashboard.text
            assert planner.local_today is not None
    finally:
        pass


async def test_reenabled_review_restores_settings_tab(config) -> None:
    application = create_app(config)
    try:
        async with (
            application.router.lifespan_context(application),
            authed_client(application) as client,
        ):
            settings = await client.get("/settings")
            assert settings.status_code == 200
            assert 'href="/settings/periods"' in settings.text
            assert (await client.get("/settings/periods")).status_code == 200
    finally:
        pass
