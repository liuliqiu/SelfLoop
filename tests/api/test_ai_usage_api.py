"""AI usage dashboard API + /ai/audit page tests (no real provider calls)."""

from __future__ import annotations

import secrets

import httpx

from auth_helpers import authed_client, ensure_admin, login
from task_center.services import auth
from task_center.storage.models import AiInvocation
from task_center.timeutil import now_iso


def _row(
    owner_id: str,
    *,
    created_at: str | None = None,
    profile: str = "default",
    model: str = "mock-model",
    status: str = "ok",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cost_usd: float = 0.001,
) -> AiInvocation:
    return AiInvocation(
        id=f"aiinv_{secrets.token_hex(6)}",
        owner_id=owner_id,
        actor_id=owner_id,
        prompt_id="review.draft",
        prompt_version=1,
        profile=profile,
        provider="mock",
        model=model,
        status=status,
        error="",
        error_kind="",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        latency_ms=10,
        source_refs=[],
        created_at=created_at or now_iso(),
    )


async def _insert(app, rows: list[AiInvocation]) -> None:
    db = app.state.tc.database
    async with db.write_lock, db.session() as session:
        session.add_all(rows)
        await session.commit()


async def test_ai_usage_requires_login(app) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as anon:
        response = await anon.get("/api/v1/ai/usage")
        assert response.status_code == 401


async def test_ai_usage_api_empty_and_default_month(client: httpx.AsyncClient, app) -> None:
    response = await client.get("/api/v1/ai/usage")
    assert response.status_code == 200
    data = response.json()
    assert data["calls"] == 0
    assert data["tokens"] == {"input": 0, "output": 0, "total": 0}
    assert data["cost_usd"] == 0.0
    assert data["by_profile"] == []
    assert data["by_model"] == []
    assert data["budget_usd"] == app.state.tc.config.ai.budget_usd
    assert len(data["month"]) == 7
    assert data["owner_id"]

    explicit = await client.get("/api/v1/ai/usage", params={"month": "2025-01"})
    assert explicit.status_code == 200
    assert explicit.json()["month"] == "2025-01"
    assert explicit.json()["calls"] == 0


async def test_ai_usage_api_invalid_month_400(client: httpx.AsyncClient) -> None:
    for bad in ("2026-13", "2026-00", "not-a-month", "2026-1"):
        response = await client.get("/api/v1/ai/usage", params={"month": bad})
        assert response.status_code == 400, bad
        body = response.json()
        assert body["error"]["code"] == "invalid_month"


async def test_ai_usage_api_aggregates_owner_data(client: httpx.AsyncClient, app) -> None:
    admin = await ensure_admin(app)
    await _insert(
        app,
        [
            _row(
                admin["id"],
                created_at="2026-12-05T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                status="ok",
                input_tokens=100,
                output_tokens=50,
                cost_usd=1.0,
            ),
            _row(
                admin["id"],
                created_at="2026-12-06T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                status="fallback",
                input_tokens=200,
                output_tokens=100,
                cost_usd=2.0,
            ),
            _row(
                admin["id"],
                created_at="2026-12-07T02:00:00.000000+00:00",
                profile="strong",
                model="gpt-big",
                status="error",
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
            ),
            _row(
                admin["id"],
                created_at="2026-11-15T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                cost_usd=5.0,
            ),
        ],
    )
    response = await client.get("/api/v1/ai/usage", params={"month": "2026-12"})
    assert response.status_code == 200
    data = response.json()
    assert data["month"] == "2026-12"
    assert data["calls"] == 3
    assert data["succeeded"] == 1
    assert data["fallback"] == 1
    assert data["failed"] == 1
    assert data["tokens"] == {"input": 300, "output": 150, "total": 450}
    assert data["cost_usd"] == 3.0
    assert data["budget_usd"] == 10.0
    assert data["remaining_usd"] == 7.0
    assert data["percent"] == 30.0
    assert data["status"] == "ok"
    assert {item["profile"] for item in data["by_profile"]} == {"cheap", "strong"}
    assert {item["model"] for item in data["by_model"]} == {"gpt-mini", "gpt-big"}


