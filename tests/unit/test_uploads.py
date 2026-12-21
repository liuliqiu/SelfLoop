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


@pytest.mark.parametrize("filename", ["notes.txt", "notes", "notes.json", ""])
def test_rejects_non_markdown(config, filename: str) -> None:
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename=filename, data=b"# x\n")


def test_rejects_invalid_content(config) -> None:
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="empty.md", data=b"")
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="binary.md", data=b"\xff\xfe")
    with pytest.raises(ValidationError):
        uploads.save_markdown(config, filename="nul.md", data=b"# x\x00")
    small = replace(config, artifact_upload_max_bytes=1024)
    with pytest.raises(ValidationError):
        uploads.save_markdown(small, filename="big.md", data=b"x" * 2048)
