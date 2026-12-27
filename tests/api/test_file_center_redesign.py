"""File-center redesign and plugin contributions via HTTP (issue #39)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx

from auth_helpers import authed_client
from task_center.api.app import create_app
from task_center.services import artifacts

DEMO_PLUGIN = """
from __future__ import annotations
from typing import Any

class Plugin:
    def register(self, ctx: Any) -> None:
        roots = tuple(ctx.app_config.artifact_roots)
        root = str(roots[0]) if roots else "var/radar"
        ctx.register_file_source(
            {
                "id": "demo",
                "root": root,
                "views": [
                    {
                        "id": "reports",
                        "title": "示例源",
                        "description": "演示文件源",
                        "group": "result",
                        "base_path": "reports",
                        "include_in_recent": True,
                        "show_in_quick": True,
                        "order": 5,
                    }
                ],
            }
        )

        def section_provider(_context: Any) -> dict[str, Any]:
            import pathlib
            target = pathlib.Path(root) / "reports" / "demo.md"
            return {
                "title": "示例报告区块",
                "badges": ["示例"],
                "entries": [
                    {
                        "title": "demo",
                        "summary": "演示条目",
                        "artifact_path": str(target),
                    }
                ],
            }

        ctx.register_file_center_section(
            {
                "slot": "recent",
                "id": "demo.latest",
                "title": "示例报告",
                "order": 5,
                "provider": section_provider,
            }
        )
        ctx.register_artifact_opener(
            {
                "title": "示例打开",
                "suffixes": [".md"],
                "url_builder": lambda artifact: (
                    "/demo-open?root=" + str(artifact.get("root_id", ""))
                    + "&path=" + str(artifact.get("relative", ""))
                ),
            }
        )
