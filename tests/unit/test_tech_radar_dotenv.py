from __future__ import annotations

import os
from pathlib import Path

from scripts.tech_radar.dotenv import dotenv_values, load_dotenv


def test_dotenv_values_parses_quotes_comments_and_prefixes(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        """
# comment
export TECH_RADAR_PROXY_ENABLED=true
TECH_RADAR_PROXY_URL="socks5h://127.0.0.1:1081"
TASK_CENTER_URL='http://127.0.0.1:8765/#value'
SELF_LOOP_URL=http://127.0.0.1:8324
SELF_LOOP_TOKEN="sl-token-value"
TECH_RADAR_EMPTY=
TECH_RADAR_HASH="a#b"
TECH_RADAR_QUOTED_COMMENT="value" # trailing comment
TECH_RADAR_COMMENTED=value # trailing comment
PATH=/should/not/load
""",
        encoding="utf-8",
    )
    values = dotenv_values([path])
    assert values["TECH_RADAR_PROXY_ENABLED"] == "true"
    assert values["TECH_RADAR_PROXY_URL"] == "socks5h://127.0.0.1:1081"
    assert values["TASK_CENTER_URL"] == "http://127.0.0.1:8765/#value"
    assert values["SELF_LOOP_URL"] == "http://127.0.0.1:8324"
    assert values["SELF_LOOP_TOKEN"] == "sl-token-value"
    assert values["TECH_RADAR_EMPTY"] == ""
    assert values["TECH_RADAR_HASH"] == "a#b"
    assert values["TECH_RADAR_QUOTED_COMMENT"] == "value"
    assert values["TECH_RADAR_COMMENTED"] == "value"
    assert "PATH" not in values


def test_dotenv_values_earlier_file_wins(tmp_path: Path) -> None:
    first = tmp_path / "first.env"
    second = tmp_path / "second.env"
    first.write_text("TECH_RADAR_PROXY_URL=socks5h://127.0.0.1:1111\n", encoding="utf-8")
    second.write_text("TECH_RADAR_PROXY_URL=socks5h://127.0.0.1:2222\n", encoding="utf-8")
    values = dotenv_values([first, second])
    assert values["TECH_RADAR_PROXY_URL"] == "socks5h://127.0.0.1:1111"


def test_load_dotenv_does_not_override_real_env(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    key = "TECH_RADAR_DOTENV_TEST_KEY"
    path = tmp_path / ".env"
    path.write_text(f"{key}=from-file\n", encoding="utf-8")
    monkeypatch.setenv(key, "from-shell")
    try:
        load_dotenv([path])
        assert os.environ[key] == "from-shell"
    finally:
        os.environ.pop(key, None)
