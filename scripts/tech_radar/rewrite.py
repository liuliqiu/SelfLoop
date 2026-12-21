"""Optional section rewrite extension point.

The default report renderer is deterministic. A future AI provider can implement
this protocol and be passed to ``write_reports``; returning ``None`` falls back to
the deterministic section.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from zoneinfo import ZoneInfo

from .report_types import ItemTrace, SectionTrace


class SectionRewriter(Protocol):
    def rewrite(
        self,
        section: SectionTrace,
        items: Sequence[ItemTrace],
        tz: ZoneInfo,
    ) -> str | None: ...
