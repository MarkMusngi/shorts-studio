"""Project paths, validated settings and the list of channels.

config/settings.json holds the defaults for everything. Each channel has its own
folder under channels/ with a channel.json that may override the schedule.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, fields, replace
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CODE_ROOT = Path(__file__).resolve().parent.parent
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# Windows cannot use these as folder names
_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(10)),
                   *(f"lpt{n}" for n in range(10))}

# name -> (lowest, highest) allowed value
_INTEGER_RANGES = {
    "max_uploads_per_day": (1, 100),  # the API allows 100 video uploads a day
    "min_publish_lead_minutes": (15, 10080),
    "thumbnail_delay_minutes": (0, 1440),
    "file_stable_seconds": (5, 3600),
    "rescan_interval_seconds": (30, 86400),
    "max_retries": (0, 50),
    "retry_base_seconds": (1, 3600),
    "retry_max_seconds": (1, 86400),
    "upload_chunk_mb": (1, 256),
    "log_max_mb": (1, 1024),
    "log_backups": (0, 100),
}

# settings a channel.json may override
CHANNEL_OVERRIDES = (
    "timezone", "upload_times", "max_uploads_per_day", "auto_upload",
    "min_publish_lead_minutes", "thumbnail_delay_minutes", "shorts_only",
    "require_approval", "upload_at_once",
)

# settings that may be left out of settings.json, with their default
OPTIONAL_SETTINGS = {"require_approval": False, "upload_at_once": False}


class ConfigError(ValueError):
    """A settings file is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    timezone: str
    upload_times: tuple[str, ...]
    max_uploads_per_day: int
    auto_upload: bool
    shorts_only: bool
    min_publish_lead_minutes: int
    thumbnail_delay_minutes: int
    file_stable_seconds: int
    rescan_interval_seconds: int
    max_retries: int
    retry_base_seconds: int
    retry_max_seconds: int
    upload_chunk_mb: int
    log_level: str
    log_max_mb: int
    log_backups: int
    # only videos approved in Shorts Studio (by file hash) may be queued
    require_approval: bool = False
    # a running uploader uploads waiting videos at once instead of at upload_times
    upload_at_once: bool = False

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class ChannelPaths:
    home: Path
    name: str

    @property
    def root(self) -> Path:
        return self.home / "channels" / self.name

    @property
    def config(self) -> Path:
        return self.root / "channel.json"

    @property
    def videos(self) -> Path:
        return self.root / "input" / "videos"

    @property
    def thumbnails(self) -> Path:
        return self.root / "input" / "thumbnails"

    @property
    def metadata(self) -> Path:
        return self.root / "input" / "metadata"

    @property
    def uploaded(self) -> Path:
        return self.root / "uploaded"

    @property
    def failed(self) -> Path:
        return self.root / "failed"

    @property
    def credentials(self) -> Path:
        return self.home / "credentials" / self.name

    @property
    def shared_credentials(self) -> Path:
        return self.home / "credentials"

    def directories(self) -> tuple[Path, ...]:
        return (self.videos, self.thumbnails, self.metadata, self.uploaded,
                self.failed, self.credentials)

    def create_directories(self) -> None:
        for directory in self.directories():
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class ProjectPaths:
    home: Path

    @property
    def channels(self) -> Path:
        return self.home / "channels"

    @property
    def credentials(self) -> Path:
        return self.home / "credentials"

    @property
    def database(self) -> Path:
        return self.home / "database" / "uploads.db"

    @property
    def lock(self) -> Path:
        return self.home / "database" / "worker.lock"

    @property
    def logs(self) -> Path:
        return self.home / "logs"

    @property
    def settings(self) -> Path:
        return self.home / "config" / "settings.json"

    def channel(self, name: str) -> ChannelPaths:
        return ChannelPaths(self.home, name)

    def directories(self) -> tuple[Path, ...]:
        return (self.channels, self.credentials, self.database.parent, self.logs)

    def create_directories(self) -> None:
        for directory in self.directories():
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class Channel:
    name: str
    channel_id: str  # "" skips the wrong-channel check
    enabled: bool
    settings: Settings  # the defaults with this channel's overrides applied
    paths: ChannelPaths


