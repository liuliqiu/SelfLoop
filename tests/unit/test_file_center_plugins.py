"""File-center plugin contributions and aggregation (issue #39)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from plugin_helpers import copy_bundled_plugin
from task_center.config import init_project, load_config
from task_center.file_sources import (
    FileCenterSection,
    FileSource,
    FileSourceView,
    RegisteredFileSource,
)
from task_center.plugin_runtime import PluginRegistrationError, PluginRuntime
from task_center.services import artifacts, file_center, uploads


class _FakeRuntime:
    def __init__(self, sources: list[RegisteredFileSource], sections: list[FileCenterSection]):
        self._sources = sources
        self._sections = sections

    def file_sources(self) -> list[RegisteredFileSource]:
        return list(self._sources)

    def file_center_sections(self, slot: str = "recent") -> list[FileCenterSection]:
        return [item for item in self._sections if item.slot == slot]


def _source(root: Path, *, base: str = "output", **view_overrides: Any) -> RegisteredFileSource:
    options: dict[str, Any] = {
        "id": "output",
        "title": "报告结果",
        "description": "最新周报与分类分册",
        "group": "result",
        "base_path": base,
        "include_in_recent": True,
        "show_in_quick": True,
        "order": 10,
    }
    options.update(view_overrides)
    return RegisteredFileSource(
        plugin_id="demo",
        source=FileSource(id="demo", root=str(root), views=(FileSourceView(**options),)),
    )


def _write(path: Path, text: str = "# Doc\n\nbody\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_runtime_registers_and_revokes_file_sources_and_sections(tmp_path: Path) -> None:
    copy_bundled_plugin(tmp_path, "template")
    init_project(tmp_path)
    config = replace(
        load_config(tmp_path / "self-loop.toml"),
        project_root=tmp_path,
        plugins=replace(
            load_config(tmp_path / "self-loop.toml").plugins,
            enabled=("template",),
            disabled=(),
        ),
    )
    runtime = PluginRuntime(config)
    # Register from outside a loaded record still validates and tracks cleanup.
    with pytest.raises(PluginRegistrationError):
        runtime.register_file_source("demo", {"id": "", "root": "var/radar", "views": []})
    with pytest.raises(PluginRegistrationError):
        runtime.register_file_source(
            "demo",
            {
                "id": "demo",
                "root": "var/radar",
                "views": [{"id": "x", "title": "X", "group": "bad"}],
            },
        )
    runtime.register_file_source(
        "demo",
        {
            "id": "demo",
            "root": str(tmp_path / "var" / "radar"),
            "views": [
                {
                    "id": "out",
                    "title": "结果",
                    "group": "result",
                    "base_path": "output",
                    "include_in_recent": True,
                    "show_in_quick": True,
                }
            ],
        },
    )
    runtime.register_file_center_section(
        "demo",
        {
            "slot": "recent",
            "id": "demo.latest",
            "title": "最新",
            "provider": lambda _ctx: {"title": "最新", "entries": []},
        },
    )
    assert runtime.file_sources() == []
    assert runtime.file_center_sections("recent") == []
    runtime.load_all()
    try:
        # Registered before load_all but plugin not in loaded map; runtime filters loaded.
        assert runtime.contributions()["file_sources"] == []
        # Register on a loaded plugin.
        runtime.register_file_source(
            "template",
            {
                "id": "tpl",
                "root": str(tmp_path / "var" / "radar"),
                "views": [{"id": "out", "title": "模板", "group": "result"}],
            },
        )
        runtime.register_file_center_section(
            "template",
            {
                "slot": "recent",
                "id": "tpl.latest",
                "title": "模板区块",
                "provider": lambda _ctx: {"title": "模板区块"},
            },
        )
        assert [item.plugin_id for item in runtime.file_sources()] == ["template"]
        assert [item.id for item in runtime.file_center_sections("recent")] == ["tpl.latest"]
        assert "template:tpl" in runtime.contributions()["file_sources"]
        assert "template:recent:tpl.latest" in runtime.contributions()["file_center_sections"]
        runtime.disable_plugin("template", persist=False)
        assert runtime.file_sources() == []
        assert runtime.file_center_sections("recent") == []
    finally:
        runtime.unload_all()


def test_resolve_sources_uses_plugin_views_and_skips_out_of_scope_roots(config) -> None:
    radar = config.artifact_roots[0]
    tech = config.artifact_roots[1]
    _write(radar / "output" / "2026-W51" / "report.md")
    _write(tech / "output" / "2026-W51" / "other.md")
    allowed = _source(radar)
    outside = RegisteredFileSource(
        plugin_id="bad",
        source=FileSource(
            id="bad",
            root=str(config.project_root / "secret"),
            views=(FileSourceView(id="x", title="越界", group="result"),),
        ),
    )
    sources, warnings = file_center.resolve_sources(
        config,
        _FakeRuntime([allowed, outside], []),
    )
    titles = {item["title"] for item in sources}
    assert "报告结果" in titles
    # radar is covered by the plugin source (no generic duplicate); tech-radar stays fallback.
    assert "radar" not in titles
    assert "tech-radar" in titles
    assert any("不在允许的 artifacts.roots" in item for item in warnings)
    plugin_view = next(item for item in sources if item["title"] == "报告结果")
    assert plugin_view["base_path"] == "output"
    assert plugin_view["root_id"] == artifacts.root_id_for(radar)
    assert plugin_view["count"] == 1
    assert str(radar) not in plugin_view["href"]


def test_build_browse_view_search_filter_sort_and_breadcrumbs(config) -> None:
    radar = config.artifact_roots[0]
    report = _write(radar / "output" / "2026-W51" / "radar-2026-W51" / "AI Agent.md", "# AI\n")
    _write(radar / "output" / "2026-W51" / "radar-2026-W51" / "data.json", "{}")
    runtime = _FakeRuntime([_source(radar)], [])
    view = file_center.build_browse_view(
        config,
        runtime=runtime,
        root_id=artifacts.root_id_for(radar),
        path="output",
        sort="name-asc",
    )
    assert view["active_source"]["title"] == "报告结果"
    assert [crumb["title"] for crumb in view["breadcrumbs"]] == ["报告结果"]
    assert view["parent_href"] is None
    assert [entry["name"] for entry in view["entries"]] == ["2026-W51"]
    entry = view["entries"][0]
    assert entry["browse_href"] == (
        f"/artifacts?root={artifacts.root_id_for(radar)}&path=output/2026-W51"
    )
    assert str(radar) not in entry["browse_href"]

    nested = file_center.build_browse_view(
        config,
        runtime=runtime,
        root_id=artifacts.root_id_for(radar),
        path="output/2026-W51/radar-2026-W51",
        sort="name-asc",
    )
    assert [crumb["title"] for crumb in nested["breadcrumbs"]] == [
        "报告结果",
        "2026-W51",
        "radar-2026-W51",
    ]
    assert nested["parent_href"] == (
        f"/artifacts?root={artifacts.root_id_for(radar)}&path=output/2026-W51"
    )
    assert [entry["name"] for entry in nested["entries"]] == ["AI Agent.md", "data.json"]

    searched = file_center.build_browse_view(
        config,
        runtime=runtime,
        root_id=artifacts.root_id_for(radar),
        path="output",
        query="agent",
    )
    assert [entry["name"] for entry in searched["entries"]] == ["AI Agent.md"]
    assert searched["entries"][0]["display_path"] == "2026-W51/radar-2026-W51/AI Agent.md"
    assert searched["is_search"] is True

    filtered = file_center.build_browse_view(
        config,
        runtime=runtime,
        root_id=artifacts.root_id_for(radar),
        path="output/2026-W51/radar-2026-W51",
        type_filter="markdown",
    )
    assert [entry["name"] for entry in filtered["entries"]] == ["AI Agent.md"]
    assert report.is_file()


@pytest.mark.asyncio
async def test_recent_view_aggregates_sections_sources_and_docs(config) -> None:
    from types import SimpleNamespace

    actor = SimpleNamespace(id="u_admin")
    radar = config.artifact_roots[0]
    _write(radar / "output" / "2026-W51" / "report.md", "# Latest\n")
    uploads.save_markdown(config, filename="我的文档.md", data=b"# Mine\n")

    def good_provider(_ctx: Any) -> dict[str, Any]:
        return {
            "title": "最新结果 · 2026-W51",
            "badges": ["技术雷达周报"],
            "warning": "当前周没有可用结果",
            "entries": [
                {
                    "title": "report",
                    "summary": "周报",
                    "artifact_path": str(radar / "output" / "2026-W51" / "report.md"),
                }
            ],
            "actions": [
                {
                    "title": "查看文件夹",
                    "artifact_path": str(radar / "output" / "2026-W51"),
                    "action": "browse",
                }
            ],
        }

    def bad_provider(_ctx: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    sections = [
        FileCenterSection(
            plugin_id="demo",
            slot="recent",
            id="demo.good",
            title="最新结果",
            order=10,
            provider=good_provider,
        ),
        FileCenterSection(
            plugin_id="demo",
            slot="recent",
            id="demo.bad",
            title="坏区块",
            order=20,
            provider=bad_provider,
        ),
    ]
    runtime = _FakeRuntime([_source(radar)], sections)
    view = await file_center.recent_view(
        config,
        runtime,
        database=None,
        actor=actor,
        owner_ids=[actor.id],
        legacy_admin_id=actor.id,
        upload_roots=(config.artifact_upload_dir,),
    )
    assert [section["title"] for section in view["sections"]] == ["最新结果 · 2026-W51"]
    section = view["sections"][0]
    assert section["entries"][0]["href"].startswith("/artifacts/view?root=")
    assert str(radar) not in section["entries"][0]["href"]
    assert section["actions"][0]["title"] == "查看文件夹"
    assert any("坏区块" in warning for warning in view["warnings"])
    titles = [item["title"] for item in view["recent_files"]]
    assert "我的文档.md" in titles
    assert "report.md" in titles
    assert any(card["title"] == "报告结果" for card in view["quick_cards"])


def test_build_browse_view_empty_sources_returns_empty_view(config) -> None:
    view = file_center.build_browse_view(
        config,
        runtime=_FakeRuntime([], []),
        root_id=None,
        path=None,
    )
    assert view["entries"] == []
    assert view["sources"] == []
    assert view["breadcrumbs"] == []


def test_build_legacy_absolute_path_view(config) -> None:
    radar = config.artifact_roots[0]
    _write(radar / "output" / "a.md")
    view = file_center.build_legacy_browse_view(
        config,
        runtime=_FakeRuntime([], []),
        raw_path=str(radar),
    )
    assert view["legacy"] is True
    assert view["root_id"] == artifacts.root_id_for(radar)
    assert str(radar) not in view["entries"][0]["browse_href"]
    assert any(item["name"] == "output" for item in view["entries"])


def test_plugin_context_exposes_file_center_contributions() -> None:
    import inspect

    from task_center.plugin_runtime import PluginContext

    assert list(inspect.signature(PluginContext.register_file_source).parameters) == [
        "self",
        "source",
    ]
    assert list(inspect.signature(PluginContext.register_file_center_section).parameters) == [
        "self",
        "section",
    ]


def test_radar_plugin_registers_source_and_section(tmp_path: Path) -> None:
    copy_bundled_plugin(tmp_path, "radar")
    init_project(tmp_path)
    config = replace(
        load_config(tmp_path / "self-loop.toml"),
        project_root=tmp_path,
        artifact_roots=(tmp_path / "var" / "radar",),
        plugins=replace(
            load_config(tmp_path / "self-loop.toml").plugins,
            enabled=("radar",),
            disabled=(),
        ),
    )
    runtime = PluginRuntime(config)
    runtime.load_all()
    try:
        assert runtime.is_loaded("radar"), runtime.errors()
        sources = runtime.file_sources()
        assert len(sources) == 1
        source = sources[0].source
        assert source.id == "radar"
        assert {view.id for view in source.views} == {"output", "markdown", "inputs", "raw"}
        raw_view = next(view for view in source.views if view.id == "raw")
        assert raw_view.group == "raw"
        assert raw_view.include_in_recent is False
        sections = runtime.file_center_sections("recent")
        assert [section.id for section in sections] == ["radar.latest"]
        assert "radar:radar" in runtime.contributions()["file_sources"]
    finally:
        runtime.unload_all()
