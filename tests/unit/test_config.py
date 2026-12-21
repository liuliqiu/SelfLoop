from pathlib import Path

import pytest

from task_center.config import ConfigError, load_config
from task_center.timeutil import human_bytes, human_duration, parse_duration


def test_duration_parsing() -> None:
    assert parse_duration("30s") == 30
    assert parse_duration("1h30m") == 5400
    assert parse_duration("2d") == 172800
    assert human_duration(130) == "2 分 10 秒"
    assert human_bytes(1536) == "1.5 KB"


def test_init_and_load_config(tmp_path: Path) -> None:
    from task_center.config import init_project

    path = init_project(tmp_path)
    assert path.exists()
    config = load_config(path)
    assert config.port == 8765
    assert config.data_dir == (tmp_path / "var").resolve()
    assert config.allowed_roots
    assert config.scheduler_enabled is True
    assert config.scheduler_tick_seconds == 5.0
    assert config.scheduler_batch_size == 50
    assert config.scheduler_missed_grace_seconds == 60
    assert config.artifact_roots == ((tmp_path / "var" / "radar").resolve(),)
    assert config.artifact_max_bytes == 1048576
    assert config.artifact_upload_dir == (tmp_path / "var" / "radar-uploads").resolve()
    assert config.artifact_upload_max_bytes == 10485760
    assert config.safe_mode is True
    assert config.ai.enabled is False
    assert config.ai.model == ""
    assert config.ai.api_key_env == "TASK_CENTER_AI_API_KEY"
    assert config.visuals.imagekit_path == Path("~/code/ai_image").expanduser().resolve()
    assert config.visuals.output_dir == (tmp_path / "output" / "visuals").resolve()
    assert config.health.data_dir == (tmp_path / "var" / "health").resolve()
    assert config.health.weekly_dir == (tmp_path / "var" / "health" / "weekly").resolve()


@pytest.mark.parametrize(
    "scheduler",
    [
        '[scheduler]\nenabled = "yes"\n',
        "[scheduler]\ntick_seconds = 0\n",
        "[scheduler]\ntick_seconds = 61\n",
        "[scheduler]\nbatch_size = 0\n",
        "[scheduler]\nmissed_grace_seconds = -1\n",
        '[artifacts]\nroots = "var/radar"\n',
        "[artifacts]\nmax_preview_bytes = 0\n",
    ],
)
def test_invalid_scheduler_config(tmp_path: Path, scheduler: str) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text(scheduler)
    with pytest.raises(ConfigError):
        load_config(path)


def test_safe_mode_can_be_overridden(tmp_path: Path) -> None:
    from task_center.config import init_project

    path = init_project(tmp_path)
    safe = load_config(path)
    full = load_config(path, overrides={"safe_mode": False})
    assert safe.safe_mode is True
    assert full.safe_mode is False


def test_ai_config_can_be_enabled(tmp_path: Path) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text(
        '[ai]\nenabled = true\nmodel = "test-model"\nbase_url = "https://example.com/v1"\n'
    )
    config = load_config(path)
    assert config.ai.enabled is True
    assert config.ai.model == "test-model"
    assert config.ai.base_url == "https://example.com/v1"
    assert config.ai.timeout_seconds == 60.0


def test_ai_config_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text("[ai]\nenabled = false\n")
    monkeypatch.setenv("TASK_CENTER_AI_ENABLED", "true")
    monkeypatch.setenv("TASK_CENTER_AI_MODEL", "env-model")
    config = load_config(path)
    assert config.ai.enabled is True
    assert config.ai.model == "env-model"


def test_health_config_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text('[health]\ndata_dir = "toml-health"\n')
    assert load_config(path).health.data_dir == (tmp_path / "toml-health").resolve()

    monkeypatch.setenv("TASK_CENTER_HEALTH_DIR", "env-health")
    config = load_config(path)
    assert config.health.data_dir == (tmp_path / "env-health").resolve()
    assert config.health.weekly_dir == (tmp_path / "env-health" / "weekly").resolve()


def test_visuals_config_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text('[visuals]\nimagekit_path = "/toml/imagekit"\noutput_dir = "toml-out"\n')
    assert load_config(path).visuals.imagekit_path == Path("/toml/imagekit")
    assert load_config(path).visuals.output_dir == (tmp_path / "toml-out").resolve()

    monkeypatch.setenv("TASK_CENTER_IMAGEKIT_PATH", "/env/imagekit")
    monkeypatch.setenv("TASK_CENTER_VISUALS_OUTPUT_DIR", "env-out")
    config = load_config(path)
    assert config.visuals.imagekit_path == Path("/env/imagekit")
    assert config.visuals.output_dir == (tmp_path / "env-out").resolve()


@pytest.mark.parametrize(
    "ai",
    [
        "[ai]\nenabled = true\n",
        '[ai]\nenabled = true\nmodel = "m"\nprovider = "other"\n',
        '[ai]\nenabled = true\nmodel = "m"\nbase_url = "ftp://example.com"\n',
        "[ai]\ntimeout_seconds = 0\n",
        "[ai]\ntemperature = 3\n",
    ],
)
def test_invalid_ai_config(tmp_path: Path, ai: str) -> None:
    path = tmp_path / "task-center.toml"
    path.write_text(ai)
    with pytest.raises(ConfigError):
        load_config(path)
