"""Application configuration."""

from __future__ import annotations

import json
import os
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from task_center.services.redaction import register_config_secret_envs
from task_center.timeutil import display_tz, parse_duration


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or validated."""


ENV_PREFIX = "TASK_CENTER_"
ENV_ALIAS_PREFIX = "SELF_LOOP_"


def _env_candidates(name: str) -> tuple[str, str]:
    """Return ``(SELF_LOOP_*, TASK_CENTER_*)`` candidates for an env variable.

    Issue #8 branding: ``SELF_LOOP_*`` is preferred while ``TASK_CENTER_*``
    remains fully supported for backwards compatibility.
    """

    suffix = name
    for prefix in (ENV_PREFIX, ENV_ALIAS_PREFIX):
        if suffix.startswith(prefix):
            suffix = suffix[len(prefix) :]
            break
    return (f"{ENV_ALIAS_PREFIX}{suffix}", f"{ENV_PREFIX}{suffix}")


def get_env(name: str, default: str | None = None) -> str | None:
    """Read an env var, preferring the new ``SELF_LOOP_*`` name."""

    for candidate in _env_candidates(name):
        value = os.environ.get(candidate)
        if value is not None:
            return value
    return default


def has_env(name: str) -> bool:
    """True when either the new or legacy env var name is set."""

    return any(candidate in os.environ for candidate in _env_candidates(name))


DEFAULT_CONFIG_NAME = "self-loop.toml"
# Issue #8: ``self-loop.toml`` is the primary config filename; the legacy
# ``task-center.toml`` is still discovered (only when the new name is absent)
# and can always be passed explicitly via ``--config``.
LEGACY_CONFIG_NAMES: tuple[str, ...] = ("task-center.toml",)
CONFIG_CANDIDATE_NAMES: tuple[str, ...] = (DEFAULT_CONFIG_NAME, *LEGACY_CONFIG_NAMES)


@dataclass(frozen=True)
class AiProfileConfig:
    """One model profile (cheap/strong/classify/review) for the AI Gateway.

    Profiles inherit omitted fields from the legacy ``[ai]`` section.  No
    secret is stored here: only the name of the environment variable holding
    the API key (``api_key_env``) and an optional ``base_url_env`` override.
    """

    name: str = "default"
    provider: str = "openai"
    base_url: str = "https://api.openai.com/v1"
    base_url_env: str = ""
    model: str = ""
    api_key_env: str = "TASK_CENTER_AI_API_KEY"
    timeout_seconds: float = 60.0
    max_input_chars: int = 48000
    max_output_tokens: int = 4000
    temperature: float = 0.2
    max_retries: int = 1
    input_cost_per_1k: float = 0.00015
    output_cost_per_1k: float = 0.0006
    # Optional per-owner cumulative budget override for this profile.
    budget_usd: float | None = None

    def resolved_base_url(self) -> str:
        if self.base_url_env:
            override = os.environ.get(self.base_url_env, "").strip()
            if override:
                return override
        return self.base_url

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        value = os.environ.get(self.api_key_env, "").strip()
        return value or None

    def key_available(self) -> bool:
        if self.provider == "mock":
            return True
        return self.api_key() is not None


@dataclass(frozen=True)
class AiConfig:
    """AI Gateway configuration (D4: enabled by default, emergency switch).

    Legacy ``[ai]`` fields stay compatible; optional ``[ai.profiles.<name>]``
    tables override per-profile provider/model/timeout/pricing/budget.
    """

    enabled: bool = True
    provider: str = "openai"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key_env: str = "TASK_CENTER_AI_API_KEY"
    timeout_seconds: float = 60.0
    max_input_chars: int = 48000
    max_output_tokens: int = 4000
    temperature: float = 0.2
    prompt_version: str = "planner-parent-v1"
    default_profile: str = "default"
    profiles: dict[str, AiProfileConfig] = field(default_factory=dict)
    # Cumulative per-owner spend limit in USD (0 disables spending).
    budget_usd: float = 10.0
    rate_limit_per_minute: int = 60
    max_retries: int = 1

    def _legacy_profile(self) -> AiProfileConfig:
        return AiProfileConfig(
            name="default",
            provider=self.provider,
            base_url=self.base_url,
            model=self.model,
            api_key_env=self.api_key_env,
            timeout_seconds=self.timeout_seconds,
            max_input_chars=self.max_input_chars,
            max_output_tokens=self.max_output_tokens,
            temperature=self.temperature,
            max_retries=self.max_retries,
        )

    def resolved_profiles(self) -> dict[str, AiProfileConfig]:
        merged: dict[str, AiProfileConfig] = {"default": self._legacy_profile()}
        merged.update(self.profiles)
        return merged

    def get_profile(self, name: str | None = None) -> AiProfileConfig | None:
        profiles = self.resolved_profiles()
        return profiles.get(name or self.default_profile)

    @property
    def usable(self) -> bool:
        """True when AI is enabled and at least one profile has a model."""

        if not self.enabled:
            return False
        profiles = self.resolved_profiles()
        profile = profiles.get(self.default_profile) or profiles.get("default")
        if profile is None:
            return False
        return profile.provider == "mock" or bool(profile.model)


@dataclass(frozen=True)
class VisualsConfig:
    """Settings for the generic ``/visuals`` JSON -> image renderer.

    ``engine`` defaults to the built-in zero-dependency ``svg`` engine; the
    optional ``imagekit`` engine uses ``imagekit_path``.  ``output_dir`` stores
    cached renders and any source ``*.json`` documents under
    ``<data_dir>/visuals/``.  The page is read-only with respect to
    application data.
    """

    imagekit_path: Path = field(
        default_factory=lambda: Path("~/code/ai_image").expanduser().resolve()
    )
    output_dir: Path = field(default_factory=lambda: Path("output/visuals").resolve())
    engine: str = "svg"


@dataclass(frozen=True)
class PluginsConfig:
    """Optional ``[plugins]`` settings for the plugin skeleton.

    All fields are optional so an existing configuration without a
    ``[plugins]`` section keeps the legacy behavior.  ``[plugins.<id>]`` tables
    are stored verbatim in ``configs`` and only their optional ``enabled``
    boolean is interpreted by the kernel plugin registry.
    """

    enabled: tuple[str, ...] = ()
    disabled: tuple[str, ...] = ()
    overrides: dict[str, bool] = field(default_factory=dict)
    configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Runtime enable/disable state persisted by ``task-center plugin enable/disable``
    # in ``<data_dir>/plugins-state.json``.  Highest precedence but optional so
    # legacy configurations and direct ``PluginsConfig(...)`` construction stay
    # compatible.
    state_overrides: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True)
class HealthConfig:
    """Garmin health data directory used by planner summaries."""

    data_dir: Path = field(default_factory=lambda: Path("var/health").resolve())

    @property
    def weekly_dir(self) -> Path:
        return self.data_dir / "weekly"


@dataclass(frozen=True)
class BackupConfig:
    """Optional ``[backup]`` settings (issue #41); safe defaults keep legacy behavior."""

    dir: Path | None = None
    keep: int = 7
    include_uploads: bool = True
    include_health: bool = True

    def resolved_dir(self, data_dir: Path) -> Path:
        return self.dir if self.dir is not None else data_dir / "backups"


@dataclass(frozen=True)
class Config:
    project_root: Path
    config_path: Path | None
    data_dir: Path
    database_path: Path
    logs_dir: Path
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = True
    allowed_roots: tuple[Path, ...] = field(default_factory=tuple)
    max_parallel: int = 2
    max_queue: int = 50
    default_timeout: int = 3600
    kill_grace: float = 5.0
    shutdown_grace: float = 10.0
    max_log_bytes: int = 100 * 1024 * 1024
    # Issue #47: diagnostic redaction is on by default.  Setting this to true
    # is an explicit opt-in to raw (potentially sensitive) task logs.
    raw_logs: bool = False
    # Extra environment variable *names* whose values should be redacted in
    # diagnostic output (values themselves are never stored in config).
    known_secret_envs: tuple[str, ...] = field(default_factory=tuple)
    scheduler_enabled: bool = True
    scheduler_tick_seconds: float = 5.0
    scheduler_batch_size: int = 50
    scheduler_missed_grace_seconds: int = 60
    artifact_roots: tuple[Path, ...] = field(default_factory=tuple)
    artifact_max_bytes: int = 1024 * 1024
    artifact_upload_dir: Path | None = None
    artifact_upload_max_bytes: int = 10 * 1024 * 1024
    # Retained for config compatibility only; login + ownership replace safe mode.
    safe_mode: bool = False
    session_ttl_seconds: int = 7 * 24 * 3600
    cookie_secure: bool = False
    ai: AiConfig = field(default_factory=AiConfig)
    visuals: VisualsConfig = field(default_factory=VisualsConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)

    @property
    def db_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.database_path}"

    @property
    def backup_dir(self) -> Path:
        return self.backup.resolved_dir(self.data_dir)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.data_dir.chmod(0o700)
            self.logs_dir.chmod(0o700)
            if self.artifact_upload_dir is not None:
                self.artifact_upload_dir.mkdir(parents=True, exist_ok=True)
                self.artifact_upload_dir.chmod(0o700)
            self.visuals.output_dir.mkdir(parents=True, exist_ok=True)
            self.health.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def _resolve_path(root: Path, value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _allowed_roots(root: Path, values: list[str]) -> tuple[Path, ...]:
    roots: list[Path] = []
    for value in values:
        path = _resolve_path(root, value)
        if path.is_dir() and path not in roots:
            roots.append(path)
    if not roots:
        home = Path.home().resolve()
        roots.append(home)
    return tuple(roots)


def _toml_section(data: dict[str, Any], name: str) -> dict[str, Any]:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] 必须是表")
    return section


