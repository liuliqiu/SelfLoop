"""CLI entry point for report_weekly.py."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from .cli import (
    _message,
    add_common_arguments,
    add_report_arguments,
    configure_logging,
    execute_report,
)
from .config import ConfigError
from .dotenv import load_dotenv
from .link_proxy import LinkProxyError
from .report_input import ReportInputError
from .storage import StorageError
from .taxonomy import TaxonomyError
from .timeutil import WeekError


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    common = argparse.ArgumentParser(add_help=False)
    add_common_arguments(common)
    parser = argparse.ArgumentParser(
        prog="report_weekly",
        parents=[common],
        description="生成技术雷达周报与过程文档",
    )
    add_report_arguments(parser)
    args = parser.parse_args(argv)
    configure_logging(bool(args.verbose))
    try:
        return execute_report(
            week_value=args.week,
            config_path=args.config,
            home=args.home,
            taxonomy_path=args.taxonomy,
            output_format=args.format,
            write=args.write,
            per_category=args.per_category,
            per_source=args.per_source,
            explain=args.explain,
            stdout=args.stdout,
            link_proxy=args.link_proxy,
            input_dir=args.input_dir,
            input_mode=args.input_mode,
            output_dir=args.output_dir,
            history_dir=args.history_dir,
            history_weeks=args.history_weeks,
            max_section_items=args.max_section_items,
            keep_repeats=args.keep_repeats,
            feedback=args.feedback,
        )
    except (
        ConfigError,
        LinkProxyError,
        TaxonomyError,
        StorageError,
        WeekError,
        KeyError,
        ReportInputError,
    ) as exc:
        print(f"error: {_message(exc)}", file=sys.stderr)
        return 2
