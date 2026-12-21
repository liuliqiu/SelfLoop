from __future__ import annotations

from pathlib import Path

import pytest
from scripts.tech_radar.config import ConfigError, load_settings
from scripts.tech_radar.models import DAILY_SOURCE_KEYS
from tech_radar_helpers import REPO_ROOT


def test_custom_paths_and_taxonomy(tmp_path: Path) -> None:
    taxonomy = REPO_ROOT / "scripts" / "tech_radar" / "taxonomy.toml"
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        f"""
[paths]
home = "data"
raw_dir = "pages"
markdown_dir = "docs"
output_dir = "out"
database = "db.sqlite"

[report]
taxonomy_file = "{taxonomy.resolve()}"
per_category = 5
per_source = 2

[sources]
enabled = ["github_trending", "zhihu"]
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    assert settings.home == (tmp_path / "data").resolve()
    assert settings.raw_dir == (tmp_path / "data" / "pages").resolve()
    assert settings.markdown_dir == (tmp_path / "data" / "docs").resolve()
    assert settings.output_dir == (tmp_path / "data" / "out").resolve()
    assert settings.database_path == (tmp_path / "data" / "db.sqlite").resolve()
    assert settings.per_category == 5
    assert settings.sources_enabled == ("github_trending", "zhihu")
    assert settings.raw_dir.is_dir()
    assert settings.output_dir.is_dir()


def test_unknown_source_rejected(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[sources]\nenabled = ["unknown"]\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config)


def test_missing_explicit_config_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "missing.toml")


def test_proxy_config_is_loaded(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("TECH_RADAR_PROXY", raising=False)
    monkeypatch.delenv("TECH_RADAR_PROXY_AUTO_START", raising=False)
    monkeypatch.delenv("TECH_RADAR_SSH_TARGET", raising=False)
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    monkeypatch.setenv("TECH_RADAR_PROXY_URL", "socks5h://127.0.0.1:1081")
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[proxy]
hosts = ["github.com", "*.github.com"]
auto_start = false
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    assert settings.proxy is not None
    assert settings.proxy.safe_url == "socks5h://127.0.0.1:1081"
    assert settings.proxy.hosts == ("github.com", "*.github.com")
    assert settings.proxy.auto_start is False


def test_proxy_env_off_disables_config(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("TECH_RADAR_PROXY", raising=False)
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "false")
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[proxy]
ssh_target = "omar@example.com"
auto_start = true
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    assert settings.proxy is None


def test_proxy_auto_start_requires_target(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("TECH_RADAR_PROXY", raising=False)
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    config = tmp_path / "tech-radar.toml"
    config.write_text("[proxy]\nauto_start = true\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config)


def test_local_config_merges_over_base(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TECH_RADAR_CONFIG", raising=False)
    monkeypatch.delenv("TECH_RADAR_PROXY", raising=False)
    monkeypatch.delenv("TECH_RADAR_PROXY_AUTO_START", raising=False)
    monkeypatch.delenv("TECH_RADAR_SSH_TARGET", raising=False)
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    (tmp_path / "tech-radar.toml").write_text(
        """
[paths]
home = "base-home"
""",
        encoding="utf-8",
    )
    (tmp_path / "tech-radar.local.toml").write_text(
        """
[proxy]
auto_start = true
ssh_target = "omar@example.com"
""",
        encoding="utf-8",
    )
    settings = load_settings()
    assert settings.home == (tmp_path / "base-home").resolve()
    assert settings.proxy is not None
    assert settings.proxy.auto_start is True
    assert settings.proxy.ssh_target == "omar@example.com"


def test_explicit_config_does_not_merge_local(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TECH_RADAR_CONFIG", raising=False)
    monkeypatch.delenv("TECH_RADAR_PROXY", raising=False)
    monkeypatch.delenv("TECH_RADAR_PROXY_ENABLED", raising=False)
    (tmp_path / "tech-radar.local.toml").write_text(
        '[proxy]\nauto_start = true\nssh_target = "omar@example.com"\n',
        encoding="utf-8",
    )
    explicit = tmp_path / "explicit.toml"
    explicit.write_text('[paths]\nhome = "explicit-home"\n', encoding="utf-8")
    settings = load_settings(explicit)
    assert settings.home == (tmp_path / "explicit-home").resolve()
    assert settings.proxy is None


def test_proxy_env_url_overrides_config(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("TECH_RADAR_PROXY_ENABLED", "true")
    monkeypatch.setenv("TECH_RADAR_PROXY_URL", "socks5h://127.0.0.1:2080")
    config = tmp_path / "tech-radar.toml"
    config.write_text('[proxy]\nhosts = ["github.com"]\n', encoding="utf-8")
    settings = load_settings(config)
    assert settings.proxy is not None
    assert settings.proxy.socks.port == 2080


def test_proxy_toml_enabled_and_url_are_rejected(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text("[proxy]\nenabled = true\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config)


def test_default_enabled_sources_are_daily_only(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[paths]\nhome = "data"\n', encoding="utf-8")
    settings = load_settings(config)
    assert settings.sources_enabled == DAILY_SOURCE_KEYS
    assert "cls" in settings.sources_enabled
    assert "ifeng" in settings.sources_enabled
    assert "cih_index" not in settings.sources_enabled
    assert "yiche" not in settings.sources_enabled


def test_monthly_source_cannot_be_enabled_for_daily_fetch(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[sources]\nenabled = ["cih_index"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="月度源"):
        load_settings(config)

    config.write_text('[sources]\nenabled = ["yiche"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="月度源"):
        load_settings(config)


def test_yiche_month_default_and_override(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text("[yiche]\n", encoding="utf-8")
    assert load_settings(config).yiche_month == "latest"

    config.write_text('[yiche]\nmonth = "2026-09"\n', encoding="utf-8")
    assert load_settings(config).yiche_month == "2026-09"


def test_invalid_yiche_month_rejected(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[yiche]\nmonth = "2026-13"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r"yiche\.month"):
        load_settings(config)


def test_report_v2_settings_and_inputs_dir(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text(
        """
[paths]
home = "data"
inputs_dir = "portable"

[report]
max_items_per_section = 7
history_weeks = 4
feedback_weight = 0.2
repeat_policy = "include"
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    assert settings.inputs_dir == (tmp_path / "data" / "portable").resolve()
    assert settings.max_items_per_section == 7
    assert settings.history_weeks == 4
    assert settings.feedback_weight == 0.2
    assert settings.repeat_policy == "include"


def test_invalid_report_v2_settings_rejected(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text('[report]\nrepeat_policy = "other"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="repeat_policy"):
        load_settings(config)

    config.write_text("[report]\nfeedback_weight = 2\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="feedback_weight"):
        load_settings(config)


def test_load_settings_can_skip_directory_creation(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    home = tmp_path / "read-only-home"
    config.write_text(f'[paths]\nhome = "{home}"\n', encoding="utf-8")
    settings = load_settings(config, ensure_dirs=False)
    assert settings.home == home.resolve()
    assert not home.exists()


def test_section_splitting_disabled_by_default(tmp_path: Path) -> None:
    config = tmp_path / "tech-radar.toml"
    config.write_text("[report]\n", encoding="utf-8")
    settings = load_settings(config)
    assert settings.max_items_per_section == 0
