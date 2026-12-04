"""What every agent adapter provides, and the events the window understands.

An adapter knows three things about one coding agent: how to start it, how to read
its output, and whether it can continue an earlier conversation. Everything else
(the prompt, the project folder, studio.json) is shared by all agents; see
docs/AGENT_CONTRACT.md.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Event:
    kind: str           # session, text, tool, result, error, log
    text: str = ""
    session_id: str = ""
    cost_usd: float | None = None
    failed: bool = False


@dataclass(frozen=True)
class RunRequest:
    """Everything an adapter may need to build its command."""
    session_id: str          # "" when the agent picks its own
    resume: bool             # continue session_id instead of starting fresh
    pipeline: Path           # the working folder
    project: str = ""        # project folder, relative to the pipeline
    prompt_file: Path | None = None  # the prompt, also written to a file


@dataclass(frozen=True)
class AgentConfig:
    """One entry of "agents" in config/studio.json."""
    name: str
    type: str                     # claude, codex, gemini or command
    command: str = ""             # executable; "" = the type's usual name
    model: str = ""
    max_budget_usd: float = 15.0  # only agents that can enforce it use it
    args: tuple[str, ...] = ()    # command type: the full command line template
    extra_args: tuple[str, ...] = field(default_factory=tuple)  # appended as-is
    # Claude only: tools allowed on top of the file and shell tools, e.g. "mcp__blender"
    allowed_tools: tuple[str, ...] = ()


def short(value, limit: int = 140) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def describe_tool(name: str, data: dict) -> str:
    if name.lower() in ("bash", "shell", "run_shell_command"):
        return f"$ {short(data.get('command', ''))}"
    for key in ("file_path", "path", "absolute_path", "pattern"):
        if key in data:
            return f"{name} {short(data[key])}"
    return name


def load_json(line: str) -> dict | None | Event:
    """A JSON object, None for a blank line, or a log event for plain text."""
    line = line.strip()
    if not line:
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return Event("log", short(line, 300))
    return data if isinstance(data, dict) else None


class Parser:
    """Turns an agent's output, one line at a time, into events."""

    def parse(self, line: str) -> list[Event]:
        raise NotImplementedError

    def finish(self, exit_code: int, saw_result: bool) -> list[Event]:
        """Events to add when the process ends."""
        if saw_result:
            return []
        return [Event("result", f"The agent exited (code {exit_code}) without a result. "
                      "See the run log.", failed=True)]


class Agent:
    """Base class: subclasses set the class attributes and build the command."""

    type = ""
    label = ""
    default_command = ""
    supports_resume = False
    picks_session_id = False   # True: the app chooses the ID (Claude's --session-id)
    enforces_budget = False
    install_hint = ""
    sign_in_hint = ""

    def __init__(self, config: AgentConfig):
        self.config = config

    @property
    def name(self) -> str:
        return self.config.name

    def executable(self) -> str:
        wanted = self.config.command or self.default_command
        found = shutil.which(wanted)
        if not found:
            raise FileNotFoundError(f"'{wanted}' was not found. {self.install_hint}".strip())
        return found

    def command(self, request: RunRequest) -> list[str]:
        raise NotImplementedError

    def parser(self) -> Parser:
        raise NotImplementedError

    def stdin_prompt(self) -> bool:
        """False when the prompt reaches the agent through {prompt_file} instead."""
        return True
