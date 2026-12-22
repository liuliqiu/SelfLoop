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
    }
    assert expected <= ids
    assert all(prompt.id and prompt.version >= 1 for prompt in BUILTIN_PROMPTS)
    capture = registry.require("capture.classify")
    assert capture.response_schema is not None
    assert "kind" in capture.response_schema["required"]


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