def _env_bool(name: str, default: bool) -> bool:
    raw = get_env(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} 必须是布尔值")


def _plugin_id_list(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{label} 必须是字符串数组")
    return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))


PLUGIN_STATE_FILENAME = "plugins-state.json"
AI_STATE_FILENAME = "ai-config.json"
ONBOARDING_STATE_FILENAME = "onboarding.json"

# Legacy plugin id aliases: ``tech-radar`` was renamed to ``radar`` (issue #11).
# Old config tables (``[plugins.tech-radar]``), ``[plugins] enabled/disabled``
# lists and ``plugins-state.json`` keys are mapped to the canonical id; when
# both keys exist the canonical ``radar`` value wins.
PLUGIN_ID_ALIASES: dict[str, str] = {"tech-radar": "radar"}


def canonical_plugin_id(plugin_id: str) -> str:
    """Map a legacy plugin id alias to its canonical id."""

    return PLUGIN_ID_ALIASES.get(plugin_id, plugin_id)


def _canonical_plugin_list(value: Any, label: str) -> tuple[str, ...]:
    raw = _plugin_id_list(value, label)
    return tuple(dict.fromkeys(canonical_plugin_id(item) for item in raw))


_AI_STATE_TOP_KEYS = (
    "enabled",
    "provider",
    "base_url",
    "model",
    "api_key_env",
    "timeout_seconds",
    "max_input_chars",
    "max_output_tokens",
    "temperature",
    "max_retries",
    "prompt_version",
    "default_profile",
    "budget_usd",
    "rate_limit_per_minute",
)
_AI_PROFILE_STATE_KEYS = (
    "provider",
    "base_url",
    "base_url_env",
    "model",
    "api_key_env",
    "timeout_seconds",
    "max_input_chars",
    "max_output_tokens",
    "temperature",
    "max_retries",
    "input_cost_per_1k",
    "output_cost_per_1k",
    "budget_usd",
)


def _sanitize_ai_state_section(section: dict[str, Any]) -> dict[str, Any]:
    """Keep only known, non-secret AI configuration fields.

    API key values are never part of the persisted state: only the name of the
    environment variable (``api_key_env``) is stored.  Unknown keys (including
    any accidental ``api_key`` submission) are dropped.
    """

    clean: dict[str, Any] = {}
    for key in _AI_STATE_TOP_KEYS:
        if key in section:
            clean[key] = section[key]
    raw_profiles = section.get("profiles")
    if isinstance(raw_profiles, dict):
        profiles: dict[str, Any] = {}
        for name, raw_profile in raw_profiles.items():
            if not isinstance(raw_profile, dict):
                continue
            profile_clean: dict[str, Any] = {}
            for key in _AI_PROFILE_STATE_KEYS:
                if key in raw_profile:
                    profile_clean[key] = raw_profile[key]
            profiles[str(name)] = profile_clean
        clean["profiles"] = profiles
    return clean


