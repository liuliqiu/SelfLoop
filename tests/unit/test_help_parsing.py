from __future__ import annotations

from task_center.parsing import parse_help_options

FETCH_HELP = """usage: fetch_all [-h] [--config CONFIG] [--home HOME] [-v]
                 [--source {github_trending,ai_index,juejin,hacker_news,product_hunt,zhihu}]
                 [--taxonomy TAXONOMY] [--timeout TIMEOUT] [--retries RETRIES]
                 [--delay DELAY]

技术雷达独立抓取脚本

options:
  -h, --help            show this help message and exit
  --config CONFIG       tech-radar.toml 路径
  --home HOME           数据根目录（覆盖配置中的 paths.home）
  -v, --verbose         输出调试日志
  --source {github_trending,ai_index,juejin,hacker_news,product_hunt,zhihu}
                        只抓取指定源，可重复；默认读取 [sources].enabled
  --taxonomy TAXONOMY   taxonomy.toml 路径
  --timeout TIMEOUT     HTTP 超时秒数
  --retries RETRIES     HTTP 重试次数
  --delay DELAY         源之间等待秒数
"""


def test_parse_argparse_options() -> None:
    options = parse_help_options(FETCH_HELP)

    assert options["--config"].takes_value is True
    assert options["--config"].metavar == "CONFIG"
    assert options["--config"].help == "tech-radar.toml 路径"
    assert options["--home"].takes_value is True
    assert options["-v"].takes_value is False
    assert options["--verbose"].takes_value is False
    assert options["-v"] is options["--verbose"]

    source = options["--source"]
    assert source.takes_value is True
    assert source.choices == (
        "github_trending",
        "ai_index",
        "juejin",
        "hacker_news",
        "product_hunt",
        "zhihu",
    )
    assert "可重复" in source.help
    assert options["--timeout"].metavar == "TIMEOUT"


def test_parse_click_style_options() -> None:
    options = parse_help_options(
        "Usage: demo [OPTIONS]\n\n"
        "Options:\n"
        "  --count INTEGER  count\n"
        "  --help           Show this message and exit.\n"
    )
    assert options["--count"].takes_value is True
    assert options["--count"].metavar == "INTEGER"
    assert options["--help"].takes_value is False


def test_optional_and_short_option_values() -> None:
    options = parse_help_options(
        """options:
  -C, --config-setting CONFIG_SETTING
  --color [auto|always|never]
  --write, --no-write   是否写入
"""
    )
    assert options["-C"].takes_value is True
    assert options["-C"] is options["--config-setting"]
    assert options["--color"].takes_value is True
    assert options["--color"].choices is None
    assert options["--write"].takes_value is False
    assert options["--no-write"].takes_value is False


def test_no_options_section_returns_empty() -> None:
    assert parse_help_options("usage: demo [-h]\n\nhello\n") == {}


def test_ansi_sequences_are_stripped() -> None:
    options = parse_help_options("options:\n  \x1b[32m--name NAME\x1b[0m   name\n")
    assert options["--name"].metavar == "NAME"


def test_options_header_without_colon() -> None:
    options = parse_help_options("Options\n  --flag  flag\n")
    assert options["--flag"].takes_value is False
