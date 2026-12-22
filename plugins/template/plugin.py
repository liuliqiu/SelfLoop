"""Copyable minimal plugin template.

Demonstrates three contribution types through ``PluginContext``:
job handler, review section provider and CLI command.  Copy this directory to
``plugins/<my-plugin>/`` and edit ``plugin.toml`` / this file.
"""

from __future__ import annotations

from typing import Any

import typer

from task_center.jobs import JOB_STATUS_SUCCESS, JobContext, JobResult
from task_center.review_sections import ReviewContext, ReviewSection


class TemplateReviewSectionProvider:
    id = "template.weekly"
    order = 600

    async def section(self, ctx: ReviewContext) -> ReviewSection:
        return ReviewSection(
            id="template.weekly",
            title="模板插件区块",
            content=f"- 模板插件: {ctx.week}",
            order=600,
            source_refs=("template",),
            allow_ai_rewrite=False,
        )


class TemplateJobHandler:
    async def run(self, ctx: JobContext) -> JobResult:
        return JobResult(
            status=JOB_STATUS_SUCCESS,
            outcome="template.echo",
            message=f"template handler fired for task={ctx.task_id}",
        )


class Plugin:
    """Plugin lifecycle object with register/unload hooks."""

    def register(self, ctx: Any) -> None:
        ctx.register_job_handler("template.echo", TemplateJobHandler())
        ctx.register_review_section_provider(TemplateReviewSectionProvider())

        def _hello() -> None:
            typer.echo("template plugin says hello")

        ctx.register_cli_command("template-hello", _hello, help="模板插件示例命令")

    def unload(self) -> None:
        return None
