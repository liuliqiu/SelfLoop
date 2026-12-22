from __future__ import annotations

from dataclasses import replace

from typer.testing import CliRunner

import task_center.cli.main as cli


def test_serve_ignores_legacy_full_flag_and_keeps_login(monkeypatch, config) -> None:
    overrides_seen: list[dict] = []

    def fake_load_config(*, overrides):
        overrides_seen.append(dict(overrides))
        return replace(config, safe_mode=False)

    monkeypatch.setattr(cli, "load_config", fake_load_config)
    monkeypatch.setattr(cli, "create_app", lambda config: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: None)
    runner = CliRunner()

    default = runner.invoke(cli.app, ["serve", "--no-open", "--port", "8876"])
    assert default.exit_code == 0, default.output
    assert "安全模式" not in default.output
    assert "需登录" in default.output
    assert "safe_mode" not in overrides_seen[0]

    full = runner.invoke(cli.app, ["serve", "--full", "--no-open", "--port", "8876"])
    assert full.exit_code == 0, full.output
    assert "已弃用" in full.output
    assert "safe_mode" not in overrides_seen[1]
