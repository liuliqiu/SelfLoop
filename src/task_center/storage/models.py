"""SQLAlchemy models for v0.1.0."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SchemaMeta(Base):
    __tablename__ = "schema_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class Script(Base):
    __tablename__ = "scripts"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(128, collation="NOCASE"), unique=True, nullable=False)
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

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(128, collation="NOCASE"), unique=True, nullable=False)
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
    __table_args__ = (UniqueConstraint("url", "source", name="uq_links_url_source"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    click_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_clicked_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_clicked_at: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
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
    entry_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    tag: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    start_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    end_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)


class PlannerSummary(Base):
    __tablename__ = "planner_summaries"
    __table_args__ = (
        UniqueConstraint("period_start", "period_end", name="uq_planner_summaries_period"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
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

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(String(40), nullable=False)
