from __future__ import annotations

from dataclasses import replace

from typer.testing import CliRunner

import task_center.cli.main as cli


def test_serve_safe_and_full_overrides(monkeypatch, config) -> None:
    seen: list[bool] = []

    def fake_load_config(*, overrides):
        safe_mode = bool(overrides["safe_mode"])
        seen.append(safe_mode)
        return replace(config, safe_mode=safe_mode)

    monkeypatch.setattr(cli, "load_config", fake_load_config)
    monkeypatch.setattr(cli, "create_app", lambda config: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda *args, **kwargs: None)
    runner = CliRunner()

    safe = runner.invoke(cli.app, ["serve", "--no-open", "--port", "8876"])
    assert safe.exit_code == 0, safe.output
    full = runner.invoke(cli.app, ["serve", "--full", "--no-open", "--port", "8876"])
    assert full.exit_code == 0, full.output
    assert seen == [True, False]
