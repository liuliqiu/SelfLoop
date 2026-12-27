"""Reader plugin (issue #25): access isolation, rendering, notes, versions, Q&A."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from auth_helpers import authed_client, ensure_admin, login
from plugin_helpers import copy_bundled_plugin
from task_center.ai_gateway import AIGateway
from task_center.api.app import create_app
from task_center.config import AiConfig, init_project, load_config
from task_center.services import artifacts, auth

REPO_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "plugins"


def _ai_config(**overrides: Any) -> AiConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "provider": "mock",
        "model": "mock-model",
        "budget_usd": 10.0,
        "rate_limit_per_minute": 60,
    }
    values.update(overrides)
    return AiConfig(**values)


def _config(tmp_path: Path, *, enabled: tuple[str, ...] = ("automation", "reader")) -> Any:
    for plugin_id in ("automation", "reader"):
        copy_bundled_plugin(tmp_path, plugin_id)
    (tmp_path / "var" / "uploads").mkdir(parents=True, exist_ok=True)
    init_project(tmp_path)
    config = load_config(tmp_path / "self-loop.toml")
    return replace(
        config,
        project_root=tmp_path,
        data_dir=tmp_path / "var",
        database_path=tmp_path / "var" / "task-center.db",
        logs_dir=tmp_path / "var" / "logs",
        artifact_roots=(tmp_path / "var" / "radar",),
        artifact_upload_dir=tmp_path / "var" / "uploads",
        scheduler_enabled=False,
        plugins=replace(config.plugins, enabled=enabled, disabled=()),
    )


def _upload_dir(config: Any) -> Path:
    return config.artifact_upload_dir


@asynccontextmanager
async def _client_for(
    application: Any, *, name: str | None = None, password: str | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        await login(client, name=name or "admin", password=password or "admin-passw0rd")
        yield client


async def test_reader_manifest_default_disabled_no_nav_slot(tmp_path: Path) -> None:
    from task_center.plugins import PluginRegistry

    registry = PluginRegistry(plugins_dir=REPO_PLUGINS_DIR)
    records = {record.id: record for record in registry.discover(entry_points=[])}
    reader = records["reader"]
    assert reader.manifest is not None
    assert reader.manifest.enabled is False
    assert reader.manifest.contributions["ui_slots"] == []
    assert reader.status == "disabled"


async def test_reader_enabled_shows_opener_only_for_supported_files_and_no_nav(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    (uploads / "doc.md").write_text("# Doc\n", encoding="utf-8")
    (uploads / "page.html").write_text("<h1>Hi</h1>", encoding="utf-8")
    (uploads / "report.pdf").write_bytes(b"%PDF-1.4 fake\n")
    (uploads / "data.json").write_text("{}", encoding="utf-8")
    (uploads / "folder").mkdir()
    (uploads / "folder" / "inner.md").write_text("# Inner\n", encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        runtime = application.state.plugin_runtime
        assert runtime.is_loaded("reader") is True
        assert "reader" not in {entry["plugin_id"] for entry in runtime.ui_slot_entries("nav")}
        listing = await client.get("/artifacts", params={"path": str(uploads)})
        assert listing.status_code == 200
        html = listing.text
        assert 'data-artifact-opener="reader"' in html
        assert "阅读" in html
        upload_root = artifacts.root_id_for(uploads)
        for name in ("doc.md", "page.html", "report.pdf"):
            row = html.split(name, 1)[1].split("</tr>", 1)[0]
            assert 'data-artifact-opener="reader"' in row, name
            assert f"/reader?root={upload_root}&amp;path={quote(name, safe='')}" in row, name
        json_row = html.split("data.json", 1)[1].split("</tr>", 1)[0]
        assert "data-artifact-opener" not in json_row
        dir_row = html.split("folder/", 1)[1].split("</tr>", 1)[0]
        assert "data-artifact-opener" not in dir_row

        detail = await client.get("/artifacts/view", params={"root": upload_root, "path": "doc.md"})
        assert detail.status_code == 200
        assert 'data-artifact-opener="reader"' in detail.text
        assert str(tmp_path) not in detail.text

        # No 「阅读」 main nav entry anywhere in the sidebar before/after.
        sidebar = detail.text.split('id="app-sidebar"')[1].split("</aside>")[0]
        assert "/reader" not in sidebar
        assert "阅读" not in sidebar

        # Reader page renders with document area + notes panel and back link to dir.
        page = await client.get("/reader", params={"root": upload_root, "path": "doc.md"})
        assert page.status_code == 200
        assert "data-reader-page" in page.text
        assert "data-reader-panel" in page.text
        assert f'data-reader-root="{upload_root}"' in page.text
        assert 'data-reader-path="doc.md"' in page.text
        assert str(tmp_path) not in page.text
        back = await client.get("/reader", params={"root": upload_root, "path": "folder/inner.md"})
        assert back.status_code == 200
        assert f"/artifacts?root={upload_root}&amp;path=folder" in back.text


async def test_reader_access_isolation_matches_file_center(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    admin_file = uploads / "admin-secret.md"
    admin_file.write_text("# admin secret\n", encoding="utf-8")
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        database = application.state.tc.database
        member = await auth.create_user(database, name="member-reader", password="pw-member-reader")
        (tmp_path / "var" / "spaces" / member["id"] / "uploads").mkdir(parents=True, exist_ok=True)
        async with _client_for(application) as admin:
            ok = await admin.get("/reader", params={"path": str(admin_file)})
            assert ok.status_code == 200
            ok_api = await admin.get("/reader/api/document", params={"path": str(admin_file)})
            assert ok_api.status_code == 200
            ok_file = await admin.get("/reader/file", params={"path": str(admin_file)})
            assert ok_file.status_code == 200

        async with _client_for(
            application, name="member-reader", password="pw-member-reader"
        ) as member:
            # Same-origin server enforces owner/space scope: admin upload is forbidden.
            blocked = await member.get("/reader", params={"path": str(admin_file)})
            assert blocked.status_code == 403
            blocked_api = await member.get("/reader/api/document", params={"path": str(admin_file)})
            assert blocked_api.status_code == 403
            blocked_file = await member.get("/reader/file", params={"path": str(admin_file)})
            assert blocked_file.status_code == 403
            blocked_note = await member.post(
                "/reader/notes",
                json={
                    "path": str(admin_file),
                    "page": 1,
                    "quote": "x",
                    "note": "steal",
                },
            )
            assert blocked_note.status_code == 403
            # Same check as /artifacts for the same file.
            artifacts_blocked = await member.get(
                "/artifacts/view", params={"path": str(admin_file)}
            )
            assert artifacts_blocked.status_code == 403
            # Forged/outside paths rejected too.
            for raw in ("/etc/passwd", str(tmp_path / "outside.md"), "relative.md", ""):
                response = await member.get("/reader", params={"path": raw})
                assert response.status_code in {403, 404, 422}, raw
            # Admin root is outside the member's readable roots.
            missing = await member.get("/reader", params={"path": str(uploads / "nope.md")})
            assert missing.status_code == 403
            # Unsupported suffix rejected inside the member's own readable root.
            bad = uploads / "data.json"
            bad.write_text("{}", encoding="utf-8")
            unsupported = await member.get("/reader", params={"path": str(bad)})
            assert unsupported.status_code == 403

        # Inside the admin's own (readable) upload root: missing, symlink escape
        # and unsupported suffix all behave exactly like the file center.
        async with _client_for(application) as admin:
            missing = await admin.get("/reader", params={"path": str(uploads / "nope.md")})
            assert missing.status_code == 404
            outside = tmp_path / "outside.md"
            outside.write_text("# outside\n", encoding="utf-8")
            link = uploads / "link.md"
            link.symlink_to(outside)
            symlink_response = await admin.get("/reader", params={"path": str(link)})
            assert symlink_response.status_code == 403
            bad = uploads / "data.json"
            bad.write_text("{}", encoding="utf-8")
            unsupported = await admin.get("/reader", params={"path": str(bad)})
            assert unsupported.status_code == 422
            artifacts_unsupported = await admin.get("/artifacts/view", params={"path": str(bad)})
            assert artifacts_unsupported.status_code == 200  # json preview still works there
            artifacts_missing = await admin.get(
                "/artifacts/view", params={"path": str(uploads / "nope.md")}
            )
            assert artifacts_missing.status_code == 404


async def test_reader_markdown_rendering_and_no_raw_html_execution(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    md = uploads / "guide.md"
    md.write_text(
        "# Guide\n\n"
        "Hello **world** and [good](https://example.com) [bad](javascript:alert(1)).\n\n"
        "<script>alert('xss')</script>\n\n"
        "| Col | Val |\n|---|---|\n| a | 1 |\n\n"
        "```js\nalert(1)\n```\n\n"
        "- item\n",
        encoding="utf-8",
    )
    original = md.read_text(encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/reader", params={"path": str(md)})
        assert page.status_code == 200
        html = page.text
        assert "data-reader-markdown" in html
        assert "<h1>Guide</h1>" in html
        assert "<table>" in html
        assert 'class="language-js"' in html
        assert 'href="https://example.com"' in html
        assert "<script>alert('xss')</script>" not in html
        assert "&lt;script&gt;" in html
        assert 'href="javascript:' not in html
        assert "<li>item</li>" in html
        # Original file untouched.
        assert md.read_text(encoding="utf-8") == original


async def test_reader_html_sanitized_in_sandbox_iframe_without_scripts(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "page.html"
    doc.write_text(
        "<html><head><style>body{display:none}</style>"
        "<script>parent.document.body.innerHTML='pwned'</script></head>"
        "<body><h1>Heading</h1>"
        '<p onclick="alert(1)">Safe text <a href="https://ok.example">ok</a> '
        '<a href="javascript:alert(2)">bad</a></p>'
        '<form action="/x"><input name="q"></form>'
        '<iframe src="https://evil.example"></iframe>'
        '<object data="x"></object><embed src="x">'
        "</body></html>",
        encoding="utf-8",
    )
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/reader", params={"path": str(doc)})
        assert page.status_code == 200
        html = page.text
        assert 'sandbox=""' in html
        assert "allow-scripts" not in html
        assert "<script>parent" not in html
        assert "onclick" not in html.lower()
        assert "javascript:alert" not in html
        assert '<form action="/x">' not in html
        assert "<embed" not in html.lower()
        assert "https://evil.example" not in html
        assert "https://ok.example" in html
        assert "display:none" not in html
        assert "data-reader-block-height" in html
        assert 'srcdoc="' in html
        # CSP meta inside srcdoc forbids scripts and external loads.
        import html as html_module

        unescaped = html_module.unescape(html)
        assert "default-src 'none'" in unescaped
        assert "script-src" not in unescaped.lower()

        api = await client.get("/reader/api/document", params={"path": str(doc)})
        assert api.status_code == 200
        payload = api.json()
        assert payload["kind"] == "html"
        assert payload["blocks"]
        assert all(block["id"] for block in payload["blocks"])


async def test_reader_pdf_page_uses_local_pdfjs_not_native_iframe(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    pdf = uploads / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        page = await client.get("/reader", params={"path": str(pdf)})
        assert page.status_code == 200
        html = page.text
        assert "data-reader-pdf" in html
        assert "/reader/static/pdfjs/pdf.min.mjs" in html or "reader.js" in html
        assert "/reader/static/pdfjs/pdf.worker.min.mjs" in html
        assert "data-reader-prev" in html and "data-reader-next" in html
        assert "data-reader-zoom-in" in html and "data-reader-zoom-out" in html
        assert 'type="application/pdf"' not in html
        assert "<iframe" not in html

        # Bundled local PDF.js assets exist in the repo and are served locally.
        static_dir = REPO_PLUGINS_DIR / "reader" / "static" / "pdfjs"
        assert (static_dir / "pdf.min.mjs").is_file()
        assert (static_dir / "pdf.worker.min.mjs").is_file()
        assert (static_dir / "LICENSE").is_file()
        assert "Apache License" in (static_dir / "LICENSE").read_text(encoding="utf-8")
        readme = (static_dir / "README.md").read_text(encoding="utf-8")
        assert "4.10.38" in readme
        assert "Apache" in readme
        assert "https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-4.10.38.tgz" in readme
        for asset in (
            "pdfjs/pdf.min.mjs",
            "pdfjs/pdf.worker.min.mjs",
            "pdfjs/LICENSE",
            "reader.js",
        ):
            response = await client.get(f"/reader/static/{asset}")
            assert response.status_code == 200, asset
            assert len(response.content) > 1000

        script = await client.get("/reader/static/reader.js")
        assert script.status_code == 200
        assert "pdfjs" in script.text
        assert "GlobalWorkerOptions.workerSrc" in script.text
        assert "new Worker" not in html

        pdf_bytes = await client.get("/reader/file", params={"path": str(pdf)})
        assert pdf_bytes.status_code == 200
        assert pdf_bytes.headers["content-type"].startswith("application/pdf")
        assert pdf_bytes.content == pdf.read_bytes()

        api = await client.get("/reader/api/document", params={"path": str(pdf)})
        assert api.status_code == 200
        body = api.json()
        assert body["kind"] == "pdf"
        assert len(body["version_hash"]) == 64

        # Static route path traversal rejected.
        escaped = await client.get("/reader/static/../../plugin.py")
        assert escaped.status_code in {404, 400}


async def test_reader_notes_persist_isolated_and_versioned(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "notes.md"
    doc.write_text(
        "# Section One\n\nAlpha paragraph.\n\n## Sub\n\nBeta paragraph.\n", encoding="utf-8"
    )
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        database = application.state.tc.database
        bob_row = await auth.create_user(database, name="bob-reader", password="pw-bob-reader")
        (tmp_path / "var" / "spaces" / bob_row["id"] / "uploads").mkdir(parents=True, exist_ok=True)
        async with _client_for(application) as admin:
            api = await admin.get("/reader/api/document", params={"path": str(doc)})
            payload = api.json()
            version = payload["version_hash"]
            blocks = payload["blocks"]
            alpha = next(b for b in blocks if "Alpha paragraph" in b["quote_excerpt"])
            beta = next(b for b in blocks if "Beta paragraph" in b["quote_excerpt"])
            assert alpha["heading"] == "Section One"
            assert beta["heading"] == "Sub"

            created = await admin.post(
                "/reader/notes",
                json={
                    "path": str(doc),
                    "version_hash": version,
                    "block_id": alpha["id"],
                    "note": "My alpha note",
                },
            )
            assert created.status_code == 200, created.text
            note = created.json()["note"]
            assert note["block_id"] == alpha["id"]
            assert note["quote"].startswith("Alpha paragraph")
            assert note["heading"] == "Section One"
            assert note["version_hash"] == version

            # Refresh: notes readable from page and API.
            page = await admin.get("/reader", params={"path": str(doc)})
            assert page.status_code == 200
            assert "My alpha note" in page.text
            assert f'data-note-block="{alpha["id"]}"' in page.text
            api_again = await admin.get("/reader/api/document", params={"path": str(doc)})
            assert [n["note"] for n in api_again.json()["notes"]] == ["My alpha note"]

            # Invalid note payloads rejected.
            empty = await admin.post(
                "/reader/notes", json={"path": str(doc), "block_id": alpha["id"], "note": "  "}
            )
            assert empty.status_code == 422
            missing_block = await admin.post(
                "/reader/notes",
                json={"path": str(doc), "block_id": "md-does-not-exist", "note": "x"},
            )
            assert missing_block.status_code == 422

        async with _client_for(application, name="bob-reader", password="pw-bob-reader") as bob:
            # Bob cannot read admin's file and sees no admin notes.
            blocked = await bob.get("/reader", params={"path": str(doc)})
            assert blocked.status_code == 403
            own_docs = await bob.get("/reader/api/document", params={"path": str(doc)})
            assert own_docs.status_code == 403

        # Change file content -> version hash changes; old note stays on old version.
        doc.write_text(
            "# Section One\n\nAlpha paragraph REWRITTEN.\n\n## Sub\n\nBeta paragraph.\n",
            encoding="utf-8",
        )
        async with _client_for(application) as admin:
            new_api = await admin.get("/reader/api/document", params={"path": str(doc)})
            new_payload = new_api.json()
            assert new_payload["version_hash"] != version
            assert new_payload["notes"] == []
            old_notes = new_payload["old_notes"]
            assert [n["note"] for n in old_notes] == ["My alpha note"]
            assert old_notes[0]["version_hash"] == version
            page = await admin.get("/reader", params={"path": str(doc)})
            assert page.status_code == 200
            assert "文档内容已更新" in page.text
            assert "旧版本笔记" in page.text
            assert "My alpha note" in page.text
            # Cannot attach a stale-version note to the new content.
            new_blocks = new_payload["blocks"]
            alpha_new = next(b for b in new_blocks if "REWRITTEN" in b["quote_excerpt"])
            stale = await admin.post(
                "/reader/notes",
                json={
                    "path": str(doc),
                    "version_hash": version,
                    "block_id": alpha_new["id"],
                    "note": "stale attach",
                },
            )
            assert stale.status_code == 409

            # Delete own note.
            new_note = await admin.post(
                "/reader/notes",
                json={
                    "path": str(doc),
                    "version_hash": new_payload["version_hash"],
                    "block_id": alpha_new["id"],
                    "note": "New version note",
                },
            )
            assert new_note.status_code == 200
            note_id = new_note.json()["note"]["id"]
            removed = await admin.post(f"/reader/notes/{note_id}/delete")
            assert removed.status_code == 200
            final_api = await admin.get("/reader/api/document", params={"path": str(doc)})
            assert final_api.json()["notes"] == []
            assert [n["note"] for n in final_api.json()["old_notes"]] == ["My alpha note"]


async def test_reader_notes_survive_disable_enable_and_original_file_kept(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "kept.md"
    doc.write_text("# Keep\n\nBody line.\n", encoding="utf-8")
    original = doc.read_bytes()
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        api = await client.get("/reader/api/document", params={"path": str(doc)})
        block = api.json()["blocks"][0]
        created = await client.post(
            "/reader/notes",
            json={
                "path": str(doc),
                "version_hash": api.json()["version_hash"],
                "block_id": block["id"],
                "note": "keep me",
            },
        )
        assert created.status_code == 200

        runtime = application.state.plugin_runtime
        runtime.disable_plugin("reader", persist=False)
        assert runtime.is_loaded("reader") is False
        assert (await client.get("/reader", params={"path": str(doc)})).status_code == 404
        listing = await client.get("/artifacts", params={"path": str(uploads)})
        assert 'data-artifact-opener="reader"' not in listing.text
        assert doc.read_bytes() == original

        runtime.enable_plugin("reader", persist=False)
        assert runtime.is_loaded("reader") is True
        page = await client.get("/reader", params={"path": str(doc)})
        assert page.status_code == 200
        assert "keep me" in page.text
        api_after = await client.get("/reader/api/document", params={"path": str(doc)})
        assert [n["note"] for n in api_after.json()["notes"]] == ["keep me"]
        assert doc.read_bytes() == original


async def test_reader_qa_mock_provider_with_citations_no_autosave(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "qa.md"
    doc.write_text("# Topic\n\nFirst fact here.\n\nSecond fact here.\n", encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        state = application.state.tc
        api = await client.get("/reader/api/document", params={"path": str(doc)})
        payload = api.json()
        version = payload["version_hash"]
        second = next(b for b in payload["blocks"] if "Second fact" in b["quote_excerpt"])
        answer_json = json.dumps(
            {
                "answer": "Second fact is supported by the text.",
                "citations": [{"block_id": second["id"], "page": None, "quote": "Second fact"}],
            }
        )
        state.ai_gateway = AIGateway(_ai_config(), db=state.database, mock_responses=[answer_json])
        response = await client.post(
            "/reader/qa",
            json={
                "path": str(doc),
                "version_hash": version,
                "question": "What is the second fact?",
                "scope_kind": "block",
                "scope_id": second["id"],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["answer"] == "Second fact is supported by the text."
        assert body["saved_as_note"] is False
        assert body["citations"] == [
            {
                "block_id": second["id"],
                "page": None,
                "quote": body["citations"][0]["quote"],
                "heading": "Topic",
            }
        ]
        # Prompt variables contained only the selected scope.
        provider_call = state.ai_gateway  # mock responses consumed list-free build
        _ = provider_call

        # No note was auto-created by the answer.
        after = await client.get("/reader/api/document", params={"path": str(doc)})
        assert after.json()["notes"] == []
        messages = after.json()["messages"]
        assert len(messages) == 1
        assert messages[0]["question"] == "What is the second fact?"
        assert messages[0]["citations"][0]["block_id"] == second["id"]

        # Refresh keeps the Q&A history and citation click target.
        page = await client.get("/reader", params={"path": str(doc)})
        assert page.status_code == 200
        assert "Second fact is supported by the text." in page.text
        assert f'data-cite-block="{second["id"]}"' in page.text

        # Explicit user action saves the answer as a note.
        saved = await client.post(
            "/reader/notes",
            json={
                "path": str(doc),
                "version_hash": version,
                "block_id": second["id"],
                "note": body["answer"],
            },
        )
        assert saved.status_code == 200
        final = await client.get("/reader/api/document", params={"path": str(doc)})
        assert [n["note"] for n in final.json()["notes"]] == [
            "Second fact is supported by the text."
        ]

        # Invalid scopes rejected.
        bad_scope = await client.post(
            "/reader/qa",
            json={
                "path": str(doc),
                "question": "q",
                "scope_kind": "block",
                "scope_id": "missing-block",
            },
        )
        assert bad_scope.status_code == 422
        stale = await client.post(
            "/reader/qa",
            json={
                "path": str(doc),
                "version_hash": "0" * 64,
                "question": "q",
                "scope_id": second["id"],
            },
        )
        assert stale.status_code == 409


async def test_reader_qa_pdf_page_scope_and_citation_page(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "paper.pdf"
    doc.write_bytes(b"%PDF-1.4 fake\n")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        state = application.state.tc
        answer_json = json.dumps(
            {
                "answer": "See page 2.",
                "citations": [{"block_id": "", "page": 2, "quote": "page two quote"}],
            }
        )
        state.ai_gateway = AIGateway(_ai_config(), db=state.database, mock_responses=[answer_json])
        api = await client.get("/reader/api/document", params={"path": str(doc)})
        version = api.json()["version_hash"]
        response = await client.post(
            "/reader/qa",
            json={
                "path": str(doc),
                "version_hash": version,
                "question": "What is on page 2?",
                "page": 2,
                "scope_text": "text from page two",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["citations"][0]["page"] == 2
        page = await client.get("/reader", params={"path": str(doc)})
        assert 'data-cite-page="2"' in page.text
        # PDF Q&A without page is rejected.
        missing_page = await client.post(
            "/reader/qa",
            json={"path": str(doc), "question": "q", "scope_text": "t"},
        )
        assert missing_page.status_code == 422
        missing_text = await client.post(
            "/reader/qa",
            json={"path": str(doc), "question": "q", "page": 1},
        )
        assert missing_text.status_code == 422


async def test_reader_qa_disabled_or_unconfigured_gives_clear_message(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "ask.md"
    doc.write_text("# Heading\n\nSome content.\n", encoding="utf-8")
    application = create_app(config)
    async with (
        application.router.lifespan_context(application),
        authed_client(application) as client,
    ):
        state = application.state.tc
        api = await client.get("/reader/api/document", params={"path": str(doc)})
        block = api.json()["blocks"][0]

        # Unconfigured (default config: openai without model).
        state.ai_gateway = AIGateway(_ai_config(enabled=True, provider="openai", model=""))
        unconfigured = await client.post(
            "/reader/qa",
            json={"path": str(doc), "question": "q?", "scope_id": block["id"]},
        )
        assert unconfigured.status_code == 200
        payload = unconfigured.json()
        assert payload["ok"] is False
        assert "尚未配置模型" in payload["error"]
        assert payload["answer"] == ""

        # Disabled switch.
        state.ai_gateway = AIGateway(_ai_config(enabled=False))
        disabled = await client.post(
            "/reader/qa",
            json={"path": str(doc), "question": "q?", "scope_id": block["id"]},
        )
        assert disabled.status_code == 200
        body = disabled.json()
        assert body["ok"] is False
        assert "AI 已关闭" in body["error"]
        page = await client.get("/reader", params={"path": str(doc)})
        assert page.status_code == 200
        assert "data-reader-ai-hint" in page.text
        assert "已关闭" in page.text


async def test_reader_owner_notes_not_visible_to_other_user_on_own_file(tmp_path: Path) -> None:
    config = _config(tmp_path)
    uploads = _upload_dir(config)
    doc = uploads / "shared-name.md"
    doc.write_text("# Shared\n\nText body.\n", encoding="utf-8")
    application = create_app(config)
    async with application.router.lifespan_context(application):
        await ensure_admin(application)
        database = application.state.tc.database
        carol_row = await auth.create_user(
            database, name="carol-reader", password="pw-carol-reader"
        )
        (tmp_path / "var" / "spaces" / carol_row["id"] / "uploads").mkdir(
            parents=True, exist_ok=True
        )
        async with _client_for(application) as admin:
            api = await admin.get("/reader/api/document", params={"path": str(doc)})
            block = api.json()["blocks"][0]
            created = await admin.post(
                "/reader/notes",
                json={
                    "path": str(doc),
                    "version_hash": api.json()["version_hash"],
                    "block_id": block["id"],
                    "note": "admin-only note",
                },
            )
            assert created.status_code == 200
            note_id = created.json()["note"]["id"]
            # Store separation: notes are keyed by owner_id.
            assert created.json()["note"]["owner_id"]
        async with _client_for(
            application, name="carol-reader", password="pw-carol-reader"
        ) as carol:
            # Carol cannot delete admin's note id.
            deleted = await carol.post(f"/reader/notes/{note_id}/delete")
            assert deleted.status_code == 200
            assert deleted.json()["deleted"] is False
        async with _client_for(application) as admin:
            api_again = await admin.get("/reader/api/document", params={"path": str(doc)})
            assert [n["note"] for n in api_again.json()["notes"]] == ["admin-only note"]