def load_ai_state_file(data_dir: Path) -> dict[str, Any] | None:
    """Read ``<data_dir>/ai-config.json`` tolerantly (missing/corrupt -> None)."""

    path = data_dir / AI_STATE_FILENAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def save_ai_state_file(data_dir: Path, section: dict[str, Any]) -> Path:
    """Atomically persist the AI settings section to ``<data_dir>/ai-config.json``."""

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    clean = _sanitize_ai_state_section(dict(section))
    path = data_dir / AI_STATE_FILENAME
    tmp = data_dir / f".{AI_STATE_FILENAME}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def _ai_profile_to_state(profile: AiProfileConfig) -> dict[str, Any]:
    return {
        "provider": profile.provider,
        "base_url": profile.base_url,
        "base_url_env": profile.base_url_env,
        "model": profile.model,
        "api_key_env": profile.api_key_env,
        "timeout_seconds": profile.timeout_seconds,
        "max_input_chars": profile.max_input_chars,
        "max_output_tokens": profile.max_output_tokens,
        "temperature": profile.temperature,
        "max_retries": profile.max_retries,
        "input_cost_per_1k": profile.input_cost_per_1k,
        "output_cost_per_1k": profile.output_cost_per_1k,
        "budget_usd": profile.budget_usd,
    }


def ai_config_to_state(ai: AiConfig) -> dict[str, Any]:
    """Serialize an :class:`AiConfig` into the ``ai-config.json`` shape.

    The ``default`` profile is represented by the legacy top-level fields, but
    it is also included in ``profiles`` (full snapshot) so that saved state is
    self-consistent and profile edits (including per-profile pricing/budget)
    round-trip cleanly.  No secret values are ever included.
    """

    profiles = {
        name: _ai_profile_to_state(profile) for name, profile in ai.resolved_profiles().items()
    }
    return {
        "enabled": ai.enabled,
        "provider": ai.provider,
        "base_url": ai.base_url,
        "model": ai.model,
        "api_key_env": ai.api_key_env,
        "timeout_seconds": ai.timeout_seconds,
        "max_input_chars": ai.max_input_chars,
        "max_output_tokens": ai.max_output_tokens,
        "temperature": ai.temperature,
        "max_retries": ai.max_retries,
        "prompt_version": ai.prompt_version,
        "default_profile": ai.default_profile,
        "budget_usd": ai.budget_usd,
        "rate_limit_per_minute": ai.rate_limit_per_minute,
        "profiles": profiles,
    }


def read_plugin_state(data_dir: Path) -> dict[str, bool]:
    """Read persisted per-plugin enable/disable state (tolerant of missing/broken)."""

    path = data_dir / PLUGIN_STATE_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("plugins", raw)
    if not isinstance(entries, dict):
        return {}
    state: dict[str, bool] = {}
    for key, value in entries.items():
        if not isinstance(key, str) or not isinstance(value, bool):
            continue
        canonical = canonical_plugin_id(key)
        if canonical != key and canonical in entries and isinstance(entries[canonical], bool):
            # Canonical key present: it wins over the legacy alias.
            continue
        state[canonical] = value
    return state


def onboarding_done(data_dir: Path) -> bool:
    """True when the admin skipped/completed the first-run onboarding."""

    path = Path(data_dir) / ONBOARDING_STATE_FILENAME
    if not path.is_file():
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(raw, dict) and raw.get("done") is True)


