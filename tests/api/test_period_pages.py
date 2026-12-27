"""Period center page tests (sidebar entry, three tabs, legacy URLs, settings link)."""

from __future__ import annotations

import re
from datetime import timedelta

import httpx

from auth_helpers import authed_client, ensure_admin, login
from task_center.services import access, auth, periods, review_chat, reviews
from task_center.services.planner import local_today
from task_center.weekutil import parse_week_label, week_label, week_start

BASE_URL = "http://127.0.0.1:8765"


def _active_tab(html: str) -> str:
    match = re.search(r'class="tab active"[^>]*data-period-tab="([^"]+)"', html)
    if match:
        return match.group(1)
    match = re.search(r'data-period-tab="([^"]+)"[^>]*class="tab active"', html)
    return match.group(1) if match else ""


def _make_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)


async def test_sidebar_review_single_entry_and_tabs(client: httpx.AsyncClient) -> None:
    page = await client.get("/periods")
    assert page.status_code == 200
    html = page.text
    # Sidebar has a single review entry 周期 and the admin-only 设置 link.
    assert 'href="/periods" data-short="周期"' in html
    assert 'href="/periods/calendar" data-short' not in html
    assert 'href="/planner" data-short' not in html
    assert 'href="/summaries" data-short' not in html
    assert 'href="/settings"' in html
    # Cycle center now has exactly three tabs: 周计划 / 复盘 / 总结.
    assert "period-tabs" in html
    for title in ("周计划", "复盘", "总结"):
        assert f">{title}</a>" in html
    for tab in ("planner", "review", "summaries"):
        assert f'data-period-tab="{tab}"' in html
    assert ">周计划</a>" in html
    assert ">复盘</a>" in html
    assert ">总结</a>" in html
    # Old independent tabs (本周期/时间线/补课/周总结) are no longer top-level tabs.
    assert 'data-period-tab="home"' not in html
    assert 'data-period-tab="timeline"' not in html
    assert 'data-period-tab="catchup"' not in html
    assert ">本周期</a>" not in html
    assert ">时间线</a>" not in html
    assert ">补课</a>" not in html
    assert _active_tab(html) == "review"
    # Old quick buttons removed from period home actions (tabs replace them).
    assert "周期日历" not in html.split('id="app-sidebar"')[0]
    # Core features remain: quick capture and week card.
    assert "快速捕获" in html
    assert "本周" in html
    # Old URLs remain reachable (no dead links).
    assert 'href="/periods/calendar' in html
    assert 'href="/periods/catchup' in html
    for legacy in ("/periods/calendar", "/periods/catchup"):
        legacy_page = await client.get(legacy)
        assert legacy_page.status_code == 200, legacy


async def test_period_center_tabs_and_legacy_urls(client: httpx.AsyncClient) -> None:
    checks = {
        "/periods": "review",
        "/periods/review": "review",
        "/periods/calendar": "review",
        "/periods/catchup": "review",
        "/planner": "planner",
        "/summaries": "summaries",
        "/periods/summaries": "summaries",
    }
    for path, tab in checks.items():
        response = await client.get(path, follow_redirects=True)
        assert response.status_code == 200, path
        assert _active_tab(response.text) == tab, (path, _active_tab(response.text))
        assert "period-tabs" in response.text

    # /periods/review redirects to the current week's review workbench.
    current = await client.get("/periods/review", follow_redirects=False)
    assert current.status_code == 303
    assert current.headers["location"].startswith("/periods/week/")

    # ?tab= redirects (303) to the canonical URLs.
    for tab, target, active in (
        ("timeline", "/periods/calendar", "review"),
        ("catchup", "/periods/catchup", "review"),
        ("planner", "/planner", "planner"),
        ("summaries", "/periods/summaries", "summaries"),
    ):
        redirected = await client.get(f"/periods?tab={tab}", follow_redirects=False)
        assert redirected.status_code == 303, tab
        assert redirected.headers["location"] == target
        followed = await client.get(f"/periods?tab={tab}", follow_redirects=True)
        assert followed.status_code == 200
        assert str(followed.url).endswith(target)
        assert _active_tab(followed.text) == active, (tab, _active_tab(followed.text))

    # Legacy /periods/{kind}/{key} review page still works (redirects/renders now).
    week = await client.get("/periods/week/2026-W51")
    assert week.status_code == 200
    assert "当前周期材料" in week.text
    assert "尚未保存总结" in week.text


async def test_timeline_no_longer_has_multi_year_or_boundary_forms(
    client: httpx.AsyncClient,
) -> None:
    page = await client.get("/periods/calendar")
    assert page.status_code == 200
    assert "创建多年块" not in page.text
    assert "边界归属设置" not in page.text
    assert "/periods/calendar/multi-year" not in page.text
    assert "/periods/calendar/boundary" not in page.text.replace(
        "/periods/calendar/boundary/reset", ""
    )
    # Existing timeline features stay.
    assert "切换 / 选择周期" in page.text
    assert "周期列表" in page.text
    assert "覆盖率" in page.text
    assert "上一周" in page.text
    assert "下一周" in page.text
    assert "打开周复盘" in page.text
    # Admin gets a link to the new settings tab.
    assert 'href="/settings/periods"' in page.text


