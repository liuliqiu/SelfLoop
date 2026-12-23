"""Configuration loading for the tech radar tool."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .models import DAILY_SOURCE_KEYS, MONTHLY_SOURCE_KEYS, SOURCE_KEYS
from .proxy import (
    ProxyError,
    ProxySettings,
    parse_proxy_settings,
    parse_proxy_url,
)
from .timeutil import WeekError, get_zone

DEFAULT_CONFIG_NAME = "tech-radar.toml"
DEFAULT_LOCAL_CONFIG_NAME = "tech-radar.local.toml"
DEFAULT_RULES_PATH = "radar.toml"
# Legacy compatibility: old configs pointed at the taxonomy-only file.
DEFAULT_TAXONOMY_PATH = "scripts/tech_radar/taxonomy.toml"


class ConfigError(ValueError):
    """Raised when tech radar configuration cannot be loaded or validated."""


@dataclass(frozen=True, slots=True)
class AiSettings:
    """OpenAI-compatible content summary settings."""

    enabled: bool = False
    provider: str = "openai"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key_env: str = "TECH_RADAR_AI_API_KEY"
    timeout_seconds: float = 60.0
    max_input_chars: int = 24000
    max_output_tokens: int = 500
    temperature: float = 0.2
    prompt_version: str = "content-summary-v1"


@dataclass(frozen=True, slots=True)
class Settings:
    root_dir: Path
    config_path: Path | None
    home: Path
    raw_dir: Path
    markdown_dir: Path
    inputs_dir: Path
    output_dir: Path
    database_path: Path
    taxonomy_file: Path
    timezone: str
    tz: ZoneInfo
    timeout_seconds: float
    retries: int
    delay_seconds: float
    per_category: int
    per_source: int
    sources_enabled: tuple[str, ...]
    zhihu_cookie: str | None = field(default=None, repr=False)
    # Effective rules file (radar.toml by default; legacy taxonomy.toml maps to
    # the same structure).  ``taxonomy_file`` stays for compatibility.
    rules_file: Path | None = None
    product_hunt_feed: str = "https://www.producthunt.com/feed"
    proxy: ProxySettings | None = None
    max_items_per_section: int = 0
    history_weeks: int = 12
    feedback_weight: float = 0.15
    repeat_policy: str = "suppress"
    ai: AiSettings = field(default_factory=AiSettings)
    yiche_month: str = "latest"

    def ensure_dirs(self) -> None:
        for path in (
            self.home,
            self.raw_dir,
            self.markdown_dir,
            self.inputs_dir,
            self.output_dir,
            self.database_path.parent,
        ):
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ConfigError(f"无法创建目录 {path}: {exc}") from exc


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_config_data(
    config_path: str | Path | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Load and merge the base config with its ignored local overlay."""

    explicit = config_path or os.environ.get("TECH_RADAR_CONFIG")
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        if not candidate.exists():
            raise ConfigError(f"配置文件不存在: {candidate}")
        return _load_toml(candidate), candidate
    return _load_implicit_config(repo_root())