def mark_onboarding_done(data_dir: Path) -> Path:
    """Persist the onboarding skipped/completed marker (separate from plugin state)."""

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / ONBOARDING_STATE_FILENAME
    tmp = data_dir / f".{ONBOARDING_STATE_FILENAME}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps({"done": True}, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def read_plugin_configs(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Read persisted per-plugin configs from ``<data_dir>/plugins-state.json``.

    Tolerant of missing/broken files and of the legacy ``{"plugins": ...}``
    shape (which has no ``configs`` key).
    """

    path = data_dir / PLUGIN_STATE_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries = raw.get("configs", {})
    if not isinstance(entries, dict):
        return {}
    configs: dict[str, dict[str, Any]] = {}
    for plugin_id, values in entries.items():
        if not isinstance(plugin_id, str) or not isinstance(values, dict):
            continue
        canonical = canonical_plugin_id(plugin_id)
        if canonical != plugin_id and canonical in entries and isinstance(entries[canonical], dict):
            configs[canonical] = {**values, **entries[canonical]}
            continue
        configs[canonical] = dict(values)
    return configs


def read_nav_preferences(data_dir: Path) -> dict[str, list[str]]:
    """Read sidebar navigation preferences from ``<data_dir>/plugins-state.json``.

    Returns ``{"hidden": [...], "order": [...]}`` with href keys.  Missing,
    corrupt or legacy files (without a ``nav`` key) yield empty lists, which
    means "show everything in the default order".
    """

    hidden: list[str] = []
    order: list[str] = []
    path = Path(data_dir) / PLUGIN_STATE_FILENAME
    if not path.is_file():
        return {"hidden": hidden, "order": order}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"hidden": hidden, "order": order}
    if not isinstance(raw, dict):
        return {"hidden": hidden, "order": order}
    nav = raw.get("nav")
    if not isinstance(nav, dict):
        return {"hidden": hidden, "order": order}
    for key, target in (("hidden", hidden), ("order", order)):
        values = nav.get(key)
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, str) and item and item not in target:
                target.append(item)
    return {"hidden": hidden, "order": order}


def _load_plugins_config(section: dict[str, Any], data_dir: Path | None = None) -> PluginsConfig:
    enabled = _canonical_plugin_list(section.get("enabled", []), "plugins.enabled")
    disabled = _canonical_plugin_list(section.get("disabled", []), "plugins.disabled")
    overrides: dict[str, bool] = {}
    configs: dict[str, dict[str, Any]] = {}
    for key, value in section.items():
        if key in {"enabled", "disabled"}:
            continue
        if not isinstance(value, dict):
            raise ConfigError(f"plugins.{key} 必须是表")
        canonical = canonical_plugin_id(key)
        merged_table = dict(value)
        if canonical != key and canonical in configs:
            # Both legacy and canonical tables exist: canonical ``radar`` wins
            # per key, legacy keys only fill gaps.
            merged_table = {**value, **configs[canonical]}
        configs[canonical] = merged_table
        if "enabled" in merged_table:
            if not isinstance(merged_table["enabled"], bool):
                raise ConfigError(f"plugins.{canonical}.enabled 必须是布尔值")
            overrides[canonical] = merged_table["enabled"]
    env_enabled = get_env("TASK_CENTER_PLUGINS_ENABLED")
    if env_enabled is not None:
        enabled = _plugin_id_list(
            [item.strip() for item in env_enabled.split(",") if item.strip()],
            "TASK_CENTER_PLUGINS_ENABLED",
        )
    env_disabled = get_env("TASK_CENTER_PLUGINS_DISABLED")
    if env_disabled is not None:
        extra = [item.strip() for item in env_disabled.split(",") if item.strip()]
        disabled = tuple(dict.fromkeys([*disabled, *extra]))
    if data_dir is not None:
        # State configs (saved from the settings center) override TOML
        # ``[plugins.<id>]`` keys while preserving unrelated TOML keys.
        for plugin_id, state_values in read_plugin_configs(data_dir).items():
            canonical = canonical_plugin_id(plugin_id)
            merged = dict(configs.get(canonical, {}))
            merged.update(state_values)
            configs[canonical] = merged
    state_overrides = read_plugin_state(data_dir) if data_dir is not None else {}
    return PluginsConfig(
        enabled=enabled,
        disabled=disabled,
        overrides=overrides,
        configs=configs,
        state_overrides=state_overrides,
    )


SUPPORTED_AI_PROVIDERS = ("openai", "mock")


def _validate_ai_provider(provider: str, label: str) -> None:
    if provider not in SUPPORTED_AI_PROVIDERS:
        raise ConfigError(f"{label} 目前只支持 openai/mock")


def _validate_ai_base_url(base_url: str, label: str) -> None:
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ConfigError(f"{label} 必须是 http(s) 地址")


def _parse_ai_profile(
    name: str, raw: dict[str, Any], base: AiProfileConfig, *, label_prefix: str = "ai.profiles"
) -> AiProfileConfig:
    label = f"{label_prefix}.{name}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} 必须是表")
    provider = str(raw.get("provider", base.provider)).strip().lower()
    _validate_ai_provider(provider, f"{label}.provider")
    base_url = str(raw.get("base_url", base.base_url)).strip()
    base_url_env = str(raw.get("base_url_env", base.base_url_env)).strip()
    model = str(raw.get("model", base.model)).strip()
    api_key_env = str(raw.get("api_key_env", base.api_key_env)).strip()
    try:
        timeout_seconds = float(raw.get("timeout_seconds", base.timeout_seconds))
        max_input_chars = int(raw.get("max_input_chars", base.max_input_chars))
        max_output_tokens = int(raw.get("max_output_tokens", base.max_output_tokens))
        temperature = float(raw.get("temperature", base.temperature))
        max_retries = int(raw.get("max_retries", base.max_retries))
        input_cost = float(raw.get("input_cost_per_1k", base.input_cost_per_1k))
        output_cost = float(raw.get("output_cost_per_1k", base.output_cost_per_1k))
        raw_budget = raw.get("budget_usd", base.budget_usd)
        budget_usd = None if raw_budget is None else float(raw_budget)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} 配置无效: {exc}") from exc
    if not 1 <= timeout_seconds <= 600:
        raise ConfigError(f"{label}.timeout_seconds 必须在 1-600 之间")
    if not 1000 <= max_input_chars <= 1_000_000:
        raise ConfigError(f"{label}.max_input_chars 必须在 1000-1000000 之间")
    if not 100 <= max_output_tokens <= 100_000:
        raise ConfigError(f"{label}.max_output_tokens 必须在 100-100000 之间")
    if not 0 <= temperature <= 2:
        raise ConfigError(f"{label}.temperature 必须在 0-2 之间")
    if not 0 <= max_retries <= 5:
        raise ConfigError(f"{label}.max_retries 必须在 0-5 之间")
    if input_cost < 0 or output_cost < 0:
        raise ConfigError(f"{label} 价格不能为负")
    if budget_usd is not None and budget_usd < 0:
        raise ConfigError(f"{label}.budget_usd 不能为负")
    if provider == "openai":
        _validate_ai_base_url(base_url, f"{label}.base_url")
        if not api_key_env:
            raise ConfigError(f"{label}.api_key_env 不能为空")
    return AiProfileConfig(
        name=name,
        provider=provider,
        base_url=base_url,
        base_url_env=base_url_env,
        model=model,
        api_key_env=api_key_env,
        timeout_seconds=timeout_seconds,
        max_input_chars=max_input_chars,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        max_retries=max_retries,
        input_cost_per_1k=input_cost,
        output_cost_per_1k=output_cost,
        budget_usd=budget_usd,
    )


def _build_ai_config(
    section: dict[str, Any],
    *,
    state_section: dict[str, Any] | None = None,
    check_enabled_model: bool = True,
    validate_urls_only_when_enabled: bool = True,
) -> AiConfig:
    """Validate and construct :class:`AiConfig` from merged (toml/state) input.

    ``section`` is the legacy ``[ai]`` mapping (already overlaid with any
    state-file values where appropriate).  ``state_section`` marks the source as
    the settings-center JSON file, which relaxes the "model required when AI is
    enabled" check so the UI can save intermediate configurations (status still
    reports ``unconfigured``).  ``enabled=false`` always allows an empty model.
    """

    from_state = state_section is not None
    # D4: AI is a default-on kernel capability. The legacy generated template
    # (and operators) can still write ``enabled = false`` as an emergency off
    # switch. Environment variables take precedence.
    env_enabled = get_env("TASK_CENTER_AI_ENABLED")
    explicit_enabled = env_enabled is not None or "enabled" in section
    if env_enabled is not None:
        enabled = _env_bool("TASK_CENTER_AI_ENABLED", True)
    elif "enabled" in section:
        raw_enabled = section.get("enabled")
        if not isinstance(raw_enabled, bool):
            raise ConfigError("ai.enabled 必须是布尔值")
        enabled = raw_enabled
    else:
        enabled = True
    provider = str(section.get("provider", "openai")).strip().lower()
    base_url = (
        get_env(
            "TASK_CENTER_AI_BASE_URL", str(section.get("base_url", "https://api.openai.com/v1"))
        )
        or ""
    ).strip()
    model = (get_env("TASK_CENTER_AI_MODEL", str(section.get("model", ""))) or "").strip()
    api_key_env = (
        get_env(
            "TASK_CENTER_AI_API_KEY_ENV", str(section.get("api_key_env", "TASK_CENTER_AI_API_KEY"))
        )
        or ""
    ).strip()
    try:
        timeout_seconds = float(
            get_env("TASK_CENTER_AI_TIMEOUT", str(section.get("timeout_seconds", 60))) or "60"
        )
        max_input_chars = int(
            get_env("TASK_CENTER_AI_MAX_INPUT_CHARS", str(section.get("max_input_chars", 48000)))
            or "48000"
        )
        max_output_tokens = int(
            get_env(
                "TASK_CENTER_AI_MAX_OUTPUT_TOKENS",
                str(section.get("max_output_tokens", 4000)),
            )
            or "4000"
        )
        temperature = float(section.get("temperature", 0.2))
        default_max_retries = int(section.get("max_retries", 1))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"ai 配置无效: {exc}") from exc
    prompt_version = str(section.get("prompt_version", "planner-parent-v1")).strip()
    default_profile = str(section.get("default_profile", "default")).strip() or "default"
    try:
        budget_usd = float(section.get("budget_usd", 10.0))
        rate_limit_per_minute = int(section.get("rate_limit_per_minute", 60))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"ai 配置无效: {exc}") from exc
    if budget_usd < 0:
        raise ConfigError("ai.budget_usd 不能为负")
    if rate_limit_per_minute < 0:
        raise ConfigError("ai.rate_limit_per_minute 不能为负")
    if not 0 <= default_max_retries <= 5:
        raise ConfigError("ai.max_retries 必须在 0-5 之间")
    _validate_ai_provider(provider, "ai.provider")
    if not 1 <= timeout_seconds <= 600:
        raise ConfigError("ai.timeout_seconds 必须在 1-600 之间")
    if not 1000 <= max_input_chars <= 1_000_000:
        raise ConfigError("ai.max_input_chars 必须在 1000-1000000 之间")
    if not 100 <= max_output_tokens <= 100_000:
        raise ConfigError("ai.max_output_tokens 必须在 100-100000 之间")
    if not 0 <= temperature <= 2:
        raise ConfigError("ai.temperature 必须在 0-2 之间")
    if not prompt_version:
        raise ConfigError("ai.prompt_version 不能为空")
    if explicit_enabled and enabled and not from_state:
        if not model:
            raise ConfigError("启用 AI 时 ai.model 不能为空")
        if not api_key_env:
            raise ConfigError("启用 AI 时 ai.api_key_env 不能为空")
        _validate_ai_base_url(base_url, "ai.base_url")
    elif from_state and provider == "openai" and base_url:
        # Validate the URL shape whenever a base_url is provided, but the
        # settings UI enforces a filled URL on save.
        _validate_ai_base_url(base_url, "ai.base_url")
    # Optional profiles: [ai.profiles.<name>].
    legacy_profile = AiProfileConfig(
        name="default",
        provider=provider,
        base_url=base_url,
        model=model,
        api_key_env=api_key_env,
        timeout_seconds=timeout_seconds,
        max_input_chars=max_input_chars,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        max_retries=default_max_retries,
    )
    raw_profiles = section.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ConfigError("ai.profiles 必须是表")
    env_forced: dict[str, Any] = {}
    env_map = (
        ("TASK_CENTER_AI_BASE_URL", "base_url"),
        ("TASK_CENTER_AI_MODEL", "model"),
        ("TASK_CENTER_AI_API_KEY_ENV", "api_key_env"),
        ("TASK_CENTER_AI_TIMEOUT", "timeout_seconds"),
        ("TASK_CENTER_AI_MAX_INPUT_CHARS", "max_input_chars"),
        ("TASK_CENTER_AI_MAX_OUTPUT_TOKENS", "max_output_tokens"),
    )
    for env_name, field_name in env_map:
        if has_env(env_name):
            env_forced[field_name] = getattr(legacy_profile, field_name)
    profiles: dict[str, AiProfileConfig] = {}
    for name, raw_profile in raw_profiles.items():
        clean_name = str(name).strip()
        if not clean_name:
            raise ConfigError("ai.profiles 中 profile 名称不能为空")
        profile = _parse_ai_profile(clean_name, raw_profile, legacy_profile)
        if clean_name == "default" and env_forced:
            # Environment overrides remain highest precedence for the legacy
            # default profile even when the state file carries a full snapshot.
            profile = AiProfileConfig(**{**profile.__dict__, **env_forced})
        if (
            check_enabled_model
            and explicit_enabled
            and enabled
            and profile.provider == "openai"
            and not profile.model
            and not from_state
        ):
            raise ConfigError(f"启用 AI 时 ai.profiles.{clean_name}.model 不能为空")
        profiles[clean_name] = profile
    resolved_names = {"default", *profiles.keys()}
    if default_profile not in resolved_names:
        raise ConfigError(f"ai.default_profile 指向未知 profile: {default_profile}")
    return AiConfig(
        enabled=enabled,
        provider=provider,
        base_url=base_url,
        model=model,
        api_key_env=api_key_env,
        timeout_seconds=timeout_seconds,
        max_input_chars=max_input_chars,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        prompt_version=prompt_version,
        default_profile=default_profile,
        profiles=profiles,
        budget_usd=budget_usd,
        rate_limit_per_minute=rate_limit_per_minute,
        max_retries=default_max_retries,
    )


def _load_ai_config(
    section: dict[str, Any], *, state_section: dict[str, Any] | None = None
) -> AiConfig:
    if state_section is not None:
        merged = dict(section)
        for key in _AI_STATE_TOP_KEYS:
            if key in state_section:
                merged[key] = state_section[key]
        if "profiles" in state_section and isinstance(state_section["profiles"], dict):
            # A state file profiles table is authoritative (supports deletions).
            merged["profiles"] = state_section["profiles"]
        return _build_ai_config(merged, state_section=state_section)
    # No state file: preserve legacy strict behavior (and preserve the
    # ``explicit_enabled`` error raised by older callers/tests).
    return _build_ai_config(section)


def load_ai_config_file(data_dir: Path) -> tuple[dict[str, Any], AiConfig]:
    """Merge ``<data_dir>/ai-config.json`` with an empty base and return config.

    Used by the settings center to validate/persist profile edits before
    swapping ``state.config.ai`` at runtime.  Raises :class:`ConfigError` when
    the resulting configuration is invalid.
    """

    state_section = load_ai_state_file(data_dir) or {}
    return state_section, _load_ai_config({}, state_section=state_section)


def load_config(
    path: str | Path | None = None,
    *,
    require_file: bool = False,
    overrides: dict[str, Any] | None = None,
) -> Config:
    """Load configuration with defaults and environment overrides.

    Precedence: explicit path / SELF_LOOP_CONFIG / TASK_CENTER_CONFIG ->
    ./self-loop.toml -> ./task-center.toml (legacy), environment variables, then
    TOML values and defaults.
    """
    env_path = get_env("TASK_CENTER_CONFIG")
    candidate: Path | None
    if path is not None:
        candidate = Path(path).expanduser().resolve()
    elif env_path:
        candidate = Path(env_path).expanduser().resolve()
    else:
        candidate = None
        for name in CONFIG_CANDIDATE_NAMES:
            option = (Path.cwd() / name).resolve()
            if option.exists():
                candidate = option
                break
        if candidate is None and require_file:
            missing = (Path.cwd() / DEFAULT_CONFIG_NAME).resolve()
            raise ConfigError(f"配置文件不存在: {missing}")
    if candidate is not None and not candidate.exists():
        if require_file:
            raise ConfigError(f"配置文件不存在: {candidate}")
        candidate = None

    project_root = candidate.parent if candidate else Path.cwd().resolve()
    data: dict[str, Any] = {}
    if candidate:
        try:
            with candidate.open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"无法读取配置 {candidate}: {exc}") from exc

    core = _toml_section(data, "core")
    server = _toml_section(data, "server")
    fs = _toml_section(data, "fs")
    executor = _toml_section(data, "executor")
    scheduler = _toml_section(data, "scheduler")
    artifacts = _toml_section(data, "artifacts")

    data_dir_value = get_env("TASK_CENTER_DATA_DIR", core.get("data_dir", "var"))
    data_dir = _resolve_path(project_root, str(data_dir_value))
    timezone = get_env("TASK_CENTER_TIMEZONE", core.get("timezone", "Asia/Shanghai"))
    try:
        display_tz(str(timezone))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    host = get_env("TASK_CENTER_HOST", str(server.get("host", "127.0.0.1"))) or "127.0.0.1"
    port_text = get_env("TASK_CENTER_PORT", str(server.get("port", 8765))) or "8765"
    try:
        port = int(port_text)
    except (TypeError, ValueError) as exc:
        raise ConfigError("server.port 必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ConfigError("server.port 必须在 1-65535 之间")

    root_values = fs.get("allowed_roots", ["~", "/Volumes"])
    if not isinstance(root_values, list) or not all(isinstance(v, str) for v in root_values):
        raise ConfigError("fs.allowed_roots 必须是字符串数组")
    env_roots = get_env("TASK_CENTER_ALLOWED_ROOTS")
    if env_roots:
        root_values = [item for item in env_roots.split(os.pathsep) if item]
    allowed_roots = _allowed_roots(project_root, root_values)

    try:
        default_timeout = parse_duration(executor.get("default_timeout", "1h"))
        max_parallel = int(executor.get("max_parallel", 2))
        max_queue = int(executor.get("max_queue", 50))
        kill_grace = float(parse_duration(executor.get("kill_grace", "5s")))
        shutdown_grace = float(parse_duration(executor.get("shutdown_grace", "10s")))
        max_log_bytes = int(executor.get("max_log_bytes", 100 * 1024 * 1024))
        raw_logs = executor.get("raw_logs", False)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"executor 配置无效: {exc}") from exc
    if not isinstance(raw_logs, bool):
        raise ConfigError("executor.raw_logs 必须是布尔值")
    raw_logs = _env_bool("TASK_CENTER_RAW_LOGS", raw_logs)
    raw_known_envs = executor.get("known_secret_envs", [])
    if not isinstance(raw_known_envs, list) or not all(
        isinstance(item, str) for item in raw_known_envs
    ):
        raise ConfigError("executor.known_secret_envs 必须是字符串数组")
    known_secret_envs = tuple(
        dict.fromkeys(item.strip() for item in raw_known_envs if item.strip())
    )
    env_known = get_env("TASK_CENTER_KNOWN_SECRET_ENVS")
    if env_known:
        known_secret_envs = tuple(
            dict.fromkeys(
                [
                    *known_secret_envs,
                    *(item.strip() for item in env_known.split(",") if item.strip()),
                ]
            )
        )
    if max_parallel < 1 or max_parallel > 32:
        raise ConfigError("executor.max_parallel 必须在 1-32 之间")
    if max_queue < 1 or max_queue > 10000:
        raise ConfigError("executor.max_queue 必须在 1-10000 之间")
    if kill_grace < 0.1 or shutdown_grace < 0.1:
        raise ConfigError("kill_grace/shutdown_grace 必须 >= 0.1")
    if max_log_bytes < 1024:
        raise ConfigError("executor.max_log_bytes 必须 >= 1024")

    scheduler_enabled = scheduler.get("enabled", True)
    if not isinstance(scheduler_enabled, bool):
        raise ConfigError("scheduler.enabled 必须是布尔值")
    try:
        scheduler_tick_seconds = float(scheduler.get("tick_seconds", 5))
        scheduler_batch_size = int(scheduler.get("batch_size", 50))
        scheduler_missed_grace_seconds = int(scheduler.get("missed_grace_seconds", 60))
    except (TypeError, ValueError) as exc:
        raise ConfigError("scheduler 配置无效") from exc
    if not 1 <= scheduler_tick_seconds <= 60:
        raise ConfigError("scheduler.tick_seconds 必须在 1-60 之间")
    if not 1 <= scheduler_batch_size <= 1000:
        raise ConfigError("scheduler.batch_size 必须在 1-1000 之间")
    if not 0 <= scheduler_missed_grace_seconds <= 3600:
        raise ConfigError("scheduler.missed_grace_seconds 必须在 0-3600 之间")

    artifact_values = artifacts.get("roots", ["var/radar"])
    if not isinstance(artifact_values, list) or not all(
        isinstance(value, str) for value in artifact_values
    ):
        raise ConfigError("artifacts.roots 必须是字符串数组")
    artifact_roots = tuple(_resolve_path(project_root, value) for value in artifact_values)
    try:
        artifact_max_bytes = int(artifacts.get("max_preview_bytes", 1024 * 1024))
    except (TypeError, ValueError) as exc:
        raise ConfigError("artifacts.max_preview_bytes 必须是整数") from exc
    if not 1024 <= artifact_max_bytes <= 10 * 1024 * 1024:
        raise ConfigError("artifacts.max_preview_bytes 必须在 1KB-10MB 之间")

    upload_value = artifacts.get("upload_dir", "var/radar-uploads")
    if not isinstance(upload_value, str) or not upload_value.strip():
        raise ConfigError("artifacts.upload_dir 必须是非空字符串")
    artifact_upload_dir = _resolve_path(project_root, upload_value)
    try:
        artifact_upload_max_bytes = int(artifacts.get("upload_max_bytes", 10 * 1024 * 1024))
    except (TypeError, ValueError) as exc:
        raise ConfigError("artifacts.upload_max_bytes 必须是整数") from exc
    if not 1024 <= artifact_upload_max_bytes <= 50 * 1024 * 1024:
        raise ConfigError("artifacts.upload_max_bytes 必须在 1KB-50MB 之间")

    ai_toml_section = _toml_section(data, "ai")
    ai_state = load_ai_state_file(data_dir)
    ai: AiConfig | None = None
    if ai_state is not None:
        try:
            ai = _load_ai_config(ai_toml_section, state_section=ai_state)
        except ConfigError:
            # A corrupt/invalid settings state must not block startup; fall
            # back to the TOML [ai] section (which still gets validated).
            ai = None
    if ai is None:
        ai = _load_ai_config(ai_toml_section)

    visuals_section = _toml_section(data, "visuals")
    imagekit_value = (
        get_env(
            "TASK_CENTER_IMAGEKIT_PATH",
            str(visuals_section.get("imagekit_path", "~/code/ai_image")),
        )
        or ""
    )
    if not imagekit_value.strip():
        raise ConfigError("visuals.imagekit_path 必须是非空字符串")
    imagekit_path = Path(os.path.expanduser(imagekit_value)).resolve()
    visuals_output_value = (
        get_env(
            "TASK_CENTER_VISUALS_OUTPUT_DIR",
            str(visuals_section.get("output_dir", "output/visuals")),
        )
        or ""
    )
    if not visuals_output_value.strip():
        raise ConfigError("visuals.output_dir 必须是非空字符串")
    visuals_output_dir = _resolve_path(project_root, visuals_output_value)
    visuals_engine = (
        str(
            get_env(
                "TASK_CENTER_VISUALS_ENGINE",
                str(visuals_section.get("engine", "svg")),
            )
        )
        .strip()
        .lower()
    )
    if visuals_engine not in {"svg", "imagekit"}:
        raise ConfigError("visuals.engine 目前只支持 svg/imagekit")
    visuals = VisualsConfig(
        imagekit_path=imagekit_path,
        output_dir=visuals_output_dir,
        engine=visuals_engine,
    )

    health_section = _toml_section(data, "health")
    health_dir_value = (
        get_env(
            "TASK_CENTER_HEALTH_DIR",
            str(health_section.get("data_dir", "var/health")),
        )
        or ""
    ).strip()
    if not health_dir_value:
        raise ConfigError("health.data_dir 必须是非空字符串")
    health = HealthConfig(data_dir=_resolve_path(project_root, health_dir_value))

    plugins = _load_plugins_config(_toml_section(data, "plugins"), data_dir)

    backup_section = _toml_section(data, "backup")
    backup_dir_value = backup_section.get("dir")
    backup_dir: Path | None = None
    if backup_dir_value is not None:
        if not isinstance(backup_dir_value, str) or not backup_dir_value.strip():
            raise ConfigError("backup.dir 必须是非空字符串")
        backup_dir = _resolve_path(project_root, backup_dir_value)
    try:
        backup_keep = int(backup_section.get("keep", 7))
    except (TypeError, ValueError) as exc:
        raise ConfigError("backup.keep 必须是整数") from exc
    if backup_keep < 1:
        raise ConfigError("backup.keep 必须 >= 1")
    backup_include_uploads = backup_section.get("include_uploads", True)
    backup_include_health = backup_section.get("include_health", True)
    if not isinstance(backup_include_uploads, bool):
        raise ConfigError("backup.include_uploads 必须是布尔值")
    if not isinstance(backup_include_health, bool):
        raise ConfigError("backup.include_health 必须是布尔值")
    backup = BackupConfig(
        dir=backup_dir,
        keep=backup_keep,
        include_uploads=backup_include_uploads,
        include_health=backup_include_health,
    )

    log_level = str(core.get("log_level", "INFO")).upper()
    open_browser = bool(server.get("open_browser", True))
    # Safe mode is retired as a security boundary; keep the field inert for old callers.
    safe_mode = False
    try:
        session_ttl_seconds = int(
            get_env(
                "TASK_CENTER_SESSION_TTL_SECONDS",
                str(server.get("session_ttl_seconds", 7 * 24 * 3600)),
            )
            or ""
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError("server.session_ttl_seconds 必须是整数") from exc
    if session_ttl_seconds < 60:
        raise ConfigError("server.session_ttl_seconds 必须 >= 60")
    cookie_secure = _env_bool("TASK_CENTER_COOKIE_SECURE", bool(server.get("cookie_secure", False)))
    if overrides:
        if overrides.get("host") is not None:
            host = str(overrides["host"])
        if overrides.get("port") is not None:
            port = int(overrides["port"])
        if overrides.get("open_browser") is not None:
            open_browser = bool(overrides["open_browser"])
        if overrides.get("session_ttl_seconds") is not None:
            session_ttl_seconds = int(overrides["session_ttl_seconds"])
    if not 1 <= port <= 65535:
        raise ConfigError("server.port 必须在 1-65535 之间")

    config = Config(
        project_root=project_root,
        config_path=candidate,
        data_dir=data_dir,
        database_path=data_dir / "task-center.db",
        logs_dir=data_dir / "logs",
        timezone=str(timezone),
        log_level=log_level,
        host=host,
        port=port,
        open_browser=open_browser,
        allowed_roots=allowed_roots,
        max_parallel=max_parallel,
        max_queue=max_queue,
        default_timeout=default_timeout,
        kill_grace=kill_grace,
        shutdown_grace=shutdown_grace,
        max_log_bytes=max_log_bytes,
        raw_logs=raw_logs,
        known_secret_envs=known_secret_envs,
        scheduler_enabled=scheduler_enabled,
        scheduler_tick_seconds=scheduler_tick_seconds,
        scheduler_batch_size=scheduler_batch_size,
        scheduler_missed_grace_seconds=scheduler_missed_grace_seconds,
        artifact_roots=artifact_roots,
        artifact_max_bytes=artifact_max_bytes,
        artifact_upload_dir=artifact_upload_dir,
        artifact_upload_max_bytes=artifact_upload_max_bytes,
        safe_mode=safe_mode,
        session_ttl_seconds=session_ttl_seconds,
        cookie_secure=cookie_secure,
        ai=ai,
        visuals=visuals,
        health=health,
        plugins=plugins,
        backup=backup,
    )
    register_config_secret_envs(config)
    config.ensure_dirs()
    return config


DEFAULT_CONFIG_TEXT = """# SelfLoop (task-center compatible) — `self-loop init` 生成
# 主配置名 self-loop.toml；旧文件名 task-center.toml 仍可读取。
[core]
data_dir = "var"
timezone = "Asia/Shanghai"
log_level = "INFO"

