"""Maintenance reminder scan workflow (advisory only)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from task_center.ai_gateway import AIGateway
from task_center.services import captures, periods, review_cadence, rollup
from task_center.services.ai_workflows._common import (
    _owner_write,
    _suggestion_dict,
)
from task_center.storage.db import Database
from task_center.storage.models import AiSuggestion
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, week_label, week_start


async def maintenance_scan(
    db: Database,
    gateway: AIGateway | None = None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    today: date | None = None,
    weeks: int = 6,
) -> dict[str, Any]:
    """Advisory maintenance scan (rules first, optional AI summary; no writes to data)."""
    import secrets

    acting, target = await _owner_write(db, actor, owner_id)
    day = today or date.today()
    issues: list[dict[str, Any]] = []

    entries = await review_cadence.week_catchup_entries(
        db, actor=acting, owner_id=target, today=day, weeks=weeks
    )
    current_week = week_label(week_start(day))
    for entry in entries:
        week = entry["week"]
        status = entry["status"]
        if entry["rhythm"]["stage"] == "upcoming":
            continue
        if status == "missing":
            issues.append(
                {
                    "kind": "missing_review",
                    "ref": week,
                    "reason": f"{week} 尚未开始复盘（{entry['rhythm']['label']}）",
                }
            )
        elif status == "draft":
            issues.append(
                {
                    "kind": "unconfirmed_review",
                    "ref": week,
                    "reason": f"{week} 复盘仍是草稿，未确认（{entry['rhythm']['label']}）",
                }
            )
        elif week != current_week and status == "confirmed":
            continue
    all_captures = await captures.list_captures(db, actor=acting, owner_id=target, limit=1000)
    cutoff = day - timedelta(days=14)
    for capture in all_captures:
        if capture.get("status") != "inbox":
            continue
        stamp = str(capture.get("occurred_at") or "")[:10]
        if not stamp:
            continue
        try:
            occurred = parse_date(stamp)
        except ValueError:
            continue
        if occurred < cutoff:
            issues.append(
                {
                    "kind": "stale_capture",
                    "ref": str(capture["id"]),
                    "reason": f"收件箱捕获自 {stamp} 起未整理（{(day - occurred).days} 天）",
                }
            )
    link_groups: dict[str, list[str]] = {}
    for capture in all_captures:
        link = str(capture.get("link") or "").strip().rstrip("/").lower()
        if link:
            link_groups.setdefault(link, []).append(str(capture["id"]))
    for link, ids in link_groups.items():
        if len(ids) > 1:
            issues.append(
                {
                    "kind": "duplicate_link",
                    "ref": ids[0],
                    "reason": f"发现 {len(ids)} 条相同链接捕获: {', '.join(ids)}（{link}）",
                    "refs": ids,
                }
            )
    non_week = await periods.list_periods(db, actor=acting, owner_id=target)
    stale_rollups: list[dict[str, Any]] = []
    for period in non_week:
        if period["kind"] == "week":
            continue
        try:
            plan = await rollup.rollup_plan(db, period["id"], actor=acting, owner_id=target)
        except Exception:
            continue
        if plan["stale"]:
            stale_rollups.append({"id": period["id"], "kind": period["kind"], "key": period["key"]})
            issues.append(
                {
                    "kind": "stale_rollup",
                    "ref": period["id"],
                    "reason": f"上卷草稿可能过期: {period['kind']} {period['key']}",
                }
            )
    rules_issues = [dict(issue) for issue in issues]
    status = "ok"
    error = ""
    ai_generated_meta: dict[str, Any] | None = None
    fallback = False
    if gateway is not None:
        materials = "\n".join(
            f"- {issue['kind']} [{issue['ref']}]: {issue['reason']}" for issue in issues
        )
        result = await gateway.invoke(
            "maintenance.scan",
            {"materials": materials or "(无规则发现)"},
            context={
                "facts": {
                    "today": day.isoformat(),
                    "rule_issue_count": len(issues),
                    "issues": materials or "(none)",
                },
                "untrusted": [],
            },
            owner_id=target,
            actor_id=acting.id,
        )
        if result.ok:
            status = "ok"
            ai_generated_meta = dict(result.ai_generated or {})
            ai_generated_meta["source_ids"] = list(result.source_ids)
            if result.audit_id:
                ai_generated_meta["invocation_id"] = result.audit_id
            data = result.data if isinstance(result.data, dict) else {}
            existing_keys = {(issue["kind"], issue["ref"]) for issue in issues}
            for item in data.get("issues") or []:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "ai_note")
                ref = str(item.get("ref") or "")
                reason = str(item.get("reason") or "")
                if not reason or (kind, ref) in existing_keys:
                    continue
                issues.append(
                    {
                        "kind": kind,
                        "ref": ref,
                        "reason": reason,
                        "source": "ai",
                    }
                )
        else:
            status = result.status
            error = result.error
            fallback = True
    else:
        status = "disabled"
        fallback = True
    ai_meta: dict[str, Any] = {
        "advisory": True,
        "rules_issue_count": len(rules_issues),
        "fallback": fallback,
        "ai_status": status,
    }
    if ai_generated_meta is not None:
        ai_meta["ai_generated"] = ai_generated_meta
    now = now_iso()
    async with db.write_lock, db.session() as session:
        row = AiSuggestion(
            id=f"ais_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            kind="maintenance",
            period_id=None,
            capture_id=None,
            status="pending",
            items=issues,
            ai_meta=ai_meta,
            error=error,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.commit()
        suggestion = _suggestion_dict(row)
    return {
        "status": status,
        "disabled": status == "disabled",
        "fallback": fallback,
        "error": error,
        "issues": issues,
        "rules_issues": rules_issues,
        "suggestion": suggestion,
        "suggestion_id": suggestion["id"],
        "ai_generated": ai_generated_meta,
        "stale_rollups": stale_rollups,
        "today": day.isoformat(),
    }
