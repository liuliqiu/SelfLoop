"""Pure-text secret redaction for logs, errors, audits and exports.

This module is intentionally dependency-free (stdlib only) so it can be used
from the executor, API boundary, AI provider/gateway and audit helpers without
creating import cycles.  It only transforms diagnostic text and never touches
user-authored content, cards, materials or model input bodies.

Coverage:

* common provider keys (``sk-`` / ``sk-ant-``), GitHub PATs (``ghp_``,
  ``github_pat_`` ...), Bearer tokens, ``Authorization:`` headers, cookies,
  password/secret/api-key assignments, URL userinfo (``user:pass@host``),
  JWTs, PEM private-key blocks and long high-entropy tokens;
* configured known secret values (values of provider/token environment
  variables currently used by configuration).  Values are held in memory only
  and never logged or serialized; only their names appear in config.

Default is on everywhere.  The only opt-in to raw diagnostic output is the
explicit ``executor.raw_logs`` / ``TASK_CENTER_RAW_LOGS`` switch handled by the
executor and log download boundary.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"
MIN_KNOWN_SECRET_LENGTH = 8

# Environment variable names that commonly hold credentials used by SelfLoop or
# its bundled integrations.  Only names are listed here, never values.
_FIXED_SECRET_ENV_NAMES: tuple[str, ...] = (
    "TASK_CENTER_AI_API_KEY",
    "SELF_LOOP_AI_API_KEY",
    "TASK_CENTER_GITHUB_TOKEN",
    "SELF_LOOP_GITHUB_TOKEN",
    "TASK_CENTER_GARMIN_TOKEN",
    "SELF_LOOP_GARMIN_TOKEN",
    "TASK_CENTER_TOKEN",
    "SELF_LOOP_TOKEN",
    "TECH_RADAR_AI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "TASK_CENTER_USER_PASSWORD",
    "SELF_LOOP_USER_PASSWORD",
)

_registered_env_names: set[str] = set()
_registered_values: set[str] = set()

# --- patterns -------------------------------------------------------------

_URL_USERINFO_RE = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<userinfo>[^\s/@'\"]+)@")
_AUTHORIZATION_RE = re.compile(
    r"(?i)(?P<prefix>(?<![A-Za-z0-9_])Authorization\s*[:=]\s*)"
    r"(?:(?P<scheme>Bearer|Basic|Token)\s+)?(?P<value>[^\s'\"]+)"
)
# Only redact cookie headers whose value looks like ``name=value`` pairs, so
# ordinary prose such as "cookie: 很好吃" is not mangled.
_COOKIE_RE = re.compile(
    r"(?i)(?P<prefix>(?<![A-Za-z0-9_])(?:Set-)?Cookie\s*[:=]\s*)(?P<value>[^\r\n;]*=[^\r\n]*)"
)
_BEARER_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{8,}")
_SK_ANT_RE = re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{8,}")
_SK_RE = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{8,}")
_GITHUB_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})"
    r"(?![A-Za-z0-9_])"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])")
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"(?![A-Za-z0-9_-])"
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
_ASSIGNMENT_RE = re.compile(
    r"(?i)(?P<prefix>(?<![A-Za-z0-9_])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|client[_-]?secret|token|password|passwd|secret)\b[\"']?\s*[:=]\s*)"
    r"(?P<value>\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;'\"]+)"
)
_LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-+=])[A-Za-z0-9_\-+=]{32,}(?![A-Za-z0-9_\-+=])")

_SKIP_ASSIGNMENT_VALUES = {
    "",
    "none",
    "null",
    "true",
    "false",
    "undefined",
    "redacted",
    "[redacted]",
    "[redacted_secret]",
    "[redacted_key]",
}
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    length = len(text)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _looks_like_high_entropy_token(token: str) -> bool:
    if len(token) < 32:
        return False
    has_lower = any("a" <= ch <= "z" for ch in token)
    has_upper = any("A" <= ch <= "Z" for ch in token)
    has_digit = any("0" <= ch <= "9" for ch in token)
    if not (has_lower and has_upper and has_digit):
        return False
    if len(set(token)) < 12:
        return False
    return _shannon_entropy(token) >= 3.5


def _redact_long_token(match: re.Match[str]) -> str:
    token = match.group(0)
    if _looks_like_high_entropy_token(token):
        return "[REDACTED_TOKEN]"
    return token


_CODE_CALL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*\(")


def _redact_assignment(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    raw_value = match.group("value")
    quote = ""
    value = raw_value
    if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in {'"', "'"}:
        quote = raw_value[0]
        value = raw_value[1:-1]
    stripped = value.strip()
    lowered = stripped.lower()
    if lowered in _SKIP_ASSIGNMENT_VALUES or _NUMBER_RE.match(stripped):
        return match.group(0)
    if stripped.startswith(("$", "<", "{")):
        return match.group(0)
    # Already redacted markers and common code expressions (calls, indexing,
    # attribute access) are not secrets worth replacing.
    if stripped.startswith("[") and stripped.endswith("]"):
        return match.group(0)
    if _CODE_CALL_RE.match(stripped):
        return match.group(0)
    return f"{prefix}{quote}{REDACTED}{quote}"


def register_secret_env_names(names: Iterable[str]) -> None:
    """Remember environment variable *names* (never values) that may hold secrets."""

    for name in names:
        clean = str(name or "").strip()
        if clean:
            _registered_env_names.add(clean)


def register_known_secrets(values: Iterable[str]) -> None:
    """Remember literal secret values supplied by configuration/runtime."""

    for value in values:
        clean = str(value or "").strip()
        if len(clean) >= MIN_KNOWN_SECRET_LENGTH:
            _registered_values.add(clean)


def _config_secret_env_names(config: Any) -> set[str]:
    names: set[str] = set()
    if config is None:
        return names
    extra = getattr(config, "known_secret_envs", None)
    if extra:
        names.update(str(item) for item in extra if str(item).strip())
    ai = getattr(config, "ai", None)
    if ai is None:
        ai = config
    profiles_fn = getattr(ai, "resolved_profiles", None)
    profiles: dict[str, Any] = {}
    if callable(profiles_fn):
        try:
            resolved = profiles_fn()
            if isinstance(resolved, dict):
                profiles = resolved
        except Exception:  # pragma: no cover - defensive
            profiles = {}
    legacy_env = getattr(ai, "api_key_env", None)
    if isinstance(legacy_env, str) and legacy_env.strip():
        names.add(legacy_env.strip())
    for profile in profiles.values():
        env_name = getattr(profile, "api_key_env", None)
        if isinstance(env_name, str) and env_name.strip():
            names.add(env_name.strip())
    plugins = getattr(config, "plugins", None)
    configs = getattr(plugins, "configs", None) if plugins is not None else None
    if isinstance(configs, dict):
        for plugin_config in configs.values():
            if not isinstance(plugin_config, dict):
                continue
            for key in ("token_env", "api_key_env", "secret_env", "password_env"):
                value = plugin_config.get(key)
                if isinstance(value, str) and value.strip():
                    names.add(value.strip())
    return names


def register_config_secret_envs(config: Any) -> None:
    """Register env names referenced by current configuration (values not stored)."""

    register_secret_env_names(_config_secret_env_names(config))


def collect_known_secrets(
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return known secret values, longest first (values never serialized)."""

    source: Mapping[str, str] = os.environ if env is None else env
    names = set(_FIXED_SECRET_ENV_NAMES) | _registered_env_names | _config_secret_env_names(config)
    values: set[str] = set(_registered_values)
    for name in names:
        raw = source.get(name)
        if isinstance(raw, str):
            value = raw.strip()
            if len(value) >= MIN_KNOWN_SECRET_LENGTH:
                values.add(value)
    return sorted(values, key=len, reverse=True)