def load_settings(
    config_path: str | Path | None = None,
    *,
    home_override: str | Path | None = None,
    taxonomy_override: str | Path | None = None,
    rules_override: str | Path | None = None,
    ensure_dirs: bool = True,
) -> Settings:
    root = repo_root()
    data, candidate = load_config_data(config_path)

    base = candidate.parent if candidate is not None else root

    paths = _section(data, "paths")
    fetch = _section(data, "fetch")
    report = _section(data, "report")
    sources = _section(data, "sources")
    proxy_section = _section(data, "proxy")
    ai_section = _section(data, "ai")
    yiche_section = _section(data, "yiche")
    try:
        proxy = parse_proxy_settings(proxy_section)
    except ProxyError as exc:
        raise ConfigError(str(exc)) from exc

    home_value = os.environ.get("TECH_RADAR_HOME", paths.get("home", "var/radar"))
    if home_override is not None:
        home = _resolve_cli_path(home_override)
    else:
        home = _resolve_path(base, str(home_value))

    raw_dir = _resolve_path(home, str(paths.get("raw_dir", "raw")))
    markdown_dir = _resolve_path(home, str(paths.get("markdown_dir", "markdown")))
    inputs_dir = _resolve_path(home, str(paths.get("inputs_dir", "inputs")))
    output_dir = _resolve_path(home, str(paths.get("output_dir", "output")))
    database_path = _resolve_path(home, str(paths.get("database", "radar.db")))

    taxonomy_file = _resolve_rules_file(
        base,
        report=report,
        override=rules_override if rules_override is not None else taxonomy_override,
    )

    timezone = str(os.environ.get("TECH_RADAR_TZ", "Asia/Shanghai"))
    try:
        tz = get_zone(timezone)
    except WeekError as exc:
        raise ConfigError(str(exc)) from exc

    timeout_seconds = _float_env(
        "TECH_RADAR_TIMEOUT", fetch.get("timeout_seconds", 20.0), "fetch.timeout_seconds"
    )
    retries = _int_env("TECH_RADAR_RETRIES", fetch.get("retries", 2), "fetch.retries")
    delay_seconds = _float_env(
        "TECH_RADAR_DELAY", fetch.get("delay_seconds", 1.0), "fetch.delay_seconds"
    )
    if timeout_seconds <= 0:
        raise ConfigError("fetch.timeout_seconds 必须大于 0")
    if retries < 0:
        raise ConfigError("fetch.retries 不能小于 0")
    if delay_seconds < 0:
        raise ConfigError("fetch.delay_seconds 不能小于 0")

    per_category = _int_value(report.get("per_category", 20), "report.per_category")
    per_source = _int_value(report.get("per_source", 8), "report.per_source")
    if per_category < 0 or per_source < 0:
        raise ConfigError("report.per_category/per_source 不能小于 0")
    max_items_per_section = _int_env(
        "TECH_RADAR_MAX_SECTION_ITEMS",
        report.get("max_items_per_section", 0),
        "report.max_items_per_section",
    )
    history_weeks = _int_env(
        "TECH_RADAR_HISTORY_WEEKS",
        report.get("history_weeks", 12),
        "report.history_weeks",
    )
    if max_items_per_section < 0:
        raise ConfigError("report.max_items_per_section 不能小于 0")
    if history_weeks < 0:
        raise ConfigError("report.history_weeks 不能小于 0")
    feedback_weight = _float_env(
        "TECH_RADAR_FEEDBACK_WEIGHT",
        report.get("feedback_weight", 0.15),
        "report.feedback_weight",
    )
    if not 0.0 <= feedback_weight <= 1.0:
        raise ConfigError("report.feedback_weight 必须在 0-1 之间")
    repeat_policy = str(
        os.environ.get("TECH_RADAR_REPEAT_POLICY", report.get("repeat_policy", "suppress"))
    ).lower()
    if repeat_policy not in {"suppress", "include"}:
        raise ConfigError("report.repeat_policy 必须是 suppress 或 include")
    ai = _parse_ai_settings(ai_section)
    yiche_month = _parse_yiche_month(yiche_section)

    enabled_value = sources.get("enabled", list(DAILY_SOURCE_KEYS))
    if not isinstance(enabled_value, list) or not all(
        isinstance(item, str) for item in enabled_value
    ):
        raise ConfigError("[sources].enabled 必须是字符串数组")
    enabled = tuple(dict.fromkeys(enabled_value))
    unknown = [item for item in enabled if item not in SOURCE_KEYS]
    if unknown:
        raise ConfigError(f"未知抓取源: {', '.join(unknown)}")
    monthly = [item for item in enabled if item in MONTHLY_SOURCE_KEYS]
    if monthly:
        raise ConfigError(
            "月度源不能放入 [sources].enabled: "
            f"{', '.join(monthly)}；请使用 scripts/fetch/fetch_monthly.py"
        )

    settings = Settings(
        root_dir=root,
        config_path=candidate,
        home=home,
        raw_dir=raw_dir,
        markdown_dir=markdown_dir,
        inputs_dir=inputs_dir,
        output_dir=output_dir,
        database_path=database_path,
        taxonomy_file=taxonomy_file,
        rules_file=taxonomy_file,
        timezone=timezone,
        tz=tz,
        timeout_seconds=timeout_seconds,
        retries=retries,
        delay_seconds=delay_seconds,
        per_category=per_category,
        per_source=per_source,
        sources_enabled=enabled,
        zhihu_cookie=os.environ.get("TECH_RADAR_ZHIHU_COOKIE") or None,
        product_hunt_feed=os.environ.get(
            "TECH_RADAR_PRODUCT_HUNT_FEED", "https://www.producthunt.com/feed"
        ),
        proxy=proxy,
        max_items_per_section=max_items_per_section,
        history_weeks=history_weeks,
        feedback_weight=feedback_weight,
        repeat_policy=repeat_policy,
        ai=ai,
        yiche_month=yiche_month,
    )
    if ensure_dirs:
        settings.ensure_dirs()
    return settings


