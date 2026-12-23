"""Radar CLI contribution (``task-center radar ...`` / ``task-center tech-radar ...``)."""

from __future__ import annotations

from typing import Annotated, Any

import typer


def _load_config() -> Any:
    # Resolve through the CLI module so tests can monkeypatch
    # ``task_center.cli.main.load_config`` for plugin-provided commands too.
    from task_center.cli import main as cli_main

    return cli_main.load_config()


def build_radar_app() -> typer.Typer:
    """Build the ``radar`` Typer group (also exposed as ``tech-radar`` alias)."""
    radar_app = typer.Typer(help="雷达结果与链接。", no_args_is_help=True)

    @radar_app.command("results")
    def radar_results(
        json_output: Annotated[bool, typer.Option("--json", help="以 JSON 输出")] = False,
    ) -> None:
        """Show the latest radar weekly output discovered from disk."""
        import json

        from task_center.config import ConfigError
        from task_center.services import results

        try:
            config = _load_config()
        except ConfigError as exc:
            typer.echo(f"错误: {exc}", err=True)
            raise typer.Exit(2) from exc
        data = results.latest_result(config)
        if json_output:
            typer.echo(json.dumps(data, ensure_ascii=False, indent=2))
            return
        result = data.get("result")
        if not result:
            typer.echo(f"{data['current_week']}: 暂无结果")
            return
        typer.echo(f"最新结果: {result['week']}（当前周 {data['current_week']}）")
        for item in result.get("files", []):
            typer.echo(f"- {item.get('title') or item.get('name')}")

    return radar_app
