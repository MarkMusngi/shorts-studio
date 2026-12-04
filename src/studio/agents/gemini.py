"""Google Gemini CLI: headless mode with `--output-format stream-json`.

Events (packages/core/src/output/types.ts): init {session_id, model},
message {role, content, delta?}, tool_use {tool_name, parameters},
tool_result {status}, error {message}, result {status, error?, stats}.
"""

from __future__ import annotations

from src.studio.agents.base import (Agent, Event, Parser, RunRequest, describe_tool,
                                    load_json, short)

SIGN_IN_HINT = ("Gemini CLI on this PC is not signed in. Open a terminal, run: gemini  "
                "and sign in (or set GEMINI_API_KEY), then press Run again.")
_AUTH_WORDS = ("auth", "api key", "login", "credentials", "401", "403")


class _GeminiParser(Parser):
    def __init__(self):
        self.buffer = ""      # streamed message chunks, shown as one paragraph
        self.last_text = ""

    def _flush(self) -> list[Event]:
        text, self.buffer = self.buffer.strip(), ""
        if not text:
            return []
        self.last_text = text
        return [Event("text", text)]

    def parse(self, line: str) -> list[Event]:
        data = load_json(line)
        if data is None:
            return []
        if isinstance(data, Event):
            return [data]
        kind = data.get("type", "")
        if kind == "message":
            if data.get("role") != "assistant":
                return []
            if data.get("delta"):
                self.buffer += data.get("content", "")
                return []
            self.buffer += data.get("content", "")
            return self._flush()
        events = self._flush()
        if kind == "init":
            events.append(Event("session", "Gemini started",
                                session_id=data.get("session_id", "")))
        elif kind == "tool_use":
            events.append(Event("tool", describe_tool(data.get("tool_name", "tool"),
                                                      data.get("parameters") or {})))
        elif kind == "error":
            events.append(Event("error", _hint(data.get("message", ""))))
        elif kind == "result":
            failed = data.get("status") == "error"
            message = (data.get("error") or {}).get("message", "") if failed else ""
            text = _hint(message) if message else (self.last_text or
                                                   ("Gemini stopped with an error."
                                                    if failed else "Done."))
            events.append(Event("result", short(text, 2000), failed=failed))
        return events

    def finish(self, exit_code: int, saw_result: bool) -> list[Event]:
        events = self._flush()
        if not saw_result:
            # exit codes: 0 success, 1 error, 42 input error, 53 turn limit
            events.append(Event("result", self.last_text or "Done.") if exit_code == 0 else
                          Event("result", f"Gemini exited with code {exit_code}. See the "
                                "run log.", failed=True))
        return events


def _hint(message: str) -> str:
    lowered = message.lower()
    return SIGN_IN_HINT if any(word in lowered for word in _AUTH_WORDS) else short(message, 2000)


class GeminiAgent(Agent):
    type = "gemini"
    label = "Google Gemini CLI"
    default_command = "gemini"
    supports_resume = True
    install_hint = "Install the Gemini CLI (npm install -g @google/gemini-cli) or set its command."
    sign_in_hint = SIGN_IN_HINT

    def command(self, request: RunRequest) -> list[str]:
        # yolo: approve every tool call; the prompt arrives on stdin (headless mode)
        command = [self.executable(), "--output-format", "stream-json",
                   "--approval-mode", "yolo"]
        if self.config.model:
            command += ["--model", self.config.model]
        if request.resume and request.session_id:
            command += ["--resume", request.session_id]
        return command + list(self.config.extra_args)

    def parser(self) -> Parser:
        return _GeminiParser()
