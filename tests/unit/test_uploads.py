from __future__ import annotations

from dataclasses import replace

import pytest

from task_center.errors import ForbiddenError, ValidationError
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


def test_document_folders_upload_rename_move_delete(config) -> None:
    created = uploads.create_folder(config, relative_dir="", name="项目资料")
    assert created["kind"] == "directory"
    assert created["relative"] == "项目资料"
    sub = uploads.create_folder(config, relative_dir="项目资料", name="周报")
    assert sub["relative"] == "项目资料/周报"

    saved = uploads.save_markdown(
        config,
        filename="note.md",
        data=b"# Note\n\nbody\n",
        relative_dir="项目资料/周报",
    )
    assert saved["relative"] == "项目资料/周报/note.md"
    assert saved["root_id"].startswith("r_")
    assert saved["view_href"].startswith("/artifacts/view?root=")
    assert "项目资料" in str(saved["path"])

    listing = uploads.list_entries(config, relative="项目资料")
    assert [entry["name"] for entry in listing["entries"]] == ["周报"]
    nested = uploads.list_entries(config, relative="项目资料/周报")
    assert [entry["name"] for entry in nested["entries"]] == ["note.md"]
    assert nested["parent"] == "项目资料"
    assert nested["entries"][0]["relative"] == "项目资料/周报/note.md"

    # Review materials see nested uploads too.
    names = {item["name"] for item in uploads.list_uploads(config)}
    assert "note.md" in names

    renamed = uploads.rename_entry(config, relative="项目资料/周报/note.md", new_name="renamed.md")
    assert renamed["relative"] == "项目资料/周报/renamed.md"

    uploads.create_folder(config, relative_dir="", name="归档")
    moved = uploads.move_entry(config, relative="项目资料/周报/renamed.md", target_dir="归档")
    assert moved["relative"] == "归档/renamed.md"
    assert not (config.artifact_upload_dir / "项目资料" / "周报" / "renamed.md").exists()

    folders = uploads.list_folders(config)
    assert {folder["path"] for folder in folders} >= {"", "项目资料", "项目资料/周报", "归档"}

    uploads.delete_entry(config, relative="归档/renamed.md")
    assert not (config.artifact_upload_dir / "归档" / "renamed.md").exists()
    uploads.delete_entry(config, relative="项目资料")
    assert not (config.artifact_upload_dir / "项目资料").exists()


def test_document_folders_reject_escape_and_conflicts(config) -> None:
    uploads.create_folder(config, relative_dir="", name="A")
    with pytest.raises(ValidationError):
        uploads.create_folder(config, relative_dir="", name="A")
    for bad in ("../escape", "/abs", "a\\b", ".hidden", "a/../../b"):
        with pytest.raises(ValidationError):
            uploads.normalize_relative_path(bad)
    for bad_name in ("../x", "a/b", ".hidden", ""):
        with pytest.raises(ValidationError):
            uploads.create_folder(config, relative_dir="", name=bad_name)
    saved = uploads.save_markdown(config, filename="note.md", data=b"# Note\n", relative_dir="A")
    duplicate = uploads.save_markdown(
        config, filename="note.md", data=b"# Other\n", relative_dir="A"
    )
    assert duplicate["relative"] == "A/note-1.md"
    with pytest.raises(ValidationError):
        uploads.move_entry(config, relative="A/note.md", target_dir="A")
    assert saved["relative"] == "A/note.md"
    with pytest.raises(ValidationError):
        uploads.create_folder(config, relative_dir="A", name=".")


def test_document_folders_reject_symlink_escape(config, tmp_path) -> None:
    root = config.artifact_upload_dir
    root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("# secret\n", encoding="utf-8")
    (root / "link").symlink_to(outside, target_is_directory=True)
    listing = uploads.list_entries(config)
    assert "link" not in [entry["name"] for entry in listing["entries"]]
    with pytest.raises((ValidationError, ForbiddenError)):
        uploads.delete_entry(config, relative="link/secret.md")
