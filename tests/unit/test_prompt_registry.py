"""PromptRegistry: rendering, versions and built-in prompts."""

from __future__ import annotations

import pytest

from task_center.prompt_registry import (
    BUILTIN_PROMPTS,
    PromptRegistry,
    PromptTemplate,
    get_prompt_registry,
    render_template,
    template_variables,
)


def test_builtin_prompts_registered() -> None:
    registry = PromptRegistry()
    ids = set(registry.ids())
    expected = {
        "review.draft",
        "review.coach",
        "rollup.draft",
        "capture.classify",
        "plan.suggest",
        "maintenance.scan",
        "assistant.chat",
    }
    assert expected <= ids
    assert len(BUILTIN_PROMPTS) >= 7
    assert all(prompt.id and prompt.version >= 1 for prompt in BUILTIN_PROMPTS)
    capture = registry.require("capture.classify")
    assert capture.response_schema is not None
    assert "kind" in capture.response_schema["required"]


def test_assistant_chat_prompt_renders_and_declares_schema() -> None:
    registry = PromptRegistry()
    prompt = registry.require("assistant.chat")
    assert prompt.version == 3
    assert registry.versions("assistant.chat") == [1, 2, 3]
    assert registry.require("assistant.chat", 1) is not None
    assert registry.require("assistant.chat", 2) is not None
    assert {"message", "history", "tool_results", "context"} <= set(prompt.variables())
    system, user = prompt.render(
        {
            "message": "我最近有哪些捕获？",
            "history": "user: 你好",
            "tool_results": "(无)",
            "context": "step=1/3",
        }
    )
    assert "SelfLoop 助手" in system
    assert "shell" in system
    assert "不可信" in system
    assert "proposed_actions" in system
    assert "最近一周" in system and "ISO 周" in system
    assert "start_date" in system and "get_activity_overview" in system
    assert "github_activity" in system and "github_get_item" in system
    assert "available=false" in system
    assert "不编造" in system or "绝不编造" in system
    assert "我最近有哪些捕获？" in user
    assert "user: 你好" in user
    assert "step=1/3" in user
    schema = prompt.response_schema
    assert schema is not None
    assert schema.get("additionalProperties") is False
    props = schema["properties"]
    assert {"answer", "tool_calls", "proposed_actions"} <= set(props)
    assert props["tool_calls"]["items"]["required"] == ["name"]
    assert props["proposed_actions"]["items"]["required"] == ["tool", "summary"]
    # answer/tool_calls/proposed_actions are all optional.
    assert "required" not in schema
    assert prompt.to_dict()["metadata"]["domain"] == "assistant"


def test_render_template_supports_both_placeholder_styles() -> None:
    assert render_template("hello {name}, {{role}}", {"name": "A", "role": "B"}) == "hello A, B"
    # Unknown placeholders are left literal so partial vars do not crash.
    assert render_template("{a} {missing}", {"a": "x"}) == "x {missing}"
    assert render_template("{a}", {"a": None}) == "{a}"
    assert template_variables("{a} {{b}} {a}") == ["a", "b"]


def test_prompt_render_system_and_user() -> None:
    prompt = PromptTemplate(
        id="demo.prompt",
        version=1,
        system="sys {x}",
        user="user {x} {y}",
    )
    system, user = prompt.render({"x": "1", "y": "2"})
    assert system == "sys 1"
    assert user == "user 1 2"
    assert prompt.variables() == ["x", "y"]


def test_register_new_version_and_lookup() -> None:
    registry = PromptRegistry(load_builtins=False)
    first = registry.register(PromptTemplate(id="p", version=1, system="s1", user="u1"))
    assert registry.get("p") == first
    second = registry.register_version("p", user="u2")
    assert second.version == 2
    assert registry.versions("p") == [1, 2]
    assert registry.get("p") is not None
    assert registry.get("p", 1) is not None and registry.get("p", 1).user == "u1"  # type: ignore[union-attr]
    assert registry.get("p").user == "u2"  # type: ignore[union-attr]
    # Explicit version override stores a distinct version.
    third = registry.register(PromptTemplate(id="p", version=9, system="s", user="u"), version=3)
    assert third.version == 3
    assert registry.versions("p") == [1, 2, 3]


def test_duplicate_version_rejected_and_upsert_overwrites() -> None:
    registry = PromptRegistry(load_builtins=False)
    registry.register(PromptTemplate(id="p", version=1, system="s", user="u"))
    with pytest.raises(ValueError):
        registry.register(PromptTemplate(id="p", version=1, system="s2", user="u2"))
    updated = registry.upsert(PromptTemplate(id="p", version=1, system="s3", user="u3"))
    assert updated.system == "s3"
    assert registry.get("p").system == "s3"  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        registry.register(PromptTemplate(id="  ", version=1, system="", user=""))


def test_require_unknown_raises_and_list_summarizes() -> None:
    registry = PromptRegistry()
    with pytest.raises(KeyError):
        registry.require("does.not.exist")
    items = {item["id"]: item for item in registry.list()}
    assert "versions" in items["review.draft"]
    assert "variables" in items["review.draft"]
    assert "period" in items["review.draft"]["variables"]


def test_global_registry_and_reset() -> None:
    from task_center.prompt_registry import reset_prompt_registry

    registry = reset_prompt_registry()
    assert registry is get_prompt_registry()
    assert "review.coach" in registry.ids()