[server]
host = "127.0.0.1"
port = 8765
open_browser = true

[fs]
# 文件/目录选择器允许访问的根目录；可加入 /mnt、/media 等
allowed_roots = ["~", "/Volumes"]

[executor]
max_parallel = 2
max_queue = 50
default_timeout = "1h"
kill_grace = "5s"
shutdown_grace = "10s"
max_log_bytes = 104857600
# 诊断输出脱敏默认开启；仅排障时显式开启原始日志（可能包含敏感信息，勿分享）。
raw_logs = false
# 额外需要脱敏的环境变量名（只写变量名，不写值），逗号分隔；也可用 TASK_CENTER_KNOWN_SECRET_ENVS。
# known_secret_envs = []

[scheduler]
enabled = true
tick_seconds = 5
batch_size = 50
missed_grace_seconds = 60

[artifacts]
roots = ["var/radar"]
upload_dir = "var/radar-uploads"
max_preview_bytes = 1048576
upload_max_bytes = 10485760

[ai]
# AI Gateway 默认开启；应急关闭：enabled = false 或 TASK_CENTER_AI_ENABLED=false。
# 未配置 model / API key 时不会外发请求，调用返回结构化 unavailable / 降级。
provider = "openai"
base_url = "https://api.openai.com/v1"
model = ""
api_key_env = "TASK_CENTER_AI_API_KEY"
timeout_seconds = 60
max_input_chars = 48000
max_output_tokens = 4000
temperature = 0.2
prompt_version = "planner-parent-v1"

