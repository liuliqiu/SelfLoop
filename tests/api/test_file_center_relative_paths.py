"""File-center browser URLs must use root id + relative paths, not abs paths."""

from __future__ import annotations

from dataclasses import replace

import httpx

from auth_helpers import authed_client
from plugin_helpers import copy_bundled_plugin
from task_center.api.app import create_app
from task_center.services import artifacts, results


async def test_artifacts_directory_links_are_relative_and_hide_abs_paths(
    client: httpx.AsyncClient, config
) -> None:
    radar = config.artifact_roots[0]
    folder = radar / "output" / "2026-W52"
    folder.mkdir(parents=True)
    (folder / "report.md").write_text("# Report\n", encoding="utf-8")
    root_id = artifacts.root_id_for(radar)

    root_page = await client.get("/artifacts")
    assert root_page.status_code == 200
    assert f"/artifacts?root={root_id}" in root_page.text
    assert str(radar) not in root_page.text

    page = await client.get("/artifacts", params={"root": root_id, "path": "output"})
    assert page.status_code == 200
    assert str(config.project_root) not in page.text
    assert f"/artifacts?root={root_id}&amp;path=output/2026-W52" in page.text
    assert "path=" in page.text

    nested = await client.get("/artifacts", params={"root": root_id, "path": "output/2026-W52"})
    assert nested.status_code == 200
    assert str(config.project_root) not in nested.text
    assert f"/artifacts/view?root={root_id}&amp;path=output/2026-W52/report.md" in nested.text
    # Parent link is also root-relative.
    assert f"/artifacts?root={root_id}&amp;path=output" in nested.text


async def test_artifacts_view_and_download_accept_relative_reference(
    client: httpx.AsyncClient, config
) -> None:
    radar = config.artifact_roots[0]
    doc = radar / "folder" / "note.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Note\n\nbody\n", encoding="utf-8")
    root_id = artifacts.root_id_for(radar)

    view = await client.get("/artifacts/view", params={"root": root_id, "path": "folder/note.md"})
    assert view.status_code == 200
    assert "<h1>Note</h1>" in view.text
    assert str(config.project_root) not in view.text
    assert f"/artifacts?root={root_id}&amp;path=folder" in view.text
    assert f"/artifacts/download?root={root_id}&amp;path=folder/note.md" in view.text

    download = await client.get(
        "/artifacts/download", params={"root": root_id, "path": "folder/note.md"}
    )
    assert download.status_code == 200
    assert download.text == "# Note\n\nbody\n"


async def test_artifacts_relative_path_rejects_escape_and_unknown_root(
    client: httpx.AsyncClient, config
) -> None:
    radar = config.artifact_roots[0]
    radar.mkdir(parents=True, exist_ok=True)
    (config.project_root / "secret.md").write_text("secret", encoding="utf-8")
    root_id = artifacts.root_id_for(radar)

    for path in ("../secret.md", "/etc/passwd", "folder/../../secret.md", ".env"):
        response = await client.get("/artifacts/view", params={"root": root_id, "path": path})
        assert response.status_code in {403, 422}, path
    unknown = await client.get("/artifacts/view", params={"root": "r_doesnotexist", "path": "a.md"})
    assert unknown.status_code == 403
    relative_without_root = await client.get("/artifacts/view", params={"path": "a.md"})
    assert relative_without_root.status_code == 422


async def test_uploads_page_links_use_relative_file_center_paths(
    client: httpx.AsyncClient, config
) -> None:
    config.artifact_upload_dir.mkdir(parents=True, exist_ok=True)
    saved = config.artifact_upload_dir / "note.md"
    saved.write_text("# Note\n", encoding="utf-8")
    root_id = artifacts.root_id_for(config.artifact_upload_dir)

    page = await client.get("/uploads")
    assert page.status_code == 200
    assert str(config.project_root) not in page.text
    assert f"/artifacts/view?root={root_id}&amp;path=note.md" in page.text


async def test_results_page_links_use_relative_file_center_paths(
    client: httpx.AsyncClient, config
) -> None:
    week = results.current_week(config)
    folder = config.project_root / "var" / "radar" / "output" / week / f"radar-{week}"
    folder.mkdir(parents=True)
    (folder / "AI 算法.md").write_text(f"# AI 算法 · {week}\n", encoding="utf-8")
    root_id = artifacts.root_id_for(config.artifact_roots[0])

    page = await client.get("/results")
    assert page.status_code == 200
    assert str(config.project_root) not in page.text
    view_url = artifacts.artifact_url_for_path(config, folder / "AI 算法.md", action="view")
    folder_url = artifacts.artifact_url_for_path(config, folder, action="browse")
    assert root_id in view_url and root_id in folder_url
    assert view_url.replace("&", "&amp;") in page.text
    assert folder_url.replace("&", "&amp;") in page.text


async def test_reader_workbench_relative_links_and_api_paths(config) -> None:
    uploads = config.artifact_upload_dir
    uploads.mkdir(parents=True, exist_ok=True)
    doc = uploads / "guide.md"
    doc.write_text("# Guide\n\nHello\n", encoding="utf-8")
    root_id = artifacts.root_id_for(uploads)
    copy_bundled_plugin(config.project_root, "reader")
    reader_config = replace(
        config,
        plugins=replace(
            config.plugins,
            enabled=(*config.plugins.enabled, "reader"),
            disabled=(),
        ),
    )
    application = create_app(reader_config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/reader", params={"root": root_id, "path": "guide.md"})
        assert page.status_code == 200
        assert str(config.project_root) not in page.text
        assert 'data-reader-root="' in page.text
        assert 'data-reader-path="guide.md"' in page.text
        assert f"/artifacts/view?root={root_id}&amp;path=guide.md" in page.text

        api = await client.get("/reader/api/document", params={"root": root_id, "path": "guide.md"})
        assert api.status_code == 200
        payload = api.json()
        assert payload["root"] == root_id
        assert payload["path"] == "guide.md"
        assert str(config.project_root) not in api.text
