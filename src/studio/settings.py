"""Shorts Studio settings: config/studio.json, created with defaults on first use.

The file is personal (channels, folders, agents), so git ignores it;
config/studio.example.json shows every setting.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

from src.config import CODE_ROOT, ProjectPaths
from src.studio import agents

DEFAULT_PROMPT = CODE_ROOT / "config" / "studio_prompt.md"
# keys from before agents were pluggable; folded into agents["claude"] on load
_LEGACY = {"claude_command": "command", "model": "model", "max_budget_usd": "max_budget_usd"}


@dataclass(frozen=True)
class StudioSettings:
    # channel name -> the folder its videos are built in (relative to this project)
    pipelines: dict = field(default_factory=dict)
    agent: str = "claude"              # the default agent (a name from agents)
    agents: dict = field(default_factory=dict)          # name -> settings, over the built-ins
    channel_agents: dict = field(default_factory=dict)  # channel -> agent name
    channel_prompts: dict = field(default_factory=dict)  # channel -> extra prompt file
    script_gate: bool = True           # stop after the script for an OK
    stall_minutes: int = 20            # no output for this long = show "stalled"
    stats_refresh_minutes: int = 60
    publish_time: str = "13:05"        # default publish time of day, channel time zone
    prompt_file: str = "config/studio_prompt.md"
    theme: str = "light"               # light, dark or system


DEFAULTS = StudioSettings()


def settings_path(paths: ProjectPaths) -> Path:
    return paths.home / "config" / "studio.json"


def _migrate(data: dict) -> dict:
    legacy = {key: data.pop(key) for key in list(data) if key in _LEGACY}
    if legacy:
        claude = dict((data.get("agents") or {}).get("claude", {}))
        for old, new in _LEGACY.items():
            if old in legacy and new not in claude:
                claude[new] = legacy[old]
        data["agents"] = {**(data.get("agents") or {}), "claude": claude}
    return data


def validate(settings: StudioSettings, name: str = "studio.json") -> StudioSettings:
    for key in ("pipelines", "agents", "channel_agents", "channel_prompts"):
        if not isinstance(getattr(settings, key), dict):
            raise ValueError(f"{name}: {key} must be an object")
    if settings.theme not in ("light", "dark", "system"):
        raise ValueError(f"{name}: theme must be light, dark or system")
    known = agents.all_configs(settings.agents)
    for agent_name, values in known.items():
        agents.config_of(agent_name, values)  # raises with a clear message
    for wanted in (settings.agent, *settings.channel_agents.values()):
        if wanted not in known:
            raise ValueError(f"{name}: no agent named '{wanted}' (known: {', '.join(known)})")
    return settings


def load(paths: ProjectPaths) -> StudioSettings:
    path = settings_path(paths)
    if not path.is_file():
        save(paths, DEFAULTS)
        return DEFAULTS
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    migrated = any(key in data for key in _LEGACY)
    data = _migrate(data)
    known = {item.name for item in fields(StudioSettings)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"{path.name}: unknown setting: {', '.join(unknown)}")
    settings = validate(replace(DEFAULTS, **data), path.name)
    if migrated:
        save(paths, settings)
    return settings


def save(paths: ProjectPaths, settings: StudioSettings) -> None:
    path = settings_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings), indent=2) + "\n", encoding="utf-8")


def pipeline_dir(paths: ProjectPaths, settings: StudioSettings, channel: str) -> Path:
    folder = settings.pipelines.get(channel)
    if not folder:
        raise ValueError(f"No video pipeline is set for {channel}. Add it under \"pipelines\" "
                         f"in config/{settings_path(paths).name} (Settings → Open settings "
                         "file), e.g. \"pipelines\": {\"" + channel + "\": "
                         "\"examples/minimal-pipeline\"}, then restart the app.")
    return (paths.home / folder).resolve()


def _resolve(paths: ProjectPaths, text: str) -> Path:
    path = Path(text)
    return path if path.is_absolute() else paths.home / path


def prompt_path(paths: ProjectPaths, settings: StudioSettings) -> Path:
    return _resolve(paths, settings.prompt_file)


def full_prompt(paths: ProjectPaths, settings: StudioSettings, channel: str) -> str:
    """The standard prompt plus the channel's own notes, if it has any."""
    text = prompt_path(paths, settings).read_text(encoding="utf-8").strip()
    extra = settings.channel_prompts.get(channel)
    if extra:
        text += "\n\n" + _resolve(paths, extra).read_text(encoding="utf-8").strip()
    return text


def agent_name(settings: StudioSettings, channel: str, project_agent: str = "") -> str:
    """The project's own agent if it has one, else the channel's, else the default."""
    known = agents.all_configs(settings.agents)
    for name in (project_agent, settings.channel_agents.get(channel, ""), settings.agent):
        if name and name in known:
            return name
    return "claude"


def agent_for(settings: StudioSettings, channel: str, project_agent: str = "") -> agents.Agent:
    return agents.make(agent_name(settings, channel, project_agent), settings.agents)
