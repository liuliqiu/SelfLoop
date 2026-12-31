"""AI assistant conversations (issue #20 backend, part A).

Storage: ``<data_dir>/spaces/<owner_id>/assistant/<conversation_id>.json``.
Every read/write is owner-scoped (the owner directory is derived from the
authenticated actor, never from untrusted input), conversation ids are strictly
validated, directories are created 0700 and writes are atomic.

A conversation turn (:func:`run_turn`) is a bounded read-only tool loop:

* up to ``max_steps`` model calls through :class:`AIGateway` (prompt
  ``assistant.chat``), each audited in ``ai_invocations``;
* only read tools are executed (write tools in ``tool_calls`` are refused);
* write operations can only appear as ``proposed_actions`` -> pending records
  that never mutate business data until :func:`adopt_action` is called;
* total turn duration is bounded by ``timeout_seconds``; AI disabled /
  unavailable / errors / timeouts return structured results (never raise).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any

from task_center.ai_gateway import AIGateway, AIResult
from task_center.ai_schema import validate_json_schema
from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access, ai_tool_audit
from task_center.services.date_range import build_date_context, format_date_context
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.timeutil import now_iso
from task_center.tool_registry import (
    PERMISSION_READ,
    PERMISSION_WRITE,
    ToolRegistry,
    get_tool_registry,
)

ASSISTANT_PROMPT_ID = "assistant.chat"
MAX_MESSAGE_CHARS = 8000
MAX_HISTORY_MESSAGES = 20
MAX_HISTORY_CHARS = 12000
# Model-facing tool result budget (issue #26): results larger than this are
# replaced by a structured continuation envelope rather than a mid-JSON cut.
MAX_TOOL_RESULT_CHARS = 12000
# UI display summary kept in stored conversation messages (never used as model input).
UI_TOOL_RESULT_CHARS = 2000
MAX_TOOL_CALLS_PER_STEP = 5
MAX_PROPOSED_ACTIONS = 5
DEFAULT_MAX_STEPS = 3
DEFAULT_TIMEOUT_SECONDS = 30.0

CONVERSATION_ID_RE = re.compile(r"^conv_[A-Za-z0-9]{1,40}$")
OWNER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

ACTION_PENDING = "pending"
ACTION_ADOPTED = "adopted"
ACTION_REJECTED = "rejected"


# ---------------------------------------------------------------------------
# Storage helpers


def _safe_owner_id(actor: Any) -> str:
    owner_id = str(getattr(actor, "id", "") or "")
    if not OWNER_ID_RE.fullmatch(owner_id):
        raise ValidationError("无效的 owner", code="invalid_owner")
    return owner_id


def _assistant_dir(config: Config, owner_id: str) -> Path:
    if not OWNER_ID_RE.fullmatch(owner_id):
        raise ValidationError("无效的 owner", code="invalid_owner")
    return config.data_dir / "spaces" / owner_id / "assistant"


def _conversation_path(config: Config, owner_id: str, conversation_id: str) -> Path:
    if not CONVERSATION_ID_RE.fullmatch(conversation_id):
        raise ValidationError("无效的会话 id", code="invalid_conversation_id")
    directory = _assistant_dir(config, owner_id)
    path = directory / f"{conversation_id}.json"
    resolved_dir = directory.resolve()
    resolved_path = path.resolve()
    if resolved_dir not in resolved_path.parents:
        raise ValidationError("无效的会话路径", code="invalid_conversation_id")
    return path


def _ensure_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # best effort on odd filesystems
        directory.chmod(0o700)


def _write_conversation(config: Config, conversation: dict[str, Any]) -> Path:
    owner_id = str(conversation["owner_id"])
    path = _conversation_path(config, owner_id, str(conversation["id"]))
    _ensure_dir(path.parent)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(
            json.dumps(conversation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def _read_conversation_file(path: Path, *, owner_id: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NotFoundError("会话数据损坏", code="conversation_corrupt") from exc
    if not isinstance(raw, dict):
        raise NotFoundError("会话数据损坏", code="conversation_corrupt")
    if str(raw.get("owner_id") or "") != owner_id:
        raise NotFoundError("会话不存在", code="conversation_not_found")
    return raw


def _load_owned_conversation(config: Config, actor: Any, conversation_id: str) -> dict[str, Any]:
    owner_id = _safe_owner_id(actor)
    path = _conversation_path(config, owner_id, conversation_id)
    data = _read_conversation_file(path, owner_id=owner_id)
    if data is None:
        raise NotFoundError("会话不存在", code="conversation_not_found")
    return data


def _title_from_message(message: str) -> str:
    text = message.strip().replace("\n", " ")
    return (text[:60] + "…") if len(text) > 60 else text


def create_conversation(config: Config, actor: Any, *, title: str = "") -> dict[str, Any]:
    """Create an empty conversation owned by ``actor``."""
    owner_id = _safe_owner_id(actor)
    now = now_iso()
    conversation = {
        "id": f"conv_{secrets.token_hex(12)}",
        "title": (title or "").strip()[:120] or "新对话",
        "owner_id": owner_id,
        "created_at": now,
        "updated_at": now,
        "messages": [],
    }
    _write_conversation(config, conversation)
    return conversation


def get_conversation(config: Config, actor: Any, conversation_id: str) -> dict[str, Any]:
    return _load_owned_conversation(config, actor, conversation_id)


def delete_conversation(config: Config, actor: Any, conversation_id: str) -> None:
    owner_id = _safe_owner_id(actor)
    path = _conversation_path(config, owner_id, conversation_id)
    data = _read_conversation_file(path, owner_id=owner_id)
    if data is None:
        raise NotFoundError("会话不存在", code="conversation_not_found")
    path.unlink(missing_ok=True)


def list_conversations(config: Config, actor: Any, *, limit: int = 100) -> list[dict[str, Any]]:
    """List the actor's conversations, newest update first (without messages)."""
    owner_id = _safe_owner_id(actor)
    directory = _assistant_dir(config, owner_id)
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in directory.iterdir():
        if not path.is_file() or path.suffix != ".json" or path.name.startswith("."):
            continue
        conversation_id = path.stem
        if not CONVERSATION_ID_RE.fullmatch(conversation_id):
            continue
        try:
            data = _read_conversation_file(path, owner_id=owner_id)
        except NotFoundError:
            continue
        if data is None:
            continue
        items.append(_conversation_summary(data))
    items.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
    return items[: max(1, min(limit, 500))]


