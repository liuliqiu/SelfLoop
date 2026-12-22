"""Compatibility home for the automation JobHandler implementation.

The kernel ``task_center.jobs`` module only provides the JobHandler SPI and
registry.  The concrete ``automation.argv`` handler lives here so the bundled
``plugins/automation`` plugin can import it without the kernel pre-registering
any automation handler.  Existing code that imported
``task_center.jobs.AutomationArgvJobHandler`` can import it from this module.
"""

from __future__ import annotations

from task_center.jobs import JOB_STATUS_SKIPPED, JOB_STATUS_SUCCESS, JobContext, JobResult


class AutomationArgvJobHandler:
    """Built-in handler preserving legacy Task -> queued Run behavior."""

    async def run(self, ctx: JobContext) -> JobResult:
        from task_center.services import runs

        if ctx.db is None or ctx.config is None or ctx.executor is None:
            raise RuntimeError("automation.argv 缺少数据库/配置/执行器上下文")
        if ctx.task is None or ctx.script is None:
            raise RuntimeError("automation.argv 需要 task 与 script 上下文")
        if await runs.has_active_task(ctx.db, ctx.task.id):
            return JobResult(
                status=JOB_STATUS_SKIPPED,
                outcome="active_run",
                message="上一次运行仍在排队/运行中，本次定时触发已跳过",
            )
        from task_center.services import access

        # Scheduled runs belong to the task's owner space, regardless of who
        # happens to be logged in; the actor is the owner space itself.
        owner = await access.owner_actor(ctx.db, str(ctx.task.owner_id))
        run = await runs.create_run(
            ctx.db,
            ctx.config,
            ctx.executor,
            script=ctx.script,
            params={},
            task=ctx.task,
            requested_from="schedule",
            confirm_dangerous=ctx.allow_dangerous,
            actor=owner,
        )
        return JobResult(
            status=JOB_STATUS_SUCCESS,
            outcome="run_created",
            run_id=str(run["id"]),
        )


__all__ = ["AutomationArgvJobHandler"]
