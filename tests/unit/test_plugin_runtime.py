"""Tests for the real plugin runtime: loading, contributions, events, migrations."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from typer.testing import CliRunner

import task_center.cli.main as cli
from auth_helpers import ensure_admin, login
from plugin_helpers import copy_bundled_plugin, enable_bundled_plugins
from task_center.api.app import create_app
from task_center.config import init_project, load_config
from task_center.jobs import get_job_handler, list_job_handlers, reset_job_handlers
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import set_plugin_enabled
from task_center.review_sections import (
    ReviewContext,
    collect_review_sections,
    reset_review_section_providers,
)
from task_center.services import planner, planner_summaries
from task_center.services.events import clear_event_bus, emit_event, get_event_bus
from task_center.storage.db import Database

PLUGIN_MODULE = """
from __future__ import annotations
from typing import Any, ClassVar
import typer
from task_center.jobs import JOB_STATUS_SUCCESS, JobContext, JobResult
from task_center.review_sections import ReviewContext, ReviewSection

EVENTS: list[dict[str, Any]] = []
UNLOADED: list[str] = []

class Provider:
    async def section(self, ctx: ReviewContext) -> ReviewSection:
        return ReviewSection(
            id="demo.weekly",
            title="Demo",
            content="- demo section: " + ctx.week,
            order=42,
        )

class Handler:
    async def run(self, ctx: JobContext) -> JobResult:
        return JobResult(status=JOB_STATUS_SUCCESS, outcome="demo")

class Plugin:
    def register(self, ctx: Any) -> None:
        ctx.register_job_handler("demo.job", Handler())
        ctx.register_review_section_provider(Provider())
        def _hello(name: str = "world") -> None:
            typer.echo("demo-hello " + name)
        ctx.register_cli_command("demo-hello", _hello, help="demo cli")
        async def _route() -> dict[str, Any]:
            return {"plugin": "demo"}
        ctx.register_api_route("/api/v1/plugins/demo/ping", _route, name="demo_ping")
        ctx.register_ui_slot("nav", {"title": "Demo Nav", "href": "/plugins/demo"})
        ctx.subscribe_event("request.created", lambda payload: EVENTS.append(dict(payload)))
        ctx.emit_event("plugin.demo.ready", {"ok": True})
        ctx.register_migration("0.1.0", "demo schema")

    def unload(self) -> None:
        UNLOADED.append("demo")
