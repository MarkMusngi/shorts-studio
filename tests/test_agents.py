"""Agent adapters: commands, output parsing, and a fake agent run end to end."""

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from src.studio import agents, pipeline, runner
from src.studio.agents import RunRequest
from src.studio.store import StudioStore

PIPE = Path("C:/pipe")


def _which(monkeypatch, found=True):
    monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}" if found else None)


def _parse(agent, lines):
    parser = agent.parser()
    events = [event for line in lines for event in parser.parse(json.dumps(line))]
    return parser, events


def _wait(run, seconds=20):
    deadline = time.monotonic() + seconds
    while not run.finished and time.monotonic() < deadline:
        time.sleep(0.05)
    events = []
    while not run.events.empty():
        events.append(run.events.get())
    return events


# ------------------------------------------------------------------ registry ---
def test_built_in_agents_and_user_entries_merge():
    configs = agents.all_configs({"codex": {"model": "gpt-x"},
                                  "mine": {"type": "command", "args": ["mine", "{prompt_file}"]}})
    assert {"claude", "codex", "gemini", "mine"} <= set(configs)
    assert configs["codex"] == {"type": "codex", "command": "codex", "model": "gpt-x"}
    assert agents.make("mine", configs).type == "command"


@pytest.mark.parametrize("entry, message", [
    ({"type": "robot"}, "type must be one of"),
    ({"type": "command", "args": "my-agent"}, "args must be a list"),
    ({"type": "claude", "max_budget_usd": 0}, "max_budget_usd"),
    ({"type": "claude", "colour": "red"}, "unknown setting: colour"),
])
def test_bad_agent_settings_are_explained(entry, message):
    with pytest.raises(ValueError, match=message):
        agents.make("x", {"x": entry})


def test_missing_executable_says_how_to_install(monkeypatch):
    _which(monkeypatch, found=False)
    with pytest.raises(FileNotFoundError, match="npm install -g @openai/codex"):
        agents.make("codex", {}).command(RunRequest("", False, PIPE))


# -------------------------------------------------------------------- claude ---
def test_claude_command_keeps_budget_and_fences(monkeypatch):
    _which(monkeypatch)
    agent = agents.make("claude", {"claude": {"max_budget_usd": 4, "model": "opus"}})
    command = agent.command(RunRequest("id1", True, PIPE))
    assert command[command.index("--resume") + 1] == "id1"
    assert command[command.index("--max-budget-usd") + 1] == "4"
    assert "--disallowedTools" in command and agent.enforces_budget and agent.picks_session_id


def test_claude_can_be_allowed_extra_tools_such_as_mcp(monkeypatch):
    _which(monkeypatch)
    agent = agents.make("claude", {"claude": {"allowed_tools": ["mcp__blender", "Skill"]}})
    command = agent.command(RunRequest("id1", False, PIPE))
    allowed = command[command.index("--allowedTools") + 1].split(",")
    assert allowed[:6] == ["Bash", "Read", "Write", "Edit", "Glob", "Grep"]
    assert allowed[6:] == ["mcp__blender", "Skill"]
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    plain = agents.make("claude", {}).command(RunRequest("id1", False, PIPE))
    assert "mcp__" not in plain[plain.index("--allowedTools") + 1]


@pytest.mark.parametrize("entry, message", [
    ({"type": "codex", "allowed_tools": ["mcp__blender"]}, "Claude Code only"),
    ({"type": "claude", "allowed_tools": ["mcp__a,Bash"]}, "is not a tool name"),
    ({"type": "claude", "allowed_tools": "mcp__blender"}, "must be a list"),
])
def test_allowed_tools_are_checked(entry, message):
    with pytest.raises(ValueError, match=message):
        agents.make("x", {"x": entry})


