"""Command-line entry points for the tech radar tool."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .config import (
    ConfigError,
    load_settings,
    with_fetch_overrides,
    with_proxy_overrides,
)
from .dotenv import load_dotenv
from .feedback import build_feedback
from .link_proxy import LinkProxyError, link_proxy_from_env
from .models import MONTHLY_SOURCE_KEYS, SOURCE_KEYS
from .pipeline import render_summary_table, run_sources
from .proxy import ProxyError, ProxySettings, SshTunnel
from .render_summary import render_summary_markdown, summary_to_dict
from .report import build_report, write_reports
from .report_history import load_history
from .report_input import ReportInputError
from .report_links import uses_content_artifact
from .sources import SOURCE_METAS, validate_source_keys
from .storage import RadarStore, StorageError
from .taxonomy import TaxonomyError, load_taxonomy
from .timeutil import WeekError, parse_week

LOGGER = logging.getLogger(__name__)


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="tech-radar.toml 路径")
    parser.add_argument("--home", help="数据根目录（覆盖配置中的 paths.home）")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")


def add_fetch_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_source: bool = True,
    source_choices: Sequence[str] | None = None,
) -> None:
    if include_source:
        parser.add_argument(
            "--source",
            action="append",
            choices=list(source_choices or SOURCE_KEYS),
            help="只抓取指定源，可重复；默认读取 [sources].enabled",
        )
    parser.add_argument(
        "--taxonomy", "--rules", dest="taxonomy", help="radar.toml / taxonomy.toml 路径"
    )
    parser.add_argument("--timeout", type=float, help="HTTP 超时秒数")
    parser.add_argument("--retries", type=int, help="HTTP 重试次数")
    parser.add_argument("--delay", type=float, help="源之间等待秒数")
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="抓取失败或数据不完整时返回非零退出码",
    )
    proxy_group = parser.add_mutually_exclusive_group()
    proxy_group.add_argument(
        "--proxy",
        metavar="URL",
        help="SOCKS5 代理，如 socks5h://127.0.0.1:1081",
    )
    proxy_group.add_argument("--no-proxy", action="store_true", help="禁用代理")
    parser.add_argument(
        "--proxy-auto-start",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="自动启动/复用 SSH SOCKS 隧道（需要 proxy.ssh_target）",
    )


def add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--week",
        default="last",
        help="current、last（默认）或 YYYY-Www",
    )
    parser.add_argument(
        "--taxonomy", "--rules", dest="taxonomy", help="radar.toml / taxonomy.toml 路径"
    )
    parser.add_argument("--format", choices=("md", "json"), default="md", help="stdout 格式")
    parser.add_argument(
        "--write",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否写入 output 目录（默认写入）",
    )
    parser.add_argument("--per-category", type=int, help="每分类展示上限，0 表示不限")
    parser.add_argument("--per-source", type=int, help="每来源展示上限，0 表示不限")
    parser.add_argument(
        "--max-section-items",
        type=int,
        help="单个分类小节最多展示条数，0 表示不拆分；默认读取配置",
    )
    parser.add_argument(
        "--input-dir",
        help="周报输入目录（读取 inputs/；默认使用配置 home）",
    )
    parser.add_argument(
        "--input-mode",
        choices=("auto", "files", "db"),
        default="auto",
        help="输入模式：auto/files/db，默认 auto",
    )
    parser.add_argument("--output-dir", help="报告输出目录；默认读取配置")
    parser.add_argument("--history-dir", help="历史周报目录；默认输入目录的 output")
    parser.add_argument("--history-weeks", type=int, help="读取前 N 周历史，默认读取配置")
    parser.add_argument(
        "--keep-repeats",
        action="store_true",
        help="保留历史重复内容并标注；默认抑制",
    )
    parser.add_argument(
        "--feedback",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="读取 Task Center 点击反馈；默认启用",
    )
    parser.add_argument("--explain", action="store_true", help="在 Markdown 中显示分类依据")
    parser.add_argument("--stdout", action="store_true", help="写入文件的同时打印 Markdown")
    parser.add_argument(
        "--link-proxy",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="强制把报告链接登记到 Task Center；失败则报告失败",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tech-radar", description="技术雷达抓取与周报")
    parser.add_argument("--version", action="version", version=f"tech-radar {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    add_common_arguments(common)
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch = subparsers.add_parser("fetch", parents=[common], help="抓取全部或指定源")
    add_fetch_arguments(fetch)

    report = subparsers.add_parser("report", parents=[common], help="生成周报与过程文档")
    add_report_arguments(report)

    subparsers.add_parser("status", parents=[common], help="查看最近抓取状态")
    subparsers.add_parser("sources", parents=[common], help="列出抓取源")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(bool(getattr(args, "verbose", False)))
    try:
        command = str(args.command)
        if command == "fetch":
            return execute_fetch(
                getattr(args, "source", None),
                config_path=getattr(args, "config", None),
                home=getattr(args, "home", None),
                taxonomy_path=getattr(args, "taxonomy", None),
                timeout=getattr(args, "timeout", None),
                retries=getattr(args, "retries", None),
                delay=getattr(args, "delay", None),
                proxy=getattr(args, "proxy", None),
                no_proxy=bool(getattr(args, "no_proxy", False)),
                proxy_auto_start=getattr(args, "proxy_auto_start", None),
                require_complete=bool(getattr(args, "require_complete", False)),
            )
        if command == "report":
            return execute_report(
                week_value=str(getattr(args, "week", "last")),
                config_path=getattr(args, "config", None),
                home=getattr(args, "home", None),
                taxonomy_path=getattr(args, "taxonomy", None),
                output_format=str(getattr(args, "format", "md")),
                write=bool(getattr(args, "write", True)),
                per_category=getattr(args, "per_category", None),
                per_source=getattr(args, "per_source", None),
                explain=bool(getattr(args, "explain", False)),
                stdout=bool(getattr(args, "stdout", False)),
                link_proxy=getattr(args, "link_proxy", None),
                input_dir=getattr(args, "input_dir", None),
                input_mode=str(getattr(args, "input_mode", "auto")),
                output_dir=getattr(args, "output_dir", None),
                history_dir=getattr(args, "history_dir", None),
                history_weeks=getattr(args, "history_weeks", None),
                max_section_items=getattr(args, "max_section_items", None),
                keep_repeats=bool(getattr(args, "keep_repeats", False)),
                feedback=getattr(args, "feedback", None),
            )
        if command == "status":
            return execute_status(
                config_path=getattr(args, "config", None),
                home=getattr(args, "home", None),
            )
        if command == "sources":
            return execute_sources()
        parser.error(f"未知命令: {command}")
    except (
        ConfigError,
        LinkProxyError,
        TaxonomyError,
        StorageError,
        WeekError,
        KeyError,
        ProxyError,
        ReportInputError,
    ) as exc:
        print(f"error: {_message(exc)}", file=sys.stderr)
        return 2
    return 0


def execute_fetch(
    source_keys: Sequence[str] | None,
    *,
    config_path: str | Path | None = None,
    home: str | Path | None = None,
    taxonomy_path: str | Path | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    delay: float | None = None,
    proxy: str | None = None,
    no_proxy: bool = False,
    proxy_auto_start: bool | None = None,
    require_complete: bool = False,
) -> int:
    settings = load_settings(
        config_path,
        home_override=home,
        taxonomy_override=taxonomy_path,
    )
    settings = with_fetch_overrides(
        settings,
        timeout_seconds=timeout,
        retries=retries,
        delay_seconds=delay,
    )
    settings = with_proxy_overrides(
        settings,
        proxy_url=proxy,
        no_proxy=no_proxy,
        auto_start=proxy_auto_start,
    )
    taxonomy = load_taxonomy(settings.taxonomy_file)
    keys = tuple(source_keys) if source_keys else settings.sources_enabled
    keys = validate_source_keys(keys)
    if not keys:
        raise ConfigError("没有启用的抓取源")
    tunnel: SshTunnel | None = None
    if (
        settings.proxy is not None
        and settings.proxy.auto_start
        and _needs_proxy(keys, settings.proxy)
    ):
        try:
            tunnel = SshTunnel(settings.proxy)
            tunnel.start()
        except ProxyError as exc:
            tunnel = None
            LOGGER.warning("SSH 代理隧道不可用: %s", exc)
            print(f"warning: SSH 代理隧道不可用: {exc}", file=sys.stderr)
    try:
        summaries = run_sources(keys, settings=settings, taxonomy=taxonomy)
    finally:
        if tunnel is not None:
            tunnel.close()
    print(render_summary_table(summaries))
    print(f"\n数据目录: {settings.home}")
    print(f"数据库:   {settings.database_path}")
    print(f"raw:      {settings.raw_dir}")
    print(f"markdown: {settings.markdown_dir}")
    print(f"inputs:   {settings.inputs_dir}")
    if settings.proxy is not None:
        hosts = ", ".join(settings.proxy.hosts) or "全部"
        print(f"代理:     {settings.proxy.safe_url}（hosts: {hosts}）")
    failed = [summary for summary in summaries if summary.status == "failed"]
    incomplete = [
        summary for summary in summaries if summary.status != "failed" and not summary.complete
    ]
    if require_complete:
        for summary in failed:
            print(
                f"error: {summary.source}: {summary.error or '抓取失败'}",
                file=sys.stderr,
            )
        for summary in incomplete:
            print(
                f"error: {summary.source}: 抓取不完整，保留下次重试",
                file=sys.stderr,
            )
    return 1 if failed or (require_complete and incomplete) else 0


def execute_report(
    *,
    week_value: str,
    config_path: str | Path | None = None,
    home: str | Path | None = None,
    taxonomy_path: str | Path | None = None,
    output_format: str = "md",
    write: bool = True,
    per_category: int | None = None,
    per_source: int | None = None,
    explain: bool = False,
    stdout: bool = False,
    link_proxy: bool | None = None,
    input_dir: str | Path | None = None,
    input_mode: str = "auto",
    output_dir: str | Path | None = None,
    history_dir: str | Path | None = None,
    history_weeks: int | None = None,
    max_section_items: int | None = None,
    keep_repeats: bool = False,
    feedback: bool | None = None,
) -> int:
    base_settings = load_settings(
        config_path,
        home_override=home,
        taxonomy_override=taxonomy_path,
    )
    if input_dir is not None:
        input_home = Path(input_dir).expanduser().resolve()
        settings = load_settings(
            config_path,
            home_override=input_home,
            taxonomy_override=taxonomy_path,
            ensure_dirs=False,
        )
    else:
        settings = base_settings

    output_path = (
        Path(output_dir).expanduser().resolve()
        if output_dir is not None
        else base_settings.output_dir
    )
    input_output_dir = settings.output_dir
    settings = replace(settings, output_dir=output_path)
    taxonomy = load_taxonomy(settings.taxonomy_file)
    now = datetime.now(UTC)
    week = parse_week(week_value, now=now, tz=settings.tz)
    history_dirs = _history_dirs(input_output_dir, output_path, history_dir)
    history_trace = load_history(
        history_dirs,
        week,
        weeks=history_weeks if history_weeks is not None else settings.history_weeks,
    )

    client = link_proxy_from_env(link_proxy)
    feedback_client = client if client is not None else link_proxy_from_env(None)
    feedback_trace = (
        build_feedback(
            feedback_client,
            history_trace,
            taxonomy,
            weeks=history_weeks if history_weeks is not None else settings.history_weeks,
            weight=settings.feedback_weight,
        )
        if feedback is not False
        else None
    )

    trace = build_report(
        settings,
        taxonomy,
        week,
        per_category=per_category,
        per_source=per_source,
        explain=explain,
        now=now,
        input_mode=input_mode,
        history=history_trace,
        feedback=feedback_trace,
        history_weeks=history_weeks,
        max_items_per_section=max_section_items,
        repeat_policy="include" if keep_repeats else None,
        history_dir=history_dirs[0] if history_dirs else None,
    )
    trace.output_dir = output_path
    link_urls = None
    if client is not None:
        linkable = [item for item in trace.selected_items if not uses_content_artifact(item)]
        try:
            link_urls = client.proxy_urls(
                [(item.url, item.title) for item in linkable],
                source=f"tech-radar/{trace.week}",
            )
        except LinkProxyError as exc:
            if link_proxy is True:
                raise
            print(
                f"warning: Task Center 链接代理不可用，报告链接保持原样: {exc}",
                file=sys.stderr,
            )
    if write:
        paths = write_reports(trace, output_dir=output_path, link_urls=link_urls)
        stream = sys.stderr if output_format == "json" else sys.stdout
        for label, path in paths.items():
            print(f"{label}: {path}", file=stream)
    if output_format == "json":
        print(json.dumps(summary_to_dict(trace, link_urls), ensure_ascii=False, indent=2))
    elif stdout or not write:
        print(render_summary_markdown(trace, link_urls))
    return 0


def _history_dirs(
    input_output_dir: Path,
    output_path: Path,
    history_dir: str | Path | None,
) -> list[Path]:
    if history_dir is not None:
        candidates = [Path(history_dir).expanduser().resolve()]
    else:
        candidates = [input_output_dir, output_path]
    result: list[Path] = []
    for path in candidates:
        if path not in result:
            result.append(path)
    return result


def execute_status(
    *,
    config_path: str | Path | None = None,
    home: str | Path | None = None,
) -> int:
    settings = load_settings(config_path, home_override=home)
    with RadarStore(settings.database_path) as store:
        counts = store.counts()
        runs = store.last_runs()
    print(f"数据目录: {settings.home}")
    print(
        f"数据库:   {settings.database_path} ({counts['items']} items, "
        f"{counts['observations']} observations, {counts['runs']} runs)"
    )
    print(f"raw:      {settings.raw_dir}")
    print(f"markdown: {settings.markdown_dir}")
    print(f"inputs:   {settings.inputs_dir}")
    print(f"output:   {settings.output_dir}")
    input_count = (
        sum(1 for _ in settings.inputs_dir.glob("*/*.json")) if settings.inputs_dir.is_dir() else 0
    )
    print(f"inputs 文件: {input_count}")
    if settings.proxy is None:
        print("代理:     未启用")
    else:
        hosts = ", ".join(settings.proxy.hosts) or "全部"
        print(
            f"代理:     {settings.proxy.safe_url}（hosts: {hosts}；"
            f"自动隧道: {'是' if settings.proxy.auto_start else '否'}）"
        )
    print("")
    print(f"{'source':<18} {'status':<9} {'items':>5}  week     started")
    for run in runs:
        started = str(run.get("started_at") or "")
        print(
            f"{run.get('source')!s:<18} {run.get('status')!s:<9} "
            f"{int(run.get('item_count') or 0):>5}  {run.get('week')!s:<8} {started}"
        )
    latest = _latest_report(settings.output_dir)
    print("")
    print(f"最新周报: {latest if latest is not None else '暂无'}")
    return 0


def execute_sources() -> int:
    for key in SOURCE_KEYS:
        meta = SOURCE_METAS[key]
        cadence = "月度" if key in MONTHLY_SOURCE_KEYS else "每日"
        print(
            f"{key:<18} {meta.label:<14} {cadence:<4} {meta.fetch_type:<7} "
            f"{meta.method:<4} {meta.url}"
        )
        if meta.notes:
            print(f"{'':<18} {meta.notes}")
    return 0


def _needs_proxy(keys: Sequence[str], proxy: ProxySettings) -> bool:
    for key in keys:
        host = urlsplit(SOURCE_METAS[key].url).hostname or ""
        if proxy.should_proxy(host):
            return True
    return False


def _latest_report(output_dir: Path) -> Path | None:
    candidates = sorted(
        (
            path
            for pattern in ("*/radar-*.md", "*/tech-radar-*.md")
            for path in output_dir.glob(pattern)
            if not path.name.endswith(".process.md")
        ),
        key=lambda path: path.stat().st_mtime,
    )
    return candidates[-1] if candidates else None


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _message(exc: BaseException) -> str:
    text = str(exc)
    if isinstance(exc, KeyError) and text.startswith("'") and text.endswith("'"):
        return text[1:-1]
    return text
