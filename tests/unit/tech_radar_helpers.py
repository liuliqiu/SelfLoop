from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from scripts.tech_radar.config import Settings
from scripts.tech_radar.http import HttpResponse
from scripts.tech_radar.models import DAILY_SOURCE_KEYS

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "tech_radar"


def make_settings(tmp_path: Path, *, taxonomy_file: Path | None = None) -> Settings:
    home = tmp_path / "radar"
    settings = Settings(
        root_dir=REPO_ROOT,
        config_path=None,
        home=home,
        raw_dir=home / "raw",
        markdown_dir=home / "markdown",
        inputs_dir=home / "inputs",
        output_dir=home / "output",
        database_path=home / "radar.db",
        taxonomy_file=taxonomy_file or REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml",
        timezone="Asia/Shanghai",
        tz=ZoneInfo("Asia/Shanghai"),
        timeout_seconds=20.0,
        retries=2,
        delay_seconds=0.0,
        per_category=20,
        per_source=8,
        sources_enabled=DAILY_SOURCE_KEYS,
    )
    settings.ensure_dirs()
    return settings


def fixture_text(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def fixture_json(name: str) -> dict[str, Any]:
    data = json.loads(fixture_text(name))
    assert isinstance(data, dict)
    return data


def fixture_json_list(name: str) -> list[Any]:
    data = json.loads(fixture_text(name))
    assert isinstance(data, list)
    return data


class FakeHttpClient:
    def __init__(self, responses: Sequence[HttpResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, Mapping[str, Any] | None]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        self.calls.append((method, url, json_body))
        if not self._responses:
            raise AssertionError(f"没有为请求准备响应: {method} {url}")
        return self._responses.pop(0)


def response_json(payload: Mapping[str, Any], *, url: str = "https://example.com") -> HttpResponse:
    return make_response(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        url=url,
        content_type="application/json; charset=utf-8",
    )


def make_response(
    body: bytes,
    *,
    url: str = "https://example.com",
    content_type: str = "text/plain; charset=utf-8",
    status: int = 200,
) -> HttpResponse:
    return HttpResponse(
        url=url,
        status=status,
        headers={"content-type": content_type},
        body=body,
    )


def now_for_tests() -> datetime:
    return datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