def load_env_file(path: Path) -> None:
    """Read AIYT_* lines from a .env file without overriding real variables."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.strip().partition("=")
        name = name.strip()
        if separator and name.startswith("AIYT_"):
            os.environ.setdefault(name, value.strip().strip('"'))


def project_paths() -> ProjectPaths:
    if not os.environ.get("AIYT_SKIP_ENV_FILE"):  # set by the tests
        load_env_file(CODE_ROOT / ".env")
    home = os.environ.get("AIYT_HOME")
    return ProjectPaths(Path(home).expanduser().resolve() if home else CODE_ROOT)


def _read_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"Settings file not found: {path}") from None
    except (OSError, ValueError) as error:
        raise ConfigError(f"Settings file is not valid JSON: {path}: {error}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"Settings must be a JSON object: {path}")
    return data


def load_settings(path: Path) -> Settings:
    """Load and validate settings.json; every problem is reported at once."""
    data = {**OPTIONAL_SETTINGS, **_read_object(path)}
    level = os.environ.get("AIYT_LOG_LEVEL")
    if level:
        data = {**data, "log_level": level.upper()}

    expected = {field.name for field in fields(Settings)}
    problems = [f"missing setting: {name}" for name in sorted(expected - data.keys())]
    problems += [f"unknown setting: {name}" for name in sorted(data.keys() - expected)]
    problems = problems or _check_values(data)
    if problems:
        raise ConfigError("; ".join(problems))
    return Settings(**{**data, "upload_times": tuple(sorted(data["upload_times"]))})


def check_channel_name(name: str) -> None:
    if not _CHANNEL_NAME.match(name) or name in _RESERVED_NAMES:
        raise ConfigError(
            f"{name!r} is not a usable channel name. Use up to 40 lower-case "
            "letters, digits, - and _, starting with a letter or digit.")


def _check_channel_id(value) -> None:
    if not isinstance(value, str) or (value and not _CHANNEL_ID.match(value)):
        raise ConfigError('channel_id must be "" or a channel ID starting with UC')


def channel_names(paths: ProjectPaths) -> list[str]:
    """Every folder under channels/ that has a channel.json."""
    if not paths.channels.is_dir():
        return []
    return sorted(folder.name for folder in paths.channels.iterdir()
                  if (folder / "channel.json").is_file())


def load_channel(paths: ProjectPaths, name: str, defaults: Settings) -> Channel:
    check_channel_name(name)
    channel_paths = paths.channel(name)
    if not channel_paths.config.is_file():
        known = ", ".join(channel_names(paths)) or "none yet"
        raise ConfigError(f"There is no channel {name!r}. Channels: {known}")
    data = _read_object(channel_paths.config)
    unknown = sorted(data.keys() - {"channel_id", "enabled", *CHANNEL_OVERRIDES})
    if unknown:
        raise ConfigError(f"channel {name}: unknown setting: {', '.join(unknown)}")

    enabled = data.get("enabled", True)
    channel_id = data.get("channel_id", "")
    merged = {field.name: getattr(defaults, field.name) for field in fields(Settings)}
    merged["upload_times"] = list(defaults.upload_times)
    merged.update({key: data[key] for key in CHANNEL_OVERRIDES if key in data})
    try:
        _check_channel_id(channel_id)
        if type(enabled) is not bool:
            raise ConfigError("enabled must be true or false")
        problems = _check_values(merged)
        if problems:
            raise ConfigError("; ".join(problems))
    except ConfigError as error:
        raise ConfigError(f"channel {name}: {error}") from None
    settings = replace(defaults, **{
        **merged, "upload_times": tuple(sorted(merged["upload_times"]))})
    return Channel(name, channel_id, enabled, settings, channel_paths)


def add_channel(paths: ProjectPaths, name: str, channel_id: str = "") -> ChannelPaths:
    """Create a channel's folders and channel.json. Never overwrites one."""
    check_channel_name(name)
    _check_channel_id(channel_id)
    channel_paths = paths.channel(name)
    if channel_paths.config.exists():
        raise ConfigError(f"Channel {name!r} already exists.")
    taken = {other for other in channel_names(paths) if channel_id and
             _read_channel_id(paths.channel(other).config) == channel_id}
    if taken:
        raise ConfigError(f"That channel ID already belongs to {', '.join(taken)}.")
    channel_paths.create_directories()
    channel_paths.config.write_text(
        json.dumps({"channel_id": channel_id, "enabled": True}, indent=2) + "\n",
        encoding="utf-8")
    return channel_paths


def _read_channel_id(path: Path) -> str | None:
    try:
        return _read_object(path).get("channel_id")
    except ConfigError:
        return None


def _check_values(data: dict) -> list[str]:
    problems = []
    for name, (low, high) in _INTEGER_RANGES.items():
        value = data[name]
        # bool is a subclass of int, so it has to be excluded explicitly
        if type(value) is not int or not low <= value <= high:
            problems.append(f"{name} must be a whole number from {low} to {high}")

    for name in ("auto_upload", "shorts_only", "require_approval", "upload_at_once"):
        if type(data[name]) is not bool:
            problems.append(f"{name} must be true or false")
    if data["log_level"] not in LOG_LEVELS:
        problems.append(f"log_level must be one of {', '.join(LOG_LEVELS)}")

    times = data["upload_times"]
    if (not isinstance(times, list) or not times
            or not all(isinstance(t, str) and _TIME.match(t) for t in times)):
        problems.append('upload_times must be a list of 24-hour times such as "18:00"')
    elif len(set(times)) != len(times):
        problems.append("upload_times must not repeat a time")

    try:
        ZoneInfo(data["timezone"])
    except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
        problems.append(
            f"timezone {data['timezone']!r} is unknown "
            "(on Windows this also happens when the tzdata package is not installed)"
        )

    if not problems and data["retry_base_seconds"] > data["retry_max_seconds"]:
        problems.append("retry_base_seconds must not exceed retry_max_seconds")
    return problems
