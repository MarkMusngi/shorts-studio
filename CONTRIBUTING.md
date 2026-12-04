# Contributing

Thanks for helping! Issues and pull requests are welcome.

## Getting started

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
.venv\Scripts\python.exe -m pytest
```

The tests use a pretend YouTube and stand-in agents, so they never need a Google account or a model.

## Ground rules

- **Never weaken the approval gate.** The uploader must only accept files the person approved (by SHA-256) on
  channels with `require_approval`. Changes near `src/watcher.py`, `src/worker.py` or `pipeline.approve_video`
  need tests that prove this still holds.
- **No secrets in the repo**: no client secrets, tokens, `.env`, databases, logs or channel folders. `.gitignore`
  covers them; keep it that way.
- **Keep the UI responsive.** Anything slow (agent runs, Google calls, ffmpeg) runs on a background thread and
  reports back through a queue.
- Add or update tests with every change. Keep the language in the UI and docs plain.

## Adding an agent adapter

Any CLI already works with `"type": "command"`. A built-in adapter adds nicer progress (tool calls, sessions, cost):

1. Create `src/studio/agents/<name>.py` with an `Agent` subclass: `type`, `label`, `default_command`,
   `supports_resume`, `install_hint`, `command(request)` and `parser()`.
2. Write a `Parser` that turns one output line into `Event`s: `session` (with `session_id`), `text`, `tool`,
   `error` and exactly one `result` (with `failed` and, if known, `cost_usd`). Override `finish()` if the CLI
   can exit without a final event.
3. Register it in `TYPES` (and `BUILT_IN` if it should appear by default) in `src/studio/agents/__init__.py`.
4. Add tests in `tests/test_agents.py` using real sample output lines from the CLI.
5. Mention it in the README table and `docs/AGENT_CONTRACT.md`.

`src/studio/agents/codex.py` is a compact example.
