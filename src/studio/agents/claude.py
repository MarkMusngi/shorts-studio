"""Claude Code: `claude -p` with its stream-json output."""

from __future__ import annotations

from src.studio.agents.base import (Agent, Event, Parser, RunRequest, describe_tool,
                                    load_json, short)

ALLOWED_TOOLS = "Bash,Read,Write,Edit,Glob,Grep"
# best-effort fences; the prompt also forbids these, and the uploader only takes
# files the person approved in the app
DISALLOWED_TOOLS = ",".join((
    "Read(**/credentials/**)", "Read(**/.env)", "Read(**/client_secret*)",
    "Edit(**/credentials/**)", "Write(**/credentials/**)",
    "Bash(*credentials*)", "Bash(*client_secret*)", "Bash(*.dpapi*)",
    "Bash(*src.main*)", "Bash(*googleapiclient*)", "Bash(*youtube.com/upload*)",
))
SIGN_IN_HINT = ("Claude Code on this PC is not signed in. Open a terminal, run: claude  "
                "then type /login, finish in the browser, close it and press Run again.")


def build_command(executable: str, session_id: str, resume: bool, budget: float,
                  model: str = "", extra_tools: tuple[str, ...] = ()) -> list[str]:
    allowed = ",".join((ALLOWED_TOOLS, *extra_tools))
    command = [executable, "-p", "--output-format", "stream-json", "--verbose",
               "--max-budget-usd", f"{budget:g}", "--permission-mode", "dontAsk",
               "--allowedTools", allowed, "--disallowedTools", DISALLOWED_TOOLS]
    if model:
        command += ["--model", model]
    command += ["--resume", session_id] if resume else ["--session-id", session_id]
    return command


def parse_line(line: str) -> list[Event]:
    """One line of stream-json output -> zero or more events."""
    data = load_json(line)
    if data is None:
        return []
    if isinstance(data, Event):
        return [data]
    kind = data.get("type")
    session = data.get("session_id", "")
    if kind == "system" and data.get("subtype") == "init":
        return [Event("session", "Claude started", session_id=session)]
    if kind == "assistant":
        events = []
        for item in (data.get("message") or {}).get("content") or []:
            if item.get("type") == "text" and item.get("text", "").strip():
                text = item["text"].strip()
                if "Failed to authenticate" in text or "OAuth session expired" in text:
                    events.append(Event("error", SIGN_IN_HINT, failed=True))
                else:
                    events.append(Event("text", text, session_id=session))
            elif item.get("type") == "tool_use":
                events.append(Event("tool", describe_tool(
                    item.get("name", "tool"), item.get("input") or {})))
        return events
    if kind == "result" or "total_cost_usd" in data:
        failed = bool(data.get("is_error")) or data.get("terminal_reason") == "api_error"
        text = data.get("result") or ("Claude stopped with an error." if failed else "Done.")
        if data.get("subtype") == "error_max_budget_usd":
            text, failed = "Stopped: the budget for this run was used up.", True
        return [Event("result", short(text, 2000), session_id=session,
                      cost_usd=data.get("total_cost_usd"), failed=failed)]
    return []


class _ClaudeParser(Parser):
    def parse(self, line: str) -> list[Event]:
        return parse_line(line)


class ClaudeAgent(Agent):
    type = "claude"
    label = "Claude Code"
    default_command = "claude"
    supports_resume = True
    picks_session_id = True
    enforces_budget = True
    install_hint = ("Install Claude Code (npm install -g @anthropic-ai/claude-code) or set "
                    "its command in Settings.")
    sign_in_hint = SIGN_IN_HINT

    def command(self, request: RunRequest) -> list[str]:
        command = build_command(self.executable(), request.session_id, request.resume,
                                float(self.config.max_budget_usd), self.config.model,
                                self.config.allowed_tools)
        return command + list(self.config.extra_args)

    def parser(self) -> Parser:
        return _ClaudeParser()
