"""Raw response and Markdown artifact files."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .http import HttpResponse


@dataclass(frozen=True, slots=True)
class RawArtifact:
    path: Path
    meta_path: Path
    sha256: str
    size: int


@dataclass(slots=True)
class ArtifactWriter:
    raw_dir: Path
    markdown_dir: Path
    tz: ZoneInfo

    def write_raw(
        self,
        *,
        run_id: str,
        source: str,
        week: str,
        fetched_at: datetime,
        response: HttpResponse,
        page: int | None,
    ) -> RawArtifact:
        directory = self.raw_dir / week
        directory.mkdir(parents=True, exist_ok=True)
        stamp = fetched_at.astimezone(self.tz).strftime("%Y%m%dT%H%M%S")
        page_part = f"-page{page}" if page is not None else ""
        suffix = extension_for(response)
        name = f"{stamp}-{source}{page_part}-{run_id[:8]}{suffix}"
        path = directory / name
        atomic_write_bytes(path, response.body)
        digest = hashlib.sha256(response.body).hexdigest()
        meta = {
            "source": source,
            "url": response.url,
            "status": response.status,
            "content_type": response.content_type,
            "fetched_at": fetched_at.isoformat(timespec="seconds"),
            "bytes": len(response.body),
            "sha256": digest,
            "run_id": run_id,
            "page": page,
        }
        meta_path = path.with_suffix(path.suffix + ".meta.json")
        atomic_write_text(
            meta_path,
            json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        return RawArtifact(path=path, meta_path=meta_path, sha256=digest, size=len(response.body))

    def write_markdown(
        self,
        *,
        run_id: str,
        source: str,
        week: str,
        fetched_at: datetime,
        content: str,
    ) -> Path:
        directory = self.markdown_dir / week
        directory.mkdir(parents=True, exist_ok=True)
        stamp = fetched_at.astimezone(self.tz).strftime("%Y%m%dT%H%M%S")
        path = directory / f"{stamp}-{source}-{run_id[:8]}.md"
        atomic_write_text(path, content)
        return path


def extension_for(response: HttpResponse) -> str:
    content_type = response.content_type.lower()
    if "html" in content_type:
        return ".html"
    if "json" in content_type:
        return ".json"
    if "xml" in content_type or "atom" in content_type:
        return ".xml"
    return ".txt"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def relative_display(path: Path | None, home: Path) -> str:
    if path is None:
        return "-"
    try:
        return str(path.resolve().relative_to(home.resolve()))
    except ValueError:
        return str(path)


def error_document(
    *,
    source_label: str,
    source_url: str,
    fetched_at: datetime,
    raw_paths: tuple[Path, ...],
    error: str,
    tz: ZoneInfo,
) -> str:
    raw_lines = "\n".join(f"- `{path}`" for path in raw_paths) or "- 无（请求未成功）"
    return (
        f"# {source_label} 抓取失败\n\n"
        f"- 来源：{source_url}\n"
        f"- 抓取时间：{fetched_at.astimezone(tz).isoformat(timespec='seconds')}\n"
        f"- 错误：{error}\n"
        f"- 原始文件：\n{raw_lines}\n"
    )
