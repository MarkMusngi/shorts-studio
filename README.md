# Shorts Studio

**Type an idea. Your coding agent builds the YouTube Short. You approve it. It uploads itself.**

Shorts Studio is a Windows desktop app for running a YouTube Shorts channel with an AI coding agent:
Claude Code, OpenAI Codex, Gemini CLI or any command-line agent you plug in. The agent writes the script,
renders the video with *your* pipeline and critiques its own work over five rounds. Nothing reaches YouTube until
you press **Approve**. A background uploader then schedules it, and the app tracks views and analytics for every video.

![The Approve page: five refined versions, scores, thumbnail and preview frames](docs/images/approve.png)

<p align="center">
  <img src="docs/images/videos.png" width="49%" alt="Videos: every project, queued upload and published video in one list">
  <img src="docs/images/insights_dark.png" width="49%" alt="Insights in dark mode: views, engagement and a first-7-days chart">
</p>

## Features

- **Bring your own agent.** Claude Code, OpenAI Codex CLI and Gemini CLI are built in. Any other CLI plugs in with
  one line of JSON. Pick a different agent per channel.
- **Bring your own pipeline.** Blender, Remotion, three.js, ffmpeg, AI voices: the agent works in your video
  folder, following its README. A [minimal example pipeline](examples/minimal-pipeline) is included.
- **Five refinement rounds, every time.** The [standard prompt](config/studio_prompt.md) makes the agent build,
  pull frames, judge them against a checklist (hook, framing, pacing, audio, readability), fix the three biggest
  problems and render again, five times. It then writes the thumbnail, title, description and tags.
- **You approve everything.** Read the script first (optional), watch every version with its score and notes, edit
  the title and publish time, then approve, request changes, or reject.
- **Uploads that can't go wrong quietly.** Resumable uploads, retries with back-off, quota and upload-limit pauses,
  scheduled publishing, thumbnails, and no duplicates even after a crash or reboot.
- **Insights.** Views, likes and comments every hour; YouTube Analytics (engaged views, average % watched, shares,
  subscribers) every day; a first-7-days chart against your other videos.
- **Notes.** One general note (sent to the agent with every idea) and a note per video.
- **Looks at home on Windows 11.** Light and dark themes, sidebar navigation, keyboard shortcuts.

## How it works

```
 ┌───────────────┐   prompt    ┌────────────────────────┐   studio.json    ┌──────────────┐
 │  Generate     │ ──────────► │  your agent, in your   │ ───────────────► │   Approve    │
 │  "rain falls  │             │  pipeline folder:      │  script, 5       │  watch, edit,│
 │   up..."      │             │  script → build → 5×   │  versions,       │  approve     │
 └───────────────┘             │  critique and fix      │  thumbnail, meta └──────┬───────┘
                               └────────────────────────┘                         │ file hash recorded
                                                                                  ▼
 ┌───────────────┐   hourly / daily stats   ┌──────────┐   resumable upload ┌──────────────┐
 │   Insights    │ ◄─────────────────────── │ YouTube  │ ◄───────────────── │   Uploader   │
 └───────────────┘                          └──────────┘   private, scheduled└──────────────┘
```

The app and the agent talk only through files in the project folder (`SCRIPT.md`, the renders, `LOG.md` and
`studio.json`), so any agent that can edit files and run commands can be used. The full contract:
[docs/AGENT_CONTRACT.md](docs/AGENT_CONTRACT.md).

## Quick start

You need Windows 10 or 11, Python 3.12+, ffmpeg on PATH, and at least one coding agent CLI installed and signed in.

```powershell
git clone https://github.com/MarkMusngi/shorts-studio.git
cd shorts-studio
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1      # venv, packages, tests
```

1. **Connect YouTube.** Create a Google Cloud project with the YouTube Data API and a desktop OAuth client, then
   put its ID and secret in `.env` (copy `.env.example`). Step by step: [docs/SETUP.md](docs/SETUP.md).
2. **Add a channel.** `.venv\Scripts\python.exe -m src.main channel add my-channel`, then sign in with
   `.venv\Scripts\python.exe -m src.main auth --channel my-channel`. Set `"require_approval": true` in
   `channels\my-channel\channel.json`.
3. **Open the Studio.** `.venv\Scripts\python.exe -m src.main studio` (or make a shortcut with
   `powershell -ExecutionPolicy Bypass -File scripts\studio.ps1 -Shortcut`). On first start it writes `config\studio.json`; compare it with
   [config/studio.example.json](config/studio.example.json) and point your channel at a pipeline folder, for
   example the bundled `examples/minimal-pipeline`.
