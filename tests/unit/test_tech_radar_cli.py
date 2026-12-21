from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from scripts.tech_radar.cli import build_parser, execute_fetch, execute_report, execute_status
from scripts.tech_radar.models import RunSummary
from scripts.tech_radar.storage import RadarStore
from tech_radar_helpers import REPO_ROOT


def test_parser_fetch_sources() -> None:
    args = build_parser().parse_args(["fetch", "--source", "zhihu", "--delay", "0"])
    assert args.command == "fetch"
    assert args.source == ["zhihu"]
    assert args.delay == 0.0


def test_parser_require_complete() -> None:
    args = build_parser().parse_args(["fetch", "--require-complete"])
    assert args.require_complete is True


def test_status_on_empty_home(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    code = execute_status(home=tmp_path / "home")
    assert code == 0
    output = capsys.readouterr().out
    assert "暂无" in output


def test_report_no_write_on_empty_home(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    home = tmp_path / "home"
    with RadarStore(home / "radar.db"):
        pass
    code = execute_report(
        week_value="current", home=home, write=False, link_proxy=False, feedback=False
    )
    assert code == 0
    output = capsys.readouterr().out
    assert "雷达周报" in output
    assert "技术雷达周报" not in output


def test_report_auto_link_proxy_falls_back_on_api_error(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.cli as cli
    from scripts.tech_radar.link_proxy import LinkProxyError

    class FailingClient:
        def proxy_urls(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise LinkProxyError("server offline")

    monkeypatch.setattr(cli, "link_proxy_from_env", lambda enabled: FailingClient())
    home = tmp_path / "home"
    with RadarStore(home / "radar.db"):
        pass
    code = execute_report(
        week_value="current",
        home=home,
        write=False,
        feedback=False,
    )
    assert code == 0
    captured = capsys.readouterr()
    assert "链接代理不可用" in captured.err
    assert "雷达周报" in captured.out


def test_independent_source_script_help() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "fetch" / "fetch_zhihu.py"), "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "抓取" in result.stdout


def test_parser_report_v2_arguments() -> None:
    args = build_parser().parse_args(
        [
            "report",
            "--input-dir",
            "var/radar-server",
            "--input-mode",
            "files",
            "--output-dir",
            "var/radar/output",
            "--history-weeks",
            "4",
            "--max-section-items",
            "8",
            "--keep-repeats",
            "--no-feedback",
        ]
    )
    assert args.input_dir == "var/radar-server"
    assert args.input_mode == "files"
    assert args.output_dir == "var/radar/output"
    assert args.history_weeks == 4
    assert args.max_section_items == 8
    assert args.keep_repeats is True
    assert args.feedback is False


def test_parser_proxy_arguments() -> None:
    args = build_parser().parse_args(
        ["fetch", "--proxy", "socks5h://127.0.0.1:1081", "--proxy-auto-start"]
    )
    assert args.proxy == "socks5h://127.0.0.1:1081"
    assert args.no_proxy is False
    assert args.proxy_auto_start is True


def test_parser_proxy_arguments_are_mutually_exclusive() -> None:
    import pytest

    with pytest.raises(SystemExit):
        build_parser().parse_args(["fetch", "--proxy", "socks5h://127.0.0.1:1081", "--no-proxy"])


def test_execute_fetch_manages_auto_tunnel(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.cli as cli

    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[proxy]
auto_start = true
ssh_target = "omar@example.com"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    started: list[bool] = []
    closed: list[bool] = []

    class FakeTunnel:
        def __init__(self, proxy: object) -> None:
            self.proxy = proxy

        def start(self) -> bool:
            started.append(True)
            return True

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(cli, "SshTunnel", FakeTunnel)
    monkeypatch.setattr(cli, "run_sources", lambda *args, **kwargs: [])
    code = cli.execute_fetch(
        ["github_trending"],
        config_path=config,
        home=tmp_path / "home",
        taxonomy_path=REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml",
    )
    assert code == 0
    assert started == [True]
    assert closed == [True]


def test_execute_fetch_warns_but_continues_when_tunnel_fails(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.cli as cli
    from scripts.tech_radar.proxy import ProxyError

    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[proxy]
auto_start = true
ssh_target = "omar@example.com"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    called: list[bool] = []

    class FakeTunnel:
        def __init__(self, proxy: object) -> None:
            self.proxy = proxy

        def start(self) -> bool:
            raise ProxyError("tunnel down")

        def close(self) -> None:
            raise AssertionError("close should not be called")

    monkeypatch.setattr(cli, "SshTunnel", FakeTunnel)
    monkeypatch.setattr(cli, "run_sources", lambda *args, **kwargs: called.append(True) or [])
    code = cli.execute_fetch(
        ["github_trending"],
        config_path=config,
        home=tmp_path / "home",
        taxonomy_path=REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml",
    )
    assert code == 0
    assert called == [True]


def test_execute_fetch_skips_tunnel_for_direct_source(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.cli as cli

    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[proxy]
auto_start = true
ssh_target = "omar@example.com"
hosts = ["github.com"]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    called: list[bool] = []

    class FakeTunnel:
        def __init__(self, proxy: object) -> None:
            raise AssertionError("tunnel should not start for direct source")

    monkeypatch.setattr(cli, "SshTunnel", FakeTunnel)
    monkeypatch.setattr(cli, "run_sources", lambda *args, **kwargs: called.append(True) or [])
    code = cli.execute_fetch(
        ["hacker_news"],
        config_path=config,
        home=tmp_path / "home",
        taxonomy_path=REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml",
    )
    assert code == 0
    assert called == [True]


def test_execute_fetch_require_complete_marks_incomplete(
    tmp_path: Path, monkeypatch, capsys
) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.cli as cli

    now = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
    summary = RunSummary(
        run_id="r_incomplete",
        source="yiche",
        status="partial",
        item_count=1,
        error="",
        raw_paths=(),
        markdown_path=None,
        started_at=now,
        finished_at=now,
        complete=False,
    )
    monkeypatch.setattr(cli, "run_sources", lambda *args, **kwargs: [summary])
    code = execute_fetch(
        ["yiche"],
        home=tmp_path / "home",
        taxonomy_path=REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml",
        require_complete=True,
    )
    assert code == 1
    assert "抓取不完整" in capsys.readouterr().err


def test_parser_report_link_proxy_flags() -> None:
    enabled = build_parser().parse_args(["report", "--link-proxy"])
    disabled = build_parser().parse_args(["report", "--no-link-proxy"])
    assert enabled.link_proxy is True
    assert disabled.link_proxy is False


def test_aggregate_script_help() -> None:
    for script, expected in (
        ("fetch_daily.py", "fetch_daily"),
        ("fetch_cls.py", "fetch_cls"),
        ("fetch_ifeng.py", "fetch_ifeng"),
        ("fetch_cih_index.py", "fetch_cih_index"),
        ("fetch_yiche.py", "fetch_yiche"),
        ("fetch_monthly.py", "fetch_monthly"),
        ("fetch_all.py", "fetch_all"),
    ):
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "fetch" / script), "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert expected in result.stdout


def test_monthly_wrapper_selects_cih(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.source_cli as source_cli

    captured: dict[str, list[str] | None] = {}

    def fake_execute(selected: list[str] | None, **kwargs: object) -> int:
        captured["selected"] = selected
        return 0

    monkeypatch.setattr(source_cli, "execute_fetch", fake_execute)
    code = source_cli.main(
        "cih_index",
        ["--home", str(tmp_path / "home"), "--no-proxy"],
        prog="fetch_monthly",
    )
    assert code == 0
    assert captured["selected"] == ["cih_index"]


def test_daily_wrapper_excludes_monthly_source() -> None:
    daily = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "fetch" / "fetch_daily.py"), "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert daily.returncode == 0
    expected_choices = (
        "github_trending",
        "ai_index",
        "cool_papers",
        "modelscope_papers",
        "huggingface_papers",
        "juejin",
        "hacker_news",
        "product_hunt",
        "zhihu",
        "wallstreetcn",
        "cls",
        "ifeng",
    )
    for choice in expected_choices:
        assert choice in daily.stdout
    assert "cih_index" not in daily.stdout
    assert "yiche" not in daily.stdout

    rejected = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "fetch" / "fetch_daily.py"),
            "--source",
            "cih_index",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 2
    assert "invalid choice" in rejected.stderr


def test_execute_report_skips_content_items_in_link_proxy(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    import scripts.tech_radar.cli as cli

    class FakeClient:
        def __init__(self) -> None:
            self.items: list[tuple[str, str]] = []

        def proxy_urls(self, items, *, source: str):  # type: ignore[no-untyped-def]
            self.items = list(items)
            return {}

    client = FakeClient()
    monkeypatch.setattr(cli, "link_proxy_from_env", lambda enabled: client)
    monkeypatch.setattr(cli, "render_summary_markdown", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        cli,
        "build_report",
        lambda *args, **kwargs: SimpleNamespace(
            selected_items=[
                SimpleNamespace(
                    fetch_type="content",
                    source_markdown_paths=["/tmp/cih.md"],
                    url="https://example.com/cih",
                    title="CIH",
                ),
                SimpleNamespace(
                    fetch_type="list",
                    source_markdown_paths=[],
                    url="https://example.com/list",
                    title="List",
                ),
                SimpleNamespace(
                    fetch_type="content",
                    source_markdown_paths=[],
                    url="https://example.com/fallback",
                    title="Fallback",
                ),
            ],
            output_dir=None,
            week="2026-W46",
        ),
    )
    code = execute_report(
        week_value="current",
        home=tmp_path / "home",
        write=False,
        link_proxy=True,
        feedback=False,
    )
    assert code == 0
    assert client.items == [
        ("https://example.com/list", "List"),
        ("https://example.com/fallback", "Fallback"),
    ]


def test_monthly_wrapper_selects_all_monthly_sources(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.source_cli as source_cli
    from scripts.tech_radar.models import MONTHLY_SOURCE_KEYS

    captured: dict[str, list[str] | None] = {}

    def fake_execute(selected: list[str] | None, **kwargs: object) -> int:
        captured["selected"] = selected
        return 0

    monkeypatch.setattr(source_cli, "execute_fetch", fake_execute)
    code = source_cli.main(
        None,
        ["--home", str(tmp_path / "home"), "--no-proxy"],
        prog="fetch_monthly",
        monthly=True,
    )
    assert code == 0
    assert captured["selected"] == list(MONTHLY_SOURCE_KEYS)


def test_daily_wrapper_without_source_uses_configured_sources(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import scripts.tech_radar.source_cli as source_cli

    captured: dict[str, list[str] | None] = {}

    def fake_execute(selected: list[str] | None, **kwargs: object) -> int:
        captured["selected"] = selected
        return 0

    monkeypatch.setattr(source_cli, "execute_fetch", fake_execute)
    code = source_cli.main(None, ["--home", str(tmp_path / "home"), "--no-proxy"])
    assert code == 0
    assert captured["selected"] is None
