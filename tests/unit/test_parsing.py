from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from task_center.errors import HelpIntrospectionError
from task_center.parsing import (
    ParseError,
    dangerous_warnings,
    parse_command,
    parse_help_options,
    render_argv,
    validate_definition,
    validate_param_values,
)
from task_center.services import commands


def test_parse_rsync_example() -> None:
    command = (
        "rsync -rltv --progress --stats "
        '"/Users/liqiuliu/Pictures/照片导出-2026/" '
        '"/Volumes/My Passport/Pictures/照片导出2/"'
    )
    parsed = parse_command(command, Path.home())

    assert parsed["ok"] is True
    assert parsed["recipe"] == "rsync"
    assert parsed["found"] is True
    assert [slot["kind"] for slot in parsed["slots"]] == [
        "literal_group",
        "flag",
        "flag",
        "positional",
        "positional",
    ]
    params = {param["key"]: param for param in parsed["params"]}
    assert params["source"]["type"] == "path"
    assert params["source"]["multiple"] is True
    assert params["source"]["default"] == ["/Users/liqiuliu/Pictures/照片导出-2026/"]
    assert params["destination"]["path_kind"] == "directory"
    assert params["destination"]["must_exist"] is False
    assert parsed["argv_template"][-1]["kind"] == "param"

    values = {
        params["source"]["id"]: params["source"]["default"],
        params["destination"]["id"]: params["destination"]["default"],
    }
    argv = render_argv(parsed["executable"], parsed["argv_template"], values)
    assert argv[0] == "rsync"
    assert argv[-2] == "/Users/liqiuliu/Pictures/照片导出-2026/"
    assert argv[-1] == "/Volumes/My Passport/Pictures/照片导出2/"


def test_quoted_wildcard_is_allowed() -> None:
    parsed = parse_command('rsync -av --exclude "*.tmp" src/ dest/', Path.home())
    assert any(slot["tokens"] == ["--exclude", "*.tmp"] for slot in parsed["slots"])


@pytest.mark.parametrize(
    "command",
    [
        "rsync a b | tee log",
        "rsync $HOME/a b",
        "rsync *.jpg dest/",
        "FOO=bar rsync a b",
        "rsync a b\nsecond command",
        "rsync 'unclosed",
    ],
)
def test_reject_unsafe_commands(command: str) -> None:
    with pytest.raises(ParseError):
        parse_command(command, Path.home())


def test_generic_command() -> None:
    parsed = parse_command("echo --input a b", Path.home())
    assert parsed["recipe"] == "generic"
    assert [param["key"] for param in parsed["params"]] == ["arg1", "arg2"]
    assert parsed["warnings"]


def test_cd_prefix_with_and(tmp_path: Path) -> None:
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    (script_dir / "merge_photos.py").write_text("print('ok')")
    parsed = parse_command(f'cd "{script_dir}" && python3 merge_photos.py --a A --b B', Path.home())
    assert parsed["suggested_cwd"] == str(script_dir.resolve())
    assert parsed["command"].startswith("python3 merge_photos.py")
    assert parsed["recipe"] == "python"
    assert parsed["params"][0]["default"] == "A"
    assert parsed["params"][1]["default"] == "B"
    assert all("merge_photos.py" not in str(param["default"]) for param in parsed["params"])
    assert parsed["notes"]


def test_cd_prefix_with_semicolon(tmp_path: Path) -> None:
    parsed = parse_command(f"cd {tmp_path} ; echo hi", Path.home())
    assert parsed["suggested_cwd"] == str(tmp_path.resolve())
    assert parsed["command"] == "echo hi"


def test_cd_ampersand_has_helpful_error(tmp_path: Path) -> None:
    with pytest.raises(ParseError, match="&"):
        parse_command(f"cd {tmp_path} & echo hi", Path.home())


def test_cd_missing_directory() -> None:
    with pytest.raises(ParseError, match="不存在"):
        parse_command("cd /definitely/not/a/real/dir && echo hi", Path.home())


def test_python_script_is_fixed(tmp_path: Path) -> None:
    script = tmp_path / "merge_photos.py"
    script.write_text("print('ok')")
    parsed = parse_command(f"python3 {script} --a A --b B", Path.home())
    assert parsed["recipe"] == "python"
    assert parsed["slots"][0]["kind"] == "literal_group"
    assert parsed["slots"][0]["tokens"] == [str(script)]
    assert [param["key"] for param in parsed["params"]] == ["arg1", "arg2"]


