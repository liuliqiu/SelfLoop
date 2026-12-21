from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.tech_radar.source_cli import main

# Deprecated compatibility alias: use fetch_daily.py for new commands.

if __name__ == "__main__":
    raise SystemExit(main(None, prog="fetch_all"))