def with_fetch_overrides(
    settings: Settings,
    *,
    timeout_seconds: float | None = None,
    retries: int | None = None,
    delay_seconds: float | None = None,
) -> Settings:
    changes: dict[str, Any] = {}
    if timeout_seconds is not None:
        if timeout_seconds <= 0:
            raise ConfigError("--timeout 必须大于 0")
        changes["timeout_seconds"] = timeout_seconds
    if retries is not None:
        if retries < 0:
            raise ConfigError("--retries 不能小于 0")
        changes["retries"] = retries
    if delay_seconds is not None:
        if delay_seconds < 0:
            raise ConfigError("--delay 不能小于 0")
        changes["delay_seconds"] = delay_seconds
    return replace(settings, **changes) if changes else settings


def with_proxy_overrides(
    settings: Settings,
    *,
    proxy_url: str | None = None,
    no_proxy: bool = False,
    auto_start: bool | None = None,
) -> Settings:
    if no_proxy:
        return replace(settings, proxy=None)
    proxy = settings.proxy
    try:
        if proxy_url is not None:
            socks = parse_proxy_url(proxy_url)
            proxy = ProxySettings(socks=socks) if proxy is None else replace(proxy, socks=socks)
        if proxy is not None and auto_start is not None:
            proxy = replace(proxy, auto_start=auto_start)
    except ProxyError as exc:
        raise ConfigError(str(exc)) from exc
    return replace(settings, proxy=proxy)


def _resolve_rules_file(
    base: Path,
    *,
    report: Mapping[str, Any],
    override: str | Path | None,
) -> Path:
    """Resolve the effective rules file (radar.toml, legacy taxonomy.toml).

    Precedence: explicit override/--taxonomy > TECH_RADAR_RULES >
    TECH_RADAR_TAXONOMY > [report].rules_file > [report].taxonomy_file >
    repo radar.toml (fallback legacy scripts/tech_radar/taxonomy.toml).
    """

    env_rules = os.environ.get("TECH_RADAR_RULES") or os.environ.get("TECH_RADAR_TAXONOMY")
    if override is not None:
        value: str | Path = override
    elif env_rules is not None:
        value = env_rules
    elif "rules_file" in report:
        value = str(report["rules_file"])
    elif "taxonomy_file" in report:
        value = str(report["taxonomy_file"])
    else:
        candidate = base / DEFAULT_RULES_PATH
        root_candidate = repo_root() / DEFAULT_RULES_PATH
        if candidate.is_file() or not root_candidate.is_file():
            return candidate.resolve()
        return root_candidate.resolve()
    if isinstance(value, Path):
        return value.expanduser().resolve()
    return _resolve_path(base, str(value))


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"无法读取配置 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件必须是 TOML 表: {path}")
    return data


def _load_implicit_config(root: Path) -> tuple[dict[str, Any], Path | None]:
    cwd = Path.cwd()
    for directory in (cwd, root):
        local = directory / DEFAULT_LOCAL_CONFIG_NAME
        base = directory / DEFAULT_CONFIG_NAME
        if not local.exists() and not base.exists():
            continue
        data = _load_toml(base) if base.exists() else {}
        if local.exists():
            data = _merge_dicts(data, _load_toml(local))
            return data, local.resolve()
        return data, base.resolve()
    return {}, None


