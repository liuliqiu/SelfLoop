"""SQLite database setup and helpers."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import event, insert, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from task_center import __version__
from task_center.config import Config
from task_center.storage.models import Base, SchemaMeta
from task_center.timeutil import now_iso
from task_center.weekutil import majority_month, parse_week_label, week_end

SCHEMA_VERSION = "16"

_OWNED_TABLES = ("scripts", "tasks", "task_schedules", "runs")
_REVIEW_OWNED_TABLES = ("planner_entries", "planner_summaries", "planner_meta", "links")

_PLANNER_ENTRIES_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    entry_date VARCHAR(10) NOT NULL,
    tag VARCHAR(80) NOT NULL,
    start_time VARCHAR(5),
    end_time VARCHAR(5),
    content TEXT NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_PLANNER_SUMMARIES_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    title VARCHAR(200) NOT NULL,
    period_kind VARCHAR(16) NOT NULL,
    period_start VARCHAR(10) NOT NULL,
    period_end VARCHAR(10) NOT NULL,
    parent_id VARCHAR(40),
    content TEXT NOT NULL,
    source VARCHAR(16) NOT NULL,
    meta JSON NOT NULL,
    generated_at VARCHAR(40),
    edited_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_planner_summaries_owner_period
        UNIQUE (owner_id, period_start, period_end),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(parent_id) REFERENCES planner_summaries (id) ON DELETE SET NULL
)
"""

_PLANNER_META_DDL = """
CREATE TABLE {name} (
    owner_id VARCHAR(40) NOT NULL,
    key VARCHAR(64) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    value TEXT NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (owner_id, key),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_LINKS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    click_count INTEGER NOT NULL,
    first_clicked_at VARCHAR(40),
    last_clicked_at VARCHAR(40),
    PRIMARY KEY (id),
    CONSTRAINT uq_links_owner_url_source UNIQUE (owner_id, url, source),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""


def _ensure_v12_columns(conn: Any) -> None:
    """Add v12 additive columns (review Markdown result, planner card provenance)."""
    reviews_columns = _table_columns(conn, "reviews")
    if reviews_columns and "markdown" not in reviews_columns:
        conn.exec_driver_sql("ALTER TABLE reviews ADD COLUMN markdown TEXT NOT NULL DEFAULT ''")
    entry_columns = _table_columns(conn, "planner_entries")
    if entry_columns and "source" not in entry_columns:
        conn.exec_driver_sql(
            "ALTER TABLE planner_entries ADD COLUMN source JSON NOT NULL DEFAULT '{}'"
        )


_REVIEWS_V13_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    period_id VARCHAR(40) NOT NULL,
    intent TEXT NOT NULL,
    input_summary TEXT NOT NULL,
    output_text TEXT NOT NULL,
    change_did TEXT NOT NULL,
    change_self TEXT NOT NULL,
    next_steps TEXT NOT NULL,
    markdown TEXT NOT NULL,
    ai_meta JSON NOT NULL,
    generated_at VARCHAR(40),
    edited_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_reviews_period UNIQUE (period_id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_REVIEW_PROCESSES_V13_DDL = """
