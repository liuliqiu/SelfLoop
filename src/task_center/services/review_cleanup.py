"""Historical dirty review data cleanup (issue #44).

Dry-run by default.  Cleans:
- ``draft.statements`` containing edit instructions / meta talk;
- auto-concatenated ``- 用户明确说法：...`` lines inside draft section content;
- optionally (``include_summaries``) the same lines in saved static summary
  Markdown.

Messages and ``draft_history`` are preserved for audit; static summaries are
never touched unless explicitly requested.  The operation is idempotent.
"""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select

from task_center.services import review_quality
from task_center.storage.db import Database
from task_center.storage.models import Review, ReviewProcess
from task_center.timeutil import now_iso


def clean_draft_state(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(new_state, report)`` without mutating the input state.

    Messages, ``draft_history`` and other history fields are left intact.
    """

    new_state = copy.deepcopy(state)
    report: dict[str, Any] = {
        "changed": False,
        "statements_removed": [],
        "lines_removed": [],
    }
    draft = new_state.get("draft")
    if not isinstance(draft, dict):
        return new_state, report
    statements = draft.get("statements")
    if isinstance(statements, list):
        kept, removed = review_quality.clean_statement_list(statements)
        if removed:
            report["statements_removed"] = removed
            draft["statements"] = kept
            report["changed"] = True
    sections = draft.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, dict):
                continue
            content = str(section.get("content") or "")
            cleaned, removed_lines = review_quality.strip_meta_lines(content)
            if removed_lines:
                section["content"] = cleaned
                report["lines_removed"].extend(removed_lines)
                report["changed"] = True
    if report["changed"]:
        draft["updated_at"] = now_iso()
    return new_state, report


def clean_summary_markdown(markdown: str) -> tuple[str, list[str]]:
    """Strip auto-concatenated meta lines from saved summary Markdown."""

    cleaned, removed = review_quality.strip_meta_lines(str(markdown or ""))
    return cleaned, removed


async def find_processes(db: Database, *, owner_id: str | None = None) -> list[ReviewProcess]:
    async with db.session() as session:
        statement = select(ReviewProcess)
        if owner_id:
            statement = statement.where(ReviewProcess.owner_id == owner_id)
        rows = (await session.execute(statement)).scalars().all()
    return list(rows)


async def run_cleanup(
    db: Database,
    *,
    apply: bool = False,
    include_summaries: bool = False,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Clean dirty review statements/meta lines; returns an audit report."""

    rows = await find_processes(db, owner_id=owner_id)
    process_reports: list[dict[str, Any]] = []
    changed_processes: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for row in rows:
        state = dict(row.state or {})
        new_state, report = clean_draft_state(state)
        if report["changed"]:
            item = {
                "id": row.id,
                "period_id": row.period_id,
                "owner_id": row.owner_id,
                "statements_removed": len(report["statements_removed"]),
                "lines_removed": len(report["lines_removed"]),
                "removed_samples": [
                    *[str(text)[:80] for text in report["statements_removed"][:3]],
                    *[str(text)[:80] for text in report["lines_removed"][:3]],
                ],
            }
            process_reports.append(item)
            changed_processes.append((row.id, new_state, report))
    summary_reports: list[dict[str, Any]] = []
    if include_summaries:
        async with db.session() as session:
            statement = select(Review)
            if owner_id:
                statement = statement.where(Review.owner_id == owner_id)
            review_rows = list((await session.execute(statement)).scalars().all())
        for review in review_rows:
            markdown = str(review.markdown or "")
            cleaned, removed = clean_summary_markdown(markdown)
            if removed:
                summary_reports.append(
                    {
                        "id": review.id,
                        "period_id": review.period_id,
                        "lines_removed": len(removed),
                    }
                )
                if apply:
                    async with db.write_lock, db.session() as session:
                        target = await session.get(Review, review.id)
                        if target is not None:
                            target.markdown = cleaned
                            target.updated_at = now_iso()
                            await session.commit()
    if apply and changed_processes:
        now = now_iso()
        async with db.write_lock, db.session() as process_session:
            for process_id, new_state, _report in changed_processes:
                row_target = await process_session.get(ReviewProcess, process_id)
                if row_target is None:
                    continue
                new_state["updated_at"] = now
                row_target.state = {**new_state}
                row_target.updated_at = now
            await process_session.commit()
    return {
        "dry_run": not apply,
        "include_summaries": bool(include_summaries),
        "processes_scanned": len(rows),
        "processes_changed": len(changed_processes),
        "statements_removed": sum(item["statements_removed"] for item in process_reports),
        "lines_removed": sum(item["lines_removed"] for item in process_reports),
        "processes": process_reports,
        "summaries_scanned": len(summary_reports) if include_summaries else 0,
        "summaries_changed": len(summary_reports),
        "summaries": summary_reports,
        "messages_preserved": True,
        "draft_history_preserved": True,
    }


__all__ = [
    "clean_draft_state",
    "clean_summary_markdown",
    "find_processes",
    "run_cleanup",
]
