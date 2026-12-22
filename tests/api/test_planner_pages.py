from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from auth_helpers import authed_client
from task_center.api.app import create_app
from task_center.weekutil import week_label, week_start


def _entry_data(date_value: str, content: str = "完成内容") -> dict[str, str]:
    return {
        "entry_date": date_value,
        "tag_input": "工作/项目A",
        "start_time": "09:00",
        "end_time": "10:00",
        "content": content,
    }


async def _seed_weeks(client: httpx.AsyncClient, starts: list[str]) -> list[str]:
    ids: list[str] = []
    for start in starts:
        response = await client.post("/planner/entries", data=_entry_data(start, f"{start} 的任务"))
        assert response.status_code == 303, response.text
        week = week_label(datetime.fromisoformat(start).date())
        generated = await client.post("/summaries/generate-week", data={"week": week})
        assert generated.status_code == 303, generated.text
        ids.append(generated.headers["location"].rsplit("/", 1)[-1])
    return ids


async def test_planner_page_and_card_crud(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/planner/entries", data=_entry_data("2026-12-01", "完成 **接口**")
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/planner?week=2026-W49"

    page = await client.get("/planner?week=2026-W49")
    assert page.status_code == 200
    assert "2026-W49" in page.text
    assert "完成 <strong>接口</strong>" in page.text
    assert "工作/项目A" in page.text
    assert "没有卡片" in page.text
    assert "main main-planner" in page.text
    assert 'id="planner-workspace"' in page.text
    assert 'id="planner-week-nav"' in page.text
    current_week = week_label(datetime.now(ZoneInfo("Asia/Shanghai")).date())
    assert f'data-current-week="{current_week}"' in page.text
    assert "data-week-nav" in page.text
    assert "data-tag-filter" in page.text
    assert 'draggable="true"' in page.text
    assert 'id="entry-dialog"' in page.text
    assert "data-open-week-jump" in page.text
    assert "data-week-picker" in page.text
    assert "data-week-calendar" in page.text
    assert 'type="week"' not in page.text
    assert "data-add-entry" not in page.text
    assert ">全部<" not in page.text
    assert "data-edit-entry" in page.text
    assert 'data-entry-id="' in page.text
    assert 'data-content="完成 **接口**"' in page.text
    assert "tag-filter" in page.text
    assert '<span class="tag-label">工作</span><span class="tag-count">1</span>' in page.text
    assert "筛选</button>" not in page.text
    assert 'name="date"' not in page.text

    filtered = await client.get("/planner?week=2026-W49&tag=work")
    assert "完成" in filtered.text
    assert 'name="tag" value="work"' in filtered.text
    empty = await client.get("/planner?week=2026-W49&tag=life")
    assert "完成" not in empty.text

    form = await client.get("/planner/entries/new?date=2026-12-02")
    assert form.status_code == 200
    assert 'name="tag_input"' in form.text
    assert 'list="tag-options"' in form.text
    assert "工作/项目A" in form.text

    match = re.search(r"/planner/entries/(pe_[0-9a-f]+)/edit", page.text)
    assert match is not None
    entry_id = match.group(1)
    edit = await client.get(f"/planner/entries/{entry_id}/edit")
    assert edit.status_code == 200
    assert "完成" in edit.text
    updated = await client.post(
        f"/planner/entries/{entry_id}/edit",
        data=_entry_data("2026-12-02", "更新后的内容"),
    )
    assert updated.status_code == 303
    assert updated.headers["location"] == "/planner?week=2026-W49"
    page = await client.get("/planner?week=2026-W49")
    assert "更新后的内容" in page.text
    assert "完成" not in page.text

    deleted = await client.post(f"/planner/entries/{entry_id}/delete")
    assert deleted.status_code == 303
    page = await client.get("/planner?week=2026-W49")
    assert "更新后的内容" not in page.text


async def test_invalid_card_rerenders_form(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/planner/entries",
        data={
            "entry_date": "2026-12-04",
            "tag_input": "其他",
            "start_time": "",
            "end_time": "",
            "content": "x",
        },
    )
    assert response.status_code == 422
    assert "tag 必须是" in response.text
    assert 'name="content"' in response.text
    assert 'data-open-on-load="true"' in response.text
    assert "x</textarea>" in response.text
    assert "main main-planner" in response.text


async def test_planner_week_metrics_form_and_generated_summary(
    client: httpx.AsyncClient,
) -> None:
    page = await client.get("/planner?week=2026-W49")
    assert 'name="weight_kg"' in page.text
    assert 'name="commute_km"' in page.text
    assert 'name="workdays"' in page.text

    saved = await client.post(
        "/planner/metrics",
        data={
            "week": "2026-W49",
            "weight_kg": "80.34",
            "commute_km": "860",
            "workdays": "5",
        },
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/planner?week=2026-W49"

    page = await client.get("/planner?week=2026-W49")
    assert 'value="80.34"' in page.text
    assert 'value="860.0"' in page.text or 'value="860"' in page.text
    assert 'value="5"' in page.text

    invalid = await client.post(
        "/planner/metrics",
        data={"week": "2026-W49", "weight_kg": "abc"},
    )
    assert invalid.status_code == 422
    assert "体重必须是数字" in invalid.text

    invalid_days = await client.post(
        "/planner/metrics",
        data={"week": "2026-W49", "workdays": "9"},
    )
    assert invalid_days.status_code == 422
    assert "工作天数必须在 0 到 7 之间" in invalid_days.text

    created = await client.post("/planner/entries", data=_entry_data("2026-11-30"))
    assert created.status_code == 303
    generated = await client.post("/summaries/generate-week", data={"week": "2026-W49"})
    assert generated.status_code == 303
    detail = await client.get(generated.headers["location"])
    assert detail.status_code == 200
    assert "80.34 kg" in detail.text
    assert "860 km" in detail.text
    assert "工作天数: 5 天" in detail.text


async def test_planner_write_redirects_preserve_tag_filter(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/planner/entries",
        data={**_entry_data("2026-12-01", "带筛选"), "week": "2026-W49", "tag": "work"},
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/planner?week=2026-W49&tag=work"

    page = await client.get("/planner?week=2026-W49&tag=work")
    match = re.search(r"/planner/entries/(pe_[0-9a-f]+)/edit", page.text)
    assert match is not None
    entry_id = match.group(1)

    updated = await client.post(
        f"/planner/entries/{entry_id}/edit",
        data={
            **_entry_data("2026-12-02", "更新"),
            "week": "2026-W49",
            "tag": "work",
        },
    )
    assert updated.status_code == 303
    assert updated.headers["location"] == "/planner?week=2026-W49&tag=work"

    deleted = await client.post(
        f"/planner/entries/{entry_id}/delete",
        data={"week": "2026-W49", "tag": "work"},
    )
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/planner?week=2026-W49&tag=work"


async def test_planner_accepts_slash_and_legacy_tag_fields(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/planner/entries",
        data={
            "entry_date": "2026-12-01",
            "tag_input": "生活/开发",
            "start_time": "",
            "end_time": "",
            "content": "生活卡片",
        },
    )
    assert created.status_code == 303
    legacy = await client.post(
        "/planner/entries",
        data={
            "entry_date": "2026-12-02",
            "tag_level": "work",
            "subtag": "项目A",
            "start_time": "",
            "end_time": "",
            "content": "旧字段卡片",
        },
    )
    assert legacy.status_code == 303
    page = await client.get("/planner?week=2026-W49")
    assert "生活/开发" in page.text
    assert "工作/项目A" in page.text
    assert 'data-tag="life/开发"' in page.text


async def test_planner_form_widgets_and_midnight_end(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/planner/entries",
        data={
            "entry_date": "2026-12-01",
            "tag_input": "工作/项目A",
            "start_time": "23:30",
            "end_time": "24:00",
            "content": "深夜卡片",
        },
    )
    assert created.status_code == 303
    page = await client.get("/planner?week=2026-W49")
    assert "23:30–24:00" in page.text
    assert "data-sidebar-toggle" in page.text
    assert "data-date-picker" in page.text
    assert "data-time-grid" in page.text
    assert "data-date-trigger" in page.text
    assert "data-time-trigger" in page.text
    assert "data-date-popover" in page.text
    assert "data-time-popover" in page.text
    assert "data-tag-chips" in page.text
    assert "data-planner-entry-form" in page.text
    assert 'class="tag-pick"' in page.text
    assert 'data-tag-pick="工作/项目A"' in page.text
    assert "/static/planner_form.js" in page.text

    match = re.search(r"/planner/entries/(pe_[0-9a-f]+)/edit", page.text)
    assert match is not None
    edit = await client.get(f"/planner/entries/{match.group(1)}/edit")
    assert edit.status_code == 200
    assert 'data-raw-value="24:00"' in edit.text
    assert "/static/planner_form.js" in edit.text


async def test_planner_move_entry_endpoint(client: httpx.AsyncClient) -> None:
    created = await client.post("/planner/entries", data=_entry_data("2026-12-01"))
    assert created.status_code == 303
    page = await client.get("/planner?week=2026-W49")
    match = re.search(r"/planner/entries/(pe_[0-9a-f]+)/edit", page.text)
    assert match is not None
    entry_id = match.group(1)

    moved = await client.post(
        f"/planner/entries/{entry_id}/move",
        json={"entry_date": "2026-12-03"},
    )
    assert moved.status_code == 200, moved.text
    payload = moved.json()["entry"]
    assert payload["entry_date"] == "2026-12-03"
    assert payload["tag"] == "work/项目A"
    page = await client.get("/planner?week=2026-W49")
    assert 'data-entry-date="2026-12-03"' in page.text

    invalid = await client.post(
        f"/planner/entries/{entry_id}/move",
        json={"entry_date": "2026-12-99"},
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_date"

    missing = await client.post(
        "/planner/entries/pe_missing/move",
        json={"entry_date": "2026-12-03"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "planner_entry_not_found"

    null_origin = await client.post(
        f"/planner/entries/{entry_id}/move",
        json={"entry_date": "2026-12-03"},
        headers={"Origin": "null"},
    )
    assert null_origin.status_code == 403
    assert null_origin.json()["error"]["code"] == "origin_invalid"


async def test_parent_summary_flow_with_rule_fallback(client: httpx.AsyncClient) -> None:
    ids = await _seed_weeks(client, ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"])
    summaries = await client.get("/summaries")
    assert summaries.status_code == 200
    assert "可以建立父总结" in summaries.text
    assert "2026年11月" in summaries.text

    plan = await client.get(f"/summaries/{ids[0]}/create-parent")
    assert plan.status_code == 200
    assert 'name="start_id"' in plan.text
    assert 'name="end_id"' in plan.text
    assert 'type="checkbox"' not in plan.text
    assert "确认创建" in plan.text

    created = await client.post(
        f"/summaries/{ids[0]}/create-parent",
        data={"start_id": ids[0], "end_id": ids[-1]},
    )
    assert created.status_code == 303, created.text
    parent_id = created.headers["location"].rsplit("/", 1)[-1]

    detail = await client.get(f"/summaries/{parent_id}")
    assert detail.status_code == 200
    assert "规则汇总" in detail.text
    assert "子总结" in detail.text
    assert "2026-W45 周总结" in detail.text
    assert "2026-11-02 ~ 2026-11-29" in detail.text

    roots = await client.get("/summaries")
    assert "2026年11月总结" in roots.text
    assert "2026-W45 周总结" not in roots.text


async def test_append_requires_ai_then_merges_with_fake_ai(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed_weeks(client, ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"])
    created = await client.post(
        f"/summaries/{ids[0]}/create-parent",
        data={"start_id": ids[0], "end_id": ids[-1]},
    )
    assert created.status_code == 303
    parent_id = created.headers["location"].rsplit("/", 1)[-1]

    generated = await client.post("/planner/entries", data=_entry_data("2026-10-26", "W44 内容"))
    assert generated.status_code == 303
    child = await client.post("/summaries/generate-week", data={"week": "2026-W44"})
    assert child.status_code == 303
    child_id = child.headers["location"].rsplit("/", 1)[-1]

    append_page = await client.get(f"/summaries/{child_id}/append")
    assert append_page.status_code == 200
    assert "追加需要启用 AI" in append_page.text
    rejected = await client.post(f"/summaries/{child_id}/append", data={"parent_id": parent_id})
    assert rejected.status_code == 422
    assert "追加需要启用 AI" in rejected.text

    class FakeAI:
        model = "fake"

        async def summarize(self, *, system: str, prompt: str) -> str:
            assert "现有父总结正文" in prompt
            assert "W44 内容" in prompt
            return "## 工作\n\n### 项目A\n\n合并后的 W44 内容。"

    import task_center.api.app as app_module

    monkeypatch.setattr(app_module, "build_parent_ai", lambda cfg: FakeAI())
    merged = await client.post(f"/summaries/{child_id}/append", data={"parent_id": parent_id})
    assert merged.status_code == 303, merged.text
    detail = await client.get(f"/summaries/{parent_id}")
    assert "合并后的 W44 内容" in detail.text
    assert "2026-10-26 ~ 2026-11-29" in detail.text
    roots = await client.get("/summaries")
    assert f"/summaries/{child_id}" not in roots.text


async def test_standalone_summary(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/summaries/new",
        data={
            "title": "2025年总结",
            "period_start": "2025-01-01",
            "period_end": "2025-12-31",
            "content": "# 2025\n\n## 工作\n\n- 完成",
        },
    )
    assert response.status_code == 303
    detail = await client.get(response.headers["location"])
    assert detail.status_code == 200
    assert "2025年总结" in detail.text
    assert "手动" in detail.text
    assert "完成" in detail.text

    too_short = await client.post(
        "/summaries/new",
        data={
            "title": "太短",
            "period_start": "2026-01-01",
            "period_end": "2026-01-03",
            "content": "",
        },
    )
    assert too_short.status_code == 422
    assert "至少为 7 天" in too_short.text


async def test_auto_previous_week_summary(client: httpx.AsyncClient) -> None:
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    previous = week_start(today) - timedelta(days=7)
    response = await client.post("/planner/entries", data=_entry_data(previous.isoformat()))
    assert response.status_code == 303
    page = await client.get("/summaries")
    assert page.status_code == 200
    label = week_label(previous)
    assert label in page.text
    again = await client.get("/summaries")
    assert again.text.count(label) >= 1


async def test_planner_routes_require_login_then_allow_all_pages(config) -> None:
    application = create_app(replace(config, safe_mode=True))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as anonymous:
            for path in ("/planner", "/summaries", "/tasks"):
                response = await anonymous.get(path, follow_redirects=False)
                assert response.status_code == 303, path
                assert response.headers["location"] == f"/login?next={path}"
        async with authed_client(application) as logged_in:
            for path in ("/planner", "/summaries", "/tasks"):
                response = await logged_in.get(path)
                assert response.status_code == 200, path
            page = await logged_in.get("/planner")
            assert "周计划" in page.text
            created = await logged_in.post("/planner/entries", data=_entry_data("2026-12-01"))
            assert created.status_code == 303
            assert (await logged_in.get("/tasks")).status_code == 200


async def test_null_origin_rejected_for_planner(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/planner/entries",
        data=_entry_data("2026-12-01"),
        headers={"Origin": "null"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_invalid"


async def test_invalid_dates_return_422(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/planner/entries",
        data={
            "entry_date": "",
            "tag_input": "工作",
            "start_time": "",
            "end_time": "",
            "content": "x",
        },
    )
    assert response.status_code == 422
    summary = await client.post(
        "/summaries/new",
        data={
            "title": "坏日期",
            "period_start": "",
            "period_end": "2026-01-31",
            "content": "",
        },
    )
    assert summary.status_code == 422
