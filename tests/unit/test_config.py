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
    assert config.safe_mode is False
    assert config.session_ttl_seconds == 7 * 24 * 3600
    assert config.cookie_secure is False
    assert config.ai.enabled is True
    assert config.ai.usable is False
    assert config.ai.model == ""
    assert config.ai.api_key_env == "TASK_CENTER_AI_API_KEY"
    assert config.visuals.imagekit_path == Path("~/code/ai_image").expanduser().resolve()
    assert config.visuals.output_dir == (tmp_path / "output" / "visuals").resolve()
    assert config.visuals.engine == "svg"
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


def test_safe_mode_is_retired_and_session_config_loads(tmp_path: Path) -> None:
    from task_center.config import init_project

    path = init_project(tmp_path)
    default = load_config(path)
    assert default.safe_mode is False
    overridden = load_config(path, overrides={"safe_mode": True})
    assert overridden.safe_mode is False
    with_ttl = tmp_path / "task-center.toml"
    with_ttl.write_text("[server]\nsession_ttl_seconds = 3600\ncookie_secure = true\n")
    loaded = load_config(with_ttl)
    assert loaded.session_ttl_seconds == 3600
    assert loaded.cookie_secure is True
    with_ttl.write_text("[server]\nsession_ttl_seconds = 5\n")
    with pytest.raises(ConfigError):
        load_config(with_ttl)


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
    assert config.visuals.engine == "svg"

    # Engine is configurable via TOML/env; invalid values are rejected.
    path.write_text('[visuals]\nengine = "imagekit"\n')
    assert load_config(path).visuals.engine == "imagekit"
    monkeypatch.setenv("TASK_CENTER_VISUALS_ENGINE", "svg")
    assert load_config(path).visuals.engine == "svg"
    monkeypatch.delenv("TASK_CENTER_VISUALS_ENGINE")
    path.write_text('[visuals]\nengine = "bogus"\n')
    with pytest.raises(ConfigError):
        load_config(path)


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


def test_ai_state_file_roundtrip_and_sanitizes_secrets(tmp_path: Path) -> None:
    import json

    from task_center.config import (
        AiConfig,
        AiProfileConfig,
        ai_config_to_state,
        load_ai_state_file,
        save_ai_state_file,
    )

    assert load_ai_state_file(tmp_path / "missing") is None
    config = AiConfig(
        enabled=True,
        provider="openai",
        model="m",
        default_profile="cheap",
        profiles={
            "cheap": AiProfileConfig(
                name="cheap",
                provider="mock",
                model="mock",
                budget_usd=1.5,
                input_cost_per_1k=0.01,
            )
        },
    )
    section = ai_config_to_state(config)
    # No secret values are part of the persisted shape.
    raw = json.dumps(section)
    assert 'api_key"' not in raw
    assert "api_key_env" in raw
    # Accidental secret/unknown keys are dropped on save.
    section["api_key"] = "plain-secret-value"
    section["profiles"]["cheap"]["api_key"] = "plain-secret-value"
    path = save_ai_state_file(tmp_path, section)
    assert path == tmp_path / "ai-config.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "api_key" not in saved
    assert "api_key" not in saved["profiles"]["cheap"]
    assert "plain-secret-value" not in path.read_text(encoding="utf-8")
    assert saved["profiles"]["cheap"]["budget_usd"] == 1.5
    assert saved["default_profile"] == "cheap"
    assert load_ai_state_file(tmp_path) == saved
    # Corrupt / non-dict files are tolerated as None.
    path.write_text("{broken", encoding="utf-8")
    assert load_ai_state_file(tmp_path) is None
    path.write_text("[1, 2]", encoding="utf-8")
    assert load_ai_state_file(tmp_path) is None


def test_ai_state_file_overrides_toml_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_center.config import init_project, save_ai_state_file

    path = init_project(tmp_path)
    path.write_text(
        path.read_text(encoding="utf-8").replace('model = ""', 'model = "toml-model"')
        + '\n[ai.profiles.tomlonly]\nprovider = "mock"\nmodel = "toml-mock"\n',
        encoding="utf-8",
    )
    assert load_config(path).ai.model == "toml-model"
    save_ai_state_file(
        tmp_path / "var",
        {
            "enabled": True,
            "provider": "openai",
            "base_url": "https://state.example.com/v1",
            "model": "state-model",
            "api_key_env": "STATE_KEY_ENV",
            "default_profile": "stateprof",
            "profiles": {
                "default": {
                    "provider": "openai",
                    "base_url": "https://state.example.com/v1",
                    "model": "state-model",
                    "api_key_env": "STATE_KEY_ENV",
                },
                "stateprof": {
                    "provider": "mock",
                    "model": "state-mock",
                },
            },
        },
    )
    monkeypatch.delenv("TASK_CENTER_AI_MODEL", raising=False)
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED", raising=False)
    loaded = load_config(path)
    assert loaded.ai.model == "state-model"
    assert loaded.ai.base_url == "https://state.example.com/v1"
    assert loaded.ai.default_profile == "stateprof"
    # State profiles table is authoritative (toml-only profile deleted).
    assert "tomlonly" not in loaded.ai.profiles
    assert loaded.ai.profiles["stateprof"].model == "state-mock"

    # Env overrides remain highest precedence.
    monkeypatch.setenv("TASK_CENTER_AI_MODEL", "env-model")
    assert load_config(path).ai.model == "env-model"
    monkeypatch.setenv("TASK_CENTER_AI_ENABLED", "false")
    monkeypatch.delenv("TASK_CENTER_AI_MODEL")
    disabled = load_config(path).ai
    assert disabled.enabled is False
    # The default profile snapshot also reflects env-enabled=false? No: only
    # model/base_url/key env/timeout/limits for the default snapshot, and
    # invalid/corrupt state files fall back to toml without crashing.
    monkeypatch.delenv("TASK_CENTER_AI_ENABLED")
    (tmp_path / "var" / "ai-config.json").write_text("{corrupt", encoding="utf-8")
    assert load_config(path).ai.model == "toml-model"
    (tmp_path / "var" / "ai-config.json").write_text(
        '{"profiles": "not-a-table"}', encoding="utf-8"
    )
    assert load_config(path).ai.model == "toml-model"