[visuals]
# 通用 /visuals JSON -> image 渲染：默认内置纯 Python svg 引擎（零外部依赖）；
# imagekit 为可选外部引擎（需要 imagekit_path + node）。
engine = "svg"
imagekit_path = "~/code/ai_image"
output_dir = "output/visuals"

[health]
# Garmin 健康数据根目录；fetch_garmin.py --out 和 weekly/<ISO周>.json 都在这里
data_dir = "var/health"

[backup]
# 备份快照目录（默认 <data_dir>/backups）；保留最近 keep 份（至少 1 份）
# dir = "var/backups"
keep = 7
include_uploads = true
include_health = true

[plugins]
# 可选插件骨架配置；不配置时与旧版行为一致。
# 发现方式：<项目根>/plugins/<id>/plugin.toml（或 plugins/*.toml）与
# Python entry points（group = "task_center.plugins"）。
# disabled = ["example"]
# enabled = []

# [plugins.example]
# enabled = true
"""


def init_project(directory: str | Path, *, force: bool = False) -> Path:
    root = Path(directory).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / DEFAULT_CONFIG_NAME
    if config_path.exists() and not force:
        raise ConfigError(f"配置文件已存在: {config_path}")
    if not config_path.exists() and not force:
        for legacy_name in LEGACY_CONFIG_NAMES:
            legacy_path = root / legacy_name
            if legacy_path.exists():
                # Never overwrite or silently shadow an existing legacy config.
                raise ConfigError(
                    f"检测到旧配置 {legacy_path}；请重命名/删除后再初始化"
                    "（或使用 --force 生成新配置）"
                )
    config_path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
    (root / "var").mkdir(exist_ok=True)
    (root / "var" / "logs").mkdir(parents=True, exist_ok=True)
    return config_path