def test_python_interpreter_options(tmp_path: Path) -> None:
    parsed = parse_command("python3 -u script.py --a A", Path.home())
    assert parsed["recipe"] == "python"
    assert parsed["slots"][0]["tokens"] == ["-u"]
    assert parsed["slots"][1]["tokens"] == ["script.py"]
    parsed_module = parse_command("python3 -m merge_photos --a A", Path.home())
    assert parsed_module["recipe"] == "python"
    assert parsed_module["params"][0]["key"] == "arg1"
    assert parsed_module["warnings"] == []


def test_python_inline_code_falls_back() -> None:
    parsed = parse_command('python3 -c "print(1)"', Path.home())
    assert parsed["recipe"] == "generic"


def test_shell_and_node_scripts() -> None:
    assert parse_command("bash script.sh --a A", Path.home())["recipe"] == "shell"
    assert parse_command("node app.js --a A", Path.home())["recipe"] == "node"


def test_definition_rejects_missing_param_reference() -> None:
    with pytest.raises(ValueError):
        validate_definition(
            executable="echo",
            argv_template=[{"kind": "param", "param_id": "p_missing"}],
            params=[],
            cwd=str(Path.home()),
            timeout_seconds=60,
        )


def test_path_values_are_checked_against_roots(tmp_path: Path) -> None:
    param = {
        "id": "p_path",
        "key": "source",
        "label": "源",
        "type": "path",
        "required": True,
        "default": None,
        "multiple": False,
        "path_kind": "any",
        "must_exist": True,
    }
    allowed = tmp_path.resolve()
    with pytest.raises(ValueError):
        validate_param_values(
            [param],
            {"p_path": "/etc/hosts"},
            cwd=str(allowed),
            allowed_roots=(allowed,),
        )
    values = validate_param_values(
        [param],
        {"p_path": str(allowed)},
        cwd=str(allowed),
        allowed_roots=(allowed,),
    )
    assert values["p_path"] == str(allowed)


def test_dangerous_warning() -> None:
    warnings = dangerous_warnings(
        "rsync", [{"kind": "literal", "value": "--delete"}, {"kind": "literal", "value": "x"}]
    )
    assert warnings


HELP_FOR_OPTIONS = """options:
  -v, --verbose          verbose output
  --source {a,b}         source to fetch
  --timeout TIMEOUT      HTTP timeout
  --config CONFIG        config path
"""


def test_uv_run_python_script_is_fixed(tmp_path: Path) -> None:
    script = tmp_path / "fetch_all.py"
    script.write_text("print('ok')")
    parsed = parse_command(f"uv run python {script} --a A --b B", tmp_path)

    assert parsed["recipe"] == "python"
    assert parsed["executable"] == "uv"
    assert parsed["script"] == str(script)
    assert parsed["script_path"] == str(script.resolve())
    assert parsed["slots"][0]["tokens"] == ["run", "python"]
    assert parsed["slots"][1]["tokens"] == [str(script)]
    assert all(str(script) not in str(param["default"]) for param in parsed["params"])
    assert [param["key"] for param in parsed["params"]] == ["arg1", "arg2"]

    values = {param["id"]: param["default"] for param in parsed["params"]}
    argv = render_argv(parsed["executable"], parsed["argv_template"], values)
    assert argv[:4] == ["uv", "run", "python", str(script)]
    assert argv[-2:] == ["--b", "B"]


@pytest.mark.parametrize(
    "prefix",
    [
        "uv run --frozen",
        "uv run --with requests",
        "uv run --python python3.13",
    ],
)
def test_uv_run_prefixes_still_fix_script(tmp_path: Path, prefix: str) -> None:
    script = tmp_path / "script.py"
    script.write_text("print('ok')")
    parsed = parse_command(f"{prefix} python {script}", tmp_path)

    assert parsed["recipe"] == "python"
    assert parsed["slots"][0]["tokens"][0] == "run"
    assert [slot["tokens"] for slot in parsed["slots"] if slot["kind"] == "literal_group"][-1] == [
        str(script)
    ]
    assert not any("未找到脚本文件" in warning for warning in parsed["warnings"])