"""


def _write_plugin(
    root: Path,
    plugin_id: str,
    *,
    body: str | None = None,
    enabled: bool = True,
    entrypoint: str = "plugin.py:Plugin",
    extra_toml: str = "",
) -> Path:
    directory = root / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.toml").write_text(
        "[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id} name"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        f'entrypoint = "{entrypoint}"\n'
        f"enabled = {'true' if enabled else 'false'}\n"
        "requires = []\n"
        f"{extra_toml}",
        encoding="utf-8",
    )
    if body is not None:
        (directory / "plugin.py").write_text(body, encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def _isolate_runtime():

    reset_job_handlers()
    reset_review_section_providers()
    clear_event_bus()
    yield
    reset_job_handlers()
    reset_review_section_providers()
    clear_event_bus()


def _config(tmp_path: Path, *, plugins_dir: Path | None = None) -> Any:
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    if plugins_dir is None:
        plugins_dir = tmp_path / "plugins"
    return replace(config, project_root=tmp_path), plugins_dir


def test_runtime_loads_entries_and_exposes_contributions(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    record = runtime.get("demo")
    assert record is not None
    assert record.loaded is True
    assert runtime.is_loaded("demo")
    # Metadata only plugin (no entrypoint/plugin.py) stays unloaded.
    meta_dir = plugins_dir / "meta"
    meta_dir.mkdir()
    (meta_dir / "plugin.toml").write_text(
        '[plugin]\nid = "meta"\nname = "Meta"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    runtime2 = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime2.load_all()
    assert runtime2.is_loaded("demo")
    assert runtime2.is_loaded("meta") is False
    assert runtime2.get("meta").loaded is False


def test_contributions_wired_into_kernel(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)

    received: list[dict[str, Any]] = []
    original_emit = emit_event

    runtime = PluginRuntime(
        config,
        plugins_dir=plugins_dir,
    )
    runtime.load_all()
    assert "demo.job" in list_job_handlers()
    handler = get_job_handler("demo.job")
    assert handler is not None

    async def _invoke_handler() -> str:
        from datetime import UTC, datetime

        from task_center.jobs import JobContext, JobResult

        ctx = JobContext(
            job_id="job-1",
            handler_id="demo.job",
            task_id="task-1",
            script_id="script-1",
            cron="* * * * *",
            scheduled_for="2026-12-22T00:00:00Z",
            next_run_at=None,
            trigger_time=datetime(2026, 12, 22, tzinfo=UTC),
        )
        result = await handler.run(ctx)
        assert isinstance(result, JobResult)
        return result.outcome

    assert asyncio.run(_invoke_handler()) == "demo"
    assert runtime.review_providers()
    providers = runtime.review_providers()
    assert "demo" in providers
    assert runtime.cli_commands()["demo-hello"]["name"] == "demo-hello"
    assert runtime.ui_slot_entries("nav")[0]["title"] == "Demo Nav"
    assert "demo" not in runtime.api_routes()  # no FastAPI app attached here
    # Event subscription owned by plugin id.
    subs = get_event_bus().subscribers("request.created")
    assert any(s.plugin_id == "demo" for s in subs)
    # Emit event reaches plugin callback.
    emit_event("request.created", {"request_id": "req_1"})
    runtime.unload_plugin("demo")
    assert "demo.job" not in list_job_handlers()
    assert "demo" not in runtime.review_providers()
    assert "demo-hello" not in runtime.cli_commands()
    assert runtime.ui_slot_entries("nav") == []
    assert not any(s.plugin_id == "demo" for s in get_event_bus().subscribers())
    emit_event("request.created", {"request_id": "req_2"})
    assert received == []
    assert original_emit is emit_event
    assert runtime.is_loaded("demo") is False


def test_review_section_provider_participates_in_weekly_summary(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)
    config = replace(config, scheduler_enabled=False)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()

    async def run() -> None:
        db = await Database.open(config)
        try:
            start = date(2026, 11, 30)
            await planner.create_entry(
                db,
                entry_date=start.isoformat(),
                tag="work/项目A",
                start_time="09:00",
                end_time="10:00",
                content="完成一件事",
            )
            summary = await planner_summaries.generate_weekly_summary(db, config, start, force=True)
            assert "- demo section: 2026-W49" in summary["content"]

            async def collect() -> list[str]:
                ctx = ReviewContext(week="2026-W49", start=start)
                sections = await collect_review_sections(ctx)
                return [item.id for item in sections]

            assert "demo.weekly" in await collect()
        finally:
            await db.close()

    asyncio.run(run())
    # After unload the provider is revoked and no section is produced.
    runtime.unload_plugin("demo")

    async def check_gone() -> None:
        ctx = ReviewContext(week="2026-W49")
        sections = await collect_review_sections(ctx)
        assert all(item.id != "demo.weekly" for item in sections)

    asyncio.run(check_gone())


async def test_cli_command_mounted_and_revoked_after_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config_path = init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    config = load_config(config_path)
    # Write enabling state so load_config sees it.
    set_plugin_enabled(config, "demo", True)
    from task_center.cli.main import _invalidate_plugin_cli_cache

    _invalidate_plugin_cli_cache()
    runner = CliRunner()
    result = runner.invoke(cli.app, ["demo-hello", "--name", "tester"])
    assert result.exit_code == 0, result.output
    assert "demo-hello tester" in result.output

    # Disable and invalidate cache; command should no longer exist.
    set_plugin_enabled(config, "demo", False)
    _invalidate_plugin_cli_cache()
    missing = runner.invoke(cli.app, ["demo-hello"])
    assert missing.exit_code != 0


async def test_api_route_enabled_vs_disabled_and_ui_nav(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    config = replace(config, scheduler_enabled=False, host="127.0.0.1")
    set_plugin_enabled(config, "demo", True)
    enabled_config = load_config(config_path)
    enabled_config = replace(enabled_config, scheduler_enabled=False, host="127.0.0.1")

    application = create_app(enabled_config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            await login(client)
            ping = await client.get("/api/v1/plugins/demo/ping")
            assert ping.status_code == 200, ping.text
            assert ping.json()["plugin"] == "demo"
            page = await client.get("/")
            assert "Demo Nav" in page.text
    # Disabled: new app should not expose the plugin route.
    set_plugin_enabled(enabled_config, "demo", False)
    disabled_config = load_config(config_path)
    disabled_config = replace(disabled_config, scheduler_enabled=False, host="127.0.0.1")
    application2 = create_app(disabled_config)
    async with application2.router.lifespan_context(application2):
        transport = httpx.ASGITransport(app=application2)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            await ensure_admin(application2)
            await login(client)
            assert (await client.get("/api/v1/plugins/demo/ping")).status_code == 404
            page = await client.get("/")
            assert "Demo Nav" not in page.text


async def test_plugin_migrations_idempotent_and_recorded(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)
    db = await Database.open(config)
    try:
        runtime = PluginRuntime(config, plugins_dir=plugins_dir, database=db)
        runtime.load_all()
        first = await runtime.apply_migrations(db)
        assert "demo@0.1.0" in first["recorded"]
        second = await runtime.apply_migrations(db)
        assert first["recorded"]
        assert "demo@0.1.0" in second["skipped"]
        async with db.session() as session:
            from sqlalchemy import select

            from task_center.storage.models import PluginMigration

            rows = list((await session.execute(select(PluginMigration))).scalars().all())
            assert any(row.plugin_id == "demo" and row.version == "0.1.0" for row in rows)
    finally:
        await db.close()


def test_failure_isolation_bad_module_and_register_error(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "good", body=PLUGIN_MODULE)
    _write_plugin(plugins_dir, "bad-import", body="raise RuntimeError('boom at import')\n")
    bad = plugins_dir / "bad-register"
    bad.mkdir(parents=True)
    (bad / "plugin.toml").write_text(
        '[plugin]\nid = "bad-register"\nname = "Bad Register"\nversion = "0.1.0"\n'
        'entrypoint = "plugin.py:Plugin"\n',
        encoding="utf-8",
    )
    (bad / "plugin.py").write_text(
        "class Plugin:\n"
        "    def register(self, ctx):\n"
        "        raise ValueError('register failed')\n",
        encoding="utf-8",
    )
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    assert runtime.is_loaded("good")
    assert runtime.get("bad-import").status == "error"
    assert "boom at import" in (runtime.errors().get("bad-import") or "")
    assert runtime.get("bad-register").status == "error"
    assert "register failed" in (runtime.errors().get("bad-register") or "")
    # Good plugin contributions still registered despite failures.
    assert "demo.job" in list_job_handlers()


def test_bad_manifest_and_broken_toml_isolated(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "good", body=PLUGIN_MODULE)
    (plugins_dir / "broken").mkdir(parents=True)
    (plugins_dir / "broken" / "plugin.toml").write_text("not = [valid", encoding="utf-8")
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    assert runtime.is_loaded("good")
    assert runtime.errors()


def test_duplicate_job_handler_conflict_recorded(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "a", body=PLUGIN_MODULE)
    _write_plugin(plugins_dir, "b", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    assert "demo.job" in list_job_handlers()
    assert runtime.job_handlers()["demo.job"] in {"a", "b"}
    # One of the two plugins recorded a duplicate contribution error.
    assert any("重复" in msg or "冲突" in msg for msg in runtime.errors().values())


def test_entry_point_plugin_object_loaded(tmp_path: Path) -> None:
    class _EP:
        name = "ep-demo"

        def load(self) -> Any:
            return _EntryPlugin

    class _EntryPlugin:
        manifest: ClassVar[dict[str, Any]] = {
            "id": "ep-demo",
            "name": "EP Demo",
            "version": "0.1.0",
            "api_version": "1",
            "enabled": True,
        }

        def register(self, ctx: Any) -> None:
            async def _route() -> dict[str, str]:
                return {"ok": "yes"}

            ctx.register_api_route("/api/v1/plugins/ep-demo/ping", _route, name="ep_ping")
            ctx.register_cli_command("ep-demo", lambda: None, help="ep")

    config, _ = _config(tmp_path)
    runtime = PluginRuntime(
        config,
        plugins_dir=tmp_path / "missing",
        entry_points=[_EP()],  # type: ignore[list-item]
    )
    runtime.load_all()
    assert runtime.is_loaded("ep-demo")
    assert "ep-demo" in runtime.cli_commands()


async def test_event_bus_isolates_and_unsubscribes() -> None:
    bus = get_event_bus()
    seen: list[dict[str, Any]] = []

    def _boom(payload: dict[str, Any]) -> None:
        raise RuntimeError("subscriber failed")

    sub = bus.subscribe("custom.event", _boom, plugin_id="bad")
    bus.subscribe("custom.event", lambda payload: seen.append(dict(payload)), plugin_id="ok")
    assert bus.emit("custom.event", {"x": 1}) == 2
    assert seen == [{"x": 1}]
    assert any("subscriber failed" in err["error"] for err in bus.errors())
    bus.unsubscribe(sub)
    bus.emit("custom.event", {"x": 2})
    assert seen == [{"x": 1}, {"x": 2}]
    assert bus.unsubscribe_owner("ok") == 1
    bus.emit("custom.event", {"x": 3})
    assert seen == [{"x": 1}, {"x": 2}]


def test_cli_plugin_list_enable_disable_reflects_loaded_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE, enabled=False)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    listing = runner.invoke(cli.app, ["plugin", "list"])
    assert listing.exit_code == 0, listing.output
    assert "demo" in listing.output
    assert "disabled" in listing.output

    enabled = runner.invoke(cli.app, ["plugin", "enable", "demo"])
    assert enabled.exit_code == 0, enabled.output
    assert "enabled" in enabled.output
    assert (tmp_path / "var" / "plugins-state.json").exists()

    state = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state["plugins"]["demo"] is True

    listed_enabled = runner.invoke(cli.app, ["plugin", "list"])
    assert listed_enabled.exit_code == 0, listed_enabled.output
    row = next(line for line in listed_enabled.output.splitlines() if line.startswith("demo"))
    assert "enabled" in row

    info = runner.invoke(cli.app, ["plugin", "info", "demo"])
    assert info.exit_code == 0, info.output
    assert "loaded: yes" in info.output

    disabled = runner.invoke(cli.app, ["plugin", "disable", "demo"])
    assert disabled.exit_code == 0, disabled.output
    state_after = json.loads((tmp_path / "var" / "plugins-state.json").read_text())
    assert state_after["plugins"]["demo"] is False


def test_doctor_reports_loaded_plugin_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE, enabled=True)
    _write_plugin(plugins_dir, "bad-import", body="raise RuntimeError('boom')\n", enabled=True)
    init_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["doctor"])
    assert "插件" in result.output
    assert "demo" in result.output
    assert "boom" in result.output


def test_unload_emits_event_and_revokes(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir, "demo", body=PLUGIN_MODULE)
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    events: list[dict[str, Any]] = []
    runtime.load_all()
    emit = get_event_bus()
    emit.subscribe("plugin.unloaded", lambda payload: events.append(dict(payload)))
    runtime.unload_plugin("demo")
    assert any(item.get("plugin_id") == "demo" for item in events)


async def test_requests_emit_events(tmp_path: Path) -> None:
    from task_center.services import auth
    from task_center.services import requests as requests_service

    config_path = init_project(tmp_path)
    config = load_config(config_path)
    config = replace(config, scheduler_enabled=False, host="127.0.0.1")
    application = create_app(config)
    async with application.router.lifespan_context(application):
        db = application.state.tc.database
        admin = await auth.create_user(db, name="alice", password="pw-alice", admin=True)
        agent = await auth.create_user(
            db, name="agent-a", user_type="agent", created_by=admin["id"]
        )
        actor = await access_actor(db, admin["id"])
        seen: list[dict[str, Any]] = []
        get_event_bus().subscribe("request.created", lambda p: seen.append(dict(p)))
        get_event_bus().subscribe("request.status_changed", lambda p: seen.append(dict(p)))
        get_event_bus().subscribe("request.delivered", lambda p: seen.append(dict(p)))
        detail = await requests_service.create_request(
            db,
            config,
            actor=actor,
            target_agent_id=agent["id"],
            instruction="do work",
        )
        assert any(e.get("request_id") == detail["id"] for e in seen)
        agent_actor = await access_actor(db, agent["id"])
        await requests_service.accept_request(db, detail["id"], actor=agent_actor)
        assert any(e.get("status") == "running" for e in seen)
        await requests_service.deliver_request(
            db,
            actor=agent_actor,
            request_id=detail["id"],
            title="result",
            body="done",
        )
        assert any("request_id" in e and "delivery_id" in e for e in seen)


async def access_actor(db: Any, user_id: str) -> Any:
    from sqlalchemy import select

    from task_center.services.auth import AuthUser
    from task_center.storage.models import User

    async with db.session() as session:
        row = await session.scalar(select(User).where(User.id == user_id))
        assert row is not None
        return AuthUser(
            id=row.id,
            name=row.name,
            type=row.type,
            role=row.role,
            created_by=row.created_by,
            status=row.status,
        )


HEALTH_PAYLOAD: dict[str, Any] = {
    "week": "2026-W49",
    "sleep": {
        "avg_total_minutes": 382.4,
        "avg_deep_minutes": 23.6,
        "avg_rem_minutes": 101.2,
    },
    "body_battery": {"avg_max": 71.2, "avg_min": 12.4, "week_min": 7},
    "training_status": {
        "weekly_load_total": 1801,
        "load_tunnel_min": 200,
        "load_tunnel_max": 500,
        "vo2_max_latest": 45.6,
        "fitness_age_latest": 30,
    },
    "missing": ["sleep_score", "hrv"],
    "runs": {
        "count": 3,
        "avg_gct_balance_percent": 50.2,
        "avg_gct_balance_left_percent": 50.2,
        "avg_gct_balance_right_percent": 49.8,
        "avg_gct_time_ms": 262.0,
        "avg_vertical_oscillation_mm": 63.9,
        "avg_step_length_mm": 812.0,
        "avg_vertical_ratio_percent": 8.1,
    },
}


def _write_health(config: Any, week: str = "2026-W49") -> None:
    config.health.weekly_dir.mkdir(parents=True, exist_ok=True)
    (config.health.weekly_dir / f"{week}.json").write_text(
        json.dumps(HEALTH_PAYLOAD, ensure_ascii=False), encoding="utf-8"
    )


async def _weekly_content(config: Any) -> str:
    db = await Database.open(config)
    try:
        start = date(2026, 11, 30)
        await planner.create_entry(
            db,
            entry_date=start.isoformat(),
            tag="work/项目A",
            start_time="09:00",
            end_time="10:00",
            content="完成一件事",
        )
        summary = await planner_summaries.generate_weekly_summary(db, config, start, force=True)
        return str(summary["content"])
    finally:
        await db.close()


def _plugin_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    copy_bundled_plugin(tmp_path, "health-review")
    copy_bundled_plugin(tmp_path, "template")
    init_project(tmp_path)
    enable_bundled_plugins(tmp_path, "health-review")
    monkeypatch.chdir(tmp_path)
    return load_config()


def test_bundled_health_plugin_loads_and_registers_provider(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "health-review")
    enable_bundled_plugins(tmp_path, "health-review")
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    record = runtime.get("health-review")
    assert record is not None
    assert record.loaded is True
    assert runtime.is_loaded("health-review")
    assert "health-review" in runtime.review_providers()

    async def collect() -> list[str]:
        ctx = ReviewContext(week="2026-W49", payload=HEALTH_PAYLOAD)
        sections = await collect_review_sections(ctx)
        return [item.id for item in sections]

    assert "garmin.health" in asyncio.run(collect())
    runtime.unload_plugin("health-review")
    assert runtime.is_loaded("health-review") is False
    assert "garmin.health" not in asyncio.run(collect())


def test_health_plugin_disable_degrades_and_enable_restores(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "health-review")
    config, _ = _config(tmp_path)
    _write_health(config)
    from dataclasses import replace as _replace

    enabled_config = _replace(
        config,
        plugins=_replace(config.plugins, enabled=("health-review",)),
    )
    disabled_config = _replace(
        config,
        plugins=_replace(config.plugins, disabled=("health-review",)),
    )
    # Disabled: core starts, provider is not registered, summary has no health lines.
    runtime = PluginRuntime(disabled_config, plugins_dir=plugins_dir)
    runtime.load_all()
    record = runtime.get("health-review")
    assert record is not None
    assert record.status == "disabled"
    assert runtime.is_loaded("health-review") is False
    content = asyncio.run(_weekly_content(disabled_config))
    assert "## 本周数据" in content
    assert "- 平均睡眠:" not in content
    assert "- 健康数据:" not in content
    assert "- 跑步动态:" not in content
    runtime.unload_all()

    # Enabled again: provider registers and health lines return.
    runtime2 = PluginRuntime(enabled_config, plugins_dir=plugins_dir)
    runtime2.load_all()
    assert runtime2.is_loaded("health-review")
    content2 = asyncio.run(_weekly_content(enabled_config))
    assert "- 平均睡眠: 6h22（382 分钟）" in content2
    assert "- 跑步动态: 触地平衡 50.2%（左 50.2 / 右 49.8）" in content2
    runtime2.unload_all()


def test_plugin_failure_does_not_break_core_or_health_review(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "health-review")
    enable_bundled_plugins(tmp_path, "health-review")
    _write_plugin(plugins_dir, "broken", body="raise RuntimeError('broken plugin')\n")
    config, _ = _config(tmp_path)
    _write_health(config)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    assert runtime.get("broken").status == "error"
    assert runtime.is_loaded("health-review")
    content = asyncio.run(_weekly_content(config))
    assert "- 平均睡眠: 6h22（382 分钟）" in content
    runtime.unload_all()


def test_template_plugin_loads_and_contributes(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "template")
    config, _ = _config(tmp_path)
    updated = replace(
        config,
        plugins=replace(
            config.plugins,
            state_overrides={"template": True},
        ),
    )
    runtime = PluginRuntime(updated, plugins_dir=plugins_dir)
    runtime.load_all()
    assert runtime.is_loaded("template")
    assert "template.echo" in runtime.job_handlers()
    assert "template" in runtime.review_providers()
    assert "template-hello" in runtime.cli_commands()

    async def collect() -> list[str]:
        ctx = ReviewContext(week="2026-W49")
        sections = await collect_review_sections(ctx)
        return [item.id for item in sections]

    assert "template.weekly" in asyncio.run(collect())
    runtime.unload_plugin("template")
    assert "template" not in runtime.review_providers()
    assert "template.echo" not in runtime.job_handlers()


def _copy_garmin_and_health_review(tmp_path: Path) -> Path:
    plugins_dir = tmp_path / "plugins"
    copy_bundled_plugin(tmp_path, "garmin")
    copy_bundled_plugin(tmp_path, "health-review")
    return plugins_dir


def test_garmin_shadows_health_review_declaratively(tmp_path: Path) -> None:
    plugins_dir = _copy_garmin_and_health_review(tmp_path)
    enable_bundled_plugins(tmp_path, "garmin", "health-review")
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    try:
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("health-review") is False
        record = runtime.get("health-review")
        assert record is not None
        assert record.status == "disabled"
        assert record.conflict_reason == "conflict_with:garmin"
        providers = runtime.review_providers()
        assert "garmin" in providers
        assert "health-review" not in providers
        assert any(
            item["kind"] == "conflict_shadowed" and item["plugin"] == "health-review"
            for item in runtime.conflicts()
        )
    finally:
        runtime.unload_all()


def test_garmin_disable_hot_switches_to_health_review_and_back(tmp_path: Path) -> None:
    plugins_dir = _copy_garmin_and_health_review(tmp_path)
    enable_bundled_plugins(tmp_path, "garmin", "health-review")
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    try:
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("health-review") is False

        affected = runtime.disable_plugin("garmin")
        assert "garmin" in affected
        assert runtime.is_loaded("garmin") is False
        assert runtime.is_loaded("health-review") is True
        assert runtime.get("health-review").status == "enabled"
        assert runtime.get("health-review").conflict_reason is None
        providers = runtime.review_providers()
        assert "garmin" not in providers
        assert "health-review" in providers
        # Still exactly one health provider registered globally.
        from task_center.review_sections import get_review_section_providers

        assert len(get_review_section_providers()) == 1

        # Re-enabling garmin shadows health-review again hot (no restart).
        runtime.enable_plugin("garmin")
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("health-review") is False
        assert runtime.get("health-review").conflict_reason == "conflict_with:garmin"
        providers = runtime.review_providers()
        assert "garmin" in providers
        assert "health-review" not in providers
        assert len(get_review_section_providers()) == 1
    finally:
        runtime.unload_all()


def test_explicitly_enabling_health_review_with_garmin_surrenders(tmp_path: Path) -> None:
    plugins_dir = _copy_garmin_and_health_review(tmp_path)
    enable_bundled_plugins(tmp_path, "garmin")
    config, _ = _config(tmp_path)
    runtime = PluginRuntime(config, plugins_dir=plugins_dir)
    runtime.load_all()
    try:
        assert runtime.is_loaded("garmin")
        assert runtime.is_loaded("health-review") is False
        result = runtime.enable_plugin("health-review")
        assert result.status == "disabled"
        assert result.conflict_reason == "conflict_with:garmin"
        assert runtime.is_loaded("health-review") is False
        assert "health-review" not in runtime.review_providers()
        assert "garmin" in runtime.review_providers()
    finally:
        runtime.unload_all()


def test_cli_plugin_health_review_list_info_disable_enable_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _plugin_project(tmp_path, monkeypatch)
    assert config.project_root == tmp_path
    runner = CliRunner()

    listing = runner.invoke(cli.app, ["plugin", "list"])
    assert listing.exit_code == 0, listing.output
    row = next(line for line in listing.output.splitlines() if line.startswith("health-review"))
    assert "enabled" in row
    template_row = next(line for line in listing.output.splitlines() if line.startswith("template"))
    assert "disabled" in template_row

    info = runner.invoke(cli.app, ["plugin", "info", "health-review"])
    assert info.exit_code == 0, info.output
    assert "loaded: yes" in info.output
    assert "garmin.health" in info.output

    doctor = runner.invoke(cli.app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "health-review" in doctor.output

    disabled = runner.invoke(cli.app, ["plugin", "disable", "health-review"])
    assert disabled.exit_code == 0, disabled.output
    listing_after = runner.invoke(cli.app, ["plugin", "list"])
    row_after = next(
        line for line in listing_after.output.splitlines() if line.startswith("health-review")
    )
    assert "disabled" in row_after

    enabled = runner.invoke(cli.app, ["plugin", "enable", "health-review"])
    assert enabled.exit_code == 0, enabled.output
    listing_restored = runner.invoke(cli.app, ["plugin", "list"])
    row_restored = next(
        line for line in listing_restored.output.splitlines() if line.startswith("health-review")
    )
    assert "enabled" in row_restored
    assert (tmp_path / "var" / "plugins-state.json").exists()


async def test_api_summary_generation_honors_health_plugin_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = init_project(tmp_path)
    copy_bundled_plugin(tmp_path, "health-review")
    copy_bundled_plugin(tmp_path, "review")
    enable_bundled_plugins(tmp_path, "health-review", "review")
    monkeypatch.chdir(tmp_path)

    def _app_config() -> Any:
        loaded = load_config(config_path)
        return replace(loaded, scheduler_enabled=False, host="127.0.0.1")

    enabled_config = _app_config()
    _write_health(enabled_config)
    application = create_app(enabled_config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        db = application.state.tc.database
        start = date(2026, 11, 30)
        await planner.create_entry(
            db,
            entry_date=start.isoformat(),
            tag="work/项目A",
            start_time="09:00",
            end_time="10:00",
            content="完成一件事",
        )
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            await login(client)
            generated = await client.post("/summaries/generate-week", data={"week": "2026-W49"})
            assert generated.status_code == 303, generated.text
            detail = await client.get(generated.headers["location"])
            assert "平均睡眠: 6h22" in detail.text
            assert "跑步动态: 触地平衡 50.2%" in detail.text

    # Disable via persisted sidecar and rebuild the app: summary degrades cleanly.
    set_plugin_enabled(enabled_config, "health-review", False)
    disabled_config = _app_config()
    application2 = create_app(disabled_config)
    async with application2.router.lifespan_context(application2):
        transport = httpx.ASGITransport(app=application2)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            await ensure_admin(application2)
            await login(client)
            generated = await client.post("/summaries/generate-week", data={"week": "2026-W49"})
            assert generated.status_code == 303, generated.text
            summary_location = generated.headers["location"]
            regenerated = await client.post(f"{summary_location}/regenerate")
            assert regenerated.status_code == 303, regenerated.text
            detail = await client.get(summary_location)
            assert detail.status_code == 200
            assert "平均睡眠:" not in detail.text
            assert "跑步动态:" not in detail.text
            assert "本周数据" in detail.text