CREATE TABLE IF NOT EXISTS review_processes (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    period_id VARCHAR(40) NOT NULL,
    state JSON NOT NULL,
    skipped_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_review_processes_period UNIQUE (period_id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _legacy_markdown_from_row(row: dict[str, Any], meta: dict[str, Any]) -> str:
    legacy = meta.get("legacy")
    if isinstance(legacy, dict) and legacy.get("legacy_content"):
        return str(legacy["legacy_content"]).strip() + "\n"
    mapping = (
        ("intent", "意图"),
        ("input_summary", "输入"),
        ("output_text", "输出"),
        ("change_did", "做成了什么"),
        ("change_self", "自身改变"),
        ("next_steps", "下一步"),
    )
    lines: list[str] = []
    for key, title in mapping:
        value = str(row.get(key) or "").strip()
        if value:
            lines.extend([f"## {title}", "", value, ""])
    if lines:
        return "\n".join(lines).strip() + "\n"
    draft = meta.get("ai_draft")
    fields = draft.get("fields") if isinstance(draft, dict) else None
    if isinstance(fields, dict):
        for key, title in mapping:
            value = str(fields.get(key) or "").strip()
            if value:
                lines.extend([f"## {title}", "", value, ""])
    return "\n".join(lines).strip() + ("\n" if lines else "")


def _draft_process_state(row: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    raw_chat = meta.get("review_chat")
    if isinstance(raw_chat, dict):
        state = dict(raw_chat)
    else:
        state = {
            "version": 1,
            "messages": [],
            "draft": {
                "sections": [],
                "gaps": [],
                "next_steps": [],
                "strengthen": [],
                "statements": [],
                "updated_at": row.get("updated_at") or now_iso(),
            },
            "supplements": [],
            "ended": False,
            "ended_at": None,
            "next_candidates": [],
            "created_candidates": {},
            "created_at": row.get("created_at") or now_iso(),
            "updated_at": row.get("updated_at") or now_iso(),
        }
    state.setdefault("messages", [])
    state.setdefault("supplements", [])
    state.setdefault("next_candidates", [])
    state.setdefault("created_candidates", {})
    if isinstance(meta.get("ai_draft"), dict) or any(
        row.get(key)
        for key in (
            "intent",
            "input_summary",
            "output_text",
            "change_did",
            "change_self",
            "next_steps",
        )
    ):
        state["legacy_review"] = {
            "intent": row.get("intent") or "",
            "input_summary": row.get("input_summary") or "",
            "output_text": row.get("output_text") or "",
            "change_did": row.get("change_did") or "",
            "change_self": row.get("change_self") or "",
            "next_steps": row.get("next_steps") or "",
            "ai_draft": meta.get("ai_draft"),
            "ai_fields": meta.get("ai_fields"),
        }
    return state


def _migrate_v13(conn: Any) -> None:
    """Rebuild reviews as static summaries; move drafts/skips to processes."""
    columns = _table_columns(conn, "reviews")
    if not columns or "status" not in columns:
        return
    conn.exec_driver_sql(_REVIEW_PROCESSES_V13_DDL)
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_review_processes_owner_id ON review_processes (owner_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_review_processes_period_id ON review_processes (period_id)"
    )
    result = conn.exec_driver_sql("SELECT * FROM reviews")
    names = list(result.keys())
    rows = [dict(zip(names, list(item), strict=False)) for item in result.all()]
    summaries: list[dict[str, Any]] = []
    processes: list[dict[str, Any]] = []
    stamp = now_iso()
    for row in rows:
        meta = _json_dict(row.get("ai_meta"))
        status = str(row.get("status") or "draft")
        legacy = meta.get("legacy")
        legacy_content = (
            str(legacy.get("legacy_content")).strip()
            if isinstance(legacy, dict) and legacy.get("legacy_content")
            else ""
        )
        if status == "confirmed" or (status == "draft" and legacy_content):
            markdown = str(row.get("markdown") or "").strip()
            if not markdown:
                markdown = legacy_content or _legacy_markdown_from_row(row, meta)
            summaries.append(
                {
                    "id": row["id"],
                    "owner_id": row["owner_id"],
                    "actor_id": row["actor_id"],
                    "period_id": row["period_id"],
                    "intent": row.get("intent") or "",
                    "input_summary": row.get("input_summary") or "",
                    "output_text": row.get("output_text") or "",
                    "change_did": row.get("change_did") or "",
                    "change_self": row.get("change_self") or "",
                    "next_steps": row.get("next_steps") or "",
                    "markdown": markdown,
                    "ai_meta": json.dumps(meta, ensure_ascii=False),
                    "generated_at": row.get("generated_at"),
                    "edited_at": row.get("edited_at"),
                    "created_at": row.get("created_at") or stamp,
                    "updated_at": row.get("updated_at") or stamp,
                }
            )
            continue
        state = _draft_process_state(row, meta)
        processes.append(
            {
                "id": f"rp_{secrets.token_hex(8)}",
                "owner_id": row["owner_id"],
                "actor_id": row["actor_id"],
                "period_id": row["period_id"],
                "state": json.dumps(state, ensure_ascii=False),
                "skipped_at": (
                    row.get("confirmed_at") or row.get("updated_at") or stamp
                    if status == "skipped"
                    else None
                ),
                "created_at": row.get("created_at") or stamp,
                "updated_at": row.get("updated_at") or stamp,
            }
        )
    conn.exec_driver_sql("ALTER TABLE reviews RENAME TO _old_reviews")
    conn.exec_driver_sql(_REVIEWS_V13_DDL.format(name="reviews"))
    conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_reviews_owner_id ON reviews (owner_id)")
    conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_reviews_period_id ON reviews (period_id)")
    for item in summaries:
        conn.exec_driver_sql(
            "INSERT INTO reviews (id, owner_id, actor_id, period_id, intent, input_summary, "
            "output_text, change_did, change_self, next_steps, markdown, ai_meta, "
            "generated_at, edited_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["id"],
                item["owner_id"],
                item["actor_id"],
                item["period_id"],
                item["intent"],
                item["input_summary"],
                item["output_text"],
                item["change_did"],
                item["change_self"],
                item["next_steps"],
                item["markdown"],
                item["ai_meta"],
                item["generated_at"],
                item["edited_at"],
                item["created_at"],
                item["updated_at"],
            ),
        )
    for item in processes:
        conn.exec_driver_sql(
            "INSERT OR IGNORE INTO review_processes "
            "(id, owner_id, actor_id, period_id, state, skipped_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["id"],
                item["owner_id"],
                item["actor_id"],
                item["period_id"],
                item["state"],
                item["skipped_at"],
                item["created_at"],
                item["updated_at"],
            ),
        )
    conn.exec_driver_sql("DROP TABLE _old_reviews")


def _migrate_v16_user_profiles(conn: Any) -> None:
    """Add owner-level developer identity columns (schema v16, issue #36)."""
    users_columns = _table_columns(conn, "users")
    if not users_columns:
        return
    if "github_username" not in users_columns:
        conn.exec_driver_sql(
            "ALTER TABLE users ADD COLUMN github_username VARCHAR(64) NOT NULL DEFAULT ''"
        )
    if "git_emails" not in users_columns:
        conn.exec_driver_sql("ALTER TABLE users ADD COLUMN git_emails JSON NOT NULL DEFAULT '[]'")


def _migrate_v14_parent_links(conn: Any) -> None:
    """Recompute derived parent links for child periods (majority-month rule).

    Existing rows created under the old "Monday's month" default are repaired
    in place (e.g. 2026-W49 moves from 2026-11 to 2026-12).  Explicit boundary
    decisions still win.  Child dates/content and timestamps are untouched.
    """
    if not _table_columns(conn, "periods"):
        return
    decision_rows = conn.exec_driver_sql(
        "SELECT owner_id, child_kind, child_key, decision FROM boundary_decisions"
    ).all()
    decisions = {(str(row[0]), str(row[1]), str(row[2])): str(row[3]) for row in decision_rows}
    period_rows = conn.exec_driver_sql(
        "SELECT id, owner_id, kind, key, start_date, end_date, parent_kind, parent_key, "
        "parent_id FROM periods"
    ).all()
    ids = {(str(row[1]), str(row[2]), str(row[3])): str(row[0]) for row in period_rows}
    parent_kinds = {"week": "month", "month": "quarter", "quarter": "year"}
    for row in period_rows:
        kind = str(row[2])
        parent_kind = parent_kinds.get(kind)
        if parent_kind is None:
            continue
        owner_id = str(row[1])
        key = str(row[3])
        try:
            start = date.fromisoformat(str(row[4]))
            end = date.fromisoformat(str(row[5]))
        except ValueError:
            continue
        decision = decisions.get((owner_id, kind, key))
        if kind == "week":
            if decision == "prev":
                parent_key = f"{start.year}-{start.month:02d}"
            elif decision == "next":
                parent_key = f"{end.year}-{end.month:02d}"
            else:
                year, month = majority_month(start, end)
                parent_key = f"{year}-{month:02d}"
        elif kind == "month":
            if decision == "prev":
                anchor = start - timedelta(days=1)
            elif decision == "next":
                anchor = end + timedelta(days=1)
            else:
                anchor = start
            parent_key = f"{anchor.year}-Q{(anchor.month - 1) // 3 + 1}"
        else:
            if decision == "prev":
                parent_key = str(start.year - 1)
            elif decision == "next":
                parent_key = str(end.year + 1)
            else:
                parent_key = str(start.year)
        parent_id = ids.get((owner_id, parent_kind, parent_key))
        if row[6] != parent_kind or row[7] != parent_key or row[8] != parent_id:
            conn.exec_driver_sql(
                "UPDATE periods SET parent_kind = ?, parent_key = ?, parent_id = ? WHERE id = ?",
                (parent_kind, parent_key, parent_id, str(row[0])),
            )


def _container_bounds_for_migration(
    kind: str, key: str, config: dict[str, Any]
) -> tuple[date, date]:
    if kind == "multi_year":
        anchor_raw = config.get("anchor_date")
        if anchor_raw:
            anchor = date.fromisoformat(str(anchor_raw))
        else:
            anchor = date(int(key.split("-")[0]), 1, 1)
        raw_length = config.get("length")
        if raw_length is not None:
            length = int(raw_length)
        else:
            parts = key.split("-")
            length = int(parts[1]) - int(parts[0]) + 1 if anchor_raw is None else 5
        end = date(anchor.year + length, anchor.month, anchor.day) - timedelta(days=1)
        return anchor, end
    if kind == "week":
        start = parse_week_label(key)
        return start, week_end(start)
    if kind == "month":
        year_text, month_text = key.split("-")
        year, month = int(year_text), int(month_text)
        start = date(year, month, 1)
        next_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return start, next_first - timedelta(days=1)
    if kind == "quarter":
        year_text, quarter_text = key.split("-Q")
        year, quarter = int(year_text), int(quarter_text)
        start_month = (quarter - 1) * 3 + 1
        start = date(year, start_month, 1)
        end_year, end_month = (year + 1, 1) if start_month == 10 else (year, start_month + 3)
        return start, date(end_year, end_month, 1) - timedelta(days=1)
    if kind == "year":
        year = int(key)
        return date(year, 1, 1), date(year, 12, 31)
    raise ValueError(f"unknown period kind: {kind}")


def _migrate_v15_period_spans(conn: Any) -> None:
    """Recompute derived rollup spans for parent periods (schema v15).

    Parent ``start_date/end_date`` become the min/max span of existing directly
    assigned children (recursively week -> month -> quarter -> year ->
    multi_year), or empty string when no child exists.  Child dates/content,
    summaries and timestamps are untouched.  Idempotent.
    """
    if not _table_columns(conn, "periods"):
        return
    _migrate_v14_parent_links(conn)
    raw_rows = conn.exec_driver_sql(
        "SELECT id, owner_id, kind, key, start_date, end_date, parent_kind, parent_key, "
        "parent_id, status, config FROM periods"
    ).all()
    parsed_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        config_raw = row[10]
        if isinstance(config_raw, str):
            try:
                config = json.loads(config_raw) if config_raw else {}
            except ValueError:
                config = {}
        elif isinstance(config_raw, dict):
            config = dict(config_raw)
        else:
            config = {}
        parsed_rows.append(
            {
                "id": str(row[0]),
                "owner_id": str(row[1]),
                "kind": str(row[2]),
                "key": str(row[3]),
                "start_date": str(row[4] or ""),
                "end_date": str(row[5] or ""),
                "parent_kind": row[6],
                "parent_key": row[7],
                "parent_id": row[8],
                "status": str(row[9] or "open"),
                "config": config,
            }
        )

    def update_row(item: dict[str, Any], *, parent: bool = False, span: bool = False) -> None:
        if parent:
            conn.exec_driver_sql(
                "UPDATE periods SET parent_kind = ?, parent_key = ?, parent_id = ? WHERE id = ?",
                (
                    item["parent_kind"],
                    item["parent_key"],
                    item["parent_id"],
                    item["id"],
                ),
            )
        if span:
            conn.exec_driver_sql(
                "UPDATE periods SET start_date = ?, end_date = ? WHERE id = ?",
                (item["start_date"], item["end_date"], item["id"]),
            )

    owners: dict[str, list[dict[str, Any]]] = {}
    for item in parsed_rows:
        owners.setdefault(item["owner_id"], []).append(item)

    for rows in owners.values():
        by_id = {item["id"]: item for item in rows}
        # 1) Re-derive year -> multi_year links using container bounds.
        blocks = sorted(
            (
                item
                for item in rows
                if item["kind"] == "multi_year" and item["status"] != "archived"
            ),
            key=lambda item: item["key"],
        )
        for item in rows:
            if item["kind"] != "year":
                continue
            try:
                y_start, y_end = _container_bounds_for_migration("year", item["key"], {})
            except (ValueError, IndexError):
                continue
            chosen: dict[str, Any] | None = None
            for block in blocks:
                try:
                    b_start, b_end = _container_bounds_for_migration(
                        "multi_year", block["key"], block["config"]
                    )
                except (ValueError, IndexError):
                    continue
                if b_start <= y_start and b_end >= y_end:
                    chosen = block
                    break
            desired = (
                ("multi_year", chosen["key"], chosen["id"])
                if chosen is not None
                else (None, None, None)
            )
            if (
                item["parent_kind"],
                item["parent_key"],
                item["parent_id"],
            ) != desired:
                item["parent_kind"], item["parent_key"], item["parent_id"] = desired
                update_row(item, parent=True)

        # 2) Week leaves always use canonical ISO bounds.
        for item in rows:
            if item["kind"] != "week":
                continue
            try:
                w_start, w_end = _container_bounds_for_migration("week", item["key"], {})
            except (ValueError, IndexError):
                continue
            new_start, new_end = w_start.isoformat(), w_end.isoformat()
            if item["start_date"] != new_start or item["end_date"] != new_end:
                item["start_date"], item["end_date"] = new_start, new_end
                update_row(item, span=True)

        # 3) Parent spans from existing assigned direct children (recursive).
        for parent_kind, child_kind in (
            ("month", "week"),
            ("quarter", "month"),
            ("year", "quarter"),
            ("multi_year", "year"),
        ):
            groups: dict[str, list[dict[str, Any]]] = {}
            for child in rows:
                if child["kind"] != child_kind:
                    continue
                if child["parent_kind"] != parent_kind or not child["parent_key"]:
                    continue
                if child["parent_kind"] == "multi_year" and child["parent_id"] not in by_id:
                    continue
                groups.setdefault(str(child["parent_key"]), []).append(child)
            for item in rows:
                if item["kind"] != parent_kind:
                    continue
                children = groups.get(item["key"], [])
                starts = [child["start_date"] for child in children if child["start_date"]]
                ends = [child["end_date"] for child in children if child["end_date"]]
                new_start = min(starts) if starts else ""
                new_end = max(ends) if ends else ""
                if item["start_date"] != new_start or item["end_date"] != new_end:
                    item["start_date"], item["end_date"] = new_start, new_end
                    update_row(item, span=True)


_REVIEW_DDL = {
    "planner_entries": _PLANNER_ENTRIES_DDL,
    "planner_summaries": _PLANNER_SUMMARIES_DDL,
    "planner_meta": _PLANNER_META_DDL,
    "links": _LINKS_DDL,
}

_REVIEW_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_owner_id ON planner_entries (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_entry_date ON planner_entries (entry_date)",
    "CREATE INDEX IF NOT EXISTS ix_planner_entries_tag ON planner_entries (tag)",
    "CREATE INDEX IF NOT EXISTS ix_planner_summaries_owner_id ON planner_summaries (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_planner_summaries_parent_id ON planner_summaries (parent_id)",
    "CREATE INDEX IF NOT EXISTS ix_links_owner_id ON links (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_links_last_clicked_at ON links (last_clicked_at)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_owner_id ON link_clicks (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_link_id ON link_clicks (link_id)",
    "CREATE INDEX IF NOT EXISTS ix_link_clicks_clicked_at ON link_clicks (clicked_at)",
)

_REVIEW_FALLBACK_COLUMNS: dict[str, dict[str, str]] = {
    "planner_entries": {
        "content": "''",
        "source": "'{}'",
        "created_at": "''",
        "updated_at": "''",
    },
    "planner_summaries": {
        "content": "''",
        "source": "'manual'",
        "meta": "'{}'",
        "created_at": "''",
        "updated_at": "''",
    },
    "planner_meta": {"value": "''", "updated_at": "''"},
    "links": {
        "title": "''",
        "source": "''",
        "created_at": "''",
        "click_count": "0",
    },
}

_SCRIPTS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    name VARCHAR(128) COLLATE NOCASE NOT NULL,
    description TEXT NOT NULL,
    executable VARCHAR(512) NOT NULL,
    argv_template JSON NOT NULL,
    params JSON NOT NULL,
    cwd TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    source_command TEXT NOT NULL,
    warnings JSON NOT NULL,
    version INTEGER NOT NULL,
    content_hash VARCHAR(64) NOT NULL,
    archived_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    last_run_at VARCHAR(40),
    run_count INTEGER NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_scripts_owner_name UNIQUE (owner_id, name),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_TASKS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    name VARCHAR(128) COLLATE NOCASE NOT NULL,
    description TEXT NOT NULL,
    script_id VARCHAR(40) NOT NULL,
    params JSON NOT NULL,
    archived_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    last_run_at VARCHAR(40),
    run_count INTEGER NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_tasks_owner_name UNIQUE (owner_id, name),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(script_id) REFERENCES scripts (id) ON DELETE RESTRICT
)
"""

_TASK_SCHEDULES_DDL = """
CREATE TABLE {name} (
    task_id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    cron VARCHAR(128) NOT NULL,
    enabled BOOLEAN NOT NULL,
    next_run_at VARCHAR(40),
    last_fire_at VARCHAR(40),
    last_error TEXT NOT NULL,
    allow_dangerous BOOLEAN NOT NULL,
    success_policy VARCHAR(32) DEFAULT 'keep' NOT NULL,
    last_success_at VARCHAR(40),
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    PRIMARY KEY (task_id),
    FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT
)
"""

_RUNS_DDL = """
CREATE TABLE {name} (
    id VARCHAR(40) NOT NULL,
    owner_id VARCHAR(40) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    script_id VARCHAR(40) NOT NULL,
    task_id VARCHAR(40),
    script_version INTEGER NOT NULL,
    script_name VARCHAR(128) NOT NULL,
    task_name VARCHAR(128),
    params JSON NOT NULL,
    definition JSON NOT NULL,
    argv JSON NOT NULL,
    command_preview TEXT NOT NULL,
    cwd TEXT NOT NULL,
    status VARCHAR(20) NOT NULL,
    created_at VARCHAR(40) NOT NULL,
    started_at VARCHAR(40),
    finished_at VARCHAR(40),
    duration_ms INTEGER,
    pid INTEGER,
    exit_code INTEGER,
    term_signal INTEGER,
    error_type VARCHAR(32),
    error_message TEXT,
    stdout_path TEXT,
    stderr_path TEXT,
    stdout_bytes INTEGER NOT NULL,
    stderr_bytes INTEGER NOT NULL,
    stdout_lines INTEGER NOT NULL,
    stderr_lines INTEGER NOT NULL,
    stdout_truncated INTEGER NOT NULL,
    stderr_truncated INTEGER NOT NULL,
    summary JSON,
    summary_text TEXT,
    cancel_requested_at VARCHAR(40),
    requested_from VARCHAR(16) NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT,
    FOREIGN KEY(script_id) REFERENCES scripts (id) ON DELETE RESTRICT,
    FOREIGN KEY(task_id) REFERENCES tasks (id) ON DELETE SET NULL
)
"""

_NEW_DDL = {
    "scripts": _SCRIPTS_DDL,
    "tasks": _TASKS_DDL,
    "task_schedules": _TASK_SCHEDULES_DDL,
    "runs": _RUNS_DDL,
}

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_scripts_owner_id ON scripts (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_owner_id ON tasks (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_script_id ON tasks (script_id)",
    "CREATE INDEX IF NOT EXISTS ix_task_schedules_owner_id ON task_schedules (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_task_schedules_next_run_at ON task_schedules (next_run_at)",
    "CREATE INDEX IF NOT EXISTS ix_runs_owner_id ON runs (owner_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_script_id ON runs (script_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_task_id ON runs (task_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_status ON runs (status)",
    "CREATE INDEX IF NOT EXISTS ix_runs_created_at ON runs (created_at)",
)

_FALLBACK_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "scripts": [
        ("description", "''"),
        ("executable", "''"),
        ("argv_template", "'[]'"),
        ("params", "'[]'"),
        ("cwd", "''"),
        ("timeout_seconds", "3600"),
        ("source_command", "''"),
        ("warnings", "'[]'"),
        ("version", "1"),
        ("content_hash", "''"),
        ("created_at", "''"),
        ("updated_at", "''"),
        ("run_count", "0"),
    ],
    "tasks": [
        ("description", "''"),
        ("params", "'{}'"),
        ("created_at", "''"),
        ("updated_at", "''"),
        ("run_count", "0"),
    ],
    "task_schedules": [
        ("cron", "'* * * * *'"),
        ("enabled", "1"),
        ("last_error", "''"),
        ("allow_dangerous", "0"),
        ("success_policy", "'keep'"),
        ("created_at", "''"),
        ("updated_at", "''"),
    ],
    "runs": [
        ("script_version", "1"),
        ("script_name", "''"),
        ("params", "'{}'"),
        ("definition", "'{}'"),
        ("argv", "'[]'"),
        ("command_preview", "''"),
        ("cwd", "''"),
        ("status", "'failed'"),
        ("created_at", "''"),
        ("stdout_bytes", "0"),
        ("stderr_bytes", "0"),
        ("stdout_lines", "0"),
        ("stderr_lines", "0"),
        ("stdout_truncated", "0"),
        ("stderr_truncated", "0"),
        ("requested_from", "'web'"),
    ],
}


class DatabaseError(RuntimeError):
    pass


def _ensure_schedule_success_columns(conn: Any) -> None:
    """Add v4 schedule columns without rebuilding existing tables."""
    columns = {str(row[1]) for row in conn.exec_driver_sql("PRAGMA table_info(task_schedules)")}
    if "success_policy" not in columns:
        conn.exec_driver_sql(
            "ALTER TABLE task_schedules "
            "ADD COLUMN success_policy VARCHAR(32) NOT NULL DEFAULT 'keep'"
        )
    if "last_success_at" not in columns:
        conn.exec_driver_sql("ALTER TABLE task_schedules ADD COLUMN last_success_at VARCHAR(40)")


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).first()
    return row is not None


def _table_columns(conn: Any, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}


def _table_sql(conn: Any, table: str) -> str:
    row = conn.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).first()
    return str(row[0] or "") if row is not None else ""


def _default_owner_id(conn: Any) -> str:
    """Return the default human admin id, creating/using one if needed."""
    row = conn.exec_driver_sql(
        "SELECT id FROM users WHERE type='human' AND role='admin' "
        "ORDER BY created_at ASC, id ASC LIMIT 1"
    ).first()
    if row is not None:
        return str(row[0])
    existing = conn.exec_driver_sql(
        "SELECT id, role FROM users WHERE type='human' AND lower(name)='admin' LIMIT 1"
    ).first()
    if existing is not None:
        conn.exec_driver_sql(
            "UPDATE users SET role='admin', updated_at=? WHERE id=?",
            (now_iso(), str(existing[0])),
        )
        return str(existing[0])
    owner_id = f"u_{secrets.token_hex(8)}"
    stamp = now_iso()
    conn.exec_driver_sql(
        "INSERT INTO users (id, name, type, role, status, created_by, password_hash, "
        "created_at, updated_at) VALUES (?, 'admin', 'human', 'admin', 'active', NULL, NULL, ?, ?)",
        (owner_id, stamp, stamp),
    )
    return owner_id


def _table_is_v7(conn: Any, table: str) -> bool:
    columns = _table_columns(conn, table)
    if not {"owner_id", "actor_id"} <= columns:
        return False
    sql = _table_sql(conn, table)
    if "REFERENCES users" not in sql:
        return False
    if table == "scripts":
        return "uq_scripts_owner_name" in sql
    if table == "tasks":
        return "uq_tasks_owner_name" in sql
    return True


def _migrate_v7_ownership(conn: Any) -> None:
    """Add owner_id/actor_id, backfill old data to default admin, adjust uniques."""
    if all(_table_is_v7(conn, table) for table in _OWNED_TABLES):
        return
    default_owner = _default_owner_id(conn)
    literals = {table: _sql_literal(default_owner) for table in _OWNED_TABLES}
    old_columns = {table: _table_columns(conn, table) for table in _OWNED_TABLES}

    # Rename old tables first so SQLite keeps old cross-references pointing at
    # the ``_old_*`` names; the new tables can then reference the final names.
    for table in _OWNED_TABLES:
        if _table_exists(conn, table):
            conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO _old_{table}")

    for table in _OWNED_TABLES:
        conn.exec_driver_sql(_NEW_DDL[table].format(name=table))

    def copy_columns(table: str) -> tuple[list[str], list[str]]:
        target_columns = [
            str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")
        ]
        available = old_columns[table]
        owners = (
            f"COALESCE(NULLIF(owner_id, ''), {literals[table]})"
            if "owner_id" in available
            else literals[table]
        )
        actors = (
            f"COALESCE(NULLIF(actor_id, ''), {literals[table]})"
            if "actor_id" in available
            else owners
        )
        names: list[str] = []
        selects: list[str] = []
        for column in target_columns:
            if column == "owner_id":
                names.append("owner_id")
                selects.append(owners)
            elif column == "actor_id":
                names.append("actor_id")
                selects.append(actors)
            elif column in available:
                names.append(f'"{column}"')
                selects.append(f'"{column}"')
            else:
                fallback = dict(_FALLBACK_COLUMNS.get(table, [])).get(column)
                if fallback is None:
                    continue
                names.append(f'"{column}"')
                selects.append(fallback)
        return names, selects

    for table in ("scripts", "tasks", "task_schedules", "runs"):
        if not old_columns[table]:
            continue
        names, selects = copy_columns(table)
        conn.exec_driver_sql(
            f"INSERT INTO {table} ({', '.join(names)}) "
            f"SELECT {', '.join(selects)} FROM _old_{table}"
        )

    for table in ("runs", "task_schedules", "tasks", "scripts"):
        if _table_exists(conn, f"_old_{table}"):
            conn.exec_driver_sql(f"DROP TABLE _old_{table}")
    for statement in _INDEX_SQL:
        conn.exec_driver_sql(statement)


def _planner_meta_primary_key(conn: Any, table: str) -> list[str]:
    rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").all()
    ordered = sorted(rows, key=lambda row: int(row[5] or 0))
    return [str(row[1]) for row in ordered if int(row[5] or 0)]


def _table_is_v8_review(conn: Any, table: str) -> bool:
    columns = _table_columns(conn, table)
    if not {"owner_id", "actor_id"} <= columns:
        return False
    sql = _table_sql(conn, table)
    if "REFERENCES users" not in sql:
        return False
    if table == "planner_summaries":
        return "uq_planner_summaries_owner_period" in sql
    if table == "links":
        return "uq_links_owner_url_source" in sql
    if table == "planner_meta":
        return _planner_meta_primary_key(conn, table) == ["owner_id", "key"]
    return True


def _migrate_v8_review_ownership(conn: Any) -> None:
    """Add owner_id/actor_id to review/link tables and scope their unique keys."""
    if all(_table_is_v8_review(conn, table) for table in _REVIEW_OWNED_TABLES):
        return
    default_owner = _default_owner_id(conn)
    literal = _sql_literal(default_owner)
    old_columns = {table: _table_columns(conn, table) for table in _REVIEW_OWNED_TABLES}

    for table in _REVIEW_OWNED_TABLES:
        if _table_exists(conn, table):
            conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO _old_{table}")

    for table in _REVIEW_OWNED_TABLES:
        conn.exec_driver_sql(_REVIEW_DDL[table].format(name=table))

    conn.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
    try:
        for table in _REVIEW_OWNED_TABLES:
            available = old_columns[table]
            if not available:
                continue
            target_columns = [
                str(row[1]) for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")
            ]
            owners = (
                f"COALESCE(NULLIF(owner_id, ''), {literal})" if "owner_id" in available else literal
            )
            actors = (
                f"COALESCE(NULLIF(actor_id, ''), {literal})" if "actor_id" in available else owners
            )
            names: list[str] = []
            selects: list[str] = []
            for column in target_columns:
                if column == "owner_id":
                    names.append("owner_id")
                    selects.append(owners)
                elif column == "actor_id":
                    names.append("actor_id")
                    selects.append(actors)
                elif column in available:
                    names.append(f'"{column}"')
                    selects.append(f'"{column}"')
                else:
                    fallback = _REVIEW_FALLBACK_COLUMNS.get(table, {}).get(column)
                    if fallback is None:
                        continue
                    names.append(f'"{column}"')
                    selects.append(fallback)
            conn.exec_driver_sql(
                f"INSERT INTO {table} ({', '.join(names)}) "
                f"SELECT {', '.join(selects)} FROM _old_{table}"
            )
    finally:
        conn.exec_driver_sql("PRAGMA defer_foreign_keys = OFF")

    for table in ("planner_summaries", "planner_entries", "planner_meta", "links"):
        if _table_exists(conn, f"_old_{table}"):
            conn.exec_driver_sql(f"DROP TABLE _old_{table}")
    for statement in _REVIEW_INDEX_SQL:
        conn.exec_driver_sql(statement)


class Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        self.write_lock = asyncio.Lock()

    @classmethod
    async def open(cls, config: Config) -> Database:
        config.ensure_dirs()
        engine = create_async_engine(
            config.db_url,
            connect_args={"timeout": 10},
            pool_pre_ping=True,
        )

        @event.listens_for(engine.sync_engine, "connect")
        def _set_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = NORMAL")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.close()

        db = cls(engine)
        await db._init_schema()
        return db

    async def _init_schema(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            result = await conn.execute(
                select(SchemaMeta.value).where(SchemaMeta.key == "schema_version")
            )
            version = result.scalar_one_or_none()
            if version is None:
                await conn.execute(
                    insert(SchemaMeta),
                    [
                        {"key": "schema_version", "value": SCHEMA_VERSION},
                        {"key": "app_version", "value": __version__},
                        {"key": "created_at", "value": now_iso()},
                    ],
                )
            elif version in {"1", "2", "3"}:
                await conn.run_sync(_ensure_schedule_success_columns)
                await conn.run_sync(_migrate_v7_ownership)
                await conn.run_sync(_migrate_v8_review_ownership)
                await conn.run_sync(_ensure_v12_columns)
                await conn.run_sync(_migrate_v13)
                await conn.run_sync(_migrate_v14_parent_links)
                await conn.run_sync(_migrate_v15_period_spans)
                await conn.run_sync(_migrate_v16_user_profiles)
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "schema_version")
                    .values(value=SCHEMA_VERSION)
                )
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "app_version")
                    .values(value=__version__)
                )
            elif version in {"4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15"}:
                # v5 planner tables, v6 auth tables, v7 automation ownership,
                # v8 review/link/uploads ownership, v9 collaboration tables,
                # v10 period domain tables, v11 AI tool audit, v12 link click
                # events + additive columns, v13 static summaries + dynamic
                # review_processes/revisions, v14 derived parent-link repair
                # (majority-month default), v15 derived period rollup spans,
                # v16 owner-level GitHub/git identity profile columns.
                # Tables are created by metadata.create_all above; old
                # tables/data are migrated by
                # _migrate_v13/_migrate_v14_parent_links/_migrate_v15_period_spans/
                # _migrate_v16_user_profiles;
                # legacy planner_* rows remain untouched.
                await conn.run_sync(_migrate_v7_ownership)
                await conn.run_sync(_migrate_v8_review_ownership)
                await conn.run_sync(_ensure_v12_columns)
                await conn.run_sync(_migrate_v13)
                await conn.run_sync(_migrate_v14_parent_links)
                await conn.run_sync(_migrate_v15_period_spans)
                await conn.run_sync(_migrate_v16_user_profiles)
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "schema_version")
                    .values(value=SCHEMA_VERSION)
                )
                await conn.execute(
                    update(SchemaMeta)
                    .where(SchemaMeta.key == "app_version")
                    .values(value=__version__)
                )
            elif version != SCHEMA_VERSION:
                raise DatabaseError(
                    f"数据库 schema 版本不匹配: {version}，程序需要 {SCHEMA_VERSION}。"
                    "请备份 var/ 后升级或重置。"
                )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def close(self) -> None:
        await self.engine.dispose()

    async def scalar(self, statement: Any) -> Any:
        async with self.session() as session:
            result = await session.execute(statement)
            return result.scalar_one_or_none()

    async def execute(self, statement: Any) -> None:
        async with self.session() as session:
            await session.execute(statement)
            await session.commit()

    async def ping(self) -> bool:
        try:
            async with self.session() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False


async def database_exists(path: Path) -> bool:
    return path.exists()
