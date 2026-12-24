"""AI-native workflows (P4B): weekly prep, coach, rollup, capture, plan, maintenance.

This module is the import facade for the split workflow submodules. Callers
continue to use ``from task_center.services import ai_workflows`` and access
the public functions/constants below unchanged.

All workflows call the P4A :class:`~task_center.ai_gateway.AIGateway` and keep
human fields protected:

* Weekly review preparation stores an independent ``ai_draft`` under
  ``review.ai_meta`` and never touches ``intent``/``input_summary``/
  ``output_text``/``change_did``/``change_self``/``next_steps``.  Human
  adoption is an explicit action.
* Output coaching stores the conversation in ``review.ai_meta['coach_messages']``
  and never writes ``output_text``.
* Rollup drafts only aggregate confirmed child reviews and store coverage/gaps
  alongside the independent draft; a confirmed parent is never overwritten.
* Capture classification only records suggestions in ``capture.meta`` and never
  archives/deletes/merges captures.
* Plan suggestions are stored in ``ai_suggestions`` and only become
  ``PlanItem`` rows after an explicit human adopt call.
* Maintenance scans are advisory only and never mutate/delete data.

Every AI call carries ``ai_generated`` metadata (prompt id/version, model,
provider, created_at, source_ids, usage/cost, invocation id) and is audited by
the gateway in ``ai_invocations``.  When AI is disabled/unavailable/failing the
workflows degrade: prepare/rollup fall back to rule drafts, others return a
structured disabled/unavailable result without blocking manual flows.

External content (captures / links / uploads) is passed to the ContextBuilder
as ``untrusted``; prompts instruct the model to treat it as data only.
"""

from __future__ import annotations

from task_center.services.ai_workflows._common import (
    AI_FIELD_KEYS as AI_FIELD_KEYS,
)
from task_center.services.ai_workflows._common import (
    DRAFT_STATUS_LABELS,
    FEEDBACK_VERDICTS,
)
from task_center.services.ai_workflows._common import (
    _ai_draft_payload as _ai_draft_payload,
)
from task_center.services.ai_workflows._common import (
    _capture_snippet as _capture_snippet,
)
from task_center.services.ai_workflows._common import (
    _clean as _clean,
)
from task_center.services.ai_workflows._common import (
    _draft_fields_from_text as _draft_fields_from_text,
)
from task_center.services.ai_workflows._common import (
    _existing_text as _existing_text,
)
from task_center.services.ai_workflows._common import (
    _facts_text as _facts_text,
)
from task_center.services.ai_workflows._common import (
    _owner_read as _owner_read,
)
from task_center.services.ai_workflows._common import (
    _owner_write as _owner_write,
)
from task_center.services.ai_workflows._common import (
    _suggestion_dict as _suggestion_dict,
)
from task_center.services.ai_workflows.capture import (
    _duplicate_candidates as _duplicate_candidates,
)
from task_center.services.ai_workflows.capture import (
    classify_captures,
    decide_capture_suggestion,
)
from task_center.services.ai_workflows.coach import coach
from task_center.services.ai_workflows.feedback import (
    _feedback_dict as _feedback_dict,
)
from task_center.services.ai_workflows.feedback import (
    list_feedback,
    record_feedback,
)
from task_center.services.ai_workflows.maintenance import maintenance_scan
from task_center.services.ai_workflows.plan import (
    _parse_plan_candidates as _parse_plan_candidates,
)
from task_center.services.ai_workflows.plan import (
    adopt_plan_suggestions,
    ignore_suggestion,
    list_suggestions,
    suggest_plan,
)
from task_center.services.ai_workflows.rollup_draft import (
    _rollup_sources_map as _rollup_sources_map,
)
from task_center.services.ai_workflows.rollup_draft import (
    _rule_rollup_fields as _rule_rollup_fields,
)
from task_center.services.ai_workflows.rollup_draft import (
    generate_rollup_draft,
)
from task_center.services.ai_workflows.weekly import (
    _captures_for_period as _captures_for_period,
)
from task_center.services.ai_workflows.weekly import (
    _collect_evidence as _collect_evidence,
)
from task_center.services.ai_workflows.weekly import (
    _rule_draft_fields as _rule_draft_fields,
)
from task_center.services.ai_workflows.weekly import (
    ensure_weekly_draft,
    prepare_review_draft,
    prepare_weekly_review,
)

__all__ = [
    "DRAFT_STATUS_LABELS",
    "FEEDBACK_VERDICTS",
    "adopt_plan_suggestions",
    "classify_captures",
    "coach",
    "decide_capture_suggestion",
    "ensure_weekly_draft",
    "generate_rollup_draft",
    "ignore_suggestion",
    "list_feedback",
    "list_suggestions",
    "maintenance_scan",
    "prepare_review_draft",
    "prepare_weekly_review",
    "record_feedback",
    "suggest_plan",
]