def _redact_url_userinfo(match: re.Match[str]) -> str:
    scheme = match.group("scheme")
    userinfo = match.group("userinfo")
    # Redact ``user:password@host`` always; for bare ``user@host`` only when
    # the userinfo looks like a token (ssh://git@host stays readable).
    if ":" in userinfo or _looks_like_high_entropy_token(userinfo) or len(userinfo) >= 24:
        return f"{scheme}{REDACTED}@"
    return match.group(0)


def redact_text(
    text: str,
    *,
    config: Any = None,
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] | None = None,
) -> str:
    """Redact secret shapes and configured known secret values from *text*."""

    if not text:
        return text
    result = str(text)
    secret_values = collect_known_secrets(config, env=env)
    if extra_secrets:
        for value in extra_secrets:
            clean = str(value or "").strip()
            if len(clean) >= MIN_KNOWN_SECRET_LENGTH and clean not in secret_values:
                secret_values.append(clean)
        secret_values.sort(key=len, reverse=True)
    for value in secret_values:
        if value and value in result:
            result = result.replace(value, REDACTED)
    result = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", result)
    result = _URL_USERINFO_RE.sub(_redact_url_userinfo, result)
    result = _AUTHORIZATION_RE.sub(
        lambda m: (
            f"{m.group('prefix')}{m.group('scheme') or ''} {REDACTED}"
            if m.group("scheme")
            else f"{m.group('prefix')}{REDACTED}"
        ),
        result,
    )
    result = _COOKIE_RE.sub(lambda m: f"{m.group('prefix')}{REDACTED}", result)
    result = _BEARER_RE.sub(f"Bearer {REDACTED}", result)
    result = _SK_ANT_RE.sub("[REDACTED_KEY]", result)
    result = _SK_RE.sub("[REDACTED_KEY]", result)
    result = _GITHUB_TOKEN_RE.sub("[REDACTED_GITHUB_TOKEN]", result)
    result = _AWS_KEY_RE.sub("[REDACTED_AWS_KEY]", result)
    result = _JWT_RE.sub("[REDACTED_JWT]", result)
    result = _ASSIGNMENT_RE.sub(_redact_assignment, result)
    result = _LONG_TOKEN_RE.sub(_redact_long_token, result)
    # Marker for already-redacted text, exported for reuse by call sites that
    # need to check whether redaction actually changed a value.
    return result