# --------------------------------------------------------------------- codex ---
def test_codex_command_new_and_resumed(monkeypatch):
    _which(monkeypatch)
    agent = agents.make("codex", {"codex": {"model": "gpt-5"}})
    new = agent.command(RunRequest("", False, PIPE))
    assert new[:4] == ["/bin/codex", "exec", "--json", "--sandbox"]
    assert new[-1] == "-" and "resume" not in new and new[new.index("--model") + 1] == "gpt-5"
    again = agent.command(RunRequest("thread-9", True, PIPE))
    assert again[-3:] == ["resume", "thread-9", "-"]


def test_codex_events_become_steps():
    agent = agents.make("codex", {})
    parser, events = _parse(agent, [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "1", "type": "reasoning", "text": "hmm"}},
        {"type": "item.completed", "item": {"id": "2", "type": "command_execution",
                                            "command": "node render.mjs", "status": "completed"}},
        {"type": "item.completed", "item": {"id": "3", "type": "file_change",
                                            "changes": [{"path": "SCRIPT.md", "kind": "add"}]}},
        {"type": "item.completed", "item": {"id": "4", "type": "agent_message",
                                            "text": "Script written."}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 2}},
    ])
    assert [(e.kind, e.text) for e in events] == [
        ("session", "Codex started"), ("tool", "$ node render.mjs"), ("tool", "Edit SCRIPT.md"),
        ("text", "Script written."), ("result", "Script written.")]
    assert events[0].session_id == "t1" and not events[-1].failed
    assert parser.finish(0, True) == []


def test_codex_failure_and_sign_in():
    agent = agents.make("codex", {})
    _, events = _parse(agent, [{"type": "turn.failed", "error": {"message": "401 Unauthorized"}}])
    assert events[0].failed and "codex login" in events[0].text


# -------------------------------------------------------------------- gemini ---
def test_gemini_command(monkeypatch):
    _which(monkeypatch)
    agent = agents.make("gemini", {"gemini": {"model": "pro"}})
    command = agent.command(RunRequest("s5", True, PIPE))
    assert command[command.index("--output-format") + 1] == "stream-json"
    assert command[command.index("--approval-mode") + 1] == "yolo"
    assert command[command.index("--resume") + 1] == "s5"
    assert "--resume" not in agent.command(RunRequest("", False, PIPE))


def test_gemini_streamed_chunks_are_joined():
    agent = agents.make("gemini", {})
    _, events = _parse(agent, [
        {"type": "init", "session_id": "g1", "model": "pro"},
        {"type": "message", "role": "user", "content": "the prompt"},
        {"type": "message", "role": "assistant", "content": "Writing ", "delta": True},
        {"type": "message", "role": "assistant", "content": "the script.", "delta": True},
        {"type": "tool_use", "tool_name": "write_file", "parameters": {"file_path": "SCRIPT.md"}},
        {"type": "tool_result", "status": "success"},
        {"type": "result", "status": "success", "stats": {}},
    ])
    assert [(e.kind, e.text) for e in events] == [
        ("session", "Gemini started"), ("text", "Writing the script."),
        ("tool", "write_file SCRIPT.md"), ("result", "Writing the script.")]
    assert events[0].session_id == "g1"


def test_gemini_error_result_and_exit_without_result():
    agent = agents.make("gemini", {})
    parser, events = _parse(agent, [{"type": "result", "status": "error",
                                     "error": {"type": "x", "message": "quota exceeded"}}])
    assert events[0].failed and events[0].text == "quota exceeded"
    assert agent.parser().finish(53, False)[0].failed


# ------------------------------------------------------------------- command ---
def test_command_template_fills_placeholders(monkeypatch, tmp_path):
    _which(monkeypatch)
    agent = agents.make("mine", {"mine": {
        "type": "command", "model": "m1",
        "args": ["mine", "--prompt", "{prompt_file}", "--in", "{pipeline}/{project}", "-m", "{model}"]}})
    command = agent.command(RunRequest("", False, tmp_path, "scripts/01_x", tmp_path / "p.md"))
    assert command == ["/bin/mine", "--prompt", str(tmp_path / "p.md"), "--in",
                       f"{tmp_path}/scripts/01_x", "-m", "m1"]
    assert not agent.stdin_prompt()
    stdin = agents.make("s", {"s": {"type": "command", "args": ["mine"]}})
    assert stdin.stdin_prompt() and not stdin.supports_resume


