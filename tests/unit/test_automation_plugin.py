"""Regression tests for the bundled automation plugin contract."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from plugin_helpers import copy_bundled_plugin
from task_center import jobs
from task_center.config import init_project, load_config
from task_center.plugin_runtime import PluginRuntime
from task_center.plugins import STATUS_DISABLED


def _automation_project(tmp_path: Path):
    copy_bundled_plugin(tmp_path, "automation")
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    config = replace(config, project_root=tmp_path)
    return replace(config, plugins=replace(config.plugins, enabled=("automation",)))


def test_automation_plugin_registers_and_unloads_default_handler(tmp_path: Path) -> None:
    config = _automation_project(tmp_path)
    jobs.reset_job_handlers()
    assert jobs.get_job_handler("automation.argv") is not None

    runtime = PluginRuntime(config)
    runtime.load_all()
    assert runtime.is_loaded("automation")
    assert runtime.job_handlers()["automation.argv"] == "automation"
    assert jobs.get_job_handler("automation.argv") is not None

    runtime.unload_plugin("automation")
    assert jobs.get_job_handler("automation.argv") is None


def test_disabled_automation_plugin_removes_default_handler(tmp_path: Path) -> None:
    config = _automation_project(tmp_path)
    disabled = replace(config, plugins=replace(config.plugins, disabled=("automation",)))
    jobs.reset_job_handlers()

    runtime = PluginRuntime(disabled)
    runtime.load_all()
    record = runtime.get("automation")
    assert record is not None
    assert record.status == STATUS_DISABLED
    assert runtime.is_loaded("automation") is False
    assert jobs.get_job_handler("automation.argv") is None
