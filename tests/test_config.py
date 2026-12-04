import json
import os

import pytest

from src import config
from src.config import ConfigError, ProjectPaths, load_env_file, load_settings

SHIPPED = config.CODE_ROOT / "config" / "settings.json"


def write_settings(folder, **changes):
    data = json.loads(SHIPPED.read_text(encoding="utf-8"))
    data.update(changes)
    path = folder / "settings.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_shipped_settings_are_valid():
    settings = load_settings(SHIPPED)
    assert settings.timezone == "Asia/Manila"
    assert settings.upload_times == ("12:00", "18:00", "21:00")
    assert settings.max_uploads_per_day == 3
    assert settings.auto_upload is True
    assert settings.thumbnail_delay_minutes == 10


def test_upload_times_are_sorted(tmp_path):
    path = write_settings(tmp_path, upload_times=["21:00", "09:30"])
    assert load_settings(path).upload_times == ("09:30", "21:00")


@pytest.mark.parametrize("changes", [
    {"timezone": "Asia/Nowhere"},
    {"upload_times": []},
    {"upload_times": ["25:00"]},
    {"upload_times": ["9:00"]},
    {"upload_times": ["12:00", "12:00"]},
    {"upload_times": "12:00"},
    {"max_uploads_per_day": 0},
    {"max_uploads_per_day": 101},
    {"max_uploads_per_day": True},
    {"auto_upload": "yes"},
    {"log_level": "LOUD"},
    {"retry_base_seconds": 600, "retry_max_seconds": 60},
    {"surprise": 1},
    {"thumbnail_delay_minutes": -1},
])
def test_invalid_settings_are_rejected(tmp_path, changes):
    with pytest.raises(ConfigError):
        load_settings(write_settings(tmp_path, **changes))


def test_missing_setting_is_named(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ConfigError, match="missing setting: timezone"):
        load_settings(path)


@pytest.mark.parametrize("content", ["", "{", "[]"])
def test_broken_file_is_rejected(tmp_path, content):
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(path)


def test_absent_file_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "nothing.json")


def test_utf8_bom_from_windows_editors_is_accepted(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(SHIPPED.read_text(encoding="utf-8"), encoding="utf-8-sig")
    assert load_settings(path).timezone == "Asia/Manila"


def test_log_level_variable_overrides_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AIYT_LOG_LEVEL", "debug")
    assert load_settings(write_settings(tmp_path)).log_level == "DEBUG"


def test_env_file_does_not_override_real_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("AIYT_LOG_LEVEL", "ERROR")
    env = tmp_path / ".env"
    env.write_text("AIYT_LOG_LEVEL=DEBUG\nAIYT_HOME=C:\\data\nOTHER=1\n", encoding="utf-8")
    load_env_file(env)
    assert os.environ["AIYT_LOG_LEVEL"] == "ERROR"
    assert os.environ["AIYT_HOME"] == "C:\\data"
    assert "OTHER" not in os.environ


def test_home_variable_moves_the_data_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("AIYT_HOME", str(tmp_path))
    assert config.project_paths().home == tmp_path.resolve()


def test_create_directories_is_repeatable(tmp_path):
    paths = ProjectPaths(tmp_path)
    paths.create_directories()
    paths.create_directories()
    assert all(directory.is_dir() for directory in paths.directories())
    assert not paths.database.exists()
