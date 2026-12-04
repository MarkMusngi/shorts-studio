"""Any other agent: a command line template from config/studio.json.

Placeholders: {prompt_file} (the prompt as a file), {pipeline} (the working folder),
{project} (the project folder, relative to it), {model}. Without {prompt_file} the
prompt goes in on stdin. Each output line is shown as text, and exit code 0 means
the stage is done. The agent writes studio.json like every other agent.
"""

from __future__ import annotations

import shutil

from src.studio.agents.base import Agent, Event, Parser, RunRequest, short

PLACEHOLDERS = ("{prompt_file}", "{pipeline}", "{project}", "{model}")


class _LineParser(Parser):
    def __init__(self):
        self.last_text = ""

    def parse(self, line: str) -> list[Event]:
        text = line.rstrip()
        if not text.strip():
            return []
        self.last_text = short(text, 2000)
        return [Event("text", self.last_text)]

    def finish(self, exit_code: int, saw_result: bool) -> list[Event]:
        if exit_code == 0:
            return [Event("result", self.last_text or "Done.")]
        return [Event("result", f"The agent exited with code {exit_code}: "
                      f"{self.last_text or 'no output'}", failed=True)]


class CommandAgent(Agent):
    type = "command"
    label = "Custom command"
    install_hint = "Check the command in Settings (agents → args)."

    def executable(self) -> str:
        if not self.config.args:
            raise ValueError(f"Agent '{self.name}' needs \"args\": the command line to run, "
                             "e.g. [\"my-agent\", \"--prompt-file\", \"{prompt_file}\"].")
        wanted = self.config.args[0]
        found = shutil.which(wanted)
        if not found:
            raise FileNotFoundError(f"'{wanted}' was not found. {self.install_hint}")
        return found

    def command(self, request: RunRequest) -> list[str]:
        values = {"{prompt_file}": str(request.prompt_file or ""),
                  "{pipeline}": str(request.pipeline), "{project}": request.project,
                  "{model}": self.config.model}
        command = [self.executable()]
        for argument in self.config.args[1:]:
            for key, value in values.items():
                argument = argument.replace(key, value)
            command.append(argument)
        return command + list(self.config.extra_args)

    def stdin_prompt(self) -> bool:
        return not any("{prompt_file}" in argument for argument in self.config.args)

    def parser(self) -> Parser:
        return _LineParser()