async def test_owner_id_preserved_in_period_tabs(client: httpx.AsyncClient, app) -> None:
    admin = await ensure_admin(app)
    created = await client.post("/api/v1/agents", json={"name": "ai-space-tab", "token_name": "t"})
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]
    page = await client.get(f"/periods/calendar?owner_id={agent_id}")
    assert page.status_code == 200
    assert f"/periods/review?owner_id={agent_id}" in page.text
    assert f"/periods/summaries?owner_id={agent_id}" in page.text
    assert admin["id"]


async def test_member_has_no_settings_entry_and_no_settings_link(config) -> None:
    from task_center.api.app import create_app

    application = create_app(config)
    try:
        async with application.router.lifespan_context(application):
            await ensure_admin(application)
            database = application.state.tc.database
            await auth.create_user(database, name="member1", password="pw-member1")
            member = _make_client(application)
            await login(member, name="member1", password="pw-member1")
            try:
                page = await member.get("/periods")
                assert page.status_code == 200
                assert 'href="/settings"' not in page.text
                assert 'href="/settings/periods"' not in page.text
                timeline = await member.get("/periods/calendar")
                assert timeline.status_code == 200
                assert 'href="/settings/periods"' not in timeline.text
            finally:
                await member.aclose()
            async with authed_client(application) as admin_client:
                admin_page = await admin_client.get("/periods")
                assert 'href="/settings"' in admin_page.text
    finally:
        pass


