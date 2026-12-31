"""Async single-process executor.

Queued runs are persisted in SQLite. This manager is the only component that
claims them and starts subprocesses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from task_center.config import Config
from task_center.executor.summary import build_summary
from task_center.services.redaction import redact_bytes, redact_text, redact_value
from task_center.storage.db import Database
from task_center.storage.models import Run, Script, Task
from task_center.timeutil import human_duration, now_iso

logger = logging.getLogger(__name__)


class ExecutorManager:
    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._wake = asyncio.Event()
        self._stopping = False
        self._dispatcher: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._active_by_script: Counter[str] = Counter()
        self._active_total = 0
        self.on_run_finished: Callable[[str], Awaitable[None]] | None = None

    async def start(self) -> None:
        await self._recover_interrupted()
        self._dispatcher = asyncio.create_task(self._dispatch_loop(), name="task-center-dispatcher")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._dispatcher is not None:
            self._dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._dispatcher
        for event in list(self._cancel_events.values()):
            event.set()
        if self._tasks:
            done, pending = await asyncio.wait(
                list(self._tasks.values()), timeout=self.config.shutdown_grace
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            _ = done
        async with self.db.write_lock, self.db.session() as session:
            await session.execute(
                update(Run)
                .where(Run.status == "queued")
                .values(
                    status="cancelled",
                    finished_at=now_iso(),
                    error_type="cancelled",
                    error_message="服务关闭，排队中的运行已取消",
                )
            )
            await session.commit()

    def wake(self) -> None:
        self._wake.set()

    def request_cancel(self, run_id: str) -> bool:
        event = self._cancel_events.get(run_id)
        if event is None:
            return False
        event.set()
        return True

    @property
    def active_count(self) -> int:
        return self._active_total

    async def _recover_interrupted(self) -> None:
        async with self.db.write_lock, self.db.session() as session:
            now = now_iso()
            result = await session.execute(select(Run).where(Run.status.in_(["queued", "running"])))
            stale = list(result.scalars())
            for run in stale:
                run.status = "interrupted"
                run.finished_at = now
                run.error_type = "interrupted"
                run.error_message = "服务重启导致运行中断"
                if run.started_at:
                    run.duration_ms = 0
            await session.commit()
            if stale:
                logger.info("标记了 %d 条残留运行为 interrupted", len(stale))

    async def _dispatch_loop(self) -> None:
        while not self._stopping:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            self._wake.clear()
            if self._stopping:
                return
            try:
                await self._dispatch_once()
            except Exception:
                logger.exception("执行器调度循环异常")

    async def _dispatch_once(self) -> None:
        async with self.db.session() as session:
            result = await session.execute(
                select(Run).where(Run.status == "queued").order_by(Run.created_at.asc()).limit(50)
            )
            queued = list(result.scalars())
        for run in queued:
            if self._stopping or self._active_total >= self.config.max_parallel:
                break
            if self._active_by_script[run.script_id] >= 1:
                continue
            claimed = await self._claim(run.id)
            if not claimed:
                continue
            self._active_by_script[run.script_id] += 1
            self._active_total += 1
            cancel_event = asyncio.Event()
            self._cancel_events[run.id] = cancel_event
            task = asyncio.create_task(
                self._execute(run.id, run.script_id, cancel_event),
                name=f"task-center-run-{run.id}",
            )
            self._tasks[run.id] = task

    async def _claim(self, run_id: str) -> bool:
        async with self.db.write_lock, self.db.session() as session:
            result = await session.execute(
                update(Run)
                .where(Run.id == run_id, Run.status == "queued")
                .values(status="running", started_at=now_iso())
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    async def _execute(self, run_id: str, script_id: str, cancel_event: asyncio.Event) -> None:
        started = asyncio.get_running_loop().time()
        run: Run | None = None
        proc: asyncio.subprocess.Process | None = None
        stdout_path: Path | None = None
        stderr_path: Path | None = None
        stdout_bytes = stderr_bytes = 0
        stdout_lines = stderr_lines = 0
        stdout_truncated = stderr_truncated = False
        status = "failed"
        error_type: str | None = None
        error_message: str | None = None
        exit_code: int | None = None
        term_signal: int | None = None
        try:
            async with self.db.session() as session:
                run = await session.get(Run, run_id)
            if run is None:
                return
            log_dir = self.config.logs_dir / "runs" / run.id
            log_dir.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                log_dir.chmod(0o700)
            stdout_path = log_dir / "stdout.log"
            stderr_path = log_dir / "stderr.log"
            timeout = int(run.definition.get("timeout_seconds", self.config.default_timeout))
            env = os.environ.copy()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *run.argv,
                    cwd=run.cwd,
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                error_type = "spawn_error"
                error_message = redact_text(str(exc)[:2000], config=self.config)
                status = "failed"
                summary, summary_text = build_summary(
                    executable=run.argv[0],
                    status=status,
                    exit_code=None,
                    term_signal=None,
                    duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                    timeout_seconds=timeout,
                    stdout_tail=b"",
                    stderr_tail=error_message.encode("utf-8", errors="replace"),
                    stdout_lines=0,
                    stderr_lines=0,
                )
                await self._finalize(
                    run,
                    status=status,
                    started=started,
                    exit_code=None,
                    term_signal=None,
                    error_type=error_type,
                    error_message=error_message,
                    stdout_path=None,
                    stderr_path=None,
                    stdout_bytes=0,
                    stderr_bytes=0,
                    stdout_lines=0,
                    stderr_lines=0,
                    stdout_truncated=False,
                    stderr_truncated=False,
                    summary=summary,
                    summary_text=summary_text,
                )
                return
            async with self.db.write_lock, self.db.session() as session:
                await session.execute(update(Run).where(Run.id == run.id).values(pid=proc.pid))
                await session.commit()
            assert proc.stdout is not None
            assert proc.stderr is not None
            stdout_reader = asyncio.create_task(
                self._read_stream(proc.stdout, stdout_path, "stdout")
            )
            stderr_reader = asyncio.create_task(
                self._read_stream(proc.stderr, stderr_path, "stderr")
            )
            timed_out = False
            cancelled = False
            deadline = started + timeout if timeout > 0 else None
            wait_task = asyncio.create_task(proc.wait())
            while not wait_task.done():
                if cancel_event.is_set():
                    cancelled = True
                    break
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    timed_out = True
                    break
                await asyncio.sleep(0.2)
            if cancelled or timed_out:
                await self._terminate(proc)
            exit_code = await proc.wait()
            stdout_stats = await stdout_reader
            stderr_stats = await stderr_reader
            stdout_bytes, stdout_lines, stdout_truncated = stdout_stats
            stderr_bytes, stderr_lines, stderr_truncated = stderr_stats
            if cancelled:
                status = "cancelled"
                error_type = "cancelled"
                error_message = "用户取消或服务关闭"
            elif timed_out:
                status = "timed_out"
                error_type = "timeout"
                error_message = f"执行超时（{human_duration(timeout)}）"
            elif exit_code == 0:
                status = "success"
            else:
                status = "failed"
                if exit_code < 0:
                    term_signal = -exit_code
                    error_type = "signal"
                    error_message = f"进程被信号 {term_signal} 终止"
                else:
                    error_type = "nonzero_exit"
                    error_message = f"退出码 {exit_code}"
            stdout_tail = await asyncio.to_thread(_tail, stdout_path, 16384)
            stderr_tail = await asyncio.to_thread(_tail, stderr_path, 16384)
            summary, summary_text = build_summary(
                executable=run.definition.get("executable", run.argv[0]),
                status=status,
                exit_code=exit_code,
                term_signal=term_signal,
                duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
                timeout_seconds=timeout,
                stdout_tail=stdout_tail,
                stderr_tail=stderr_tail,
                stdout_lines=stdout_lines,
                stderr_lines=stderr_lines,
            )
            if status == "failed" and error_type == "nonzero_exit" and summary.get("error_excerpt"):
                error_message = redact_text(
                    f"退出码 {exit_code}: {summary['error_excerpt']}", config=self.config
                )
            await self._finalize(
                run,
                status=status,
                started=started,
                exit_code=exit_code,
                term_signal=term_signal,
                error_type=error_type,
                error_message=error_message,
                stdout_path=str(stdout_path),
                stderr_path=str(stderr_path),
                stdout_bytes=stdout_bytes,
                stderr_bytes=stderr_bytes,
                stdout_lines=stdout_lines,
                stderr_lines=stderr_lines,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
                summary=summary,
                summary_text=summary_text,
            )
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                await self._terminate(proc)
            if run is not None:
                await self._finalize(
                    run,
                    status="cancelled",
                    started=started,
                    exit_code=proc.returncode if proc else None,
                    term_signal=None,
                    error_type="cancelled",
                    error_message="服务关闭",
                    stdout_path=str(stdout_path) if stdout_path else None,
                    stderr_path=str(stderr_path) if stderr_path else None,
                    stdout_bytes=stdout_bytes,
                    stderr_bytes=stderr_bytes,
                    stdout_lines=stdout_lines,
                    stderr_lines=stderr_lines,
                    stdout_truncated=stdout_truncated,
                    stderr_truncated=stderr_truncated,
                )
            raise
        except Exception as exc:
            logger.exception("运行 %s 执行失败", run_id)
            if run is not None:
                with contextlib.suppress(Exception):
                    await self._finalize(
                        run,
                        status="failed",
                        started=started,
                        exit_code=proc.returncode if proc else None,
                        term_signal=None,
                        error_type="internal_error",
                        error_message=redact_text(str(exc)[:2000], config=self.config),
                        stdout_path=str(stdout_path) if stdout_path else None,
                        stderr_path=str(stderr_path) if stderr_path else None,
                        stdout_bytes=stdout_bytes,
                        stderr_bytes=stderr_bytes,
                        stdout_lines=stdout_lines,
                        stderr_lines=stderr_lines,
                        stdout_truncated=stdout_truncated,
                        stderr_truncated=stderr_truncated,
                    )
        finally:
            self._active_by_script[script_id] -= 1
            if self._active_by_script[script_id] <= 0:
                self._active_by_script.pop(script_id, None)
            self._active_total -= 1
            self._tasks.pop(run_id, None)
            self._cancel_events.pop(run_id, None)
            self.wake()

    async def _read_stream(
        self, stream: asyncio.StreamReader, path: Path, _name: str
    ) -> tuple[int, int, bool]:
        written = 0
        lines = 0
        truncated = False
        raw_logs = bool(self.config.raw_logs)
        buffered = b""

        def redact_chunk(data: bytes) -> bytes:
            if raw_logs:
                return data
            return redact_bytes(data, config=self.config)

        with path.open("wb") as handle:
            with contextlib.suppress(OSError):
                path.chmod(0o600)

            def write_piece(piece: bytes) -> None:
                nonlocal written, truncated
                remaining = self.config.max_log_bytes - written
                if remaining > 0:
                    handle.write(piece[:remaining])
                    written += min(len(piece), remaining)
                if len(piece) > max(remaining, 0):
                    truncated = True

            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                lines += chunk.count(b"\n")
                if raw_logs:
                    write_piece(chunk)
                    continue
                buffered += chunk
                # Process complete lines so multi-chunk secrets are still caught.
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    write_piece(redact_chunk(line + b"\n"))
                # Bound memory for extremely long lines without newlines.
                if len(buffered) >= 65536:
                    write_piece(redact_chunk(buffered))
                    buffered = b""
            if buffered and not raw_logs:
                write_piece(redact_chunk(buffered))
        return written, lines, truncated

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        deadline = asyncio.get_running_loop().time() + self.config.kill_grace
        while proc.returncode is None and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()

    async def _finalize(
        self,
        run: Run,
        *,
        status: str,
        started: float,
        exit_code: int | None,
        term_signal: int | None,
        error_type: str | None,
        error_message: str | None,
        stdout_path: str | None,
        stderr_path: str | None,
        stdout_bytes: int,
        stderr_bytes: int,
        stdout_lines: int,
        stderr_lines: int,
        stdout_truncated: bool,
        stderr_truncated: bool,
        summary: dict[str, Any] | None = None,
        summary_text: str | None = None,
    ) -> None:
        finished = now_iso()
        duration_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        async with self.db.write_lock, self.db.session() as session:
            current = await session.get(Run, run.id)
            if current is None:
                return
            if current.status in {"success", "failed", "timed_out", "cancelled", "interrupted"}:
                return
            current.status = status
            current.finished_at = finished
            current.duration_ms = duration_ms
            current.exit_code = exit_code
            current.term_signal = term_signal
            current.error_type = error_type
            current.error_message = (
                redact_text((error_message or "")[:2000], config=self.config) or None
            )
            current.stdout_path = stdout_path
            current.stderr_path = stderr_path
            current.stdout_bytes = stdout_bytes
            current.stderr_bytes = stderr_bytes
            current.stdout_lines = stdout_lines
            current.stderr_lines = stderr_lines
            current.stdout_truncated = 1 if stdout_truncated else 0
            current.stderr_truncated = 1 if stderr_truncated else 0
            current.summary = redact_value(summary, config=self.config)
            current.summary_text = (
                redact_text(summary_text, config=self.config) if summary_text else summary_text
            )
            if run.task_id:
                task = await session.get(Task, run.task_id)
                if task is not None and task.owner_id == run.owner_id:
                    task.last_run_at = finished
                    task.run_count += 1
            script = await session.get(Script, run.script_id)
            if script is not None and script.owner_id == run.owner_id:
                script.last_run_at = finished
                script.run_count += 1
            await session.commit()
        if self.on_run_finished is not None:
            try:
                await self.on_run_finished(run.id)
            except Exception:
                logger.exception("运行完成回调失败: %s", run.id)


def _tail(path: Path, limit: int) -> bytes:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > limit:
                handle.seek(size - limit)
            return handle.read()
    except OSError:
        return b""