"""


def _write_demo_plugin(root: Path) -> None:
    directory = root / "plugins" / "demo-file"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.toml").write_text(
        "[plugin]\n"
        'id = "demo-file"\n'
        'name = "演示文件中心插件"\n'
        'version = "0.1.0"\n'
        'api_version = "1"\n'
        'entrypoint = "plugin.py:Plugin"\n'
        "enabled = true\n",
        encoding="utf-8",
    )
    (directory / "plugin.py").write_text(DEMO_PLUGIN, encoding="utf-8")


def _radar_output(config, week: str = "2026-W51") -> Path:
    folder = config.artifact_roots[0] / "output" / week / f"radar-{week}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "AI Agent.md").write_text("# AI Agent\n\n- 要点一\n- 要点二\n", encoding="utf-8")
    (folder / "产品.md").write_text("# 产品\n\n正文\n", encoding="utf-8")
    return folder


async def test_recent_page_has_radar_section_and_sources(client: httpx.AsyncClient, config) -> None:
    _radar_output(config)
    page = await client.get("/artifacts")
    assert page.status_code == 200
    assert 'data-file-tab="recent"' in page.text
    assert 'data-file-center-section="radar:radar.latest"' in page.text
    assert "最新结果" in page.text
    assert "报告结果" in page.text
    assert "抓取正文" in page.text
    assert "原始数据" in page.text
    assert str(config.project_root) not in page.text
    assert "AI Agent" in page.text

    browse = await client.get("/artifacts", params={"tab": "browse"})
    assert browse.status_code == 200
    assert "报告结果" in browse.text
    assert "原始数据" in browse.text
    assert "示例" not in browse.text  # plugin not loaded in default fixture

    root_id = artifacts.root_id_for(config.artifact_roots[0])
    output = await client.get(
        "/artifacts", params={"root": root_id, "path": "output/2026-W51/radar-2026-W51"}
    )
    assert output.status_code == 200
    assert "AI Agent.md" in output.text
    assert str(config.project_root) not in output.text

    searched = await client.get(
        "/artifacts",
        params={"root": root_id, "path": "output", "q": "Agent", "type": "markdown"},
    )
    assert searched.status_code == 200
    assert "AI Agent.md" in searched.text
    assert "产品.md" not in searched.text

    filtered = await client.get(
        "/artifacts",
        params={"root": root_id, "path": "output/2026-W51/radar-2026-W51", "type": "markdown"},
    )
    assert filtered.status_code == 200
    assert "AI Agent.md" in filtered.text
    assert "radar-" in filtered.text


async def test_radar_disable_removes_contribution_but_keeps_files(config) -> None:
    folder = _radar_output(config)
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        before = await client.get("/artifacts")
        assert 'data-file-center-section="radar:radar.latest"' in before.text
        assert "报告结果" in before.text
        runtime = application.state.plugin_runtime
        runtime.disable_plugin("radar", persist=False)
        after = await client.get("/artifacts")
        assert after.status_code == 200
        assert "data-file-center-section" not in after.text
        assert "报告结果" not in after.text
        assert "radar" in after.text  # generic root fallback remains browsable
        assert (await client.get("/results")).status_code == 404
        assert (folder / "AI Agent.md").is_file()
        runtime.enable_plugin("radar", persist=False)
        restored = await client.get("/artifacts")
        assert 'data-file-center-section="radar:radar.latest"' in restored.text
        assert (await client.get("/results")).status_code == 200


async def test_custom_plugin_file_source_section_and_opener_hot_lifecycle(config) -> None:
    _write_demo_plugin(config.project_root)
    folder = config.artifact_roots[0] / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "demo.md").write_text("# Demo\n", encoding="utf-8")
    config = replace(
        config,
        plugins=replace(
            config.plugins,
            enabled=(*config.plugins.enabled, "demo-file"),
            disabled=(),
        ),
    )
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("demo-file"), runtime.errors()
        recent = await client.get("/artifacts")
        assert 'data-file-center-section="demo-file:demo.latest"' in recent.text
        assert "示例报告区块" in recent.text
        assert "示例源" in recent.text
        assert 'data-artifact-opener="demo-file"' in recent.text or "示例打开" in recent.text
        root_id = artifacts.root_id_for(config.artifact_roots[0])
        browse = await client.get("/artifacts", params={"root": root_id, "path": "reports"})
        assert browse.status_code == 200
        assert "示例源" in browse.text
        assert "demo.md" in browse.text
        assert 'data-artifact-opener="demo-file"' in browse.text
        assert "示例打开" in browse.text
        assert str(config.project_root) not in browse.text

        runtime.disable_plugin("demo-file", persist=False)
        after_recent = await client.get("/artifacts")
        assert 'data-file-center-section="demo-file:demo.latest"' not in after_recent.text
        assert "示例报告区块" not in after_recent.text
        after_browse = await client.get("/artifacts", params={"root": root_id, "path": "reports"})
        assert 'data-artifact-opener="demo-file"' not in after_browse.text

        runtime.enable_plugin("demo-file", persist=False)
        restored = await client.get("/artifacts")
        assert 'data-file-center-section="demo-file:demo.latest"' in restored.text


async def test_docs_folders_uploads_operations_and_api(client: httpx.AsyncClient, config) -> None:
    created = await client.post(
        "/uploads/folders", data={"path": "", "name": "项目资料"}, follow_redirects=False
    )
    assert created.status_code == 303
    assert (config.artifact_upload_dir / "项目资料").is_dir()

    uploaded = await client.post(
        "/uploads",
        files={"file": ("note.md", "# Note\n\nbody\n", "text/markdown")},
        data={"path": "项目资料"},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303
    assert "path=" in uploaded.headers["location"]
    target = config.artifact_upload_dir / "项目资料" / "note.md"
    assert target.is_file()
    page = await client.get("/uploads", params={"path": "项目资料"})
    assert page.status_code == 200
    assert "note.md" in page.text
    assert "项目资料" in page.text
    assert str(config.project_root) not in page.text
    assert 'id="upload-file-input"' in page.text
    assert "multiple" in page.text

    api = await client.post(
        "/api/v1/uploads",
        files=[
            ("file", ("one.md", "# One\n", "text/markdown")),
            ("file", ("two.txt", "two", "text/plain")),
        ],
        data={"path": "项目资料"},
    )
    assert api.status_code == 200
    items = api.json()["items"]
    assert {item["name"] for item in items} == {"one.md", "two.txt"}
    for item in items:
        assert "path" not in item
        assert item["relative"].startswith("项目资料/")
        assert item["root_id"].startswith("r_")
    assert (config.artifact_upload_dir / "项目资料" / "one.md").is_file()

    renamed = await client.post(
        "/uploads/rename",
        data={"relative": "项目资料/note.md", "name": "renamed.md"},
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    assert (config.artifact_upload_dir / "项目资料" / "renamed.md").is_file()

    await client.post("/uploads/folders", data={"path": "", "name": "归档"})
    moved = await client.post(
        "/uploads/move",
        data={"relative": "项目资料/renamed.md", "target_dir": "归档"},
        follow_redirects=False,
    )
    assert moved.status_code == 303
    assert (config.artifact_upload_dir / "归档" / "renamed.md").is_file()

    deleted = await client.post(
        "/uploads/delete", data={"relative": "归档/renamed.md"}, follow_redirects=False
    )
    assert deleted.status_code == 303
    assert not (config.artifact_upload_dir / "归档" / "renamed.md").exists()

    for bad_path in ("../", "/etc", "a\\b", ".hidden"):
        response = await client.get("/uploads", params={"path": bad_path})
        assert response.status_code in {403, 422}, bad_path
    blocked = await client.post(
        "/uploads/delete", data={"relative": "../outside"}, follow_redirects=False
    )
    assert blocked.status_code in {403, 422}


async def test_docs_csrf_still_required_for_operations(config) -> None:
    application = create_app(config)
    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as anonymous:
            response = await anonymous.post(
                "/uploads/folders", data={"path": "", "name": "x"}, follow_redirects=False
            )
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login?next=")
            assert not (config.artifact_upload_dir / "x").exists()


async def test_preview_page_toc_copy_neighbors_and_no_abs_path(
    client: httpx.AsyncClient, config
) -> None:
    folder = _radar_output(config)
    root_id = artifacts.root_id_for(config.artifact_roots[0])
    first = "output/2026-W51/radar-2026-W51/AI Agent.md"
    second = "output/2026-W51/radar-2026-W51/产品.md"
    page = await client.get("/artifacts/view", params={"root": root_id, "path": first})
    assert page.status_code == 200
    assert str(config.project_root) not in page.text
    assert "<h1>AI Agent</h1>" in page.text
    assert "data-copy-text=" in page.text
    expected_link = artifacts.artifact_url("view", root_id, first).replace("&", "&amp;")
    assert expected_link in page.text
    assert "file_center.js" in page.text
    assert "上一份" not in page.text
    # Neighbor link points to the second file (sorted by name in directory listing).
    assert "下一份" in page.text or "上一份" in page.text
    assert (folder / "AI Agent.md").is_file()
    other = await client.get("/artifacts/view", params={"root": root_id, "path": second})
    assert other.status_code == 200
    assert "产品" in other.text
