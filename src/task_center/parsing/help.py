"""Parse ``--help`` output into option metadata.

Only the options section is parsed.  The parser tolerates the common
argparse/click layout (two-space option entries, wrapped help text) and
never executes anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
OPTION_RE = re.compile(r"(?<!\S)(--?[A-Za-z0-9][\w-]*)")
OPTIONS_HEADER_RE = re.compile(r"^(options|optional arguments):?\s*$", re.IGNORECASE)
SECTION_HEADER_RE = re.compile(r"^\S.*:\s*$")


@dataclass(frozen=True, slots=True)
class HelpOption:
    """One option entry from a ``--help`` options section."""

    option_strings: tuple[str, ...]
    takes_value: bool
    metavar: str | None = None
    choices: tuple[str, ...] | None = None
    help: str = ""

    @property
    def long_option(self) -> str | None:
        for option in self.option_strings:
            if option.startswith("--"):
                return option
        return self.option_strings[0] if self.option_strings else None


def parse_help_options(text: str) -> dict[str, HelpOption]:
    """Return a map from every option spelling to its :class:`HelpOption`."""
    cleaned = ANSI_RE.sub("", text)
    lines = cleaned.splitlines()
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if line and not line[0].isspace() and OPTIONS_HEADER_RE.match(line.strip())
        ),
        None,
    )
    if start is None:
        return {}

    entries: list[tuple[str, str]] = []
    spec: str | None = None
    help_parts: list[str] = []

    def flush() -> None:
        nonlocal spec, help_parts
        if spec is not None:
            entries.append((spec, " ".join(help_parts).strip()))
        spec = None
        help_parts = []

    for raw in lines[start + 1 :]:
        stripped = raw.strip()
        if not stripped:
            flush()
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0 and SECTION_HEADER_RE.match(stripped):
            break
        if stripped.startswith("-") and indent <= 4:
            flush()
            spec_text, help_text = _split_spec_help(stripped)
            spec = spec_text
            if help_text:
                help_parts.append(help_text)
            continue
        if spec is not None:
            help_parts.append(stripped)
    flush()

    options: dict[str, HelpOption] = {}
    for spec_text, help_text in entries:
        option = _parse_spec(spec_text, help_text)
        if option is None:
            continue
        for name in option.option_strings:
            options[name] = option
    return options


def _split_spec_help(content: str) -> tuple[str, str]:
    parts = re.split(r"\s{2,}", content, maxsplit=1)
    if len(parts) == 1:
        return parts[0].strip(), ""
    return parts[0].strip(), parts[1].strip()


def _parse_spec(spec: str, help_text: str) -> HelpOption | None:
    matches = list(OPTION_RE.finditer(spec))
    if not matches:
        return None
    option_strings = tuple(dict.fromkeys(match.group(1) for match in matches))
    rest = spec[matches[-1].end() :].strip()
    takes_value = bool(rest)
    metavar: str | None = None
    choices: tuple[str, ...] | None = None
    if rest:
        value = rest.removeprefix("=").strip()
        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1].strip()
        if value.startswith("{") and value.endswith("}"):
            choices = tuple(item.strip() for item in value[1:-1].split(",") if item.strip())
            metavar = value
        else:
            metavar = value.strip("<>") or None
    return HelpOption(
        option_strings=option_strings,
        takes_value=takes_value,
        metavar=metavar,
        choices=choices or None,
        help=" ".join(help_text.split()),
    )