async def test_ai_usage_api_owner_isolation(app) -> None:
    await ensure_admin(app)
    alice_row = await auth.create_user(app.state.tc.database, name="alice", password="pw-alice")
    bob_row = await auth.create_user(app.state.tc.database, name="bob", password="pw-bob")
    await _insert(
        app,
        [
            _row(alice_row["id"], created_at="2026-12-05T02:00:00.000000+00:00", cost_usd=1.0),
            _row(bob_row["id"], created_at="2026-12-05T02:00:00.000000+00:00", cost_usd=2.0),
        ],
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        await login(client, name="alice", password="pw-alice")
        own = await client.get("/api/v1/ai/usage", params={"month": "2026-12"})
        assert own.status_code == 200
        assert own.json()["calls"] == 1
        assert own.json()["cost_usd"] == 1.0
        # API is strictly scoped to the logged-in actor: owner_id cannot peek.
        other = await client.get(
            "/api/v1/ai/usage", params={"month": "2026-12", "owner_id": bob_row["id"]}
        )
        assert other.status_code == 200
        assert other.json()["owner_id"] == alice_row["id"]
        assert other.json()["calls"] == 1
        assert other.json()["cost_usd"] == 1.0

    # Admin does not bypass owner isolation either.
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765"
    ) as admin_client:
        await login(admin_client)
        admin_usage = await admin_client.get("/api/v1/ai/usage", params={"month": "2026-12"})
        assert admin_usage.status_code == 200
        assert admin_usage.json()["calls"] == 0
        intrude = await admin_client.get(
            "/api/v1/ai/usage", params={"month": "2026-12", "owner_id": alice_row["id"]}
        )
        assert intrude.status_code == 200
        assert intrude.json()["calls"] == 0


async def test_ai_usage_api_over_budget_warning(client: httpx.AsyncClient, app, config) -> None:
    from dataclasses import replace

    admin = await ensure_admin(app)
    # Configure a 1.0 USD budget on the live app state.
    app.state.tc.config = replace(
        app.state.tc.config,
        ai=replace(app.state.tc.config.ai, budget_usd=1.0),
    )
    await _insert(
        app,
        [_row(admin["id"], created_at="2026-12-05T02:00:00.000000+00:00", cost_usd=1.5)],
    )
    response = await client.get("/api/v1/ai/usage", params={"month": "2026-12"})
    assert response.status_code == 200
    data = response.json()
    assert data["budget_usd"] == 1.0
    assert data["remaining_usd"] == -0.5
    assert data["percent"] == 150.0
    assert data["status"] == "over"
    assert "超" in data["warning"]


async def test_ai_audit_page_usage_section_and_month_switch(client: httpx.AsyncClient, app) -> None:
    admin = await ensure_admin(app)
    await _insert(
        app,
        [
            _row(
                admin["id"],
                created_at="2026-12-05T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                cost_usd=0.25,
            ),
        ],
    )
    page = await client.get("/ai/audit", params={"month": "2026-12"})
    assert page.status_code == 200
    html = page.text
    assert "本月 AI 用量" in html
    assert "data-ai-usage" in html
    assert 'data-ai-usage-month="2026-12"' in html
    assert "gpt-mini" in html
    assert "cheap" in html
    assert "data-ai-usage-empty" not in html
    assert 'type="month"' in html

    # Month with no data shows the empty state.
    empty = await client.get("/ai/audit", params={"month": "2025-01"})
    assert empty.status_code == 200
    assert "data-ai-usage-empty" in empty.text
    assert "本月暂无 AI 调用" in empty.text
    assert "/settings/models" in empty.text


async def test_ai_audit_page_warning_and_owner_isolation(app, config) -> None:
    from dataclasses import replace
    from datetime import datetime
    from zoneinfo import ZoneInfo

    await ensure_admin(app)
    alice_row = await auth.create_user(app.state.tc.database, name="alice", password="pw-alice")
    bob_row = await auth.create_user(app.state.tc.database, name="bob", password="pw-bob")
    current = datetime.now(ZoneInfo("Asia/Shanghai"))
    month = f"{current.year:04d}-{current.month:02d}"
    app.state.tc.config = replace(
        app.state.tc.config,
        ai=replace(app.state.tc.config.ai, budget_usd=1.0),
    )
    await _insert(
        app,
        [
            _row(alice_row["id"], profile="cheap", model="alice-model", cost_usd=1.2),
            _row(bob_row["id"], profile="cheap", model="bob-model", cost_usd=0.1),
        ],
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        await login(client, name="alice", password="pw-alice")
        page = await client.get("/ai/audit")
        assert page.status_code == 200
        assert "alice-model" in page.text
        assert "bob-model" not in page.text
        assert "data-ai-usage-warning" in page.text
        assert "超预算" in page.text
        # Alice cannot view Bob's space via owner_id.
        denied = await client.get("/ai/audit", params={"owner_id": bob_row["id"]})
        assert denied.status_code == 404
    async with authed_client(app) as admin_client:
        admin_page = await admin_client.get("/ai/audit", params={"month": month})
        assert admin_page.status_code == 200
        assert "alice-model" not in admin_page.text
        assert "bob-model" not in admin_page.text
