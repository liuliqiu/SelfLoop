"""Example plugin demonstrating the full Task Center plugin runtime.

It registers a job handler, a review section provider, a CLI command, an API
route, a UI nav slot and an event subscription.  It is trusted in-process
code (no sandbox).
"""

from __future__ import annotations

from typing import Any

import typer

from task_center.jobs import JOB_STATUS_SUCCESS, JobContext, JobResult
from task_center.review_sections import ReviewContext, ReviewSection


class ExampleReviewSectionProvider:
    id = "example.weekly"
    order = 500

    async def section(self, ctx: ReviewContext) -> ReviewSection:
        return ReviewSection(
            id="example.weekly",
            title="示例插件区块",
            content=f"- 示例插件: {ctx.week}",
            order=500,
            source_refs=("example",),
            allow_ai_rewrite=False,
        )


class ExampleJobHandler:
    async def run(self, ctx: JobContext) -> JobResult:
        return JobResult(
            status=JOB_STATUS_SUCCESS,
            outcome="example.run",
            message=f"example handler fired for task={ctx.task_id}",
        )


class Plugin:
    """Plugin lifecycle object with register/unload hooks."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.config: dict[str, Any] = {}

    def register(self, ctx: Any) -> None:
        # Config declared via ``[plugin.config_schema.<key>]`` arrives as
        # ``ctx.config`` (state configs > ``[plugins.<id>]`` > schema default).
        self.config = dict(ctx.config)
        greeting = str(self.config.get("greeting", "hello"))
        ctx.register_job_handler("example.run", ExampleJobHandler())
        ctx.register_review_section_provider(ExampleReviewSectionProvider())
        ctx.register_ui_slot(
            "nav",
            {"title": "示例插件", "href": "/api/v1/plugins/example/ping"},
        )

        def _hello() -> None:
            typer.echo(f"example plugin cli says {greeting}")

        ctx.register_cli_command("example-hello", _hello, help="示例插件命令")

        async def _ping() -> dict[str, Any]:
            return {"plugin": "example", "status": "pong", "greeting": greeting}

        ctx.register_api_route("/api/v1/plugins/example/ping", _ping, name="example_ping")

        def _on_request(payload: dict[str, Any]) -> None:
            self.events.append(dict(payload))

        ctx.subscribe_event("request.created", _on_request)
        ctx.subscribe_event("plugin.loaded", lambda payload: self.events.append(dict(payload)))

    def unload(self) -> None:
        self.events.clear()
