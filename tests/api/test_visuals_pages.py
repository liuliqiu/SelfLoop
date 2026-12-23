from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from auth_helpers import authed_client
from task_center.api.app import create_app
from task_center.services import planner, planner_metrics, weekly_visuals
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)

WEEK_STARTS = [
    date(2026, 11, 2),
    date(2026, 11, 9),
    date(2026, 11, 16),
    date(2026, 11, 23),
    date(2026, 11, 30),
]
WEIGHTS = [80.44, 81.47, 81.65, 80.71, 80.34]
RUNS = [14.0, 12.0, 20.6, 11.0, 23.3]
COUNTS = [2, 2, 3, 2, 3]
STRENGTHS = [4, 2, 3, 1, 3]


async def _seed_visual_weeks(database: Database) -> None:
    from task_center.services import access

    owner = await access.ensure_default_admin(database)
    for index, start in enumerate(WEEK_STARTS):
        end = date.fromordinal(start.toordinal() + 6)
        content = (
            "## 本周数据\n\n"
            f"- 跑步里程: {RUNS[index]} km\n"
            f"- 跑步次数: {COUNTS[index]} 次\n"
            f"- 力量锻炼次数: {STRENGTHS[index]} 次\n"
        )
        async with database.write_lock, database.session() as session:
            session.add(
                PlannerSummary(
                    id=f"ps_visual_{index}",
                    owner_id=owner.id,
                    actor_id=owner.id,
                    title=f"2026-W{45 + index:02d} 周总结",
                    period_kind="week",
                    period_start=start.isoformat(),
                    period_end=end.isoformat(),
                    parent_id=None,
                    content=content,
                    source="cards",
                    meta={},
                    generated_at=now_iso(),
                    edited_at=None,
                    created_at=now_iso(),
                    updated_at=now_iso(),
                )
            )
            await session.commit()
        await planner_metrics.save_week_metrics(
            database,
            f"2026-W{45 + index:02d}",
            weight_kg=WEIGHTS[index],
            commute_km=860 if index == 4 else None,
            workdays=None,
        )
        await planner.create_entry(
            database,
            entry_date=start.isoformat(),
            tag="work/项目A",
            start_time="09:00",
            end_time="10:00",
            content="今日工作\n1. 完成目标",
        )


def _fake_output(config, spec):
    path = config.visuals.output_dir / spec.image_relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_1X1)
    cache_path = path.parent / ".cache.json"
    cache = {"version": 1, "images": {}}
    if cache_path.is_file():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["images"][spec.image_id] = {"hash": spec.cache_key}
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    return weekly_visuals.RenderResult(spec=spec)


async def _fake_render_specs(config, specs, *, force: bool = False):
    return [_fake_output(config, spec) for spec in specs]


async def test_visuals_page_shows_weeks_numbers_and_two_images(
    client: httpx.AsyncClient, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = app.state.tc.database
    await _seed_visual_weeks(database)
    monkeypatch.setattr(weekly_visuals, "render_specs", _fake_render_specs)

    page = await client.get("/visuals/weekly", params={"weeks": 5, "end": "2026-W49"})
    assert page.status_code == 200
    assert "周数据可视化" in page.text
    assert "最近 5 周" in page.text
    assert "2026-W45" in page.text
    assert "2026-W49" in page.text
    assert "80.34 kg" in page.text
    assert "23.3 km" in page.text
    assert "860 km" in page.text
    assert "体重 × 运动" in page.text
    assert "每周" in page.text
    assert "/visuals/image/2026-W49/window-combo.png" in page.text
    assert "/visuals/image/2026-W49/window-counts.png" in page.text
    assert "window-trend" not in page.text
    assert "体重趋势" not in page.text
    assert "week-counts" not in page.text
    assert "生成本周图" not in page.text
    assert "未记录" in page.text

    image = await client.get("/visuals/image/2026-W49/window-combo.png")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"


async def test_visuals_page_keeps_table_when_window_rendering_fails(
    client: httpx.AsyncClient, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_visual_weeks(app.state.tc.database)

    async def failing_render_specs(config, specs, *, force: bool = False):
        return [
            weekly_visuals.RenderResult(spec=spec, error="imagekit 目录不存在：/missing")
            for spec in specs
        ]

    monkeypatch.setattr(weekly_visuals, "render_specs", failing_render_specs)
    page = await client.get("/visuals/weekly", params={"weeks": 5, "end": "2026-W49"})
    assert page.status_code == 200
    assert "出图失败，页面仍显示数据" in page.text
    assert "imagekit 目录不存在" in page.text
    assert "80.34 kg" in page.text
    assert "2026-W49" in page.text


async def test_visuals_refresh_forces_rerender(
    client: httpx.AsyncClient, app, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_visual_weeks(app.state.tc.database)
    calls: list[tuple[str, bool]] = []

    async def recording_render_specs(config, specs, *, force: bool = False):
        calls.extend((spec.key, force) for spec in specs)
        return [_fake_output(config, spec) for spec in specs]

    monkeypatch.setattr(weekly_visuals, "render_specs", recording_render_specs)
    response = await client.post(
        "/visuals/refresh",
        data={"weeks": "5", "end": "2026-W49"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/visuals/weekly?weeks=5&end=2026-W49"
    assert calls == [
        ("window-combo", True),
        ("window-counts", True),
    ]


async def test_visuals_image_route_rejects_escape_and_non_png(
    client: httpx.AsyncClient, app
) -> None:
    root: Path = app.state.tc.config.visuals.output_dir
    (root / "2026-W49").mkdir(parents=True, exist_ok=True)
    (root / "2026-W49" / "ok.png").write_bytes(PNG_1X1)
    (root / "2026-W49" / "note.txt").write_text("x", encoding="utf-8")
    outside = root.parent / "outside.png"
    outside.write_bytes(PNG_1X1)

    assert (await client.get("/visuals/image/2026-W49/ok.png")).status_code == 200
    assert (await client.get("/visuals/image/2026-W49/note.txt")).status_code == 404
    escaped = await client.get("/visuals/image/..%2Foutside.png")
    assert escaped.status_code == 404


async def test_visuals_page_requires_login_and_tasks_stays_available(config) -> None:
    application = create_app(replace(config, safe_mode=True))
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as anonymous:
            denied = await anonymous.get("/visuals", follow_redirects=False)
            assert denied.status_code == 303
            assert denied.headers["location"] == "/login?next=/visuals"
        async with authed_client(application) as logged_in:
            page = await logged_in.get("/visuals")
            assert page.status_code == 200
            assert "可视化" in page.text
            assert (await logged_in.get("/tasks")).status_code == 200