def test_uv_run_module_is_fixed(tmp_path: Path) -> None:
    parsed = parse_command("uv run python -m scripts.tech_radar fetch", tmp_path)
    assert parsed["recipe"] == "python"
    assert parsed["script"] is None
    assert parsed["script_path"] is None
    assert parsed["slots"][1]["tokens"] == ["-m", "scripts.tech_radar"]
    assert [param["key"] for param in parsed["params"]] == ["arg1"]


def test_uv_run_without_interpreter_falls_back(tmp_path: Path) -> None:
    parsed = parse_command("uv run pytest", tmp_path)
    assert parsed["recipe"] == "generic"
    assert any("未识别到解释器" in warning for warning in parsed["warnings"])


def test_cd_prefix_with_uv_run(tmp_path: Path) -> None:
    script = tmp_path / "script.py"
    script.write_text("print('ok')")
    parsed = parse_command(f"cd {tmp_path} && uv run python {script}", Path.home())
    assert parsed["suggested_cwd"] == str(tmp_path.resolve())
    assert parsed["recipe"] == "python"
    assert parsed["script"] == str(script)


def test_help_options_name_present_options(tmp_path: Path) -> None:
    script = tmp_path / "script.py"
    script.write_text("print('ok')")
    options = parse_help_options(HELP_FOR_OPTIONS)
    parsed = parse_command(
        f"uv run python {script} --source a --timeout 5 -v",
        tmp_path,
        help_options=options,
    )

    assert parsed["warnings"] == []
    params = {param["key"]: param for param in parsed["params"]}
    assert set(params) == {"source", "timeout"}
    assert params["source"]["type"] == "select"
    assert params["source"]["choices"] == ["a", "b"]
    assert params["source"]["default"] == "a"
    assert params["timeout"]["type"] == "number"
    assert params["timeout"]["default"] == 5
    assert params["source"]["label"] == "--source"
    assert any(item.get("value") == "-v" for item in parsed["argv_template"])

    values = {param["id"]: param["default"] for param in parsed["params"]}
    argv = render_argv(parsed["executable"], parsed["argv_template"], values)
    assert argv[-5:] == ["--source", "a", "--timeout", "5", "-v"]


def test_help_options_handle_equals_and_unknown(tmp_path: Path) -> None:
    script = tmp_path / "script.py"
    script.write_text("print('ok')")
    options = parse_help_options(HELP_FOR_OPTIONS)
    parsed = parse_command(
        f"uv run python {script} --source=a --unknown value",
        tmp_path,
        help_options=options,
    )
    params = {param["key"]: param for param in parsed["params"]}
    assert params["source"]["default"] == "a"
    assert params["arg1"]["default"] == "value"
    assert any("--unknown" in warning for warning in parsed["warnings"])


def test_help_options_duplicate_and_missing_values(tmp_path: Path) -> None:
    script = tmp_path / "script.py"
    script.write_text("print('ok')")
    options = parse_help_options(HELP_FOR_OPTIONS)
    parsed = parse_command(
        f"uv run python {script} --source a --source b --config",
        tmp_path,
        help_options=options,
    )
    assert [param["key"] for param in parsed["params"]] == ["source"]
    assert any("重复" in warning for warning in parsed["warnings"])
    assert any("缺少值" in warning for warning in parsed["warnings"])
    assert {"kind": "literal", "value": "--source"} in parsed["argv_template"]
    assert {"kind": "literal", "value": "b"} in parsed["argv_template"]


def test_parse_with_fallback_finds_project_root(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "project"
    (root / "scripts" / "fetch").mkdir(parents=True)
    script = root / "scripts" / "fetch" / "fetch_all.py"
    script.write_text("print('ok')")

    parsed = commands.parse_with_fallback(
        "uv run python scripts/fetch/fetch_all.py",
        home,
        root,
    )

    assert parsed["suggested_cwd"] == str(root.resolve())
    assert parsed["script"] == "scripts/fetch/fetch_all.py"
    assert parsed["script_path"] == str(script.resolve())
    assert any("项目根目录" in note for note in parsed["notes"])


def test_help_introspection_rejects_paths_outside_allowed_roots(tmp_path: Path, config) -> None:
    script = tmp_path / "demo.py"
    script.write_text("print('ok')\n")
    command = f"{sys.executable} {script}"
    parsed = commands.parse_with_fallback(command, tmp_path, tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    restricted = replace(config, allowed_roots=(allowed,))

    with pytest.raises(HelpIntrospectionError, match="不在允许"):
        asyncio.run(commands.introspect_help(restricted, command, parsed, tmp_path))
