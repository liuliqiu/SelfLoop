from __future__ import annotations

from dataclasses import replace

import pytest

from task_center.errors import ValidationError
from task_center.services import uploads


def test_save_and_list_markdown(config) -> None:
    saved = uploads.save_markdown(
        config,
        filename="../../weekly.md",
        data=b"# Weekly\n\nhello\n",
    )
    assert saved["name"] == "weekly.md"
    assert saved["path"] == str(config.artifact_upload_dir / "weekly.md")
    assert (config.artifact_upload_dir / "weekly.md").read_text() == "# Weekly\n\nhello\n"

    again = uploads.save_markdown(config, filename="weekly.md", data=b"# Again\n")
    assert again["name"] == "weekly-1.md"
    items = uploads.list_uploads(config)
    assert {item["name"] for item in items} == {"weekly.md", "weekly-1.md"}


@pytest.mark.parametrize("filename", ["notes.exe", "notes.doc", "notes", ""])
def test_rejects_unsupported_document_suffixes(config, filename: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        uploads.save_markdown(config, filename=filename, data=b"# x\n")
    if filename:
        assert "只支持文档格式" in excinfo.value.message


@pytest.mark.parametrize(
    ("filename", "data"),
    [
        ("notes.txt", b"plain text\n"),
        ("data.csv", b"a,b\n1,2\n"),
        ("page.html", b"<h1>hi</h1>"),
        ("report.pdf", b"%PDF-1.4\n\x00fake\n"),
        ("brief.docx", b"PK\x03\x04fake-docx"),
        ("sheet.xlsx", b"PK\x03\x04fake-xlsx"),
        ("slides.pptx", b"PK\x03\x04fake-pptx"),
    ],
)
def test_saves_supported_documents(config, filename: str, data: bytes) -> None:
    saved = uploads.save_markdown(config, filename=filename, data=data)
    assert saved["name"] == filename
    assert saved["is_upload"] is True
    assert saved["is_markdown"] is False
    assert (config.artifact_upload_dir / filename).read_bytes() == data  # type: ignore[operator]
    names = {item["name"] for item in uploads.list_uploads(config)}
    assert filename in names


def test_rejects_invalid_content(config) -> None:
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="empty.md", data=b"")
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="binary.md", data=b"\xff\xfe")
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="nul.md", data=b"# x\x00")
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="nul.txt", data=b"a\x00b")
    small = replace(config, artifact_upload_max_bytes=1024)
    with pytest.raises(ValidationError):
        uploads.save_markdown(small, filename="big.md", data=b"x" * 2048)