def contains_secret(text: str, *, config: Any = None, env: Mapping[str, str] | None = None) -> bool:
    """True when ``text`` would change under :func:`redact_text`."""

    if not text:
        return False
    return redact_text(text, config=config, env=env) != text


def redact_bytes(
    data: bytes,
    *,
    config: Any = None,
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] | None = None,
) -> bytes:
    """Redact secret text in bytes without corrupting binary data unnecessarily."""

    if not data:
        return data
    # ``surrogateescape`` round-trips invalid UTF-8 bytes unchanged, so log
    # files that mix binary output with text are not corrupted by redaction.
    text = data.decode("utf-8", errors="surrogateescape")
    redacted = redact_text(text, config=config, env=env, extra_secrets=extra_secrets)
    if redacted == text:
        return data
    return redacted.encode("utf-8", errors="surrogateescape")


def redact_value(value: Any, *, config: Any = None) -> Any:
    """Recursively redact string values in a JSON-like structure."""

    if isinstance(value, str):
        return redact_text(value, config=config)
    if isinstance(value, dict):
        return {key: redact_value(item, config=config) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item, config=config) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, config=config) for item in value)
    return value


__all__ = [
    "MIN_KNOWN_SECRET_LENGTH",
    "REDACTED",
    "collect_known_secrets",
    "contains_secret",
    "redact_bytes",
    "redact_text",
    "redact_value",
    "register_config_secret_envs",
    "register_known_secrets",
    "register_secret_env_names",
]
