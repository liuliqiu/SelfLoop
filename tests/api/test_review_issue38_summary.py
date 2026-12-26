"""Issue #38: regenerate material summary entry (page + API) and stale notice."""

from __future__ import annotations

import json

import httpx

from task_center.ai_gateway import AIGateway
from task_center.ai_provider import MockProvider
from task_center.config import AiConfig
from task_center.services import (
    access,
    periods,
    planner,
    review_process,
)
from task_center.services.planner import local_today
from task_center.weekutil import week_label, week_start


def _ai_config() -> AiConfig:
    return AiConfig(
        enabled=True,
        provider="mock",
        model="mock-model",
        budget_usd=10.0,
        rate_limit_per_minute=120,
    )


def _gateway(db, provider: MockProvider) -> AIGateway:
    return AIGateway(_ai_config(), db=db, provider_factory=lambda _profile: provider)


def _payload(reply: str) -> str:
    return json.dumps({"reply": reply, "sections": []}, ensure_ascii=False)


async def test_workbench_regenerate_material_summary_page_and_api(
    client: httpx.AsyncClient, app
) -> None:
    tc = app.state.tc
    admin = await access.ensure_default_admin(tc.database)
    today = local_today(tc.config)
    current_week = week_label(week_start(today))
    card = await planner.create_entry(
        tc.database,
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
    page = await client.get(f"/periods/week/{current_week}")
    assert page.status_code == 200
    html = page.text
    assert "重新汇总材料" in html
    assert "data-regenerate-material-summary" in html
    assert f"/periods/week/{current_week}/review/summary/regenerate" in html
    assert 'data-generated-by="rule"' in html
    assert "data-material-stale-notice" not in html

    # Add normal conversation history (rule fallback when AI is not configured).
    sent = await client.post(
        f"/periods/week/{current_week}/review/messages",
        data={"message": "我实际也补了测试"},
        follow_redirects=False,
    )
    assert sent.status_code == 303

    # External material change => stale notice + stale marker on old summary.
    await planner.update_entry(
        tc.database,
        str(card["id"]),
        entry_date=today.isoformat(),
        tag="work",
        start_time=None,
        end_time=None,
        content="本周完成的卡片（已更新）",
        actor=admin,
    )
    stale_page = await client.get(f"/periods/week/{current_week}")
    assert stale_page.status_code == 200
    assert "data-material-stale-notice" in stale_page.text
    assert "基于旧材料" in stale_page.text
    assert 'data-stale="1"' in stale_page.text

    period = await periods.get_period_by_key(
        tc.database, "week", current_week, actor=admin, owner_id=admin.id
    )
    assert period is not None
    period_id = str(period.id)

    # Regenerate via page route with injected AI gateway.
    provider = MockProvider([_payload("本周材料汇总：\n- 页面入口重新整理的主线。")])
    tc.ai_gateway = _gateway(tc.database, provider)
    regenerated = await client.post(
        f"/periods/week/{current_week}/review/summary/regenerate", follow_redirects=False
    )
    assert regenerated.status_code == 303
    assert "done=summary_regenerated" in regenerated.headers["location"]
    after = await client.get(regenerated.headers["location"])
    assert after.status_code == 200
    assert "页面入口重新整理的主线" in after.text
    # Material itself is no longer behind the latest revision; old draft/gaps
    # may still be stale until the next AI draft update.
    assert "材料相比上次汇总已有变化" not in after.text
    assert "我实际也补了测试" in after.text
    assert "本周完成的卡片（已更新）" in after.text
    process = await review_process.get_process_for_period(
        tc.database, period_id, actor=admin, owner_id=admin.id
    )
    assert process is not None
    state = process["state"]
    summary_messages = [m for m in state["messages"] if m.get("kind") == "material_summary"]
    assert len(summary_messages) == 1
    assert summary_messages[0]["generated_by"] == "ai"
    assert summary_messages[0]["prompt"] == "review.chat@v2"
    assert summary_messages[0]["based_on_revision"] == state["material_revision"]
    assert state["material_summary_history"][-1]["generated_by"] == "rule"
    assert any(m.get("content") == "我实际也补了测试" for m in state["messages"])
    assert len(provider.calls) == 1

    # Regenerate via JSON API route (preserves normal history again).
    api_provider = MockProvider([_payload("本周材料汇总：\n- API 入口再次汇总。")])
    tc.ai_gateway = _gateway(tc.database, api_provider)
    csrf = client.headers.get("X-CSRF-Token", "")
    assert csrf
    api_regen = await client.post(
        f"/api/v1/periods/{period_id}/review/summary/regenerate",
        headers={"X-CSRF-Token": csrf},
    )
    assert api_regen.status_code == 200, api_regen.text
    payload = api_regen.json()
    assert payload["generated_by"] == "ai"
    assert payload["fallback"] is False
    assert "API 入口再次汇总" in payload["summary"]
    assert payload["message"]["kind"] == "material_summary"
    assert payload["message"]["based_on_revision"] == payload["material_revision"]["id"]
    api_state = payload["state"]
    assert len(api_state["material_summary_history"]) == 2
    assert any(m.get("content") == "我实际也补了测试" for m in api_state["messages"])
    assert len([m for m in api_state["messages"] if m.get("kind") == "material_summary"]) == 1

    # Materials API exposes the structured digest and current revision id.
    materials_resp = await client.get(f"/api/v1/periods/{period_id}/materials")
    assert materials_resp.status_code == 200
    materials_data = materials_resp.json()
    assert materials_data["materials"]["digest"]["schema"] == "material_digest.v1"
    assert (
        materials_data["material_digest"]["meta"]["revision_id"] == (api_state["material_revision"])
    )
    item = materials_data["materials"]["categories"][0]["items"][0]
    assert item["snapshot_revision"] == api_state["material_revision"]
    assert item["content_hash"]

    # CSRF is still required on the regenerate route.
    csrf_header = client.headers.pop("X-CSRF-Token", None)
    assert csrf_header
    try:
        missing_csrf = await client.post(f"/api/v1/periods/{period_id}/review/summary/regenerate")
        assert missing_csrf.status_code == 403
    finally:
        client.headers["X-CSRF-Token"] = csrf_header