def test_command_agent_needs_args():
    with pytest.raises(ValueError, match="needs \"args\""):
        agents.make("x", {"x": {"type": "command"}}).command(RunRequest("", False, PIPE))


def test_any_cli_agent_runs_end_to_end(tmp_path):
    """A stand-in agent: reads the prompt file, writes studio.json, exits 0."""
    fake = tmp_path / "fake_agent.py"
    fake.write_text(
        "import json, sys, pathlib\n"
        "prompt = pathlib.Path(sys.argv[1]).read_text()\n"
        "folder = pathlib.Path(sys.argv[2])\n"
        "folder.mkdir(parents=True, exist_ok=True)\n"
        "(folder / 'SCRIPT.md').write_text('# Rain')\n"
        "(folder / 'studio.json').write_text(json.dumps({'stage': 'script'}))\n"
        "print('read', len(prompt), 'characters')\n"
        "print('script written')\n", encoding="utf-8")
    agent = agents.make("fake", {"fake": {"type": "command", "args": [
        sys.executable, str(fake), "{prompt_file}", "{pipeline}/{project}"]}})
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("Make a video about rain", encoding="utf-8")
    command = agent.command(RunRequest("", False, tmp_path, "scripts/01_rain", prompt_file))
    run = runner.AgentRun(command, tmp_path, "unused", tmp_path / "log.txt", agent.parser(),
                          agent.stdin_prompt())
    run.start()
    events = _wait(run)
    assert [(e.kind, e.text) for e in events] == [
        ("text", "read 23 characters"), ("text", "script written"),
        ("result", "script written")]
    assert json.loads((tmp_path / "scripts/01_rain/studio.json").read_text())["stage"] == "script"


def test_failing_cli_agent_reports_its_exit_code(tmp_path):
    agent = agents.make("bad", {"bad": {"type": "command", "args": [
        sys.executable, "-c", "import sys; print('no key'); sys.exit(3)"]}})
    run = runner.AgentRun(agent.command(RunRequest("", False, tmp_path)), tmp_path, "",
                          tmp_path / "log.txt", agent.parser(), agent.stdin_prompt())
    run.start()
    last = _wait(run)[-1]
    assert last.failed and "code 3" in last.text and "no key" in last.text


# ------------------------------------------------------------- follow-ups ---
def test_follow_up_for_an_agent_without_memory_is_self_contained(tmp_path):
    with StudioStore(tmp_path / "s.db") as store:
        project = store.add_project("chess", "Rain", "rain falls up")
        project = store.update_project(project.id, folder="scripts/01_rain", agent="mine")
    assert project.agent == "mine"
    text = pipeline.standalone_message("STANDARD PROMPT", project, "use blue",
                                       pipeline.changes_message("make it shorter"))
    for part in ("STANDARD PROMPT", "scripts/01_rain", "rain falls up", "use blue",
                 "read SCRIPT.md, LOG.md and studio.json", "make it shorter"):
        assert part in text


def test_version_1_database_gains_the_agent_column(tmp_path):
    path = tmp_path / "old.db"
    with StudioStore(path):
        pass
    with sqlite3.connect(path) as db:  # rebuild the table as version 1 had it
        db.execute("ALTER TABLE projects DROP COLUMN agent")
        db.execute("INSERT INTO projects (channel, title, idea, stage, created_at, updated_at)"
                   " VALUES ('c', 't', 'i', 'new', 'x', 'x')")
        db.execute("PRAGMA user_version=1")
    with StudioStore(path) as store:
        assert store.projects()[0].agent == ""
