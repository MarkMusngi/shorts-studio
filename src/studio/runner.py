"""Runs one coding agent as a child process and turns its output into events.

The prompt goes in through stdin (or a file, for agents that want one), so no text
has to survive Windows command-line quoting. One run at a time; the caller decides
what happens next. Which agent and how to read it: src/studio/agents.
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from src.studio.agents import Parser
from src.studio.agents.base import Event
from src.studio.agents.claude import (ALLOWED_TOOLS, DISALLOWED_TOOLS, SIGN_IN_HINT,  # noqa: F401
                                      build_command, parse_line)

__all__ = ["Event", "AgentRun", "ClaudeRun", "build_command", "parse_line", "SIGN_IN_HINT"]


class _ClaudeLines(Parser):
    def parse(self, line: str) -> list[Event]:
        return parse_line(line)


class AgentRun:
    """One running agent. Events arrive on .events (a queue)."""

    def __init__(self, command: list[str], cwd: Path, prompt: str, log_path: Path,
                 parser: Parser | None = None, stdin_prompt: bool = True):
        self.command = command
        self.cwd = cwd
        self.prompt = prompt
        self.log_path = log_path
        self.parser = parser or _ClaudeLines()
        self.stdin_prompt = stdin_prompt
        self.events: "queue.Queue[Event]" = queue.Queue()
        self.last_output = time.monotonic()
        self._process: subprocess.Popen | None = None
        self._finished = threading.Event()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = subprocess.Popen(
            self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=flags, env={**os.environ},
            encoding="utf-8", errors="replace", bufsize=1)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        process = self._process
        saw_result = False
        try:
            assert process and process.stdin and process.stdout
            if self.stdin_prompt:
                process.stdin.write(self.prompt)
            process.stdin.close()
            with self.log_path.open("a", encoding="utf-8") as log:
                for line in process.stdout:
                    self.last_output = time.monotonic()
                    log.write(line)
                    log.flush()
                    for event in self.parser.parse(line):
                        saw_result |= event.kind == "result"
                        self.events.put(event)
            code = process.wait()
            for event in self.parser.finish(code, saw_result):
                self.events.put(event)
        except Exception as error:  # the UI must always hear that the run ended
            self.events.put(Event("result", f"The run broke: {error}", failed=True))
        finally:
            self._finished.set()

    def stop(self) -> None:
        process = self._process
        if process and process.poll() is None:
            # npm-installed agents start node through a .cmd; end the whole tree
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


ClaudeRun = AgentRun  # the old name
