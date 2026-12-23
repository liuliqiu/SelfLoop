"""AI usage/cost aggregation tests (owner-scoped, read-only, no provider calls)."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import init_project
from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, ai_usage, auth
from task_center.storage.db import Database
from task_center.storage.models import AiInvocation


@pytest.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _row(
    owner_id: str,
    *,
    created_at: str,
    profile: str = "default",
    model: str = "mock-model",
    status: str = "ok",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cost_usd: float = 0.001,
    actor_id: str | None = None,
) -> AiInvocation:
    rid = f"aiinv_{secrets.token_hex(6)}"
    return AiInvocation(
        id=rid,
        owner_id=owner_id,
        actor_id=actor_id or owner_id,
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
        created_at=created_at,
    )


async def _insert(db: Database, rows: list[AiInvocation]) -> None:
    async with db.write_lock, db.session() as session:
        session.add_all(rows)
        await session.commit()


async def _actors(db: Database) -> tuple[Any, Any, Any]:
    admin = await access.ensure_default_admin(db)
    alice_row = await auth.create_user(db, name="alice", password="pw-alice")
    bob_row = await auth.create_user(db, name="bob", password="pw-bob")
    alice = auth.auth_user(await auth.get_user(db, alice_row["id"]))
    bob = auth.auth_user(await auth.get_user(db, bob_row["id"]))
    return admin, alice, bob


def _ai_config(budget_usd: float = 10.0):
    from task_center.config import AiConfig

    return AiConfig(enabled=True, provider="mock", model="mock-model", budget_usd=budget_usd)


async def test_aggregate_calls_tokens_cost_and_splits(database) -> None:
    admin, _alice, _bob = await _actors(database)
    await _insert(
        database,
        [
            _row(
                admin.id,
                created_at="2026-12-05T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                status="ok",
                input_tokens=100,
                output_tokens=50,
                cost_usd=0.001,
            ),
            _row(
                admin.id,
                created_at="2026-12-06T02:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                status="fallback",
                input_tokens=200,
                output_tokens=100,
                cost_usd=0.002,
            ),
            _row(
                admin.id,
                created_at="2026-12-07T02:00:00.000000+00:00",
                profile="strong",
                model="gpt-big",
                status="error",
                input_tokens=0,
                output_tokens=0,
                cost_usd=0.0,
            ),
            _row(
                admin.id,
                created_at="2026-12-08T02:00:00.000000+00:00",
                profile="strong",
                model="gpt-big",
                status="ok",
                input_tokens=400,
                output_tokens=200,
                cost_usd=0.004,
            ),
            # Different month: must be excluded from 2026-12.
            _row(
                admin.id,
                created_at="2026-11-30T10:00:00.000000+00:00",
                profile="cheap",
                model="gpt-mini",
                status="ok",
                input_tokens=999,
                output_tokens=999,
                cost_usd=0.999,
            ),
        ],
    )
    data = await ai_usage.ai_usage(
        database, actor=admin, month="2026-12", ai_config=_ai_config(10.0)
    )
    assert data["month"] == "2026-12"
    assert data["period"] == {"month": "2026-12", "start": "2026-12-01", "end": "2026-12-31"}
    assert data["calls"] == 4
    assert data["succeeded"] == 2
    assert data["fallback"] == 1
    assert data["failed"] == 1
    assert data["status_counts"] == {"error": 1, "fallback": 1, "ok": 2}
    assert data["tokens"] == {"input": 700, "output": 350, "total": 1050}
    assert data["cost_usd"] == pytest.approx(0.007)
    assert data["budget_usd"] == 10.0
    assert data["remaining_usd"] == pytest.approx(9.993)
    assert data["percent"] == pytest.approx(0.07)
    assert data["status"] == "ok"
    assert data["warning"] == ""
    profiles = {item["profile"]: item for item in data["by_profile"]}
    assert set(profiles) == {"cheap", "strong"}
    assert profiles["cheap"]["calls"] == 2
    assert profiles["cheap"]["cost_usd"] == pytest.approx(0.003)
    assert profiles["cheap"]["succeeded"] == 1
    assert profiles["cheap"]["fallback"] == 1
    assert profiles["strong"]["calls"] == 2
    assert profiles["strong"]["failed"] == 1
    models = {item["model"]: item for item in data["by_model"]}
    assert set(models) == {"gpt-mini", "gpt-big"}
    assert models["gpt-mini"]["calls"] == 2
    assert models["gpt-mini"]["total_tokens"] == 450
    assert models["gpt-big"]["cost_usd"] == pytest.approx(0.004)
    days = [item["date"] for item in data["by_day"]]
    assert days == ["2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"]


async def test_owner_isolation_and_read_only(database) -> None:
    _admin, alice, bob = await _actors(database)
    await _insert(
        database,
        [
            _row(alice.id, created_at="2026-12-05T02:00:00.000000+00:00", cost_usd=0.5),
            _row(bob.id, created_at="2026-12-05T02:00:00.000000+00:00", cost_usd=0.25),
        ],
    )
    alice_data = await ai_usage.ai_usage(
        database, actor=alice, month="2026-12", ai_config=_ai_config(10.0)
    )
    assert alice_data["calls"] == 1
    assert alice_data["cost_usd"] == pytest.approx(0.5)
    bob_data = await ai_usage.ai_usage(
        database, actor=bob, month="2026-12", ai_config=_ai_config(10.0)
    )
    assert bob_data["calls"] == 1
    assert bob_data["cost_usd"] == pytest.approx(0.25)
    # Alice cannot peek at Bob's space.
    with pytest.raises(NotFoundError):
        await ai_usage.ai_usage(database, actor=alice, owner_id=bob.id, month="2026-12")
    # Aggregation does not write rows.
    rows = await ai_usage.ai_usage(database, actor=alice, month="2025-01")
    assert rows["calls"] == 0
    assert rows["by_profile"] == []
    assert rows["by_model"] == []
    assert rows["by_day"] == []
    assert rows["cost_usd"] == 0.0


@pytest.mark.parametrize(
    ("cost", "budget", "status", "remaining", "percent"),
    [
        (0.0, 10.0, "ok", 10.0, 0.0),
        (7.9, 10.0, "ok", 2.1, 79.0),
        (8.0, 10.0, "warning", 2.0, 80.0),
        (10.0, 10.0, "over", 0.0, 100.0),
        (12.0, 10.0, "over", -2.0, 120.0),
        (1.0, 0.0, "unlimited", None, None),
    ],
)
def test_budget_thresholds(
    cost: float, budget: float, status: str, remaining: float | None, percent: float | None
) -> None:
    data = ai_usage.aggregate_usage(
        [{"status": "ok", "profile": "default", "model": "m", "cost_usd": cost}],
        month="2026-12",
        budget_usd=budget,
    )
    assert data["status"] == status
    if remaining is None:
        assert data["remaining_usd"] is None
    else:
        assert data["remaining_usd"] == pytest.approx(remaining)
    if percent is None:
        assert data["percent"] is None
    else:
        assert data["percent"] == pytest.approx(percent)
    assert bool(data["warning"]) is (status in {"warning", "over"})


def test_normalize_month_validation() -> None:
    current = ai_usage.normalize_month(None, tz_name="Asia/Shanghai")
    assert len(current) == 7 and current[4] == "-"
    for bad in ("2026-13", "2026-00", "2026-1", "abcd-ef", "2026-12-01", "1960-01"):
        with pytest.raises(ValidationError) as exc_info:
            ai_usage.normalize_month(bad)
        assert exc_info.value.status_code == 400
    start, end = ai_usage.month_bounds("2026-12", tz_name="Asia/Shanghai")
    assert (start.year, start.month, start.day) == (2026, 12, 1)
    assert (end.year, end.month, end.day) == (2027, 1, 1)


def test_cli_ai_usage_json_and_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = init_project(tmp_path)
    monkeypatch.setenv("TASK_CENTER_CONFIG", str(config_path))
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    runner = CliRunner()

    result = runner.invoke(cli.app, ["ai", "usage", "--month", "2026-12", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["month"] == "2026-12"
    assert payload["calls"] == 0
    assert payload["by_profile"] == []
    assert payload["budget_usd"] == 10.0

    text = runner.invoke(cli.app, ["ai", "usage", "--month", "2026-12"])
    assert text.exit_code == 0, text.output
    assert "AI 用量 2026-12" in text.output
    assert "调用 0 次" in text.output
    assert "花费" in text.output

    invalid = runner.invoke(cli.app, ["ai", "usage", "--month", "2026-13"])
    assert invalid.exit_code == 2
    assert "月份" in invalid.output
