from __future__ import annotations

import pytest

from task_center.errors import NotFoundError, ValidationError
from task_center.services import links
from task_center.storage.db import Database


@pytest.fixture
async def db(config):
    database = await Database.open(config)
    try:
        yield database
    finally:
        await database.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a?b=1#frag",
        "http://127.0.0.1:8765/l/x",
        "https://example.com/path with",  # whitespace rejected below
    ],
)
def test_validate_url_cases(url: str) -> None:
    if " " in url:
        with pytest.raises(ValidationError):
            links.validate_url(url)
    else:
        assert links.validate_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "javascript:alert(1)",
        "ftp://example.com/a",
        "https://",
        "https://user:pass@example.com/a",
        "https://example.com:bad/a",
    ],
)
def test_validate_url_rejects_invalid(url: str) -> None:
    with pytest.raises(ValidationError):
        links.validate_url(url)


async def test_ensure_link_dedupes_and_tracks_clicks(db) -> None:
    item, created = await links.ensure_link(
        db, url="https://example.com/a", title="", source="tech-radar/2026-W46"
    )
    assert created is True
    assert item["proxy_path"].startswith("/l/l_")

    again, created_again = await links.ensure_link(
        db,
        url="https://example.com/a",
        title="Article",
        source="tech-radar/2026-W46",
    )
    assert created_again is False
    assert again["id"] == item["id"]
    assert again["title"] == "Article"

    clicked = await links.record_click(db, str(item["id"]))
    assert clicked is not None
    assert clicked.click_count == 1
    assert clicked.first_clicked_at
    assert clicked.last_clicked_at

    page = await links.list_links(db, source="tech-radar/2026-W46")
    assert page["total"] == 1
    assert page["items"][0]["click_count"] == 1
    assert page["items"][0]["last_clicked_at"]


async def test_click_missing_link(db) -> None:
    assert await links.record_click(db, "l_missing") is None
    with pytest.raises(NotFoundError):
        await links.get_link(db, "l_missing")
