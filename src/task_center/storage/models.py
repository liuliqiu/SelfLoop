"""SQLAlchemy models for v0.1.0."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SchemaMeta(Base):
    __tablename__ = "schema_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class PluginMigration(Base):
    """Kernel-maintained record of plugin migration/version application.

    The table is created by ``Base.metadata.create_all`` for new and existing
    databases (no schema version bump is required because it is additive).
    """

    __tablename__ = "plugin_migrations"

    plugin_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[str] = mapped_column(String(40), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(128, collation="NOCASE"), unique=True, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="human")
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="member")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_by: Mapped[str | None] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Account/owner-level developer identity (schema v16, issue #36).
    github_username: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    git_emails: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]"
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    expires_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    last_seen_at: Mapped[str] = mapped_column(String(40), nullable=False)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    last_used_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    expires_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    revoked_at: Mapped[str | None] = mapped_column(String(40), nullable=True)


class Script(Base):
    __tablename__ = "scripts"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_scripts_owner_name"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(128, collation="NOCASE"), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    executable: Mapped[str] = mapped_column(String(512), nullable=False)
    argv_template: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    params: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    cwd: Mapped[str] = mapped_column(Text, nullable=False)
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=3600)
    source_command: Mapped[str] = mapped_column(Text, nullable=False, default="")
    warnings: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    archived_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)
    last_run_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_tasks_owner_name"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(128, collation="NOCASE"), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    script_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("scripts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    params: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    archived_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)
    last_run_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TaskSchedule(Base):
    __tablename__ = "task_schedules"

    task_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    cron: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    next_run_at: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    last_fire_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    allow_dangerous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    success_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="keep", server_default="keep"
    )
    last_success_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Link(Base):
    __tablename__ = "links"
    __table_args__ = (
        UniqueConstraint("owner_id", "url", "source", name="uq_links_owner_url_source"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    click_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_clicked_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_clicked_at: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)


class LinkClick(Base):
    """One per-visit link-proxy click event (issue #29: weekly read links)."""

    __tablename__ = "link_clicks"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    link_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("links.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    clicked_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    script_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("scripts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    task_id: Mapped[str | None] = mapped_column(
        String(40), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    script_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    script_name: Mapped[str] = mapped_column(String(128), nullable=False)
    task_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    params: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    definition: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    argv: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    command_preview: Mapped[str] = mapped_column(Text, nullable=False, default="")
    cwd: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    started_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    term_signal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    stdout_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    stderr_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    stdout_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stderr_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stdout_lines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stderr_lines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stdout_truncated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stderr_truncated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    requested_from: Mapped[str] = mapped_column(String(16), nullable=False, default="web")


class PlannerEntry(Base):
    __tablename__ = "planner_entries"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    entry_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    tag: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    end_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Optional provenance (e.g. {"type": "review", "review_id": ..., "candidate_key": ...}).
    source: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class PlannerSummary(Base):
    __tablename__ = "planner_summaries"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "period_start", "period_end", name="uq_planner_summaries_owner_period"
        ),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    period_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    period_start: Mapped[str] = mapped_column(String(10), nullable=False)
    period_end: Mapped[str] = mapped_column(String(10), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(
        String(40),
        ForeignKey("planner_summaries.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    generated_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    edited_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class PlannerMeta(Base):
    __tablename__ = "planner_meta"

    owner_id: Mapped[str] = mapped_column(
        String(40),
        ForeignKey("users.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class AgentRequest(Base):
    """A human's request delivered into an AI agent's space (schema v9)."""

    __tablename__ = "requests"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    from_user_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    to_user_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    instruction: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    result_ref: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)
    finished_at: Mapped[str | None] = mapped_column(String(40), nullable=True)


class Deliverable(Base):
    """An artifact produced in a space (usually an AI agent's space, schema v9)."""

    __tablename__ = "deliverables"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_id: Mapped[str | None] = mapped_column(
        String(40), ForeignKey("requests.id", ondelete="SET NULL"), nullable=True, index=True
    )
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False, default="result")
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    ai_generated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="ai_request")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class DeliveryCopy(Base):
    """An independent copy of data placed into a target space (schema v9)."""

    __tablename__ = "delivery_copies"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="note")
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    origin: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    source_owner: Mapped[str] = mapped_column(String(40), nullable=False)
    source_ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Delivery(Base):
    """Audit record of one copy delivery between two spaces (schema v9)."""

    __tablename__ = "deliveries"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    source_owner: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    target_owner: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    copy_ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="note")
    origin: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    delivered_by: Mapped[str] = mapped_column(String(40), nullable=False)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)


class Period(Base):
    """A time slot in the week/month/quarter/year/multi_year hierarchy (v10)."""

    __tablename__ = "periods"
    __table_args__ = (
        UniqueConstraint("owner_id", "kind", "key", name="uq_periods_owner_kind_key"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(32), nullable=False)
    start_date: Mapped[str] = mapped_column(String(10), nullable=False)
    end_date: Mapped[str] = mapped_column(String(10), nullable=False)
    parent_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    parent_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    parent_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Review(Base):
    """Static period summary (one per period); existence means confirmed.

    ``markdown`` is the authoritative static summary. Old human fields are
    retained for migration compatibility only and are never used to derive
    new summary content.
    """

    __tablename__ = "reviews"
    __table_args__ = (UniqueConstraint("period_id", name="uq_reviews_period"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    period_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    intent: Mapped[str] = mapped_column(Text, nullable=False, default="")
    input_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    output_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    change_did: Mapped[str] = mapped_column(Text, nullable=False, default="")
    change_self: Mapped[str] = mapped_column(Text, nullable=False, default="")
    next_steps: Mapped[str] = mapped_column(Text, nullable=False, default="")
    markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ai_meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    generated_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    edited_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class ReviewProcess(Base):
    """Mutable review process state for a period (conversation + working draft)."""

    __tablename__ = "review_processes"
    __table_args__ = (UniqueConstraint("period_id", name="uq_review_processes_period"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    period_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    state: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    skipped_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class ReviewSummaryRevision(Base):
    """Immutable history of previous summary Markdown versions."""

    __tablename__ = "review_summary_revisions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    summary_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    markdown: Mapped[str] = mapped_column(Text, nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Capture(Base):
    """An inbox item captured from any source."""

    __tablename__ = "captures"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurred_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="inbox", index=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class Evidence(Base):
    """Review evidence with a stable text snapshot."""

    __tablename__ = "evidence"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    review_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="input")
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="other")
    source_ref: Mapped[str] = mapped_column(Text, nullable=False, default="")
    text_snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    capture_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class PlanItem(Base):
    """Lightweight plan item, optionally linked to a period or capture."""

    __tablename__ = "plan_items"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    period_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    source_capture_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class AiInvocation(Base):
    """Audit record of one AI Gateway call (no full prompt/response stored).

    Privacy: only prompt id/version, profile/provider/model, usage/cost,
    latency, status and source references are persisted; raw inputs are never
    stored.  Rows are owner-scoped and deletable per owner.
    """

    __tablename__ = "ai_invocations"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    prompt_id: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    prompt_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    profile: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="ok", index=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)


class BoundaryDecision(Base):
    """Auditable rollup assignment decision for a child period."""

    __tablename__ = "boundary_decisions"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "child_kind",
            "child_key",
            "parent_kind",
            name="uq_boundary_decisions_owner_child_parent",
        ),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    child_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    child_key: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    parent_key: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(8), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(40), nullable=False)
    decided_at: Mapped[str] = mapped_column(String(40), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    history: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class AiSuggestion(Base):
    """Owner-scoped AI suggestion batch (plan candidates / maintenance issues).

    Suggestions are never applied automatically: plan suggestions require an
    explicit human adopt action which creates ``PlanItem`` rows; maintenance
    issues are advisory only.
    """

    __tablename__ = "ai_suggestions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    period_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    capture_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    ai_meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class AiToolInvocation(Base):
    """Audit record of one AI tool call attempt (schema v11).

    Keeps only invocation metadata (tool name, permission, trigger/source,
    status, error, confirmation flag, duration and links to the owner,
    conversation and model invocation).  Full tool arguments and results are
    never copied here, so secrets or note bodies do not land in long-term
    audit storage.  Separate from ``ai_invocations`` so model-call usage,
    token, cost and budget statistics are unaffected.
    """

    __tablename__ = "ai_tool_invocations"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    invocation_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    tool: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    permission: Mapped[str] = mapped_column(String(16), nullable=False, default="read")
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="direct", index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="ok", index=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    confirmed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, index=True)


class AiFeedback(Base):
    """Owner-scoped usefulness feedback for AI outputs (useful / not_useful)."""

    __tablename__ = "ai_feedback"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    invocation_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    target_ref: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    verdict: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