def _conversation_summary(conversation: dict[str, Any]) -> dict[str, Any]:
    messages = conversation.get("messages") or []
    return {
        "id": conversation.get("id"),
        "title": conversation.get("title") or "",
        "owner_id": conversation.get("owner_id"),
        "created_at": conversation.get("created_at"),
        "updated_at": conversation.get("updated_at"),
        "message_count": len(messages),
        "last_message": str(messages[-1].get("content") or "")[:200] if messages else "",
        "pending_actions": sum(
            1
            for message in messages
            for action in (message.get("actions") or [])
            if isinstance(action, dict) and action.get("status") == ACTION_PENDING
        ),
    }


def append_message(
    config: Config, actor: Any, conversation_id: str, message: dict[str, Any]
) -> dict[str, Any]:
    """Append one message to an owned conversation and persist atomically."""
    conversation = _load_owned_conversation(config, actor, conversation_id)
    messages = list(conversation.get("messages") or [])
    entry = {
        "role": str(message.get("role") or "user"),
        "content": str(message.get("content") or ""),
        "created_at": str(message.get("created_at") or now_iso()),
        **{key: value for key, value in message.items() if key not in {"role", "content"}},
    }
    messages.append(entry)
    conversation["messages"] = messages
    conversation["updated_at"] = entry["created_at"]
    if conversation.get("title") in {"", "新对话"} and entry["role"] == "user":
        conversation["title"] = _title_from_message(entry["content"])
    _write_conversation(config, conversation)
    return conversation


def _history_context(conversation: dict[str, Any], exclude_last: int = 0) -> str:
    messages = list(conversation.get("messages") or [])
    if exclude_last:
        messages = messages[: max(0, len(messages) - exclude_last)]
    selected = messages[-MAX_HISTORY_MESSAGES:]
    lines: list[str] = []
    total = 0
    for message in reversed(selected):
        role = str(message.get("role") or "")
        content = str(message.get("content") or "").strip().replace("\n", " ")
        if not content:
            continue
        line = f"{role}: {content[:400]}"
        if total + len(line) > MAX_HISTORY_CHARS:
            break
        lines.append(line)
        total += len(line) + 1
    lines.reverse()
    return "\n".join(lines) or "(无)"


# ---------------------------------------------------------------------------
# Tool helpers


def _allowed_read_tools(registry: ToolRegistry) -> list[str]:
    """Kernel read tools + currently loaded plugin-contributed read tools.

    Write tools (kernel or plugin) are never included.
    """
    allowed: list[str] = []
    for tool in registry.list():
        if tool.permission == PERMISSION_WRITE:
            continue
        if tool.source == "kernel" or str(tool.source).startswith("plugin:"):
            allowed.append(tool.name)
    return allowed


def _write_tools(registry: ToolRegistry) -> dict[str, Any]:
    return {
        tool.name: tool
        for tool in registry.list()
        if tool.permission == PERMISSION_WRITE and tool.source == "kernel"
    }


