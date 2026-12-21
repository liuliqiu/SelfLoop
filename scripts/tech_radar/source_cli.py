"""Shared CLI entry point for the independent fetch_*.py scripts."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from .cli import (
    _message,
    add_common_arguments,
    add_fetch_arguments,
    configure_logging,
    execute_fetch,
)
from .config import ConfigError
from .dotenv import load_dotenv
from .models import DAILY_SOURCE_KEYS, MONTHLY_SOURCE_KEYS
from .proxy import ProxyError
from .storage import StorageError
from .taxonomy import TaxonomyError
from .timeutil import WeekError


def main(
    source_key: str | None = None,
    argv: Sequence[str] | None = None,
    *,
    prog: str | None = None,
    monthly: bool = False,
) -> int:
    load_dotenv()
    common = argparse.ArgumentParser(add_help=False)
    add_common_arguments(common)
    parser = argparse.ArgumentParser(
        prog=prog or (f"fetch_{source_key}" if source_key else "fetch_daily"),
        parents=[common],
        description="技术雷达独立抓取脚本",
    )
    add_fetch_arguments(
        parser,
        include_source=source_key is None and not monthly,
        source_choices=MONTHLY_SOURCE_KEYS if monthly else DAILY_SOURCE_KEYS,
    )
    args = parser.parse_args(argv)
    configure_logging(bool(args.verbose))
    try:
        selected: list[str] | None
        if source_key is not None:
            selected = [source_key]
        elif monthly:
            selected = list(MONTHLY_SOURCE_KEYS)
        else:
            selected = list(args.source) if args.source else None
        return execute_fetch(
            selected,
            config_path=args.config,
            home=args.home,
            taxonomy_path=args.taxonomy,
            timeout=args.timeout,
            retries=args.retries,
            delay=args.delay,
            proxy=args.proxy,
            no_proxy=bool(args.no_proxy),
            proxy_auto_start=args.proxy_auto_start,
            require_complete=bool(args.require_complete),
        )
    except (ConfigError, TaxonomyError, StorageError, WeekError, KeyError, ProxyError) as exc:
        print(f"error: {_message(exc)}", file=sys.stderr)
        return 2
