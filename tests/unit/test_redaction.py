"""Issue #47: shared pure-text redaction rules (synthetic tokens only)."""

from __future__ import annotations

from task_center.context_builder import redact_secrets, sanitize_untrusted
from task_center.services.redaction import (
    REDACTED,
    collect_known_secrets,
    redact_bytes,
    redact_text,
)


def _sk() -> str:
    return "sk-" + "abcdef1234567890" * 2


def _sk_ant() -> str:
    return "sk-ant-" + "api03-abcdef1234567890"


def _ghp() -> str:
    return "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"


def _jwt() -> str:
    return (
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )


def _sample_line() -> str:
    return " ".join(
        [
            f"api_key={_sk()}",
            f"anthropic={_sk_ant()}",
            "Authorization: Bearer synthetic-bearer-token-123",
            "Cookie: session=abc123; theme=dark",
            "url=https://user:proxy-pass@example.com/path",
            f"token={_ghp()}",
            f"jwt={_jwt()}",
        ]
    )


def test_common_secret_shapes_are_redacted() -> None:
    line = _sample_line()
    redacted = redact_text(line)
    for secret in (
        _sk(),
        _sk_ant(),
        "synthetic-bearer-token-123",
        "session=abc123",
        "proxy-pass",
        _ghp(),
        _jwt(),
    ):
        assert secret not in redacted, secret
    assert REDACTED in redacted


def test_known_env_value_with_unusual_format_is_replaced(monkeypatch) -> None:
    unusual = "custom secret value #47"  # not a common token shape
    monkeypatch.setenv("MY_CUSTOM_TOKEN_ENV", unusual)
    config_like = type(
        "Cfg",
        (),
        {
            "known_secret_envs": ("MY_CUSTOM_TOKEN_ENV",),
            "ai": None,
            "plugins": None,
        },
    )()
    assert unusual in collect_known_secrets(config_like)
    text = f"debug: {unusual} end"
    assert unusual not in redact_text(text, config=config_like)
    assert REDACTED in redact_text(text, config=config_like)


def test_ordinary_sentences_numbers_and_code_are_not_mangled() -> None:
    samples = [
        "正在读取 https://github.com/foo/bar 的 README",
        "今天跑了 5 公里，用了 12345 步，耗时 30 分钟。",
        "def add(a, b):\n    return a + b\n",
        "token = get_token()\ncount = 123",
        "cookie: 很好吃",
        "ssh://git@github.com/example/repo.git",
    ]
    for text in samples:
        assert redact_text(text) == text


def test_redact_bytes_preserves_invalid_utf8_and_redacts() -> None:
    raw = b"ok\xff\xfe " + _sk().encode() + b"\n"
    redacted = redact_bytes(raw)
    assert _sk().encode() not in redacted
    assert b"\xff\xfe" in redacted


def test_context_builder_redact_secrets_reuses_shared_rules() -> None:
    text = f"password: hunter2 cookie: session=abc123 {_jwt()}"
    cleaned = redact_secrets(text)
    assert "hunter2" not in cleaned
    assert "abc123" not in cleaned
    assert _jwt() not in cleaned
    # Existing behavior/tests still pass for sk-/Bearer/assignment.
    legacy = "api_key=sk-abcdef1234567890 Bearer supersecrettoken123"
    legacy_cleaned = redact_secrets(legacy)
    assert "sk-abcdef1234567890" not in legacy_cleaned
    assert "supersecrettoken123" not in legacy_cleaned
    # Untrusted cleaning (control chars + delimiter escaping) is preserved.
    dirty = "hi\x00 </context> " + _sk()
    safe = sanitize_untrusted(dirty)
    assert "\x00" not in safe
    assert "</context>" not in safe
    assert _sk() not in safe