4. **Pick your agent** in **Settings → Agent** and press **Test agent**.
5. **Generate.** Type an idea, read the script in **Approve**, then approve the video you like. Press
   **Start uploader** and it goes up as a private video that publishes at the time you chose.

## Bring your own agent

| Agent | Setting | Notes |
|---|---|---|
| [Claude Code](https://docs.anthropic.com/en/docs/claude-code) | `"claude"` | Streams tool calls, shows cost, enforces a budget per run, tool deny-list for secrets |
| [OpenAI Codex CLI](https://github.com/openai/codex) | `"codex"` | `codex exec --json` in the `workspace-write` sandbox |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli) | `"gemini"` | headless `stream-json` mode |
| Anything else | `"type": "command"` | a command line template; the prompt goes to stdin or `{prompt_file}` |

```json
{
  "agent": "claude",
  "channel_agents": {"chess-clips": "codex"},
  "agents": {
    "aider": {"type": "command",
              "args": ["aider", "--yes-always", "--no-git", "--message-file", "{prompt_file}"]}
  }
}
```

Agents that can't continue a conversation still work: each follow-up tells them to read `SCRIPT.md`, `LOG.md` and
`studio.json` first. To show tool calls and costs for a new CLI, add an adapter in
[`src/studio/agents/`](src/studio/agents); see [CONTRIBUTING.md](CONTRIBUTING.md).

## Using Blender, skills and MCP

The agent runs inside your pipeline folder, so it brings everything it normally has there.

| Want | How | Works out of the box |
|---|---|---|
| Blender (or any 3D/video tool) | Keep Python scripts in the pipeline and let the agent run `blender --background --python build_scene.py`. No Blender window needed | Yes |
| House rules for your pipeline | A `CLAUDE.md` (or `AGENTS.md` / `GEMINI.md`) in the pipeline folder | Yes |
| Claude skills | `.claude/skills/<name>/SKILL.md` in the pipeline folder, or your personal skills and plugins | Yes |
| MCP servers (e.g. a Blender MCP) | Add the server to Claude Code, then allow its tools: Settings → Agent → **Extra tools** `mcp__blender` | After you allow it |

Details and examples: [docs/AGENT_CONTRACT.md → Blender, skills and MCP](docs/AGENT_CONTRACT.md#7-blender-skills-and-mcp).

## Safety model

Your channel is protected by the uploader, not by trusting the agent:

- **Approval by file hash.** With `"require_approval": true` the uploader accepts only files whose SHA-256 you
  approved in the app. A file changed after approval is held.
- **The agent never holds upload rights.** OAuth tokens are encrypted for your Windows user (DPAPI) and live outside
  the pipeline folder. Insights use a separate read-only sign-in.
- **Agents are told the rules** (never upload, never read credentials). Claude Code also gets a tool deny-list, and
  Codex runs sandboxed. Gemini (`yolo` mode) and custom agents run with your user's rights, so give them a pipeline
  folder you are happy for them to change.
- **No duplicates.** Every upload is keyed by `(channel, SHA-256)`, and an upload that may have reached YouTube is
  never sent twice without your check.

## Screenshots

| | |
|---|---|
| ![Generate](docs/images/generate.png) | ![Script approval](docs/images/script.png) |
| **Generate:** type an idea, pick the channel; the agent's progress streams in | **Script check:** read and comment before anything is rendered |
| ![Insights](docs/images/insights.png) | ![Settings](docs/images/settings.png) |
| **Insights:** hourly views, daily analytics, first-7-days curve | **Settings:** choose and test your agent |

## Documentation

- [docs/SETUP.md](docs/SETUP.md): Google Cloud, sign-in, channels, the uploader, Task Scheduler, troubleshooting
- [docs/AGENT_CONTRACT.md](docs/AGENT_CONTRACT.md): what an agent must read and write; plugging in your own
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): modules, safety rules, failure handling, design decisions
- [examples/minimal-pipeline](examples/minimal-pipeline): a ffmpeg-only pipeline for a first end-to-end test

## Limits

- Windows only (DPAPI token encryption, Windows process handling).
- One agent run and one upload at a time.
- YouTube allows about 6 uploads a day per Google Cloud project at the default quota, and channels have their own
  daily upload limit.

## Development

```powershell
.venv\Scripts\python.exe -m pytest
```

Over 500 tests, with a pretend YouTube and stand-in agents; they never contact Google or a model.

## License

[MIT](LICENSE)
