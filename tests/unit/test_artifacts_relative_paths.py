"""File-center relative path references (root id + root-relative path)."""

from __future__ import annotations

from pathlib import Path

import pytest

from task_center.errors import ForbiddenError, ValidationError
from task_center.services import artifacts


def _prepare(config) -> tuple[Path, Path, Path]:
    radar = config.artifact_roots[0]
    other = config.artifact_roots[1]
    uploads = config.artifact_upload_dir
    for root in (radar, other, uploads):
        assert root is not None
        root.mkdir(parents=True, exist_ok=True)
    return radar, other, uploads


def test_root_id_is_stable_opaque_and_root_list_exposes_id(config) -> None:
    radar, other, uploads = _prepare(config)
    first = artifacts.root_id_for(radar)
    assert first == artifacts.root_id_for(radar)
    assert first.startswith("r_")
    assert str(radar) not in first
    assert artifacts.root_id_for(other) != first
    roots = artifacts.roots(config, upload_roots=(radar, uploads))
    ids = {item["id"] for item in roots}
    assert {first, artifacts.root_id_for(uploads)} <= ids
    assert all(item["id"].startswith("r_") for item in roots)


def test_listing_and_reading_use_root_relative_paths(config) -> None:
    radar, _other, _uploads = _prepare(config)
    folder = radar / "output" / "week"
    folder.mkdir(parents=True)
    report = folder / "report.md"
    report.write_text("# Report\n", encoding="utf-8")
    root_id = artifacts.root_id_for(radar)

    root_listing = artifacts.list_directory(config, root_id=root_id)
    assert root_listing["root_id"] == root_id
    assert root_listing["relative"] == ""
    assert root_listing["parent"] is None
    output_entry = next(item for item in root_listing["entries"] if item["name"] == "output")
    assert output_entry["relative"] == "output"
    assert output_entry["root_id"] == root_id
    assert "/" not in output_entry["relative"].strip("/")

    listing = artifacts.list_directory(config, "output/week", root_id=root_id)
    assert listing["relative"] == "output/week"
    assert listing["parent"] == "output"
    entry = next(item for item in listing["entries"] if item["name"] == "report.md")
    assert entry["relative"] == "output/week/report.md"

    artifact = artifacts.read_artifact(config, "output/week/report.md", root_id=root_id)
    assert artifact["root_id"] == root_id
    assert artifact["relative"] == "output/week/report.md"
    assert artifact["parent"] == "output/week"
    assert artifact["content"] == "# Report\n"

    raw = artifacts.read_artifact_bytes(config, "output/week/report.md", root_id=root_id)
    assert raw["relative"] == "output/week/report.md"
    assert raw["data"] == b"# Report\n"

    url = artifacts.artifact_url("view", root_id, "output/week/report.md")
    assert url == f"/artifacts/view?root={root_id}&path=output/week/report.md"
    assert str(radar) not in url


def test_same_relative_path_resolves_by_root_id(config) -> None:
    radar, other, _uploads = _prepare(config)
    (radar / "same.md").write_text("# radar\n", encoding="utf-8")
    (other / "same.md").write_text("# other\n", encoding="utf-8")
    radar_id = artifacts.root_id_for(radar)
    other_id = artifacts.root_id_for(other)
    assert artifacts.read_artifact(config, "same.md", root_id=radar_id)["content"] == "# radar\n"
    assert artifacts.read_artifact(config, "same.md", root_id=other_id)["content"] == "# other\n"
    with pytest.raises(ForbiddenError):
        artifacts.read_artifact(config, "same.md", root_id="r_missing")


@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.md",
        "folder/../../secret.md",
        "/etc/passwd",
        "folder\\secret.md",
        ".hidden.md",
        "folder/.env",
        "bad\x00path.md",
    ],
)
def test_relative_path_validation_rejects_escape_and_absolute(config, bad_path: str) -> None:
    radar, _other, _uploads = _prepare(config)
    (radar / "secret.md").write_text("secret", encoding="utf-8")
    root_id = artifacts.root_id_for(radar)
    with pytest.raises((ValidationError, ForbiddenError)):
        artifacts.list_directory(config, bad_path, root_id=root_id)
    with pytest.raises((ValidationError, ForbiddenError)):
        artifacts.read_artifact(config, bad_path, root_id=root_id)


def test_symlink_escape_rejected_with_relative_path(config, tmp_path: Path) -> None:
    radar, _other, _uploads = _prepare(config)
    outside = tmp_path / "outside.md"
    outside.write_text("# outside\n", encoding="utf-8")
    (radar / "link.md").symlink_to(outside)
    root_id = artifacts.root_id_for(radar)
    with pytest.raises(ForbiddenError):
        artifacts.read_artifact(config, "link.md", root_id=root_id)


def test_root_id_for_another_owners_upload_root_is_rejected(config, tmp_path: Path) -> None:
    _radar, _other, uploads = _prepare(config)
    admin_doc = uploads / "private.md"
    admin_doc.write_text("# admin\n", encoding="utf-8")
    admin_root = artifacts.root_id_for(uploads)
    member_uploads = tmp_path / "member-uploads"
    member_uploads.mkdir()
    (member_uploads / "private.md").write_text("# member\n", encoding="utf-8")
    with pytest.raises(ForbiddenError):
        artifacts.read_artifact(
            config, "private.md", root_id=admin_root, upload_roots=(member_uploads,)
        )


def test_reference_for_path_and_legacy_absolute_fallback(config) -> None:
    radar, _other, uploads = _prepare(config)
    doc = radar / "nested" / "doc.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Doc\n", encoding="utf-8")
    ref = artifacts.reference_for_path(config, doc)
    assert ref == {
        "root_id": artifacts.root_id_for(radar),
        "relative": "nested/doc.md",
        "name": radar.name,
    }
    assert artifacts.artifact_url_for_path(config, doc, action="download") == (
        f"/artifacts/download?root={artifacts.root_id_for(radar)}&path=nested/doc.md"
    )
    uploaded = uploads / "note.md"
    uploaded.write_text("# Note\n", encoding="utf-8")
    upload_ref = artifacts.reference_for_path(config, uploaded)
    assert upload_ref is not None
    assert upload_ref["root_id"] == artifacts.root_id_for(uploads)
    assert upload_ref["relative"] == "note.md"
