# The agent contract

Shorts Studio does not care which coding agent makes your videos. It needs the agent to follow this contract,
and nothing more. Claude Code, the OpenAI Codex CLI and the Gemini CLI are built in. Anything else can be plugged
in with a command line template.

## 1. How the agent is started

| | |
|---|---|
| Working folder | the channel's **pipeline folder** (`pipelines` in `config/studio.json`) |
| Prompt | on **stdin**, or as a file through the `{prompt_file}` placeholder |
| Prompt content | the standard prompt (`config/studio_prompt.md`) + the channel's notes (`channel_prompts`) + the project: channel, working title, project folder, the idea, your notes |
| One run per stage | stage 1 (script), stage 2 (build + 5 refine rounds) or stage 3 (changes); the agent stops after each |

## 2. What the agent must write

Everything goes in the **project folder** the prompt names (for example `scripts/07_rain/`), and its paths are
relative to the pipeline folder:

| File | When | Purpose |
|---|---|---|
| `SCRIPT.md` | stage 1 | shown on the Approve page for your OK |
| `LOG.md` | every round | what was found, what changed, a score from 1 to 10 |
| the videos | every round | `…_v1.mp4` … `…_v5.mp4`, vertical 1080x1920, under 60 s |
| a thumbnail | after round 5 | JPG, 1080x1920 |
| **`studio.json`** | always kept current | the only file the app reads |

```json
{
  "stage": "script | building | review",
  "title": "A title under 60 characters",
  "description": "One to three sentences. #shorts",
  "tags": ["shorts"],
  "thumbnail": "scripts/07_rain/out/thumb.jpg",
  "final_video": "scripts/07_rain/out/rain_v5.mp4",
  "versions": [
    {"round": 1, "video": "scripts/07_rain/out/rain_v1.mp4", "score": 5, "notes": "what changed and why"}
  ]
}
```

When a run ends, the app reads `studio.json`: `"stage": "script"` puts the script up for your OK, and
`"stage": "review"` puts the video up for approval. Anything else (or no file) marks the run as stopped, and
you can continue it.

## 3. What the agent must never do

- Upload, schedule or publish anything. **Only you can, by pressing Approve.**
- Read or copy `credentials/`, `.env`, `client_secret*.json` or token files.
- Run the uploader (`python -m src.main …`).

These rules are in the prompt for every agent. Claude Code also gets a tool deny-list, and Codex runs in its
`workspace-write` sandbox. What protects your channel **whatever the agent does** is the uploader: on channels with
`"require_approval": true`, it accepts only files whose SHA-256 you approved in the app, and its tokens are
encrypted for your Windows user (DPAPI).

## 4. Memory between stages

Agents that can resume a conversation (Claude, Codex, Gemini) continue the same session. For any other agent,
each follow-up repeats the standard prompt and says *"read SCRIPT.md, LOG.md and studio.json first"*. The files
carry the memory, so a stateless CLI works too.

## 5. Plugging in your agent

Built-in agents only need a command and an optional model:

```json
"agent": "codex",
"agents": {"codex": {"command": "codex", "model": ""}}
```

Any other program uses `"type": "command"` with a command line template:

```json
"agents": {
  "aider": {"type": "command",
            "args": ["aider", "--yes-always", "--no-git", "--message-file", "{prompt_file}"]},
  "my-script": {"type": "command", "args": ["python", "C:/tools/my_agent.py", "{prompt_file}", "{pipeline}/{project}"]}
}
```

| Placeholder | Becomes |
|---|---|
| `{prompt_file}` | a file holding the prompt; without it the prompt goes to stdin |
| `{pipeline}` | the pipeline folder |
| `{project}` | the project folder, relative to the pipeline |
| `{model}` | the agent's `model` setting |

Each output line shows in the Generate log, and exit code 0 means the stage is done.

Agents can differ per channel with `"channel_agents": {"my-channel": "gemini"}`. A project keeps the agent that
started it. **Settings → Agent → Test agent** sends a one-line prompt to check that the agent is installed and
signed in.

## 6. Adding a new built-in adapter

To show tool calls and costs nicely for a new CLI, add a module in `src/studio/agents/`. It needs a subclass of
`Agent` (its `command()` and `parser()`) and a `Parser` that turns one output line into `Event`s (`session`, `text`,
`tool`, `error`, `result`). Register it in `TYPES` in `src/studio/agents/__init__.py`, and add tests with recorded
output lines in `tests/test_agents.py`. See `codex.py` for a compact example.

## 7. Blender, skills and MCP

Shorts Studio starts the agent in the channel's **pipeline folder** and does nothing special for Blender, skills or
MCP. The agent picks up whatever it normally would in that folder.

### Blender from the command line (recommended)

Blender runs headless, so a pipeline can be a folder of Python scripts the agent edits and runs:

```
my-blender-pipeline/
  CLAUDE.md              how this pipeline works: build, render, where outputs go
  build_scene.py         bpy script: characters, set, camera, lights for one project
  render.py              renders frames or an MP4 at 1080x1920
  scripts/07_rain/       one folder per video (made by Shorts Studio)
```

```powershell
blender --background --python build_scene.py -- scripts/07_rain
blender --background scripts/07_rain/scene.blend --python render.py -- scripts/07_rain/out/rain_v1.mp4
```

Put `blender.exe` on PATH (or write its full path in `CLAUDE.md`). Headless runs need no Blender window, survive
long renders, and work with every agent, Claude, Codex, Gemini or your own. Voices, music and editing (for example
ffmpeg) are more commands in the same folder.

### Instructions and skills

- **`CLAUDE.md`** (Claude Code), **`AGENTS.md`** (Codex) or **`GEMINI.md`** (Gemini CLI) in the pipeline folder:
  read automatically at the start of every run. Use it for the pipeline's rules.
- **Claude skills:** `.claude/skills/<name>/SKILL.md` in the pipeline folder travels with the pipeline. Skills and
  plugins in your personal Claude Code setup are available too. Claude decides when to use them, as usual.
- **Channel notes** (`channel_prompts` in `config/studio.json`) are added to the prompt for one channel only.

### MCP servers

MCP tools are **off by default** in Studio runs: Claude Code runs unattended with only file and shell tools allowed.
To use an MCP server (for example one that drives a live Blender window):

1. Add the server to Claude Code, for example `claude mcp add --scope user blender -- <command that starts it>`.
   For a server defined in the pipeline's `.mcp.json`, open `claude` in that folder once and approve it.
2. Allow its tools in **Settings → Agent → Extra tools**, or in `config/studio.json`:

   ```json
   "agents": {"claude": {"allowed_tools": ["mcp__blender"]}}
   ```

   `mcp__<server>` allows every tool of that server, and `mcp__<server>__<tool>` allows one tool.
3. Press **Test agent**, then run a video.

MCP servers that control an open application need it running for the whole run. For long unattended builds the
command-line route above is more dependable.

Codex and Gemini read MCP servers from their own configuration (`~/.codex/config.toml`, Gemini's `settings.json`),
and `allowed_tools` does not apply to them. Gemini runs in `yolo` mode, so its configured tools are allowed. For a
custom command agent, MCP is up to that program.