def _merge_dicts(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in overlay.items():
        current = base.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            base[key] = _merge_dicts(current, value)
        else:
            base[key] = value
    return base


def _resolve_path(base: Path, value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _resolve_cli_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] 必须是表")
    return section


def _parse_yiche_month(section: Mapping[str, Any]) -> str:
    value = str(os.environ.get("TECH_RADAR_YICHE_MONTH", section.get("month", "latest"))).strip()
    if value != "latest" and not re.fullmatch(r"\d{4}-\d{2}", value):
        raise ConfigError("yiche.month 必须是 latest 或 YYYY-MM")
    if value != "latest":
        month = int(value[5:7])
        if not 1 <= month <= 12:
            raise ConfigError("yiche.month 月份必须在 01-12")
    return value


def _parse_ai_settings(section: Mapping[str, Any]) -> AiSettings:
    enabled = _bool_env("TECH_RADAR_AI_ENABLED", section.get("enabled", False), "ai.enabled")
    provider = str(section.get("provider", "openai")).strip().lower()
    base_url = str(
        os.environ.get(
            "TECH_RADAR_AI_BASE_URL",
            section.get("base_url", "https://api.openai.com/v1"),
        )
    ).strip()
    model = str(os.environ.get("TECH_RADAR_AI_MODEL", section.get("model", ""))).strip()
    api_key_env = str(
        os.environ.get(
            "TECH_RADAR_AI_API_KEY_ENV",
            section.get("api_key_env", "TECH_RADAR_AI_API_KEY"),
        )
    ).strip()
    timeout_seconds = _float_env(
        "TECH_RADAR_AI_TIMEOUT",
        section.get("timeout_seconds", 60.0),
        "ai.timeout_seconds",
    )
    max_input_chars = _int_env(
        "TECH_RADAR_AI_MAX_INPUT_CHARS",
        section.get("max_input_chars", 24000),
        "ai.max_input_chars",
    )
    max_output_tokens = _int_env(
        "TECH_RADAR_AI_MAX_OUTPUT_TOKENS",
        section.get("max_output_tokens", 500),
        "ai.max_output_tokens",
    )
    temperature = _float_value(section.get("temperature", 0.2), "ai.temperature")
    prompt_version = str(section.get("prompt_version", "content-summary-v1")).strip()
    if timeout_seconds <= 0:
        raise ConfigError("ai.timeout_seconds 必须大于 0")
    if max_input_chars < 1000:
        raise ConfigError("ai.max_input_chars 不能小于 1000")
    if max_output_tokens <= 0:
        raise ConfigError("ai.max_output_tokens 必须大于 0")
    if not 0.0 <= temperature <= 2.0:
        raise ConfigError("ai.temperature 必须在 0-2 之间")
    if enabled:
        if provider != "openai":
            raise ConfigError("ai.provider 目前只支持 openai")
        if not model:
            raise ConfigError("启用 AI 时 ai.model 不能为空")
        if not api_key_env:
            raise ConfigError("启用 AI 时 ai.api_key_env 不能为空")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ConfigError("ai.base_url 必须是 http/https URL")
    return AiSettings(
        enabled=enabled,
        provider=provider,
        base_url=base_url.rstrip("/"),
        model=model,
        api_key_env=api_key_env,
        timeout_seconds=timeout_seconds,
        max_input_chars=max_input_chars,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        prompt_version=prompt_version,
    )


def _bool_env(name: str, value: object, field_name: str) -> bool:
    return _bool_value(os.environ.get(name, value), field_name)


def _bool_value(value: object, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{field_name} 必须是布尔值")


def _int_value(value: object, name: str) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是整数") from exc


def _int_env(name: str, value: object, field_name: str) -> int:
    return _int_value(os.environ.get(name, value), field_name)


def _float_value(value: object, name: str) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} 必须是数字") from exc


def _float_env(name: str, value: object, field_name: str) -> float:
    return _float_value(os.environ.get(name, value), field_name)
