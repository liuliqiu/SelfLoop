"""Safe shell-like command parsing and script definition validation.

v0.1.0 never executes through a shell. This module only splits a single
command into argv tokens, rejects shell syntax, and turns the tokens into a
template plus parameter definitions.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from task_center.parsing.help import HelpOption
from task_center.parsing.help import parse_help_options as parse_help_options

PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PARAM_TYPES = {"text", "number", "boolean", "select", "path"}
PATH_KINDS = {"any", "file", "directory"}
ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

RSYNC_FLAGS = {
    "-a",
    "-r",
    "-l",
    "-t",
    "-v",
    "-z",
    "-h",
    "-P",
    "--archive",
    "--recursive",
    "--links",
    "--times",
    "--verbose",
    "--compress",
    "--human-readable",
    "--progress",
    "--stats",
    "--delete",
    "--dry-run",
    "--itemize-changes",
    "--checksum",
    "--update",
    "--inplace",
    "--numeric-ids",
    "--whole-file",
    "--partial",
    "--append",
    "--mkpath",
    "--remove-source-files",
    "--delete-before",
    "--delete-during",
    "--delete-after",
    "--delete-excluded",
    "--prune-empty-dirs",
    "--ignore-existing",
    "--existing",
    "--safe-links",
    "--copy-links",
    "--copy-unsafe-links",
    "--hard-links",
    "--devices",
    "--specials",
    "--perms",
    "--owner",
    "--group",
    "--acls",
    "--xattrs",
    "--sparse",
    "--no-whole-file",
}

RSYNC_VALUE_OPTIONS = {
    "--exclude",
    "--include",
    "--exclude-from",
    "--include-from",
    "--bwlimit",
    "--rsh",
    "--rsync-path",
    "--port",
    "--timeout",
    "--chmod",
    "--chown",
    "--files-from",
    "--log-file",
    "--backup-dir",
    "--suffix",
    "--max-size",
    "--min-size",
    "--filter",
    "--temp-dir",
    "--compare-dest",
    "--copy-dest",
    "--link-dest",
    "--partial-dir",
    "--password-file",
    "--out-format",
    "--remote-option",
}

RSYNC_SHORT_VALUE_OPTIONS = {"-e", "-f", "-T", "-B", "-M"}

DANGEROUS_EXECUTABLES = {"rm", "mv", "dd", "mkfs", "sudo", "shutdown", "reboot", "kill"}
DANGEROUS_TOKENS = {"--delete", "--remove-source-files", "--delete-excluded"}

PYTHON_INTERPRETER_RE = re.compile(r"^python(\d+(\.\d+)?)?$")
SHELL_INTERPRETERS = {"bash", "sh", "zsh"}
NODE_INTERPRETERS = {"node", "nodejs"}
CD_PREFIX_RE = re.compile(
    r"^\s*cd\s+(?P<dir>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|(?:\\.|[^\s;&|])+)"
    r"\s*(?P<sep>&&|;|&)\s*(?P<rest>.+)$",
    re.DOTALL,
)


@dataclass(slots=True)
class InterpreterMatch:
    """Result of recognizing an interpreter plus its script."""

    slots: list[dict[str, Any]]
    warnings: list[str]
    recipe: str
    script_token: str | None
    program_is_module: bool


class ParseError(ValueError):
    """The command cannot be safely parsed."""


class DefinitionError(ValueError):
    """A script definition or parameter value is invalid."""


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(16)}"


def new_param_id() -> str:
    return f"p_{secrets.token_hex(4)}"


def _split_cd_prefix(command: str, cwd: Path) -> tuple[Path, str, str]:
    """Extract a leading ``cd <path> &&|; <command>`` prefix.

    Only the leading prefix is special-cased.  The remainder is still checked
    for shell syntax by ``_check_shell_safety``.
    """
    match = CD_PREFIX_RE.match(command)
    if not match:
        if re.match(r"^\s*cd(?:\s|$)", command):
            raise ParseError("cd 前缀后需要 && 或 ;，例如：cd ~/code/scripts/ && python3 x.py")
        raise ParseError("无法解析 cd 前缀")
    separator = match.group("sep")
    if separator == "&":
        raise ParseError(
            "检测到 `cd ... &`。shell 中 & 会把 cd 放到后台，不能改变后续命令目录；"
            "请改用 `cd ... && <command>` 或 `cd ... ; <command>`，"
            "也可以直接把工作目录填到下方字段。"
        )
    raw_dir = match.group("dir")
    try:
        parts = shlex.split(raw_dir, posix=True)
    except ValueError as exc:
        raise ParseError(f"cd 路径无法解析: {exc}") from exc
    if len(parts) != 1:
        raise ParseError("cd 路径必须是一个参数")
    path = Path(os.path.expanduser(parts[0]))
    if not path.is_absolute():
        path = cwd / path
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise ParseError(f"cd 路径无效: {exc}") from exc
    if not resolved.is_dir():
        raise ParseError(f"cd 工作目录不存在或不是目录: {resolved}")
    rest = match.group("rest").strip()
    if not rest:
        raise ParseError("cd 前缀后缺少命令")
    return resolved, rest, str(resolved)


def _check_shell_safety(command: str) -> None:
    if not command.strip():
        raise ParseError("请输入命令")
    if "\n" in command or "\r" in command:
        raise ParseError("v0.1.0 只支持单行命令")
    if "\x00" in command:
        raise ParseError("命令包含 NUL 字符")
    state: str | None = None
    i = 0
    while i < len(command):
        char = command[i]
        if char == "\\" and state != "single":
            if i + 1 >= len(command):
                raise ParseError("命令以反斜杠结尾")
            i += 2
            continue
        if state == "single":
            if char == "'":
                state = None
        elif state == "double":
            if char == '"':
                state = None
            elif char in "`$":
                raise ParseError("暂不支持变量展开或命令替换，请使用具体路径")
        else:
            if char == "'":
                state = "single"
            elif char == '"':
                state = "double"
            elif char in "|&;<>()":
                raise ParseError(f"暂不支持 shell 操作符 {char!r}，请只保留单条命令")
            elif char in "`$":
                raise ParseError("暂不支持变量展开或命令替换，请使用具体路径")
            elif char in "*?":
                raise ParseError("暂不支持未加引号的通配符，请使用具体路径或给通配符加引号")
            elif ord(char) < 32 and char != "\t":
                raise ParseError("命令包含控制字符")
        i += 1
    if state == "single":
        raise ParseError("单引号未闭合")
    if state == "double":
        raise ParseError("双引号未闭合")


def _resolve_executable(executable: str, cwd: Path) -> str | None:
    if "/" in executable:
        path = Path(executable).expanduser()
        if not path.is_absolute():
            path = cwd / path
        try:
            resolved = path.resolve()
        except OSError:
            return None
        return str(resolved) if resolved.is_file() else None
    found = shutil.which(executable)
    return str(Path(found).resolve()) if found else None


def _param(
    *,
    key: str,
    label: str,
    param_type: str,
    default: Any,
    required: bool = True,
    multiple: bool = False,
    path_kind: str = "any",
    must_exist: bool = True,
    require_parent: bool = False,
    description: str = "",
) -> dict[str, Any]:
    return {
        "id": new_param_id(),
        "key": key,
        "label": label,
        "type": param_type,
        "required": required,
        "default": default,
        "description": description,
        "placeholder": "",
        "choices": None,
        "path_kind": path_kind,
        "multiple": multiple,
        "must_exist": must_exist,
        "require_parent": require_parent,
    }


def _is_remote(token: str) -> bool:
    return token.startswith("rsync://") or bool(re.match(r"^[^/]+:", token))


def _literal_slot(tokens: list[str]) -> dict[str, Any]:
    return {"kind": "literal_group", "tokens": tokens, "role": "fixed", "suggested": None}


def _flag_slot(token: str) -> dict[str, Any]:
    return {"kind": "flag", "tokens": [token], "role": "fixed", "suggested": None}


def _option_value_slot(option: str, value: str) -> dict[str, Any]:
    return {
        "kind": "option_value",
        "tokens": [option, value],
        "option": option,
        "value": value,
        "role": "fixed",
        "suggested": None,
    }


def _positional_slot(
    tokens: list[str],
    *,
    key: str,
    label: str,
    param_type: str,
    multiple: bool,
    path_kind: str,
    must_exist: bool,
    require_parent: bool,
    description: str = "",
) -> dict[str, Any]:
    param = _param(
        key=key,
        label=label,
        param_type=param_type,
        default=tokens if multiple else tokens[0],
        multiple=multiple,
        path_kind=path_kind,
        must_exist=must_exist,
        require_parent=require_parent,
        description=description,
    )
    return {
        "kind": "positional",
        "tokens": tokens,
        "role": "param",
        "suggested": param,
    }


def _parse_rsync(tokens: list[str], cwd: Path) -> tuple[list[dict[str, Any]], list[str], str]:
    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    end_of_options = False
    i = 1
    while i < len(tokens):
        token = tokens[i]
        if not end_of_options and token == "--":
            items.append(_literal_slot([token]))
            end_of_options = True
            i += 1
            continue
        if end_of_options:
            items.append({"kind": "positional", "token": token})
            i += 1
            continue
        if token.startswith("-") and token != "-":
            if token.startswith("--") and "=" in token:
                option, value = token.split("=", 1)
                if option in RSYNC_VALUE_OPTIONS:
                    items.append(_option_value_slot(option, value))
                else:
                    items.append(_literal_slot([token]))
                    warnings.append(f"未知 rsync 选项 {option}，按固定值处理")
            elif token in RSYNC_VALUE_OPTIONS or token in RSYNC_SHORT_VALUE_OPTIONS:
                if i + 1 >= len(tokens):
                    raise ParseError(f"选项 {token} 缺少值")
                items.append(_option_value_slot(token, tokens[i + 1]))
                i += 2
                continue
            elif token in RSYNC_FLAGS:
                items.append(_flag_slot(token))
            elif token.startswith("--"):
                items.append(_flag_slot(token))
                warnings.append(f"未知 rsync 选项 {token}，按无值开关处理")
            else:
                items.append(_literal_slot([token]))
            i += 1
            continue
        items.append({"kind": "positional", "token": token})
        i += 1

    positions = [index for index, item in enumerate(items) if item["kind"] == "positional"]
    if len(positions) < 2:
        raise ParseError("rsync 至少需要源路径和目标路径（v0.1.0 只支持本地 SRC...DEST）")
    if positions != list(range(positions[0], positions[-1] + 1)):
        raise ParseError("v0.1.0 不支持 rsync 位置参数与选项交错，请把选项放在路径之前")
    positional_tokens = [str(items[index]["token"]) for index in positions]
    source_tokens = positional_tokens[:-1]
    destination = positional_tokens[-1]
    remote_source = any(_is_remote(token) for token in source_tokens)
    remote_destination = _is_remote(destination)
    if remote_source:
        warnings.append("源路径包含远端地址，需手工输入，无法使用文件选择器")
    if remote_destination:
        warnings.append("目标路径是远端地址，需手工输入，无法使用文件选择器")
    source_slot = _positional_slot(
        source_tokens,
        key="source",
        label="源路径",
        param_type="text" if remote_source else "path",
        multiple=True,
        path_kind="any",
        must_exist=not remote_source,
        require_parent=False,
        description="要同步的文件或目录，可多个；目录末尾 / 表示同步目录内容",
    )
    destination_slot = _positional_slot(
        [destination],
        key="destination",
        label="目标目录",
        param_type="text" if remote_destination else "path",
        multiple=False,
        path_kind="directory",
        must_exist=False,
        require_parent=not remote_destination,
        description="目标目录；本地目录可以不存在，父目录必须存在",
    )
    new_items = [
        *items[: positions[0]],
        source_slot,
        destination_slot,
        *items[positions[-1] + 1 :],
    ]
    return new_items, warnings, "rsync"


def _parse_generic(tokens: list[str], cwd: Path) -> tuple[list[dict[str, Any]], list[str], str]:
    items: list[dict[str, Any]] = []
    warnings = ["未识别命令类型，使用通用模式，请确认参数划分"]
    end_of_options = False
    arg_index = 0
    for token in tokens[1:]:
        if not end_of_options and token == "--":
            items.append(_literal_slot([token]))
            end_of_options = True
            continue
        if not end_of_options and token.startswith("-") and token != "-":
            items.append(_literal_slot([token]))
            continue
        arg_index += 1
        items.append(
            _positional_slot(
                [token],
                key=f"arg{arg_index}",
                label=f"参数 {arg_index}",
                param_type="text",
                multiple=False,
                path_kind="any",
                must_exist=False,
                require_parent=False,
            )
        )
    return items, warnings, "generic"


def _interpreter_kind(executable: str) -> str | None:
    name = Path(executable).name
    if PYTHON_INTERPRETER_RE.match(name):
        return "python"
    if name in SHELL_INTERPRETERS:
        return "shell"
    if name in NODE_INTERPRETERS:
        return "node"
    return None


def _looks_path(value: str) -> bool:
    return (
        value.startswith(("/", "~", "./", "../"))
        or "/" in value
        or value.endswith((".py", ".sh", ".js", ".rb", ".pl"))
    )


NUMERIC_OPTION_HINTS = re.compile(
    r"(timeout|retry|retries|delay|seconds?|count|limit|size|port|percent|"
    r"per[-_]|interval|number|num)",
    re.IGNORECASE,
)
PATH_OPTION_HINTS = re.compile(
    r"(path|file|dir|directory|config|home|taxonomy|output|input|database|folder)",
    re.IGNORECASE,
)


def _looks_like_negative_number(token: str) -> bool:
    return bool(re.fullmatch(r"-\d+(?:\.\d+)?", token))


def _option_key(option: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", option.lstrip("-").lower()).strip("_")
    if not key:
        key = "option"
    if not key[0].isalpha():
        key = f"opt_{key}"
    return key[:32]


def _option_param_type(spec: HelpOption) -> str:
    haystack = " ".join(
        [
            *spec.option_strings,
            spec.metavar or "",
            spec.help,
        ]
    )
    if NUMERIC_OPTION_HINTS.search(haystack):
        return "number"
    if PATH_OPTION_HINTS.search(haystack):
        return "path"
    return "text"


def _coerce_number(value: str) -> int | float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def _option_param(
    spec: HelpOption, option: str, value: str, key: str
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    choices = list(spec.choices) if spec.choices else None
    param_type = "select" if choices else _option_param_type(spec)
    default: Any = value
    if param_type == "select":
        if value not in (choices or []):
            param_type = "text"
            choices = None
            warnings.append(f"选项 {option} 的值 {value!r} 不在 --help 候选中，按文本处理")
    elif param_type == "number":
        number = _coerce_number(value)
        if number is None:
            param_type = "text"
            warnings.append(f"选项 {option} 的值 {value!r} 不是数字，按文本处理")
        else:
            default = number
    label = spec.long_option or option
    param = _param(
        key=key,
        label=label[:50],
        param_type=param_type,
        default=default,
        required=False,
        multiple=False,
        path_kind="any",
        must_exist=False,
        require_parent=False,
        description=spec.help,
    )
    param["placeholder"] = spec.metavar or ""
    if param_type == "select":
        param["choices"] = choices
    return param, warnings


def _option_value_param_slot(option: str, value: str, param: dict[str, Any]) -> dict[str, Any]:
    slot = _option_value_slot(option, value)
    slot["role"] = "param"
    slot["suggested"] = param
    return slot


def _next_arg_key(index: int, used: set[str]) -> tuple[int, str]:
    while True:
        index += 1
        key = f"arg{index}"
        if key not in used:
            return index, key


def _script_arg_slots(
    tokens: list[str], help_options: Mapping[str, HelpOption] | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    slots: list[dict[str, Any]] = []
    warnings: list[str] = []
    end_of_options = False
    arg_index = 0
    used_keys: set[str] = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not end_of_options and token == "--":
            slots.append(_literal_slot([token]))
            end_of_options = True
            index += 1
            continue
        if not end_of_options and token.startswith("-") and token != "-":
            if help_options is None:
                slots.append(_literal_slot([token]))
                index += 1
                continue
            if token.startswith("--") and "=" in token:
                option, value = token.split("=", 1)
                spec = help_options.get(option)
                if spec is not None and spec.takes_value:
                    key = _option_key(option)
                    if key in used_keys:
                        slots.append(_literal_slot([token]))
                        warnings.append(f"选项 {option} 重复出现，后续值保持固定")
                    else:
                        param, param_warnings = _option_param(spec, option, value, key)
                        used_keys.add(key)
                        warnings.extend(param_warnings)
                        slots.append(_option_value_param_slot(option, value, param))
                    index += 1
                    continue
                if spec is not None and not spec.takes_value:
                    warnings.append(f"选项 {option} 是开关，不接受值；按固定值处理")
                slots.append(_literal_slot([token]))
                index += 1
                continue
            spec = help_options.get(token)
            if spec is None:
                slots.append(_literal_slot([token]))
                warnings.append(f"未在 --help 中找到选项 {token}，按固定值处理")
                index += 1
                continue
            if not spec.takes_value:
                slots.append(_literal_slot([token]))
                index += 1
                continue
            if index + 1 >= len(tokens):
                slots.append(_literal_slot([token]))
                warnings.append(f"选项 {token} 缺少值，按固定值处理")
                index += 1
                continue
            next_token = tokens[index + 1]
            if (
                next_token.startswith("-")
                and next_token != "-"
                and not _looks_like_negative_number(next_token)
            ):
                slots.append(_literal_slot([token]))
                warnings.append(f"选项 {token} 缺少值，按固定值处理")
                index += 1
                continue
            key = _option_key(token)
            if key in used_keys:
                slots.append(_literal_slot([token, next_token]))
                warnings.append(f"选项 {token} 重复出现，后续值保持固定")
                index += 2
                continue
            param, param_warnings = _option_param(spec, token, next_token, key)
            used_keys.add(key)
            warnings.extend(param_warnings)
            slots.append(_option_value_param_slot(token, next_token, param))
            index += 2
            continue
        arg_index, key = _next_arg_key(arg_index, used_keys)
        used_keys.add(key)
        param_type = "path" if _looks_path(token) else "text"
        slots.append(
            _positional_slot(
                [token],
                key=key,
                label=f"参数 {arg_index}",
                param_type=param_type,
                multiple=False,
                path_kind="any",
                must_exist=False,
                require_parent=False,
                description="脚本参数",
            )
        )
        index += 1
    return slots, warnings


def _parse_interpreter(
    tokens: list[str],
    cwd: Path,
    help_options: Mapping[str, HelpOption] | None = None,
) -> InterpreterMatch | None:
    """Recognize ``python script.py ...`` / ``bash script.sh ...``.

    The program (script path, ``-m`` module) is fixed.  Script arguments keep
    the generic option/positional behaviour unless ``help_options`` is given;
    then options present in the command are named from ``--help`` metadata.
    Inline ``-c`` code falls back to the generic recipe so the code remains
    editable.
    """
    executable = tokens[0]
    kind = _interpreter_kind(executable)
    if kind is None:
        return None
    slots: list[dict[str, Any]] = []
    warnings: list[str] = []
    i = 1
    script_found = False
    program_is_module = False
    script_token: str | None = None
    rest: list[str] = []
    while i < len(tokens):
        token = tokens[i]
        if token == "--":
            slots.append(_literal_slot([token]))
            i += 1
            if i < len(tokens):
                script_token = tokens[i]
                slots.append(_literal_slot([script_token]))
                rest = tokens[i + 1 :]
                script_found = True
            break
        if not token.startswith("-") or token == "-":
            script_token = token
            slots.append(_literal_slot([token]))
            rest = tokens[i + 1 :]
            script_found = True
            break
        if kind == "python":
            if token == "-c":
                return None
            if token == "-m":
                if i + 1 >= len(tokens):
                    return None
                script_token = tokens[i + 1]
                slots.append(_literal_slot(["-m", script_token]))
                rest = tokens[i + 2 :]
                script_found = True
                program_is_module = True
                break
            if token in {"-W", "-X"}:
                if i + 1 >= len(tokens):
                    return None
                slots.append(_literal_slot([token, tokens[i + 1]]))
                i += 2
                continue
            slots.append(_literal_slot([token]))
            i += 1
            continue
        if kind == "shell":
            if token == "-c":
                return None
            if token == "-o":
                if i + 1 >= len(tokens):
                    return None
                slots.append(_literal_slot([token, tokens[i + 1]]))
                i += 2
                continue
            slots.append(_literal_slot([token]))
            i += 1
            continue
        if kind == "node":
            if token in {"-e", "--eval", "-p", "--print"}:
                return None
            if token in {"-r", "--require"}:
                if i + 1 >= len(tokens):
                    return None
                slots.append(_literal_slot([token, tokens[i + 1]]))
                i += 2
                continue
            slots.append(_literal_slot([token]))
            i += 1
            continue
    if not script_found:
        return None
    if not program_is_module and script_token and not script_token.startswith("-"):
        path = Path(os.path.expanduser(script_token))
        if not path.is_absolute():
            path = cwd / path
        if not path.exists():
            warnings.append(f"未找到脚本文件 {script_token!r}（按工作目录 {cwd} 解析）")
    arg_slots, arg_warnings = _script_arg_slots(rest, help_options)
    slots.extend(arg_slots)
    warnings.extend(arg_warnings)
    return InterpreterMatch(
        slots=slots,
        warnings=warnings,
        recipe=kind,
        script_token=script_token,
        program_is_module=program_is_module,
    )


def _parse_uv_run(
    tokens: list[str],
    cwd: Path,
    help_options: Mapping[str, HelpOption] | None = None,
) -> InterpreterMatch | None:
    """Recognize ``uv run ... <interpreter> <script>``.

    The whole prefix from ``run`` through the interpreter stays literal, so
    ``uv`` options do not need their own arity table.  A candidate is rejected
    when its parsed script token is itself an interpreter; that skips option
    values such as ``--python python3.13``.
    """
    if len(tokens) < 2 or Path(tokens[0]).name != "uv" or tokens[1] != "run":
        return None
    for index in range(2, len(tokens)):
        if _interpreter_kind(tokens[index]) is None:
            continue
        match = _parse_interpreter(tokens[index:], cwd, help_options)
        if match is None:
            continue
        if (
            not match.program_is_module
            and match.script_token
            and _interpreter_kind(match.script_token) is not None
        ):
            continue
        prefix = _literal_slot(tokens[1 : index + 1])
        warnings = list(match.warnings)
        if any(token in {"--directory", "--project"} for token in tokens[2:index]):
            warnings.append("uv run 的 --directory/--project 可能改变脚本相对路径，请确认工作目录")
        return InterpreterMatch(
            slots=[prefix, *match.slots],
            warnings=warnings,
            recipe=match.recipe,
            script_token=match.script_token,
            program_is_module=match.program_is_module,
        )
    return None


def _slots_to_template(
    slots: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    template: list[dict[str, Any]] = []
    params: list[dict[str, Any]] = []
    seen_params: set[str] = set()
    for slot in slots:
        kind = str(slot["kind"])
        role = str(slot.get("role", "fixed"))
        tokens = [str(item) for item in slot.get("tokens", [])]
        if kind == "literal_group":
            template.extend({"kind": "literal", "value": token} for token in tokens)
            continue
        if kind == "flag":
            if role == "param":
                param = slot.get("suggested")
                if not isinstance(param, dict):
                    raise DefinitionError("开关参数缺少定义")
                template.append({"kind": "flag", "value": tokens[0], "param_id": str(param["id"])})
                if str(param["id"]) not in seen_params:
                    params.append(param)
                    seen_params.add(str(param["id"]))
            else:
                template.append({"kind": "literal", "value": tokens[0]})
            continue
        if kind == "option_value":
            option = str(slot.get("option") or tokens[0])
            value = str(slot.get("value") or tokens[1])
            template.append({"kind": "literal", "value": option})
            if role == "param":
                param = slot.get("suggested")
                if not isinstance(param, dict):
                    raise DefinitionError("选项值参数缺少定义")
                template.append({"kind": "param", "param_id": str(param["id"])})
                if str(param["id"]) not in seen_params:
                    params.append(param)
                    seen_params.add(str(param["id"]))
            else:
                template.append({"kind": "literal", "value": value})
            continue
        if kind == "positional":
            if role == "param":
                param = slot.get("suggested")
                if not isinstance(param, dict):
                    raise DefinitionError("位置参数缺少定义")
                template.append({"kind": "param", "param_id": str(param["id"])})
                if str(param["id"]) not in seen_params:
                    params.append(param)
                    seen_params.add(str(param["id"]))
            else:
                template.extend({"kind": "literal", "value": token} for token in tokens)
            continue
        raise DefinitionError(f"未知槽位类型: {kind}")
    return template, params


def parse_command(
    command: str,
    cwd: Path,
    *,
    help_options: Mapping[str, HelpOption] | None = None,
) -> dict[str, Any]:
    """Parse a single command into slots, template and suggested params."""
    original_command = command.strip()
    notes: list[str] = []
    working_command = original_command
    suggested_cwd: str | None = None
    effective_cwd = cwd
    if re.match(r"^\s*cd(?:\s|$)", original_command):
        cd_path, working_command, suggested_cwd = _split_cd_prefix(original_command, cwd)
        effective_cwd = cd_path
        notes.append(f"已从 cd 前缀提取工作目录: {suggested_cwd}")
    _check_shell_safety(working_command)
    try:
        tokens = shlex.split(working_command, posix=True)
    except ValueError as exc:
        raise ParseError(f"无法解析命令: {exc}") from exc
    if not tokens:
        raise ParseError("请输入命令")
    if ENV_ASSIGNMENT_RE.match(tokens[0]):
        raise ParseError("v0.1.1 不支持 KEY=VALUE 形式的环境变量，请去掉前缀")
    executable = tokens[0]
    resolved = _resolve_executable(executable, effective_cwd)
    warnings: list[str] = []
    if resolved is None:
        warnings.append(f"未找到可执行文件 {executable!r}，保存后运行会失败（spawn_error）")
    basename = Path(executable).name
    interpreted: InterpreterMatch | None = None
    if basename == "rsync":
        slots, recipe_warnings, recipe = _parse_rsync(tokens, effective_cwd)
    elif basename == "uv" and len(tokens) > 1 and tokens[1] == "run":
        interpreted = _parse_uv_run(tokens, effective_cwd, help_options)
        if interpreted is not None:
            slots = interpreted.slots
            recipe_warnings = interpreted.warnings
            recipe = interpreted.recipe
            notes.append("已识别 uv run 启动器")
        else:
            slots, recipe_warnings, recipe = _parse_generic(tokens, effective_cwd)
            recipe_warnings.append("uv run 后未识别到解释器脚本，按通用模式处理")
    else:
        interpreted = _parse_interpreter(tokens, effective_cwd, help_options)
        if interpreted is not None:
            slots = interpreted.slots
            recipe_warnings = interpreted.warnings
            recipe = interpreted.recipe
        else:
            slots, recipe_warnings, recipe = _parse_generic(tokens, effective_cwd)
    warnings.extend(recipe_warnings)
    script: str | None = None
    script_path: str | None = None
    if interpreted is not None and not interpreted.program_is_module:
        script = interpreted.script_token
        if script:
            path = Path(os.path.expanduser(script))
            if not path.is_absolute():
                path = effective_cwd / path
            try:
                script_path = str(path.resolve())
            except OSError:
                script_path = str(path)
    template, params = _slots_to_template(slots)
    dangerous = dangerous_warnings(executable, template)
    return {
        "ok": True,
        "command": working_command,
        "original_command": original_command,
        "executable": executable,
        "resolved_path": resolved,
        "found": resolved is not None,
        "recipe": recipe,
        "warnings": warnings,
        "notes": notes,
        "suggested_cwd": suggested_cwd,
        "dangerous": dangerous,
        "slots": slots,
        "argv_template": template,
        "params": params,
        "script": script,
        "script_path": script_path,
        "source_command": original_command,
    }


def dangerous_warnings(executable: str, template: list[dict[str, Any]]) -> list[str]:
    basename = Path(executable).name
    warnings: list[str] = []
    if basename in DANGEROUS_EXECUTABLES:
        warnings.append(f"命令 {basename} 可能修改或删除文件，请确认参数")
    literal_values = {
        str(item.get("value", "")) for item in template if item.get("kind") == "literal"
    }
    for token in sorted(DANGEROUS_TOKENS & literal_values):
        warnings.append(f"命令包含危险选项 {token}")
    return warnings


def _validate_default(param: dict[str, Any]) -> None:
    default = param.get("default")
    multiple = bool(param.get("multiple", False))
    if default is None:
        return
    values = default if multiple else [default]
    if not isinstance(values, list):
        raise DefinitionError(f"参数 {param.get('key')} 的默认值必须是数组")
    for value in values:
        _validate_scalar(param, value, check_path=False, cwd=Path.cwd(), roots=())


def _validate_scalar(
    param: dict[str, Any],
    value: Any,
    *,
    check_path: bool,
    cwd: Path,
    roots: tuple[Path, ...],
) -> Any:
    param_type = str(param.get("type"))
    key = str(param.get("key", "?"))
    if param_type == "text":
        if not isinstance(value, str):
            raise DefinitionError(f"参数 {key} 必须是字符串")
        return value
    if param_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DefinitionError(f"参数 {key} 必须是数字")
        return value
    if param_type == "boolean":
        if not isinstance(value, bool):
            raise DefinitionError(f"参数 {key} 必须是布尔值")
        return value
    if param_type == "select":
        choices = param.get("choices")
        if not isinstance(choices, list) or not choices:
            raise DefinitionError(f"参数 {key} 缺少 choices")
        if not isinstance(value, str) or value not in choices:
            raise DefinitionError(f"参数 {key} 的值不在候选中")
        return value
    if param_type == "path":
        if not isinstance(value, str) or not value:
            raise DefinitionError(f"参数 {key} 必须是非空路径")
        if value.startswith("-"):
            raise DefinitionError(f"参数 {key} 不能以 - 开头，请写成 ./{value}")
        if not check_path:
            return value
        resolved = resolve_path(value, cwd)
        target = Path(resolved.rstrip(os.sep) or os.sep)
        real_target = target.resolve(strict=False)
        if roots and not any(_is_relative_to(real_target, root.resolve()) for root in roots):
            raise DefinitionError(f"参数 {key} 不在允许的根目录内: {resolved}")
        kind = str(param.get("path_kind", "any"))
        must_exist = bool(param.get("must_exist", True))
        require_parent = bool(param.get("require_parent", False))
        if must_exist:
            if not real_target.exists():
                raise DefinitionError(f"参数 {key} 路径不存在: {resolved}")
            if kind == "file" and not real_target.is_file():
                raise DefinitionError(f"参数 {key} 必须是文件: {resolved}")
            if kind == "directory" and not real_target.is_dir():
                raise DefinitionError(f"参数 {key} 必须是目录: {resolved}")
        elif require_parent:
            parent = real_target.parent
            if not parent.is_dir():
                raise DefinitionError(f"参数 {key} 的父目录不存在: {parent}")
        return resolved
    raise DefinitionError(f"参数 {key} 类型无效: {param_type}")


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_path(value: str, cwd: Path) -> str:
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        expanded = os.path.join(str(cwd), expanded)
    trailing = expanded.endswith(os.sep)
    resolved = os.path.abspath(expanded)
    if trailing and not resolved.endswith(os.sep):
        resolved += os.sep
    return resolved


def validate_definition(
    *,
    executable: str,
    argv_template: list[dict[str, Any]],
    params: list[dict[str, Any]],
    cwd: str,
    timeout_seconds: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not executable.strip():
        raise DefinitionError("可执行文件不能为空")
    if "\x00" in executable:
        raise DefinitionError("可执行文件包含非法字符")
    if not isinstance(argv_template, list) or not argv_template:
        raise DefinitionError("命令模板不能为空")
    if not isinstance(params, list):
        raise DefinitionError("参数定义必须是数组")
    if timeout_seconds < 0:
        raise DefinitionError("超时时间不能为负数")
    cwd_path = Path(cwd).expanduser()
    if not cwd_path.is_absolute():
        raise DefinitionError("工作目录必须是绝对路径")
    if not cwd_path.is_dir():
        raise DefinitionError(f"工作目录不存在: {cwd_path}")

    normalized_params: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    keys: set[str] = set()
    for raw in params:
        if not isinstance(raw, dict):
            raise DefinitionError("参数定义必须是对象")
        param = dict(raw)
        param_id = str(param.get("id", ""))
        key = str(param.get("key", ""))
        label = str(param.get("label", ""))
        param_type = str(param.get("type", ""))
        if not param_id or param_id in by_id:
            raise DefinitionError(f"参数 id 缺失或重复: {param_id!r}")
        if not PARAM_KEY_RE.match(key):
            raise DefinitionError(f"参数 key 非法: {key!r}")
        if key in keys:
            raise DefinitionError(f"参数 key 重复: {key}")
        if not label or len(label) > 50:
            raise DefinitionError(f"参数 {key} 的显示名长度必须为 1-50")
        if param_type not in PARAM_TYPES:
            raise DefinitionError(f"参数 {key} 类型非法: {param_type}")
        multiple = bool(param.get("multiple", False))
        if param_type == "boolean" and multiple:
            raise DefinitionError(f"布尔参数 {key} 不能是多值")
        path_kind = str(param.get("path_kind", "any"))
        if param_type == "path" and path_kind not in PATH_KINDS:
            raise DefinitionError(f"参数 {key} 的路径类型非法")
        required = bool(param.get("required", False))
        choices = param.get("choices")
        if param_type == "select":
            if not isinstance(choices, list) or not choices:
                raise DefinitionError(f"参数 {key} 缺少 choices")
        elif choices is not None:
            raise DefinitionError(f"参数 {key} 不是 select，不能设置 choices")
        param["id"] = param_id
        param["key"] = key
        param["label"] = label
        param["type"] = param_type
        param["required"] = required
        param["multiple"] = multiple
        param["path_kind"] = path_kind
        param["must_exist"] = bool(param.get("must_exist", True))
        param["require_parent"] = bool(param.get("require_parent", False))
        param.setdefault("description", "")
        param.setdefault("placeholder", "")
        _validate_default(param)
        normalized_params.append(param)
        by_id[param_id] = param
        keys.add(key)

    referenced: set[str] = set()
    for item in argv_template:
        if not isinstance(item, dict):
            raise DefinitionError("模板片段必须是对象")
        kind = str(item.get("kind", ""))
        if kind == "literal":
            value = item.get("value")
            if not isinstance(value, str) or not value:
                raise DefinitionError("literal 片段必须是非空字符串")
            if "\x00" in value:
                raise DefinitionError("literal 片段包含非法字符")
        elif kind == "param":
            param_id = str(item.get("param_id", ""))
            if param_id not in by_id:
                raise DefinitionError(f"模板引用了不存在的参数: {param_id}")
            if by_id[param_id]["type"] == "boolean":
                raise DefinitionError("布尔参数必须使用 flag 片段")
            referenced.add(param_id)
        elif kind == "flag":
            param_id = str(item.get("param_id", ""))
            value = item.get("value")
            if param_id not in by_id:
                raise DefinitionError(f"flag 引用了不存在的参数: {param_id}")
            if by_id[param_id]["type"] != "boolean":
                raise DefinitionError("flag 片段只能引用布尔参数")
            if not isinstance(value, str) or not value:
                raise DefinitionError("flag 片段缺少选项值")
            referenced.add(param_id)
        else:
            raise DefinitionError(f"未知模板片段类型: {kind}")
    unused = [param["key"] for param in normalized_params if param["id"] not in referenced]
    if unused:
        raise DefinitionError(f"以下参数未在模板中使用: {', '.join(unused)}")
    return argv_template, normalized_params


def validate_param_values(
    params: list[dict[str, Any]],
    values: dict[str, Any],
    *,
    cwd: str,
    allowed_roots: tuple[Path, ...],
    check_paths: bool = True,
) -> dict[str, Any]:
    by_id = {str(param["id"]): param for param in params}
    unknown = [key for key in values if key not in by_id]
    if unknown:
        raise DefinitionError(f"未知参数: {', '.join(unknown)}")
    result: dict[str, Any] = {}
    for param in params:
        param_id = str(param["id"])
        key = str(param["key"])
        raw = values.get(param_id, param.get("default"))
        multiple = bool(param.get("multiple", False))
        if raw is None or raw == "" or raw == []:
            if param.get("required"):
                raise DefinitionError(f"参数 {key} 是必填项")
            result[param_id] = [] if multiple else None
            continue
        if multiple:
            if not isinstance(raw, list):
                raw = [raw]
            result[param_id] = [
                _validate_scalar(
                    param,
                    item,
                    check_path=check_paths,
                    cwd=Path(cwd),
                    roots=allowed_roots,
                )
                for item in raw
            ]
        else:
            result[param_id] = _validate_scalar(
                param,
                raw,
                check_path=check_paths,
                cwd=Path(cwd),
                roots=allowed_roots,
            )
    return result


def render_argv(
    executable: str, argv_template: list[dict[str, Any]], values: dict[str, Any]
) -> list[str]:
    argv = [executable]
    for item in argv_template:
        kind = str(item["kind"])
        if kind == "literal":
            argv.append(str(item["value"]))
        elif kind == "param":
            value = values.get(str(item["param_id"]))
            if isinstance(value, list):
                argv.extend(str(entry) for entry in value)
            elif value is not None and value != "":
                argv.append(str(value))
        elif kind == "flag" and bool(values.get(str(item["param_id"]), False)):
            argv.append(str(item["value"]))
    return argv


def content_hash(
    executable: str,
    argv_template: list[dict[str, Any]],
    params: list[dict[str, Any]],
    cwd: str,
    timeout_seconds: int,
) -> str:
    import hashlib

    payload = json.dumps(
        {
            "executable": executable,
            "argv_template": argv_template,
            "params": params,
            "cwd": cwd,
            "timeout_seconds": timeout_seconds,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonical_params(values: dict[str, Any]) -> str:
    return json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
