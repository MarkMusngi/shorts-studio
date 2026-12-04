"""OpenAI Codex CLI: `codex exec --json`, JSON Lines events.

Events (codex-rs/exec/src/exec_events.rs): thread.started {thread_id},
item.started / item.updated / item.completed {item: {id, type, ...}},
turn.completed {usage}, turn.failed {error: {message}}, error {message}.
"""

from __future__ import annotations

from src.studio.agents.base import Agent, Event, Parser, RunRequest, load_json, short

SIGN_IN_HINT = ("Codex on this PC is not signed in. Open a terminal, run: codex login  "
                "(or set OPENAI_API_KEY), then press Run again.")
_AUTH_WORDS = ("401", "unauthorized", "not logged in", "codex login", "api key")


class _CodexParser(Parser):
    def __init__(self):
        self.last_text = ""

    def parse(self, line: str) -> list[Event]:
        data = load_json(line)
        if data is None:
            return []
        if isinstance(data, Event):
            return [data]
        kind = data.get("type", "")
        if kind == "thread.started":
            return [Event("session", "Codex started", session_id=data.get("thread_id", ""))]
        if kind == "item.completed":
            return self._item(data.get("item") or {})
        if kind == "turn.completed":
            return [Event("result", short(self.last_text or "Done.", 2000))]
        if kind == "turn.failed":
            message = (data.get("error") or {}).get("message", "Codex stopped with an error.")
            return [Event("result", _hint(message), failed=True)]
        if kind == "error":
            return [Event("error", _hint(data.get("message", "")))]
        return []

    def _item(self, item: dict) -> list[Event]:
        kind = item.get("type")
        if kind == "agent_message" and item.get("text", "").strip():
            self.last_text = item["text"].strip()
            return [Event("text", self.last_text)]
        if kind == "command_execution":
            return [Event("tool", f"$ {short(item.get('command', ''))}")]
        if kind == "file_change":
            paths = ", ".join(change.get("path", "") for change in item.get("changes") or [])
            return [Event("tool", f"Edit {short(paths)}")]
        if kind == "mcp_tool_call":
            return [Event("tool", short(item.get("tool") or "tool"))]
        if kind == "error":
            return [Event("error", _hint(item.get("message", "")))]
        return []


def _hint(message: str) -> str:
    lowered = message.lower()
    return SIGN_IN_HINT if any(word in lowered for word in _AUTH_WORDS) else short(message, 2000)


class CodexAgent(Agent):
    type = "codex"
    label = "OpenAI Codex CLI"
    default_command = "codex"
    supports_resume = True
    install_hint = "Install the Codex CLI (npm install -g @openai/codex) or set its command."
    sign_in_hint = SIGN_IN_HINT

    def command(self, request: RunRequest) -> list[str]:
        # workspace-write: may edit files in the pipeline folder and run commands there
        command = [self.executable(), "exec", "--json", "--sandbox", "workspace-write",
                   "--skip-git-repo-check"]
        if self.config.model:
            command += ["--model", self.config.model]
        command += list(self.config.extra_args)
        if request.resume and request.session_id:
            command += ["resume", request.session_id]
        return command + ["-"]  # "-": read the prompt from stdin

    def parser(self) -> Parser:
        return _CodexParser()