async def test_philosophy_settings_controls_and_effect_boundary(
    client: httpx.AsyncClient, app
) -> None:
    page = await client.get("/settings/periods")
    assert page.status_code == 200
    html = page.text
    # Settings UI has add/remove/move controls and native JS (no inline script).
    assert "data-philosophy-form" in html
    assert "data-philosophy-add" in html
    assert 'data-philosophy-move="up"' in html
    assert 'data-philosophy-move="down"' in html
    assert "data-philosophy-remove" in html
    assert "恢复默认四方面" in html
    assert '<script src="/static/review_workbench.js" defer></script>' in html
    assert "onclick=" not in html
    js = await client.get("/static/review_workbench.js")
    assert js.status_code == 200
    for token in (
        "data-philosophy-item",
        "data-philosophy-move",
        "data-philosophy-remove",
        "insertBefore",
        "item.remove()",
    ):
        assert token in js.text

    # Start an in-progress review first so we can verify settings only affect NEXT.
    today = local_today(app.state.tc.config)
    current_week = week_label(week_start(today))
    workbench = await client.get(f"/periods/week/{current_week}", follow_redirects=True)
    assert workbench.status_code == 200
    assert "本次复盘理念（只读）" not in workbench.text
    assert 'id="review-head"' not in workbench.text
    assert "调整理念" not in workbench.text
    started = await client.post(
        f"/periods/week/{current_week}/review/start", follow_redirects=False
    )
    assert started.status_code == 303

    # Save reordered/renamed list: order is preserved by POST order.
    saved = await client.post(
        "/settings/periods/philosophy",
        data={"titles": ["回顾", "成果", "下一步"]},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "notice=" in saved.headers["location"]
    after_page = await client.get(saved.headers["location"])
    assert "已保存复盘理念" in after_page.text
    assert 'value="回顾"' in after_page.text
    assert 'value="成果"' in after_page.text
    # In-progress review keeps its starting philosophy; no message inserted.
    from task_center.services import review_process

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    period = await _period_dict(app, "week", current_week)
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    assert [item["title"] for item in process["state"]["philosophy"]] == [
        "目标回顾",
        "进展与成果",
        "反思与收获",
        "下周期重点",
    ]
    current_again = await client.get(f"/periods/week/{current_week}", follow_redirects=True)
    assert "本次复盘理念（只读）" not in current_again.text
    assert "调整理念" not in current_again.text

    # Next week's review uses the saved philosophy.
    next_week = week_label(week_start(today) + timedelta(days=7))
    next_page = await client.get(f"/periods/week/{next_week}", follow_redirects=True)
    assert next_page.status_code == 200
    started_next = await client.post(
        f"/periods/week/{next_week}/review/start", follow_redirects=False
    )
    assert started_next.status_code == 303
    next_period = await _period_dict(app, "week", next_week)
    next_process = await review_process.get_process_for_period(
        state.database, next_period["id"], actor=admin, owner_id=admin.id
    )
    assert next_process is not None
    assert [item["title"] for item in next_process["state"]["philosophy"]] == [
        "回顾",
        "成果",
        "下一步",
    ]

    # Reset restores the default four aspects.
    reset = await client.post("/settings/periods/philosophy/reset", follow_redirects=False)
    assert reset.status_code == 303
    after_reset = await client.get(reset.headers["location"])
    assert "已恢复默认四方面复盘理念" in after_reset.text
    assert 'value="目标回顾"' in after_reset.text

    # Member cannot save/reset; missing CSRF rejected.
    database = app.state.tc.database
    await auth.create_user(database, name="ph-member", password="pw-ph-member")
    member = _make_client(app)
    await login(member, name="ph-member", password="pw-ph-member")
    try:
        assert (
            await member.post("/settings/periods/philosophy", data={"titles": ["X"]})
        ).status_code == 403
        assert (await member.post("/settings/periods/philosophy/reset")).status_code == 403
    finally:
        await member.aclose()
    csrf = client.headers.pop("X-CSRF-Token", None)
    assert csrf
    try:
        missing = await client.post("/settings/periods/philosophy", data={"titles": ["无 CSRF"]})
        assert missing.status_code == 403
    finally:
        client.headers["X-CSRF-Token"] = csrf


async def _period_dict(app, kind: str, key: str) -> dict:
    admin = await access.ensure_default_admin(app.state.tc.database)
    await periods.ensure_period(app.state.tc.database, kind, key, actor=admin)
    row = await periods.get_period_by_key(app.state.tc.database, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


async def test_review_workbench_flows_unconfirmed_draft_save_and_edit(
    client: httpx.AsyncClient, app
) -> None:
    from task_center.services import planner, review_process

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    today = local_today(state.config)
    current_week = week_label(week_start(today))
    await planner.create_entry(
        state.database,
        entry_date=today.isoformat(),
        tag="work",
        start_time=None,
        end_time=None,
        content="本周完成的卡片",
        actor=admin,
    )
    # Empty state: GET is read-only (no process created), shows 尚未保存总结 + start.
    page = await client.get(f"/periods/week/{current_week}")
    assert page.status_code == 200
    assert "尚未保存总结" in page.text
    assert "data-start-review" in page.text
    assert "data-draft-card-view" not in page.text
    assert "本周完成的卡片" in page.text
    assert 'data-material-category="work"' in page.text
    assert "本周完成的卡片" in page.text
    assert 'data-material-category="file"' not in page.text
    assert 'data-material-category="link"' not in page.text
    period = await _period_dict(app, "week", current_week)
    assert (
        await review_process.get_process_for_period(
            state.database, period["id"], actor=admin, owner_id=admin.id
        )
        is None
    )

    # Explicit start creates dynamic process and unconfirmed draft.
    started = await client.post(
        f"/periods/week/{current_week}/review/start", follow_redirects=False
    )
    assert started.status_code == 303
    page = await client.get(started.headers["location"])
    assert page.status_code == 200
    assert "data-unconfirmed-draft" in page.text
    assert "data-draft-card-view" in page.text
    assert 'data-view-switch="markdown"' in page.text
    assert "data-save-summary-form" in page.text
    md_page = await client.get(f"/periods/week/{current_week}?view=markdown")
    assert md_page.status_code == 200
    assert "data-draft-markdown-view" in md_page.text
    assert "data-draft-markdown-source" in md_page.text
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    draft = process["state"]["draft"]
    expected_md = review_chat.render_draft_markdown(draft)
    assert expected_md.splitlines()[0] in md_page.text
    # No static summary exists yet.
    assert (
        await reviews.get_review_for_period(
            state.database, period["id"], actor=admin, owner_id=admin.id
        )
        is None
    )

    # Summary page never shows the unconfirmed process draft as a formal summary.
    draft_summary_page = await client.get(f"/periods/summaries?kind=week&key={current_week}")
    assert draft_summary_page.status_code == 200
    assert "尚未保存总结" in draft_summary_page.text
    assert "data-summary-markdown" not in draft_summary_page.text

    # Supplement enters dynamic materials + unconfirmed draft without AI call.
    supp = await client.post(
        f"/periods/week/{current_week}/review/supplements",
        data={"title": "补充项目", "text": "刚想起来的事实"},
        follow_redirects=False,
    )
    assert supp.status_code == 303
    after = await client.get(supp.headers["location"])
    assert "补充项目" in after.text
    assert "补充项目" in after.text.split("data-draft-card-view")[1]

    # Ensure a next-step candidate exists, then save summary in one step.
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    draft = process["state"]["draft"]
    candidates = review_chat.build_candidates(period["id"], draft)
    if not candidates:
        appended = await client.post(
            f"/periods/week/{current_week}/review/draft",
            data={"section_title": "下周期重点", "content": "- 验证候选"},
            follow_redirects=False,
        )
        assert appended.status_code == 303
        process = await review_process.get_process_for_period(
            state.database, period["id"], actor=admin, owner_id=admin.id
        )
        assert process is not None
        draft = process["state"]["draft"]
        candidates = review_chat.build_candidates(period["id"], draft)
    assert candidates
    selected = candidates[:1]
    final_md = review_chat.render_draft_markdown(draft)
    saved = await client.post(
        f"/periods/week/{current_week}/review/save",
        data={"keys": [selected[0]["key"]]},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    saved_page = await client.get(saved.headers["location"])
    assert saved_page.status_code == 200
    assert "data-summary-panel" in saved_page.text
    assert "data-summary-edit-form" not in saved_page.text
    assert "data-open-summary-page" in saved_page.text
    assert "data-unconfirmed-draft" not in saved_page.text
    assert "data-save-summary-form" not in saved_page.text
    summary = await reviews.get_review_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert summary is not None
    assert summary["markdown"] == final_md
    assert summary["has_summary"] is True
    assert "status" not in summary
    summary_page = await client.get(f"/periods/summaries?kind=week&key={current_week}")
    assert summary_page.status_code == 200
    assert "data-summary-markdown" in summary_page.text
    assert "data-summary-source" in summary_page.text
    # Edit button + modal dialog live on the summary page, not the workbench.
    assert "data-edit-summary" in summary_page.text
    assert 'data-dialog-open="summary-edit-dialog"' in summary_page.text
    assert '<dialog id="summary-edit-dialog"' in summary_page.text
    assert "data-summary-edit-form" in summary_page.text
    assert "data-summary-edit-markdown" in summary_page.text
    assert '<script src="/static/summary_dialog.js" defer></script>' in summary_page.text
    assert "onclick=" not in summary_page.text
    dialog_js = await client.get("/static/summary_dialog.js")
    assert dialog_js.status_code == 200
    for token in ("data-dialog-open", "showModal", "data-close-dialog", "openOnLoad"):
        assert token in dialog_js.text

    # Existing static summary blocks further process writes.
    blocked = await client.post(
        f"/periods/week/{current_week}/review/messages",
        data={"message": "保存后不能再复盘"},
        follow_redirects=False,
    )
    assert blocked.status_code == 303
    assert "error=" in blocked.headers["location"]

    # Saving again does not overwrite or duplicate cards.
    next_start = parse_week_label(current_week) + timedelta(days=7)
    entries_before = await planner.list_entries_between(
        state.database,
        owner_id=admin.id,
        start_date=next_start,
        end_date=next_start + timedelta(days=6),
    )
    again = await client.post(
        f"/periods/week/{current_week}/review/save",
        data={"keys": [c["key"] for c in candidates]},
        follow_redirects=False,
    )
    assert again.status_code == 303
    assert "error=" in again.headers["location"]
    entries_after = await planner.list_entries_between(
        state.database,
        owner_id=admin.id,
        start_date=next_start,
        end_date=next_start + timedelta(days=6),
    )
    assert len(entries_after) == len(entries_before) == len(selected)

    # Explicit Markdown edit records old version as revision; no process started.
    edited = await client.post(
        f"/periods/week/{current_week}/summary/edit",
        data={"markdown": "# 微调后的总结\n\n正文", "note": "措辞调整"},
        follow_redirects=False,
    )
    assert edited.status_code == 303
    assert edited.headers["location"].startswith("/periods/summaries?")
    edited_page = await client.get(edited.headers["location"])
    assert "微调后的总结" in edited_page.text
    assert "措辞调整" in edited_page.text
    assert "data-summary-revision" in edited_page.text
    assert "已更新总结 Markdown，旧版本已记入修改历史" in edited_page.text
    updated = await reviews.get_review_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert updated is not None and "微调后的总结" in updated["markdown"]
    assert (
        await review_process.get_process_for_period(
            state.database, period["id"], actor=admin, owner_id=admin.id
        )
        is not None
    )

    # CSRF required on review POST routes.
    csrf = client.headers.pop("X-CSRF-Token", None)
    assert csrf
    try:
        no_csrf = await client.post(
            f"/periods/week/{current_week}/summary/edit",
            data={"markdown": "x"},
        )
        assert no_csrf.status_code == 403
    finally:
        client.headers["X-CSRF-Token"] = csrf


async def test_summaries_period_dropdown_groups_statuses_and_switch(client, app) -> None:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    from task_center.services import review_process

    w51 = await periods.ensure_period(state.database, "week", "2026-W51", actor=admin)
    await reviews.save_summary(state.database, str(w51["id"]), "# W51 总结\n\n正文", actor=admin)
    w52 = await periods.ensure_period(state.database, "week", "2026-W52", actor=admin)
    await review_chat.start_or_resume(
        state.database, str(w52["id"]), gateway=None, config=None, actor=admin
    )
    w53 = await periods.ensure_period(state.database, "week", "2026-W53", actor=admin)
    await review_chat.skip_period_review(state.database, str(w53["id"]), actor=admin)
    await periods.ensure_period(state.database, "month", "2026-12", actor=admin)

    page = await client.get("/periods/summaries?kind=week&key=2026-W51")
    assert page.status_code == 200
    html = page.text
    assert '<optgroup label="周">' in html
    assert '<optgroup label="月">' in html
    assert "2026-W51 · 2026-12-14 ~ 2026-12-20 · 已有总结" in html
    assert "2026-W52 · 2026-12-21 ~ 2026-12-27 · 未确认草稿" in html
    assert "2026-W53 · 2026-12-28 ~ 2027-01-03 · 已跳过" in html
    # Month span is derived from existing assigned weeks (W51..W53), not natural Dec.
    assert "2026-12 · 2026-12-14 ~ 2027-01-03 · 尚未保存总结" in html
    assert "data-summary-markdown" in html
    # Visible switch button is removed; no-JS fallback keeps it inside <noscript>.
    assert '<noscript><button class="btn primary" type="submit">切换</button></noscript>' in html
    assert html.count(">切换</button>") == 1
    assert "data-summary-period-select" in html
    assert "data-summary-period-form" in html
    assert '<script src="/static/summary.js" defer></script>' in html
    assert "onclick=" not in html
    summary_js = await client.get("/static/summary.js")
    assert summary_js.status_code == 200
    for token in (
        "hashchange",
        "popstate",
        "pushState",
        "replaceState",
        "fetch(",
        "/periods/summaries/panel",
        "data-summary-period-select",
        "data-summary-period-link",
        "buildHash",
    ):
        assert token in summary_js.text, token

    # Breadcrumbs on the summary page target summary URLs (and dynamic loading),
    # while the explicit review link still points to the review workbench.
    crumbs = re.findall(r'<a class="crumb[^"]*"[^>]*data-summary-period-link[^>]*>', html)
    assert len(crumbs) >= 3
    for crumb in crumbs:
        assert 'href="/periods/summaries?' in crumb
        assert "data-kind=" in crumb and "data-key=" in crumb
    assert 'href="/periods/week/2026-W51"' in html
    assert "data-open-review-page" in html

    # Switching kind via the single grouped dropdown value (period_ref).
    switched = await client.get("/periods/summaries", params={"period_ref": "month|2026-12"})
    assert switched.status_code == 200
    assert "月 2026-12 总结" in switched.text
    assert 'value="month|2026-12" selected' in switched.text
    # Old kind/key URL form remains compatible.
    old_url = await client.get("/periods/summaries?kind=week&key=2026-W51")
    assert old_url.status_code == 200
    assert "周 2026-W51 总结" in old_url.text

    # Partial endpoint returns the panel fragment for each state.
    panel = await client.get("/periods/summaries/panel?kind=week&key=2026-W51")
    assert panel.status_code == 200
    assert "<html" not in panel.text
    assert 'id="summary-panel-region"' in panel.text
    assert "data-summary-markdown" in panel.text
    assert "data-edit-summary" in panel.text
    assert '<dialog id="summary-edit-dialog"' in panel.text
    assert "data-summary-revisions" in panel.text
    panel_draft = await client.get("/periods/summaries/panel?kind=week&key=2026-W52")
    assert panel_draft.status_code == 200
    assert "尚未保存总结" in panel_draft.text
    assert "data-summary-markdown" not in panel_draft.text
    panel_month = await client.get("/periods/summaries/panel?kind=month&key=2026-12")
    assert panel_month.status_code == 200
    assert "月 2026-12 总结" in panel_month.text
    assert "2026-12-14 ~ 2027-01-03" in panel_month.text
    panel_bad = await client.get("/periods/summaries/panel?kind=nope&key=x")
    assert panel_bad.status_code == 400
    assert "无效周期类型" in panel_bad.text

    # Review page breadcrumbs still target review URLs (default mode).
    review_page = await client.get("/periods/week/2026-W51")
    assert review_page.status_code == 200
    assert "data-summary-period-link" not in review_page.text
    assert 'href="/periods/month/2026-12"' in review_page.text

    # Read-only/other spaces do not leak the admin's periods.
    created = await client.post(
        "/api/v1/agents", json={"name": "summary-dropdown-ai", "token_name": "t"}
    )
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]
    other = await client.get(f"/periods/summaries?owner_id={agent_id}")
    assert other.status_code == 200
    assert "2026-W51" not in other.text
    # The current ISO week is synthesized as a default "missing" option for every
    # space (and its week number changes over time), so never assert the admin's
    # arbitrary saved/skipped weeks by hardcoding the current week label. Assert
    # on the full label including status instead, which cannot match the
    # synthesized "尚未保存总结" current-week option.
    assert "2026-W51 · 2026-12-14 ~ 2026-12-20 · 已有总结" not in other.text
    assert "2026-W52 · 2026-12-21 ~ 2026-12-27 · 未确认草稿" not in other.text
    assert "2026-W53 · 2026-12-28 ~ 2027-01-03 · 已跳过" not in other.text
    assert "month|2026-12" not in other.text
    assert "已有总结" not in other.text
    assert "已跳过" not in other.text
    other_crumbs = re.findall(
        r'<a class="crumb[^"]*"[^>]*data-summary-period-link[^>]*>', other.text
    )
    assert other_crumbs
    assert all(f"owner_id={agent_id}" in crumb for crumb in other_crumbs)
    other_panel = await client.get(
        f"/periods/summaries/panel?kind=week&key=2026-W51&owner_id={agent_id}"
    )
    assert other_panel.status_code == 200
    assert "data-edit-summary" not in other_panel.text
    assert "data-summary-edit-form" not in other_panel.text
    assert "2026-W51 ·" not in other_panel.text
    assert not await review_process.list_processes_for_periods(
        state.database, [str(w51["id"])], actor=admin, owner_id=agent_id
    )


async def test_cross_month_week_boundary_switch_on_period_page(client, app) -> None:
    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    page = await client.get("/periods/week/2026-W49")
    assert page.status_code == 200
    html = page.text
    dec_month = await periods.get_period_by_key(state.database, "month", "2026-12", actor=admin)
    assert dec_month is not None
    assert await periods.get_period_by_key(state.database, "month", "2026-11", actor=admin) is None
    assert "data-boundary-switch" in html
    assert "跨月周归属：2026-12 月" in html
    assert "默认：多数日期所在月" in html
    assert "2026-12 月（默认，12-01 ~ 12-06 共 6 天）" in html
    assert "2026-11 月（11-30 ~ 11-30 共 1 天）" in html
    assert ">月 2026-12</a>" in html  # breadcrumb uses resolved majority month
    assert ">月 2026-11</a>" not in html

    # Explicitly move W49 to November.
    saved = await client.post(
        "/periods/week/2026-W49/boundary",
        data={"month": "2026-11"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    saved_page = await client.get(saved.headers["location"])
    assert "已更新跨月周归属：2026-11 月" in saved_page.text
    assert "跨月周归属：2026-11 月" in saved_page.text
    assert "显式决定" in saved_page.text
    assert "恢复默认" in saved_page.text
    assert ">月 2026-11</a>" in saved_page.text
    week = await periods.get_period_by_key(state.database, "week", "2026-W49", actor=admin)
    assert week is not None and week.parent_key == "2026-11"
    calendar = await client.get("/periods/calendar?kind=week")
    assert "2026-W49" in calendar.text
    # Calendar rows reflect the synced parent key.
    assert "month 2026-11" in calendar.text

    # Reset returns to majority default (December).
    reset = await client.post("/periods/week/2026-W49/boundary/reset", follow_redirects=False)
    assert reset.status_code == 303
    reset_page = await client.get(reset.headers["location"])
    assert "已恢复默认归属：2026-12 月" in reset_page.text
    assert "跨月周归属：2026-12 月" in reset_page.text
    week = await periods.get_period_by_key(state.database, "week", "2026-W49", actor=admin)
    assert week is not None and week.parent_key == "2026-12"

    # Non-cross-month week has no switch control.
    regular = await client.get("/periods/week/2026-W51")
    assert regular.status_code == 200
    assert "data-boundary-switch" not in regular.text

    # Invalid target month is rejected with an error notice.
    bad = await client.post(
        "/periods/week/2026-W49/boundary",
        data={"month": "2026-10"},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "error=" in bad.headers["location"]

    # CSRF required on the boundary route.
    csrf = client.headers.pop("X-CSRF-Token", None)
    assert csrf
    try:
        missing = await client.post("/periods/week/2026-W49/boundary", data={"month": "2026-11"})
        assert missing.status_code == 403
    finally:
        client.headers["X-CSRF-Token"] = csrf

    # Read-only space can see the current ownership but not the switch controls.
    created = await client.post(
        "/api/v1/agents", json={"name": "boundary-readonly-ai", "token_name": "t"}
    )
    assert created.status_code == 201, created.text
    agent_id = created.json()["agent"]["id"]
    agent_row = await auth.get_user(state.database, agent_id)
    agent_actor = auth.auth_user(agent_row)
    await periods.ensure_period(
        state.database, "week", "2026-W49", actor=agent_actor, owner_id=agent_id
    )
    readonly = await client.get(f"/periods/week/2026-W49?owner_id={agent_id}")
    assert readonly.status_code == 200
    assert "跨月周归属：2026-12 月" in readonly.text
    assert "保存归属" not in readonly.text
    assert "恢复默认" not in readonly.text


async def test_review_material_modal_and_manual_association_route(
    client: httpx.AsyncClient, app
) -> None:
    from task_center.services import captures, planner, review_process

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    today = local_today(state.config)
    current_week = week_label(week_start(today))
    card = await planner.create_entry(
        state.database,
        entry_date=today.isoformat(),
        tag="work",
        start_time=None,
        end_time=None,
        content="整理接口文档",
        actor=admin,
    )
    capture = await captures.create_capture(
        state.database,
        title="外部参考文章",
        body="与接口无关的阅读记录",
        occurred_at=f"{today.isoformat()}T10:00:00+08:00",
        actor=admin,
    )
    started = await client.post(
        f"/periods/week/{current_week}/review/start", follow_redirects=False
    )
    assert started.status_code == 303
    page = await client.get(f"/periods/week/{current_week}")
    assert page.status_code == 200
    assert "summary_dialog.js" in page.text
    assert "material-dialog" in page.text
    assert 'data-dialog-open="material-card-' in page.text
    assert "/review/material-links" in page.text
    assert "整理接口文档" in page.text
    period = await _period_dict(app, "week", current_week)
    posted = await client.post(
        f"/periods/week/{current_week}/review/material-links",
        data={
            "material_source_id": f"cap_{capture['id']}",
            "card_source_id": f"card_{card['id']}",
        },
        follow_redirects=False,
    )
    assert posted.status_code == 303
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    assert process["state"]["material_links"][f"cap_{capture['id']}"] == f"card_{card['id']}"


async def test_review_workbench_layout_gap_box_and_save_dialog(
    client: httpx.AsyncClient, app
) -> None:
    from task_center.services import planner

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    today = local_today(state.config)
    current_week = week_label(week_start(today))
    await planner.create_entry(
        state.database,
        entry_date=today.isoformat(),
        tag="work",
        start_time=None,
        end_time=None,
        content="本周完成的卡片",
        actor=admin,
    )
    started = await client.post(
        f"/periods/week/{current_week}/review/start", follow_redirects=False
    )
    assert started.status_code == 303
    appended = await client.post(
        f"/periods/week/{current_week}/review/draft",
        data={"section_title": "下周期重点", "content": "- 验证候选"},
        follow_redirects=False,
    )
    assert appended.status_code == 303
    page = await client.get(f"/periods/week/{current_week}")
    assert page.status_code == 200
    html = page.text

    # Removed legacy header panel and bottom save section.
    assert 'id="review-head"' not in html
    assert "本周复盘" not in html
    assert 'id="review-save-summary"' not in html
    assert "本次复盘理念（只读）" not in html

    # Material sidebar: gaps at the top, compact chips, collapsible groups.
    material_start = html.index('id="review-materials"')
    gap_pos = html.index("需要补充的重点", material_start)
    chips_pos = html.index("条材料", material_start)
    assert material_start < gap_pos < chips_pos
    assert 'class="gap-box"' in html
    assert "<details" in html and "material-group" in html
    assert 'data-material-category="work"' in html
    assert "未关联材料" in html
    assert "summary_dialog.js" in html
    assert "material-dialog" in html
    assert 'data-dialog-open="material-card-' in html

    # Draft header: 卡片/内容 toggle then the save button; dialog has candidates.
    toggle_pos = html.index("data-draft-view-toggle")
    save_btn_pos = html.index('data-dialog-open="review-save-dialog"')
    assert toggle_pos < save_btn_pos
    assert ">内容</a>" in html
    assert "Markdown 渲染" not in html
    assert 'id="review-save-dialog"' in html
    assert "data-save-summary-form" in html
    assert "data-next-candidates" in html
    # No-JS fallback link opens the same dialog via server-side open state.
    assert "?save=1" in html
    fallback_page = await client.get(f"/periods/week/{current_week}?save=1")
    assert fallback_page.status_code == 200
    fallback_html = fallback_page.text
    assert '<dialog class="summary-dialog save-dialog"' in fallback_html
    assert 'id="review-save-dialog"' in fallback_html
    assert " open>" in fallback_html.split('id="review-save-dialog"')[1][:120]

    css = await client.get("/static/app.css")
    assert css.status_code == 200
    for selector in (
        ".review-grid",
        ".review-main",
        ".material-group > summary",
        ".material-row",
        ".review-message.is-ai",
        ".review-card-section",
        ".gap-box",
        ".save-dialog",
        ".gap-reason",
    ):
        assert selector in css.text


async def test_review_gap_now_direct_answer_and_local_message_time(
    client: httpx.AsyncClient, app
) -> None:
    from task_center.services import review_process

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    today = local_today(state.config)
    current_week = week_label(week_start(today))
    started = await client.post(
        f"/periods/week/{current_week}/review/start", follow_redirects=False
    )
    assert started.status_code == 303
    period = await _period_dict(app, "week", current_week)
    page = await client.get(f"/periods/week/{current_week}")
    assert page.status_code == 200
    html = page.text
    assert "data-gap-now-form" in html
    assert "data-gap-question=" in html
    assert "data-gap-kind=" in html
    js = await client.get("/static/review_workbench.js")
    assert js.status_code == 200
    for token in (
        "data-gap-now-form",
        "data-gap-question",
        "textarea[name='message']",
        "gap_index",
        "focus()",
    ):
        assert token in js.text

    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    gaps = process["state"]["draft"]["gaps"]
    target_index = next(index for index, gap in enumerate(gaps) if gap.get("kind") != "coverage")
    # Sending an answer with gap_index marks the gap resolved as "now" while
    # still using the normal conversation input.
    posted = await client.post(
        f"/periods/week/{current_week}/review/messages",
        data={"message": "关于缺口：已直接补充回答", "gap_index": str(target_index)},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    assert process["state"]["draft"]["gaps"][target_index]["resolution"] == "now"

    # Review conversation timestamps are rendered in configured timezone, not UTC.
    message_state = dict(process["state"])
    message_state["messages"] = [
        {
            "role": "user",
            "content": "本地时间检查",
            "created_at": "2026-12-25T16:30:00+00:00",
            "ai_generated": False,
        }
    ]
    await review_process.save_process_state(
        state.database, str(process["id"]), message_state, actor=admin, owner_id=admin.id
    )
    timed_page = await client.get(f"/periods/week/{current_week}")
    assert timed_page.status_code == 200
    assert "2026-12-26 00:30:00" in timed_page.text
    assert "2026-12-25 16:30" not in timed_page.text


async def test_issue44_scoped_edit_route_preserves_fields_and_reply(
    client: httpx.AsyncClient, app
) -> None:
    """Scope-protected edit through the page route only changes target section."""
    import json

    from task_center.ai_gateway import AIGateway
    from task_center.ai_provider import MockProvider
    from task_center.config import AiConfig
    from task_center.services import review_process

    state = app.state.tc
    admin = await access.ensure_default_admin(state.database)
    today = local_today(state.config)
    current_week = week_label(week_start(today))
    await client.post(f"/periods/week/{current_week}/review/start", follow_redirects=False)
    period = await _period_dict(app, "week", current_week)
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    draft_state = dict(process["state"])
    draft_state["gaps_normalized"] = {"version": 2}
    draft_state["draft"] = {
        "sections": [
            {"title": "目标回顾", "content": "我原来的目标。", "sources": []},
            {"title": "进展与成果", "content": "我完成了接口联调。", "sources": []},
            {"title": "反思与收获", "content": "我原来的反思。", "sources": []},
            {"title": "下周期重点", "content": "我原来的下周期重点。", "sources": []},
            {"title": "其他", "content": "", "sources": []},
        ],
        "gaps": [],
        "next_steps": ["写周报"],
        "strengthen": ["提前拆分任务"],
        "statements": ["我做了接口联调"],
        "updated_at": "2026-12-27T00:00:00Z",
    }
    await review_process.save_process_state(
        state.database, str(process["id"]), draft_state, actor=admin, owner_id=admin.id
    )
    provider = MockProvider(
        [
            json.dumps(
                {
                    "reply": "已只修改目标回顾。",
                    "patches": [{"title": "目标回顾", "content": "我聚焦范围保护。"}],
                },
                ensure_ascii=False,
            )
        ]
    )
    state.ai_gateway = AIGateway(
        AiConfig(enabled=True, provider="mock", model="mock-model", budget_usd=10.0),
        db=state.database,
        provider_factory=lambda _profile: provider,
    )
    posted = await client.post(
        f"/periods/week/{current_week}/review/messages",
        data={"message": "只改目标回顾，更简洁自然，其他保持不变"},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert "error=" not in posted.headers["location"]
    process = await review_process.get_process_for_period(
        state.database, period["id"], actor=admin, owner_id=admin.id
    )
    assert process is not None
    sections = {item["title"]: item["content"] for item in process["state"]["draft"]["sections"]}
    assert sections["目标回顾"] == "我聚焦范围保护。"
    assert sections["进展与成果"] == "我完成了接口联调。"
    assert sections["反思与收获"] == "我原来的反思。"
    assert sections["下周期重点"] == "我原来的下周期重点。"
    assert process["state"]["draft"]["next_steps"] == ["写周报"]
    assert process["state"]["draft"]["strengthen"] == ["提前拆分任务"]
    assert process["state"]["draft"]["statements"] == ["我做了接口联调"]
    user_messages = [m for m in process["state"]["messages"] if m.get("role") == "user"]
    assert user_messages[-1]["turn_kind"] == "edit"
    page = await client.get(f"/periods/week/{current_week}")
    assert "我聚焦范围保护。" in page.text
    assert "只改目标回顾" in page.text  # edit stays in conversation history
    draft_blob = json.dumps(process["state"]["draft"], ensure_ascii=False)
    assert "只改目标回顾" not in draft_blob