def _snippet(value: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> Any:
    """Trim tool results / arguments for storage and next-step prompts."""
    if value is None:
        return None
    try:
        serialized = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        serialized = str(value)
    if len(serialized) <= limit:
        return value
    return {"truncated": True, "preview": serialized[:limit]}


def _model_tool_result(value: Any) -> Any:
    """Return a complete structured tool result for the next model step.

    Small results are returned unchanged.  Oversized results are replaced by a
    complete structured envelope with explicit continuation guidance; JSON is
    never cut in the middle and the legacy ``truncated/preview`` shape is gone.
    """
    if value is None:
        return None
    try:
        serialized = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        serialized = str(value)
    if len(serialized) <= MAX_TOOL_RESULT_CHARS:
        return value
    keys: list[str] = sorted(value) if isinstance(value, dict) else []
    hint = (
        "结果超过单次上下文预算，未内联完整内容；"
        "请缩小日期范围、减小 limit 或用 offset 分页/详情工具继续读取"
    )
    return {
        "oversized_result": True,
        "message": hint,
        "continue_hint": hint,
        "json_chars": len(serialized),
        "max_chars": MAX_TOOL_RESULT_CHARS,
        "result_keys": keys,
        "result_type": type(value).__name__,
    }


def _tool_record(
    result: Any,
    *,
    name: str,
    args: dict[str, Any],
    duration_ms: int,
) -> dict[str, Any]:
    return {
        "name": name,
        "status": result.status,
        "ok": bool(result.ok),
        "args_keys": sorted(args),
        "duration_ms": duration_ms,
        # UI/stored display summary only; model input uses _model_tool_result.
        "result": _snippet(result.result, UI_TOOL_RESULT_CHARS),
        "error": redact_text(str(result.error or ""))[:500],
    }


async def _execute_tool(
    gateway: AIGateway,
    *,
    db: Database,
    name: str,
    args: dict[str, Any],
    allowed_read: list[str],
    context: dict[str, Any],
    actor_id: str,
    owner_id: str,
    timeout_seconds: float | None = None,
    conversation_id: str | None = None,
    invocation_id: str | None = None,
) -> tuple[dict[str, Any], Any]:
    """Execute one tool with the turn's remaining budget as its timeout.

    The timeout is enforced inside ``ToolRegistry.execute`` (cancelling the
    awaiting coroutine), with a thin outer guard for custom gateways that
    ignore ``timeout_seconds``.
    """
    from task_center.tool_registry import ToolCallResult

    started = time.monotonic()
    remaining = max(0.0, timeout_seconds) if timeout_seconds is not None else None
    try:
        result = await asyncio.wait_for(
            gateway.execute_tool(
                name,
                args,
                confirm=None,
                owner_id=owner_id,
                actor_id=actor_id,
                allowed_tools=allowed_read,
                context=context,
                invocation_id=invocation_id,
                conversation_id=conversation_id,
                trigger=ai_tool_audit.SOURCE_ASSISTANT,
                timeout_seconds=remaining,
            ),
            # Small slack so the registry's own timeout (and its audit row)
            # settles first in the normal path.
            timeout=(remaining + 0.05) if remaining is not None else None,
        )
    except TimeoutError:
        message = f"工具执行超时（{remaining or 0.0:.3f}s）"
        result = ToolCallResult(
            ok=False,
            tool=name,
            status="timeout",
            error=message,
        )
        tool_def = gateway.tools.get(name) if gateway.tools is not None else None
        await ai_tool_audit.record_tool_invocation(
            db,
            owner_id=owner_id,
            actor_id=actor_id,
            tool=name,
            permission=tool_def.permission if tool_def is not None else PERMISSION_READ,
            source=ai_tool_audit.SOURCE_ASSISTANT,
            status="timeout",
            ok=False,
            error=message,
            error_kind="timeout",
            confirmed=None,
            duration_ms=int((time.monotonic() - started) * 1000),
            conversation_id=conversation_id,
            invocation_id=invocation_id,
        )
    duration_ms = int((time.monotonic() - started) * 1000)
    return _tool_record(result, name=name, args=args, duration_ms=duration_ms), result


# ---------------------------------------------------------------------------
# Conversation turn


def _empty_turn_result(
    *,
    status: str,
    error: str = "",
    conversation: dict[str, Any] | None = None,
    message: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    pending_actions: list[dict[str, Any]] | None = None,
    ai_generated: dict[str, Any] | None = None,
    error_kind: str = "",
) -> dict[str, Any]:
    return {
        "ok": status == "ok",
        "status": status,
        "error": redact_text(error or ""),
        "error_kind": error_kind,
        "conversation": conversation,
        "message": message,
        "tools": tools or [],
        "pending_actions": pending_actions or [],
        "ai_generated": ai_generated,
        "steps": 0,
    }


async def _cancel_pending_tools(
    pending_calls: list[Any],
    *,
    registry: ToolRegistry,
    db: Database,
    owner_id: str,
    conversation_id: str,
    invocation_id: str | None,
    tools_used: list[dict[str, Any]],
) -> None:
    """Record not-started tool calls after the turn deadline as cancelled.

    They must never be started after a timeout and must never be audited as ok.
    """
    for pending in pending_calls:
        if not isinstance(pending, dict):
            continue
        pending_name = str(pending.get("name") or "").strip()
        pending_raw_args = pending.get("arguments")
        pending_args = dict(pending_raw_args) if isinstance(pending_raw_args, dict) else {}
        pending_def = registry.get(pending_name)
        pending_error = "回合超时，工具未执行"
        tools_used.append(
            {
                "name": pending_name,
                "status": "cancelled",
                "ok": False,
                "args_keys": sorted(pending_args),
                "duration_ms": 0,
                "result": None,
                "error": pending_error,
            }
        )
        await ai_tool_audit.record_tool_invocation(
            db,
            owner_id=owner_id,
            actor_id=owner_id,
            tool=pending_name,
            permission=pending_def.permission if pending_def is not None else PERMISSION_READ,
            source=ai_tool_audit.SOURCE_ASSISTANT,
            status="cancelled",
            ok=False,
            error=pending_error,
            error_kind="timeout",
            confirmed=None,
            duration_ms=0,
            conversation_id=conversation_id,
            invocation_id=invocation_id,
        )


async def run_turn(
    db: Database,
    config: Config,
    actor: Any,
    message: str,
    conversation_id: str | None = None,
    *,
    gateway: AIGateway | None = None,
    max_steps: int = DEFAULT_MAX_STEPS,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    profile: str | None = None,
    now: Any = None,
    plugin_runtime: Any | None = None,
) -> dict[str, Any]:
    """Run one assistant turn with a bounded, read-only tool loop."""
    # Absolute turn deadline (monotonic clock), fixed when the turn starts:
    # model calls and tool executions all draw from the same remaining budget.
    started = time.monotonic()
    text = (message or "").strip()
    if not text:
        raise ValidationError("消息不能为空", code="invalid_message")
    if len(text) > MAX_MESSAGE_CHARS:
        raise ValidationError(f"消息不能超过 {MAX_MESSAGE_CHARS} 个字符", code="invalid_message")
    acting = await access.resolve_actor(db, actor)
    owner_id = acting.id

    if conversation_id:
        conversation = _load_owned_conversation(config, acting, conversation_id)
    else:
        conversation = create_conversation(config, acting)
    conversation = append_message(
        config,
        acting,
        str(conversation["id"]),
        {"role": "user", "content": text, "created_at": now_iso()},
    )

    # Fixed per-turn date context (computed once at turn start, issue #26).
    date_context = build_date_context(config.timezone, now=now)
    date_context_text = format_date_context(date_context)
    steps_limit = max(1, int(max_steps))

    def remaining() -> float:
        return max(0.0, timeout_seconds - (time.monotonic() - started))

    if gateway is None:
        gateway = AIGateway(config.ai, db=db)
    registry = gateway.tools

    async def _fail(
        status: str,
        error: str,
        *,
        error_kind: str = "",
        assistant_content: str = "",
        tools_used: list[dict[str, Any]] | None = None,
        pending_actions: list[dict[str, Any]] | None = None,
        ai_generated: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        error = redact_text(error or "")
        content = assistant_content or (
            error if status == "timeout" and error else (f"AI 暂时不可用：{error}" if error else "")
        )
        stored_message: dict[str, Any] | None = None
        if content:
            stored = append_message(
                config,
                acting,
                str(conversation["id"]),
                {
                    "role": "assistant",
                    "content": content,
                    "created_at": now_iso(),
                    "ai_generated": ai_generated or {"status": status},
                    "tools": tools_used or [],
                    "actions": pending_actions or [],
                },
            )
            stored_message = stored["messages"][-1]
        return _empty_turn_result(
            status=status,
            error=error,
            error_kind=error_kind,
            conversation=_load_owned_conversation(config, acting, str(conversation["id"])),
            message=stored_message,
            tools=tools_used,
            pending_actions=pending_actions,
            ai_generated=ai_generated,
        )

    if not gateway.ai_config.enabled:
        return await _fail("disabled", "AI 已关闭（ai.enabled=false）", error_kind="disabled")

    allowed_read = _allowed_read_tools(registry)
    writable = _write_tools(registry)
    context: dict[str, Any] = {
        "db": db,
        "actor": acting,
        "owner_id": owner_id,
        "config": config,
        "ai_config": config.ai,
        "date_context": date_context,
    }
    if plugin_runtime is not None:
        # Prefer the live runtime registry (records carry real ``loaded``
        # state after ``mark_loaded``) instead of a fresh discovery pass.
        runtime_registry = getattr(plugin_runtime, "registry", None)
        if runtime_registry is not None:
            context["plugin_registry"] = runtime_registry
        context["plugin_runtime"] = plugin_runtime
    tools_used: list[dict[str, Any]] = []
    pending_actions: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    last_result: AIResult | None = None
    final_data: dict[str, Any] = {}
    history_text = _history_context(conversation, exclude_last=1)

    for step in range(steps_limit):
        if remaining() <= 0:
            return await _fail(
                "timeout",
                f"助手回合超时（{timeout_seconds}s）",
                error_kind="timeout",
                tools_used=tools_used,
                pending_actions=pending_actions,
            )
        variables = {
            "message": text,
            "history": history_text,
            "tool_results": json.dumps(tool_results, ensure_ascii=False)
            if tool_results
            else "(无)",
            "context": (
                f"## 日期上下文（服务端计算，本回合固定）\n{date_context_text}\n\n"
                f"## 工具与步数\nstep={step + 1}/{steps_limit}; "
                f"allowed_read_tools={', '.join(allowed_read) or '(无)'}; "
                f"proposed_write_tools={', '.join(sorted(writable)) or '(无)'}"
            ),
        }
        try:
            result = await asyncio.wait_for(
                gateway.invoke(
                    ASSISTANT_PROMPT_ID,
                    variables,
                    profile=profile,
                    tools=allowed_read,
                    owner_id=owner_id,
                    actor_id=owner_id,
                    actor=acting,
                    db=db,
                ),
                timeout=max(0.001, remaining()),
            )
        except TimeoutError:
            return await _fail(
                "timeout",
                f"助手回合超时（{timeout_seconds}s）",
                error_kind="timeout",
                tools_used=tools_used,
                pending_actions=pending_actions,
            )
        except Exception as exc:  # defensive: gateway normally never raises
            return await _fail(
                "error",
                f"助手调用失败: {type(exc).__name__}: {exc}",
                error_kind="exception",
                tools_used=tools_used,
                pending_actions=pending_actions,
            )
        last_result = result
        if not result.ok:
            status = result.status if result.status in {"disabled", "unavailable"} else "error"
            return await _fail(
                status,
                result.error or "AI 调用失败",
                error_kind=result.error_kind,
                tools_used=tools_used,
                pending_actions=pending_actions,
                ai_generated=result.ai_generated,
            )
        data = result.data if isinstance(result.data, dict) else {}
        final_data = data
        raw_calls = data.get("tool_calls")
        if isinstance(raw_calls, list) and raw_calls:
            if step == steps_limit - 1:
                # max_steps reached with pending tool calls: stop with partial answer.
                summary = "已达到最大工具调用步数，以下为已收集的部分结果。"
                answer = str(data.get("answer") or "").strip()
                content = f"{summary}\n{answer}" if answer else summary
                return await _finish_turn(
                    config,
                    acting,
                    conversation,
                    content,
                    tools_used,
                    pending_actions,
                    last_result,
                    status="ok",
                    error="",
                    steps=steps_limit,
                )
            executed_any = False
            step_invocation_id = result.audit_id
            batch = raw_calls[:MAX_TOOL_CALLS_PER_STEP]
            timed_out = False

            for call_index, raw_call in enumerate(batch):
                if not isinstance(raw_call, dict):
                    continue
                name = str(raw_call.get("name") or "").strip()
                raw_args = raw_call.get("arguments")
                args = dict(raw_args) if isinstance(raw_args, dict) else {}
                if remaining() <= 0:
                    timed_out = True
                    await _cancel_pending_tools(
                        batch[call_index:],
                        registry=registry,
                        db=db,
                        owner_id=owner_id,
                        conversation_id=str(conversation["id"]),
                        invocation_id=step_invocation_id,
                        tools_used=tools_used,
                    )
                    break
                if name not in allowed_read:
                    reason = (
                        "写操作只能作为 proposed_actions 提出建议，不会直接执行"
                        if name in writable
                        else "工具不在本次允许清单内"
                    )
                    tool_def = registry.get(name)
                    if name in writable:
                        error_kind = "write_not_allowed"
                    elif tool_def is None:
                        error_kind = "unknown_tool"
                    else:
                        error_kind = "tool_not_allowed"
                    permission = tool_def.permission if tool_def is not None else PERMISSION_READ
                    tools_used.append(
                        {
                            "name": name,
                            "status": "rejected",
                            "ok": False,
                            "args_keys": sorted(args),
                            "duration_ms": 0,
                            "result": None,
                            "error": reason,
                        }
                    )
                    tool_results.append(
                        {"tool": name, "status": "rejected", "error": reason, "result": None}
                    )
                    await ai_tool_audit.record_tool_invocation(
                        db,
                        owner_id=owner_id,
                        actor_id=owner_id,
                        tool=name,
                        permission=permission,
                        source=ai_tool_audit.SOURCE_ASSISTANT,
                        status="rejected",
                        ok=False,
                        error=reason,
                        error_kind=error_kind,
                        confirmed=None,
                        duration_ms=0,
                        conversation_id=str(conversation["id"]),
                        invocation_id=step_invocation_id,
                    )
                    continue
                record, tool_result = await _execute_tool(
                    gateway,
                    db=db,
                    name=name,
                    args=args,
                    allowed_read=allowed_read,
                    context=context,
                    actor_id=owner_id,
                    owner_id=owner_id,
                    timeout_seconds=remaining(),
                    conversation_id=str(conversation["id"]),
                    invocation_id=step_invocation_id,
                )
                status = str(tool_result.status or "")
                if status in {"timeout", "cancelled"}:
                    if status == "cancelled":
                        record["status"] = "cancelled"
                        record["ok"] = False
                    record["error"] = record["error"] or (
                        f"工具执行超时（回合超时 {timeout_seconds}s）"
                    )
                    tools_used.append(record)
                    tool_results.append(
                        {
                            "tool": name,
                            "status": record["status"],
                            "ok": False,
                            "result": None,
                            "error": record["error"],
                        }
                    )
                    timed_out = True
                    await _cancel_pending_tools(
                        batch[call_index + 1 :],
                        registry=registry,
                        db=db,
                        owner_id=owner_id,
                        conversation_id=str(conversation["id"]),
                        invocation_id=step_invocation_id,
                        tools_used=tools_used,
                    )
                    break
                tools_used.append(record)
                tool_results.append(
                    {
                        "tool": name,
                        "status": tool_result.status,
                        "ok": bool(tool_result.ok),
                        "result": _model_tool_result(tool_result.result),
                        "error": record["error"],
                    }
                )
                executed_any = True
            del executed_any
            if timed_out:
                return await _fail(
                    "timeout",
                    f"助手回合超时（{timeout_seconds}s），工具执行已取消",
                    error_kind="timeout",
                    tools_used=tools_used,
                    pending_actions=pending_actions,
                )
            continue

        # No tool calls: final answer + proposed (never executed) actions.
        raw_actions = data.get("proposed_actions")
        if isinstance(raw_actions, list) and raw_actions:
            pending_actions = await _build_proposed_actions(
                raw_actions,
                writable=writable,
                registry=registry,
                tools_used=tools_used,
                db=db,
                owner_id=owner_id,
                actor_id=owner_id,
                conversation_id=str(conversation["id"]),
                invocation_id=result.audit_id,
            )
        answer = str(data.get("answer") or "").strip()
        if not answer and pending_actions:
            answer = "已准备好以下操作建议，请确认后执行。"
        if not answer:
            answer = "（助手没有返回文本回答）"
        return await _finish_turn(
            config,
            acting,
            conversation,
            answer,
            tools_used,
            pending_actions,
            last_result,
            status="ok",
            error="",
            steps=step + 1,
        )

    # Loop exhausted without tool calls (e.g. max_steps reached exactly).
    answer = str(final_data.get("answer") or "").strip()
    if not answer:
        answer = "已达到最大工具调用步数，未生成最终回答。"
    raw_actions = final_data.get("proposed_actions")
    if not pending_actions and isinstance(raw_actions, list) and raw_actions:
        pending_actions = await _build_proposed_actions(
            raw_actions,
            writable=writable,
            registry=registry,
            tools_used=tools_used,
            db=db,
            owner_id=owner_id,
            actor_id=owner_id,
            conversation_id=str(conversation["id"]),
            invocation_id=last_result.audit_id if last_result is not None else None,
        )
    return await _finish_turn(
        config,
        acting,
        conversation,
        answer,
        tools_used,
        pending_actions,
        last_result,
        status="ok",
        error="",
        steps=steps_limit,
    )


async def _build_proposed_actions(
    raw_actions: list[Any],
    *,
    writable: dict[str, Any],
    registry: ToolRegistry,
    tools_used: list[dict[str, Any]],
    db: Database | None = None,
    owner_id: str | None = None,
    actor_id: str | None = None,
    conversation_id: str | None = None,
    invocation_id: str | None = None,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    now = now_iso()
    for raw in raw_actions[:MAX_PROPOSED_ACTIONS]:
        if not isinstance(raw, dict):
            continue
        tool_name = str(raw.get("tool") or "").strip()
        raw_args = raw.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        summary = str(raw.get("summary") or "").strip()[:200]
        tool = writable.get(tool_name)
        if tool is None:
            existing = registry.get(tool_name)
            error_kind = "unknown_tool" if existing is None else "write_not_allowed"
            tools_used.append(
                {
                    "name": tool_name,
                    "status": "rejected",
                    "ok": False,
                    "args_keys": sorted(args),
                    "duration_ms": 0,
                    "result": None,
                    "error": "不是允许的写工具，建议已丢弃",
                }
            )
            await ai_tool_audit.record_tool_invocation(
                db,
                owner_id=owner_id,
                actor_id=actor_id or owner_id,
                tool=tool_name,
                permission=existing.permission if existing is not None else PERMISSION_READ,
                source=ai_tool_audit.SOURCE_ASSISTANT,
                status="rejected",
                ok=False,
                error="不是允许的写工具，建议已丢弃",
                error_kind=error_kind,
                confirmed=None,
                duration_ms=0,
                conversation_id=conversation_id,
                invocation_id=invocation_id,
            )
            continue
        errors = validate_json_schema(args, tool.schema)
        if not summary:
            errors.append("缺少 summary")
        if errors:
            tools_used.append(
                {
                    "name": tool_name,
                    "status": "invalid_args",
                    "ok": False,
                    "args_keys": sorted(args),
                    "duration_ms": 0,
                    "result": None,
                    "error": "; ".join(errors),
                }
            )
            await ai_tool_audit.record_tool_invocation(
                db,
                owner_id=owner_id,
                actor_id=actor_id or owner_id,
                tool=tool_name,
                permission=tool.permission,
                source=ai_tool_audit.SOURCE_ASSISTANT,
                status="invalid_args",
                ok=False,
                error="; ".join(errors),
                error_kind="invalid_args",
                confirmed=None,
                duration_ms=0,
                conversation_id=conversation_id,
                invocation_id=invocation_id,
            )
            continue
        action = {
            "id": f"act_{secrets.token_hex(8)}",
            "tool": tool_name,
            "arguments": args,
            "summary": summary,
            "status": ACTION_PENDING,
            "result": None,
            "error": "",
            "invocation_id": invocation_id,
            "created_at": now,
            "decided_at": None,
            "decided_by": None,
        }
        actions.append(action)
        # Suggestion only (pending, never executed): recorded with a distinct
        # status so it is not counted as a successful tool execution.
        await ai_tool_audit.record_tool_invocation(
            db,
            owner_id=owner_id,
            actor_id=actor_id or owner_id,
            tool=tool_name,
            permission=tool.permission,
            source=ai_tool_audit.SOURCE_ASSISTANT,
            status="pending_suggestion",
            ok=False,
            error="",
            error_kind="",
            confirmed=None,
            duration_ms=0,
            conversation_id=conversation_id,
            invocation_id=invocation_id,
        )
    return actions


async def _finish_turn(
    config: Config,
    acting: Any,
    conversation: dict[str, Any],
    content: str,
    tools_used: list[dict[str, Any]],
    pending_actions: list[dict[str, Any]],
    last_result: AIResult | None,
    *,
    status: str,
    error: str,
    steps: int,
) -> dict[str, Any]:
    error = redact_text(error or "")
    meta: dict[str, Any] = dict(last_result.ai_generated or {}) if last_result else {}
    if last_result is not None and last_result.audit_id:
        meta["invocation_id"] = last_result.audit_id
    stored = append_message(
        config,
        acting,
        str(conversation["id"]),
        {
            "role": "assistant",
            "content": content,
            "created_at": now_iso(),
            "ai_generated": meta,
            "tools": tools_used,
            "actions": pending_actions,
        },
    )
    stored_message = stored["messages"][-1]
    stored_conversation = _load_owned_conversation(config, acting, str(conversation["id"]))
    result = _empty_turn_result(
        status=status,
        error=error,
        conversation=stored_conversation,
        message=stored_message,
        tools=tools_used,
        pending_actions=pending_actions,
        ai_generated=meta or None,
    )
    result["steps"] = steps
    result["ok"] = status == "ok"
    return result


# ---------------------------------------------------------------------------
# Action adoption / rejection


def _find_action(
    conversation: dict[str, Any], action_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    for message in conversation.get("messages") or []:
        if not isinstance(message, dict):
            continue
        for action in message.get("actions") or []:
            if isinstance(action, dict) and action.get("id") == action_id:
                return message, action
    raise NotFoundError("建议操作不存在", code="action_not_found")


def _persist_action(
    config: Config, conversation: dict[str, Any], action: dict[str, Any]
) -> dict[str, Any]:
    conversation["updated_at"] = now_iso()
    _write_conversation(config, conversation)
    return action


async def adopt_action(
    db: Database,
    config: Config,
    actor: Any,
    conversation_id: str,
    action_id: str,
) -> dict[str, Any]:
    """Execute a pending proposed action after explicit user confirmation."""
    acting = await access.resolve_actor(db, actor)
    owner_id = acting.id
    conversation = _load_owned_conversation(config, acting, conversation_id)
    _message, action = _find_action(conversation, action_id)
    status = str(action.get("status") or ACTION_PENDING)
    if status == ACTION_ADOPTED:
        return {
            "ok": True,
            "status": "already_adopted",
            "action": action,
            "conversation": conversation,
        }
    if status == ACTION_REJECTED:
        raise ConflictError("该建议已被拒绝，不能采纳", code="action_rejected")
    if status != ACTION_PENDING:
        raise ConflictError("该建议当前状态不可采纳", code="action_invalid_state")

    registry = get_tool_registry()
    tool_name = str(action.get("tool") or "")
    tool = registry.get(tool_name)
    if tool is None or tool.permission != PERMISSION_WRITE:
        action["status"] = ACTION_REJECTED
        action["error"] = "不是允许的写工具"
        action["decided_at"] = now_iso()
        action["decided_by"] = owner_id
        _persist_action(config, conversation, action)
        await ai_tool_audit.record_tool_invocation(
            db,
            owner_id=owner_id,
            actor_id=owner_id,
            tool=tool_name,
            permission="write",
            source=ai_tool_audit.SOURCE_ADOPT,
            status="rejected",
            ok=False,
            error="不是允许的写工具",
            error_kind="write_not_allowed",
            confirmed=None,
            duration_ms=0,
            conversation_id=conversation_id,
        )
        return {
            "ok": False,
            "status": "error",
            "error": action["error"],
            "action": action,
            "conversation": conversation,
        }

    started = time.monotonic()
    tool_result = await registry.execute(
        tool_name,
        dict(action.get("arguments") or {}),
        confirm=lambda _name, _args: True,
        owner_id=owner_id,
        actor_id=owner_id,
        context={
            "db": db,
            "actor": acting,
            "owner_id": owner_id,
            "config": config,
            "ai_config": config.ai,
        },
        invocation_id=action.get("invocation_id") if isinstance(action, dict) else None,
        conversation_id=conversation_id,
        trigger=ai_tool_audit.SOURCE_ADOPT,
    )
    duration_ms = int((time.monotonic() - started) * 1000)
    await ai_tool_audit.record_tool_invocation(
        db,
        owner_id=owner_id,
        actor_id=owner_id,
        tool=tool_name,
        permission=tool.permission,
        source=ai_tool_audit.SOURCE_ADOPT,
        status=tool_result.status,
        ok=bool(tool_result.ok),
        error=tool_result.error,
        error_kind="tool_error" if tool_result.status == "error" else tool_result.status,
        confirmed=tool_result.confirmed,
        duration_ms=tool_result.duration_ms or duration_ms,
        conversation_id=conversation_id,
        invocation_id=action.get("invocation_id") if isinstance(action, dict) else None,
    )
    now = now_iso()
    if tool_result.ok:
        action["status"] = ACTION_ADOPTED
        action["result"] = _snippet(tool_result.result, 1000)
        action["error"] = ""
    else:
        # Keep pending? Mark error but preserve pending so the user may retry?
        # Record the failure clearly without marking adopted.
        action["status"] = ACTION_PENDING
        action["error"] = redact_text(str(tool_result.error or tool_result.status))[:500]
    action["decided_at"] = now
    action["decided_by"] = owner_id
    updated = _persist_action(config, conversation, action)
    return {
        "ok": bool(tool_result.ok),
        "status": tool_result.status if not tool_result.ok else "adopted",
        "error": "" if tool_result.ok else redact_text(str(tool_result.error or "")),
        "action": updated,
        "result": tool_result.result if tool_result.ok else None,
        "conversation": conversation,
    }


def reject_action(
    config: Config,
    actor: Any,
    conversation_id: str,
    action_id: str,
) -> dict[str, Any]:
    """Reject a proposed action (no business data is touched)."""
    owner_id = _safe_owner_id(actor)
    conversation = _load_owned_conversation(config, actor, conversation_id)
    _message, action = _find_action(conversation, action_id)
    status = str(action.get("status") or ACTION_PENDING)
    if status == ACTION_REJECTED:
        return {
            "ok": True,
            "status": "already_rejected",
            "action": action,
            "conversation": conversation,
        }
    if status == ACTION_ADOPTED:
        raise ConflictError("该建议已采纳，不能拒绝", code="action_adopted")
    action["status"] = ACTION_REJECTED
    action["error"] = ""
    action["decided_at"] = now_iso()
    action["decided_by"] = owner_id
    updated = _persist_action(config, conversation, action)
    return {
        "ok": True,
        "status": "rejected",
        "action": updated,
        "conversation": conversation,
    }


__all__ = [
    "ACTION_ADOPTED",
    "ACTION_PENDING",
    "ACTION_REJECTED",
    "ASSISTANT_PROMPT_ID",
    "adopt_action",
    "append_message",
    "create_conversation",
    "delete_conversation",
    "get_conversation",
    "list_conversations",
    "reject_action",
    "run_turn",
]
