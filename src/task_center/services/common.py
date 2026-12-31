"""Shared service helpers and serializers."""

from __future__ import annotations

from typing import Any

from task_center.errors import ValidationError
from task_center.parsing import validate_param_values
from task_center.services.redaction import redact_text, redact_value
from task_center.storage.models import Run, Script, Task


def script_dict(script: Script, *, include_definition: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": script.id,
        "owner_id": script.owner_id,
        "actor_id": script.actor_id,
        "name": script.name,
        "description": script.description,
        "executable": script.executable,
        "cwd": script.cwd,
        "timeout_seconds": script.timeout_seconds,
        "source_command": script.source_command,
        "warnings": script.warnings,
        "version": script.version,
        "content_hash": script.content_hash,
        "archived_at": script.archived_at,
        "created_at": script.created_at,
        "updated_at": script.updated_at,
        "last_run_at": script.last_run_at,
        "run_count": script.run_count,
        "param_count": len(script.params),
    }
    if include_definition:
        data["argv_template"] = script.argv_template
        data["params"] = script.params
    return data


def task_dict(
    task: Task, script: Script | None = None, *, include_params: bool = True
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": task.id,
        "owner_id": task.owner_id,
        "actor_id": task.actor_id,
        "name": task.name,
        "description": task.description,
        "script_id": task.script_id,
        "archived_at": task.archived_at,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "last_run_at": task.last_run_at,
        "run_count": task.run_count,
    }
    if script is not None:
        data["script_name"] = script.name
        data["script_archived"] = script.archived_at is not None
        data["valid"], data["validation_errors"] = validate_task_params(task, script)
    if include_params:
        data["params"] = task.params
    return data


def run_dict(run: Run, *, include_definition: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": run.id,
        "owner_id": run.owner_id,
        "actor_id": run.actor_id,
        "script_id": run.script_id,
        "task_id": run.task_id,
        "script_name": run.script_name,
        "script_version": run.script_version,
        "task_name": run.task_name,
        "status": run.status,
        "params": run.params,
        "argv": run.argv,
        "command_preview": run.command_preview,
        "cwd": run.cwd,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "duration_ms": run.duration_ms,
        "pid": run.pid,
        "exit_code": run.exit_code,
        "term_signal": run.term_signal,
        "error_type": run.error_type,
        "error_message": redact_text(run.error_message or "") or None,
        "stdout_bytes": run.stdout_bytes,
        "stderr_bytes": run.stderr_bytes,
        "stdout_lines": run.stdout_lines,
        "stderr_lines": run.stderr_lines,
        "stdout_truncated": bool(run.stdout_truncated),
        "stderr_truncated": bool(run.stderr_truncated),
        "summary": redact_value(run.summary),
        "summary_text": redact_text(run.summary_text or ""),
        "cancel_requested_at": run.cancel_requested_at,
        "requested_from": run.requested_from,
        "has_stdout": bool(run.stdout_path),
        "has_stderr": bool(run.stderr_path),
    }
    if include_definition:
        data["definition"] = run.definition
    return data


def validate_task_params(task: Task, script: Script) -> tuple[bool, list[str]]:
    try:
        validate_param_values(
            script.params,
            dict(task.params),
            cwd=script.cwd,
            allowed_roots=(),
            check_paths=False,
        )
        return True, []
    except Exception as exc:
        return False, [str(exc)]


def ensure_nonempty(value: str, field: str, *, max_length: int = 128) -> str:
    text = value.strip()
    if not text:
        raise ValidationError(f"{field} 不能为空", details={"field": field})
    if len(text) > max_length:
        raise ValidationError(f"{field} 不能超过 {max_length} 个字符", details={"field": field})
    return text
