from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.tech_radar.artifacts import ArtifactWriter
from scripts.tech_radar.http import HttpResponse
from tech_radar_helpers import make_response


def test_raw_meta_and_markdown_are_written(tmp_path: Path) -> None:
    writer = ArtifactWriter(
        raw_dir=tmp_path / "raw",
        markdown_dir=tmp_path / "markdown",
        tz=ZoneInfo("Asia/Shanghai"),
    )
    body = b"<html>hello</html>"
    response = make_response(body, content_type="text/html; charset=utf-8")
    artifact = writer.write_raw(
        run_id="abcdef123456",
        source="github_trending",
        week="2026-W46",
        fetched_at=datetime(2026, 11, 15, 3, 0, tzinfo=UTC),
        response=response,
        page=None,
    )
    assert artifact.path.read_bytes() == body
    assert artifact.sha256 == hashlib.sha256(body).hexdigest()
    assert artifact.meta_path.exists()
    meta = artifact.meta_path.read_text(encoding="utf-8")
    assert '"sha256"' in meta
    assert '"content_type": "text/html; charset=utf-8"' in meta

    markdown = writer.write_markdown(
        run_id="abcdef123456",
        source="github_trending",
        week="2026-W46",
        fetched_at=datetime(2026, 11, 15, 3, 0, tzinfo=UTC),
        content="# hello\n",
    )
    assert markdown.read_text(encoding="utf-8") == "# hello\n"


def test_extension_detection() -> None:
    from scripts.tech_radar.artifacts import extension_for

    assert extension_for(make_response(b"", content_type="application/json")) == ".json"
    assert extension_for(make_response(b"", content_type="application/atom+xml")) == ".xml"
    assert extension_for(make_response(b"", content_type="text/html")) == ".html"
    assert extension_for(HttpResponse("u", 200, {}, b"")) == ".txt"
