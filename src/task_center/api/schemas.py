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
