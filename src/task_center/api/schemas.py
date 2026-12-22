"""Pydantic request models for the JSON API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ParseRequest(BaseModel):
    command: str = Field(min_length=1, max_length=8192)
    cwd: str | None = Field(default=None, max_length=4096)
    introspect: bool = False


class ScriptCreate(BaseModel):
    name: str
    description: str = ""
    executable: str
    argv_template: list[dict[str, Any]]
    params: list[dict[str, Any]]
    cwd: str
    timeout_seconds: int = 3600
    source_command: str = ""
    warnings: list[str] = Field(default_factory=list)


class ScriptUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    cwd: str | None = None
    timeout_seconds: int | None = None
    params: list[dict[str, Any]] | None = None


class TaskCreate(BaseModel):
    name: str
    description: str = ""
    script_id: str
    params: dict[str, Any] = Field(default_factory=dict)


class TaskUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    params: dict[str, Any] | None = None


class TaskScheduleRequest(BaseModel):
    cron: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    allow_dangerous: bool = False
    success_policy: Literal["keep", "pause_until_next_month"] | None = None


class SaveTaskRequest(BaseModel):
    name: str
    description: str = ""


class RunCreate(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)
    save_as_task: SaveTaskRequest | None = None
    confirm_dangerous: bool = False


class PreviewRequest(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)


class MkdirRequest(BaseModel):
    path: str


class RerunRequest(BaseModel):
    confirm_dangerous: bool = False


class LinkCreate(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    title: str = ""
    source: str = ""


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    token_name: str | None = Field(default=None, max_length=128)


class AgentTokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class RequestCreate(BaseModel):
    target_agent_id: str
    instruction: str = Field(min_length=1, max_length=20000)
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class RequestDeliver(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100000)
    type: str = "result"
    data: dict[str, Any] = Field(default_factory=dict)


class RequestFail(BaseModel):
    message: str = ""


class DeliveryCreate(BaseModel):
    target_owner: str
    kind: str = "note"
    source_type: str = "note"
    source_id: str | None = None
    title: str = ""
    body: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class CopyUpdate(BaseModel):
    title: str | None = None
    body: str | None = None
    data: dict[str, Any] | None = None
