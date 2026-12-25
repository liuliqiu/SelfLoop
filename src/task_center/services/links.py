"""Outbound link registry, proxy identifiers, and aggregate click tracking.

Links are owned by the space that registered them.  The public ``/l/{id}``
proxy redirect and click counter stay anonymous so report links keep working
after they are shared, but listing/creating/reading link details is scoped to
the current account's readable spaces (own + created agent spaces).
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Link, LinkClick
from task_center.timeutil import now_iso

MAX_URL_LENGTH = 4096
MAX_TITLE_LENGTH = 500
MAX_SOURCE_LENGTH = 500


def validate_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise ValidationError("链接不能为空", code="invalid_link")
    if len(text) > MAX_URL_LENGTH:
        raise ValidationError("链接过长", code="invalid_link")
    if any(char.isspace() or ord(char) < 32 for char in text):
        raise ValidationError("链接不能包含空白或控制字符", code="invalid_link")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise ValidationError(f"链接无法解析: {exc}", code="invalid_link") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ValidationError("只支持 http/https 链接", code="invalid_link")
    if not parsed.hostname:
        raise ValidationError("链接缺少 host", code="invalid_link")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("链接不能包含用户名或密码", code="invalid_link")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValidationError(f"链接端口无效: {exc}", code="invalid_link") from exc
    return text


def proxy_path(link_id: str) -> str:
    return f"/l/{link_id}"


def link_dict(link: Link) -> dict[str, Any]:
    return {
        "id": link.id,
        "owner_id": link.owner_id,
        "actor_id": link.actor_id,
        "url": link.url,
        "title": link.title,
        "source": link.source,
        "created_at": link.created_at,
        "click_count": int(link.click_count),
        "first_clicked_at": link.first_clicked_at,
        "last_clicked_at": link.last_clicked_at,
        "proxy_path": proxy_path(link.id),
    }


async def ensure_link(
    db: Database,
    *,
    url: str,
    title: str = "",
    source: str = "",
    actor: AuthUser | None = None,
) -> tuple[dict[str, Any], bool]:
    acting = await access.resolve_actor(db, actor)
    clean_url = validate_url(url)
    clean_title = (title or "").strip()[:MAX_TITLE_LENGTH]
    clean_source = (source or "").strip()[:MAX_SOURCE_LENGTH]
    async with db.write_lock, db.session() as session:
        existing = await session.scalar(
            select(Link).where(
                Link.owner_id == acting.id,
                Link.url == clean_url,
                Link.source == clean_source,
            )
        )
        if existing is not None:
            if clean_title and not existing.title:
                existing.title = clean_title
                existing.actor_id = acting.id
                await session.commit()
            return link_dict(existing), False
        link = Link(
            id=f"l_{secrets.token_hex(8)}",
            owner_id=acting.id,
            actor_id=acting.id,
            url=clean_url,
            title=clean_title,
            source=clean_source,
            created_at=now_iso(),
            click_count=0,
        )
        session.add(link)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            existing = await session.scalar(
                select(Link).where(
                    Link.owner_id == acting.id,
                    Link.url == clean_url,
                    Link.source == clean_source,
                )
            )
            if existing is None:
                raise ConflictError("链接登记冲突，请重试", code="link_conflict") from exc
            return link_dict(existing), False
        return link_dict(link), True


async def get_link(
    db: Database,
    link_id: str,
    *,
    actor: AuthUser | None = None,
    system: bool = False,
) -> Link:
    """Load a link; scoped to readable spaces unless ``system=True``.

    ``system=True`` is only used by the public ``/l/{id}`` proxy redirect so
    links embedded in exported Markdown reports keep resolving.
    """
    async with db.session() as session:
        link = await session.get(Link, link_id)
    if link is None:
        raise NotFoundError("链接不存在", code="link_not_found")
    if not system:
        acting = await access.resolve_actor(db, actor)
        await access.assert_can_view(db, acting, link.owner_id)
    return link


async def record_click(db: Database, link_id: str) -> Link | None:
    """Record one link-proxy click: aggregate counters + a per-click event row."""
    now = now_iso()
    async with db.write_lock, db.session() as session:
        link = await session.get(Link, link_id)
        if link is None:
            return None
        link.click_count = int(link.click_count or 0) + 1
        if not link.first_clicked_at:
            link.first_clicked_at = now
        link.last_clicked_at = now
        session.add(
            LinkClick(
                id=f"lc_{secrets.token_hex(8)}",
                owner_id=link.owner_id,
                link_id=link.id,
                clicked_at=now,
            )
        )
        await session.commit()
        return link


def _event_epoch(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


async def list_link_clicks_between(
    db: Database,
    *,
    owner_id: str,
    start_utc: datetime,
    end_utc: datetime,
) -> list[dict[str, Any]]:
    """Return per-click link events for ``owner_id`` in ``[start_utc, end_utc)``."""
    start_ts = start_utc.timestamp()
    end_ts = end_utc.timestamp()
    # Query a padded window first (ISO strings may carry timezone offsets).
    pad = 2 * 86400
    from task_center.timeutil import iso

    low = iso(datetime.fromtimestamp(start_ts - pad, start_utc.tzinfo))
    high = iso(datetime.fromtimestamp(end_ts + pad, start_utc.tzinfo))
    async with db.session() as session:
        rows = (
            await session.execute(
                select(LinkClick, Link)
                .join(Link, Link.id == LinkClick.link_id)
                .where(
                    LinkClick.owner_id == owner_id,
                    LinkClick.clicked_at >= (low or ""),
                    LinkClick.clicked_at < (high or ""),
                )
                .order_by(LinkClick.clicked_at.asc())
            )
        ).all()
    events: list[dict[str, Any]] = []
    for click, link in rows:
        stamp = _event_epoch(str(click.clicked_at))
        if stamp is None or stamp < start_ts or stamp >= end_ts:
            continue
        events.append(
            {
                "id": click.id,
                "owner_id": click.owner_id,
                "link_id": link.id,
                "url": link.url,
                "title": link.title,
                "source": link.source,
                "clicked_at": click.clicked_at,
                "proxy_path": proxy_path(link.id),
            }
        )
    return events


async def list_link_events(
    db: Database,
    link_id: str,
    *,
    actor: AuthUser | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List recent click events for one link (owner-scoped read)."""
    link = await get_link(db, link_id, actor=actor)
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(LinkClick)
                    .where(LinkClick.owner_id == link.owner_id, LinkClick.link_id == link.id)
                    .order_by(LinkClick.clicked_at.desc())
                    .limit(max(1, min(limit, 500)))
                )
            )
            .scalars()
            .all()
        )
    return [
        {
            "id": row.id,
            "owner_id": row.owner_id,
            "link_id": row.link_id,
            "clicked_at": row.clicked_at,
        }
        for row in rows
    ]


async def list_links(
    db: Database,
    *,
    limit: int = 200,
    offset: int = 0,
    source: str | None = None,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> dict[str, Any]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    filters: list[Any] = [Link.owner_id.in_(owner_ids)]
    if source:
        filters.append(Link.source == source)
    async with db.session() as session:
        total = int(
            (
                await session.execute(select(func.count()).select_from(Link).where(*filters))
            ).scalar_one()
        )
        result = await session.execute(
            select(Link)
            .where(*filters)
            .order_by(
                Link.click_count.desc(),
                Link.last_clicked_at.desc(),
                Link.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        items = [link_dict(link) for link in result.scalars()]
    return {"items": items, "total": total, "limit": limit, "offset": offset}
