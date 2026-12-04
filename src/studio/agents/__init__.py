"""Pluggable coding agents. Pick one in config/studio.json → "agent".

Built in: claude (Claude Code), codex (OpenAI Codex CLI), gemini (Gemini CLI) and
command (any program, from a command line template). To add a new kind, subclass
Agent in a module here and register it in TYPES.
"""

from __future__ import annotations

import re

from src.studio.agents.base import Agent, AgentConfig, Event, Parser, RunRequest
from src.studio.agents.claude import ClaudeAgent
from src.studio.agents.codex import CodexAgent
from src.studio.agents.command import CommandAgent
from src.studio.agents.gemini import GeminiAgent

TYPES: dict[str, type[Agent]] = {
    agent.type: agent for agent in (ClaudeAgent, CodexAgent, GeminiAgent, CommandAgent)}

# what config/studio.json starts with; a user's "agents" entries are merged over these
BUILT_IN = {
    "claude": {"type": "claude", "command": "claude", "model": "", "max_budget_usd": 15.0},
    "codex": {"type": "codex", "command": "codex", "model": ""},
    "gemini": {"type": "gemini", "command": "gemini", "model": ""},
}

_FIELDS = ("type", "command", "model", "max_budget_usd", "args", "extra_args", "allowed_tools")
_TOOL = re.compile(r"^[A-Za-z0-9_*().:/ -]+$")


def config_of(name: str, data: dict) -> AgentConfig:
    unknown = sorted(set(data) - set(_FIELDS))
    if unknown:
        raise ValueError(f"agent '{name}': unknown setting: {', '.join(unknown)}")
    kind = data.get("type") or (name if name in TYPES else "")
    if kind not in TYPES:
        raise ValueError(f"agent '{name}': type must be one of {', '.join(TYPES)}")
    for key in ("args", "extra_args", "allowed_tools"):
        value = data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"agent '{name}': {key} must be a list of strings")
    tools = data.get("allowed_tools", [])
    if tools and kind != "claude":
        raise ValueError(f"agent '{name}': allowed_tools is for Claude Code only; other agents "
                         "use their own MCP and approval settings")
    for tool in tools:
        if "," in tool or not _TOOL.match(tool):
            raise ValueError(f"agent '{name}': allowed_tools entry {tool!r} is not a tool name "
                             "(one per entry, e.g. \"mcp__blender\")")
    budget = data.get("max_budget_usd", 15.0)
    if not isinstance(budget, (int, float)) or not 0 < float(budget) <= 200:
        raise ValueError(f"agent '{name}': max_budget_usd must be between 0 and 200")
    return AgentConfig(name=name, type=kind, command=str(data.get("command", "")),
                       model=str(data.get("model", "")), max_budget_usd=float(budget),
                       args=tuple(data.get("args", [])),
                       extra_args=tuple(data.get("extra_args", [])),
                       allowed_tools=tuple(tools))


def all_configs(user: dict) -> dict[str, dict]:
    """Built-in agents with the user's entries merged over them."""
    merged = {name: dict(values) for name, values in BUILT_IN.items()}
    for name, values in (user or {}).items():
        merged[name] = {**merged.get(name, {}), **values}
    return merged


def make(name: str, user: dict) -> Agent:
    configs = all_configs(user)
    if name not in configs:
        raise ValueError(f"No agent named '{name}'. Known: {', '.join(configs)}.")
    config = config_of(name, configs[name])
    return TYPES[config.type](config)


__all__ = ["Agent", "AgentConfig", "Event", "Parser", "RunRequest", "TYPES", "BUILT_IN",
           "all_configs", "config_of", "make"]
