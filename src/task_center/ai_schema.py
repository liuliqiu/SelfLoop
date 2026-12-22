"""Small dependency-free JSON schema validator for AI structured output and tools.

Supports the subset of JSON Schema used by the kernel: ``type`` (string or
list), ``required``, ``properties``, ``additionalProperties``, ``enum``,
``const``, ``items``, ``minimum``/``maximum``, ``minLength``/``maxLength`` and
``minItems``/``maxItems``.  Anything more exotic is ignored rather than
rejecting valid data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_JSON_TYPES: dict[str, tuple[type[Any], ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    python_types = _JSON_TYPES.get(expected)
    if python_types is None:
        return True
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "null":
        return value is None
    return isinstance(value, python_types)


def validate_json_schema(value: Any, schema: Any, *, path: str = "$") -> list[str]:
    """Return a list of human-readable validation errors (empty = valid)."""

    errors: list[str] = []
    if not isinstance(schema, Mapping):
        return errors
    expected = schema.get("type")
    if isinstance(expected, str):
        if not _type_matches(value, expected):
            return [f"{path}: 期望类型 {expected}"]
    elif isinstance(expected, list) and expected:
        allowed = [str(item) for item in expected]
        if not any(_type_matches(value, item) for item in allowed):
            return [f"{path}: 期望类型 {'/'.join(allowed)}"]
    if "const" in schema and value != schema.get("const"):
        errors.append(f"{path}: 必须等于指定常量")
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        errors.append(f"{path}: 必须是 {enum!r} 之一")
    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in value:
                    errors.append(f"{path}.{key}: 缺少必填字段")
        properties = schema.get("properties")
        props: dict[str, Any] = dict(properties) if isinstance(properties, Mapping) else {}
        for key, item in value.items():
            if key in props:
                errors.extend(validate_json_schema(item, props[key], path=f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}.{key}: 不允许的额外字段")
            elif isinstance(schema.get("additionalProperties"), Mapping):
                errors.extend(
                    validate_json_schema(item, schema["additionalProperties"], path=f"{path}.{key}")
                )
    if isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            for index, item in enumerate(value):
                errors.extend(validate_json_schema(item, items_schema, path=f"{path}[{index}]"))
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}: 至少需要 {min_items} 项")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            errors.append(f"{path}: 最多允许 {max_items} 项")
    if isinstance(value, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(f"{path}: 长度不能小于 {min_length}")
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            errors.append(f"{path}: 长度不能大于 {max_length}")
    if isinstance(value, int | float) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, int | float) and value < minimum:
            errors.append(f"{path}: 不能小于 {minimum}")
        maximum = schema.get("maximum")
        if isinstance(maximum, int | float) and value > maximum:
            errors.append(f"{path}: 不能大于 {maximum}")
    if (
        "anyOf" in schema
        and isinstance(schema["anyOf"], list)
        and not any(
            not validate_json_schema(value, option, path=path) for option in schema["anyOf"]
        )
    ):
        errors.append(f"{path}: 不满足 anyOf 任一分支")
    return errors
