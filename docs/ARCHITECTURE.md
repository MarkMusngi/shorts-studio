# Architecture

## Shape

One background worker per project folder, serving every channel, plus short-lived
commands. They share a SQLite database; commands never talk to the worker any
other way.

```
channels/<name>/input
      |  watcher.py (+ metadata.py, files.py)
      v
database.py  <----- commands.py (CLI)
      |  worker.py asks scheduler.py what is due
      v
uploader.py ----> YouTube          failures ----> retry.py decides
      |
      v
channels/<name>/uploaded or failed
```

| Module | Job |
|---|---|
| `main.py`, `commands.py` | command line |
| `config.py` | settings, channels, paths |
| `auth.py`, `dpapi.py` | desktop OAuth, encrypted tokens |
| `uploader.py` | resumable `videos.insert`, `thumbnails.set` |
| `metadata.py` | validate metadata and thumbnails |
| `files.py` | MP4 completeness, hashing, locks, moves |
| `watcher.py` | intake and Watchdog |
| `database.py` | queue, holds, heartbeat |
| `scheduler.py` | upload times, catch-up, APScheduler timers |
| `retry.py` | what to do after a failure |
| `worker.py` | the pipeline; `run_once` does whatever is due |
| `service.py` | the process: lock, loop, stop, signals |
| `dashboard.py` | read-only Tkinter window listing every video |

## Shorts Studio (`src/studio/`)

The desktop app is a separate process. It shares the uploader's SQLite database (to
record approvals and read the queue) and keeps its own `studio.db` (projects, notes,
YouTube stats). It never uploads: approving copies the files into the channel's input
folder and records their SHA-256, and the uploader does the rest.

```
idea ─► agent run (stdin prompt, pipeline folder) ─► project folder: SCRIPT.md, versions, studio.json
                                                          │
            Approve page reads studio.json ◄──────────────┘
                  │ approve: copy to channels/<name>/input + record hash
                  ▼
            uploader (above) ─► YouTube ─► Insights (read-only sign-in)
```

| Module | Job |
|---|---|
| `app.py` | the window: Videos, Generate, Approve, Insights, Notes, Settings |
| `agents/` | one adapter per coding agent: command line, output parser, resume support |
| `runner.py` | runs one agent process, streams its events to the window, stops it |
| `pipeline.py` | project folders, the messages per stage, reading `studio.json`, approving |
| `settings.py` | `config/studio.json`: pipelines, agents, prompts |
| `store.py` | `studio.db` |
| `stats.py` | YouTube Data and Analytics API reads |
| `views.py`, `widgets.py`, `theme.py`, `frames.py` | list merging, widgets, Windows 11 theme, preview frames |

The agent contract is in [AGENT_CONTRACT.md](AGENT_CONTRACT.md).

## Concurrency

Only the worker's main thread uses its database connection. Watchdog and
APScheduler threads only set flags and wake it. The main loop also wakes every five
seconds. A Windows file lock allows one worker; it is released if the process
dies.

## Rules that keep videos safe

**Intake.** A file is taken after its size and modification time have not changed
for `file_stable_seconds`, no program holds it for writing and its MP4 boxes are
complete with an index. Metadata and thumbnail must be settled too. Everything is
checked again just before the first byte is sent.

**Duplicates.** `(channel, SHA-256)` is unique. A finished video whose file could
not be moved yet is recognised and not treated as a copy. Rows that reached, or may
have reached, YouTube cannot be deleted.

**Sessions.** `on_session` stores the resumable address (encrypted) when YouTube
creates it and again, marked `final`, before the last piece leaves. So after any
crash either nothing was created, or the session can be asked.

**Unknown outcome.** If a session is lost after the final piece was sent, the video
is `FAILED` with `needs_check` and only `retry --checked` releases it.

**Publication time.** Checked at intake, before upload and again on resume. When it
is too close, nothing more is sent; the app only asks whether the video is already
complete.

**Filing.** Metadata and thumbnail are copied first, then the video is renamed,
then originals are removed. If the video cannot move, nothing changes.

## Failure decisions (`retry.py`)

| Exception | Result |
|---|---|
| `TransientUploadError`, `AuthTemporaryError` | back off and resume; network failures never exhaust retries |
| `QuotaExceededError` | hold the Google project until midnight Pacific |
| `UploadLimitError` | hold the channel for 3 hours |
| `AuthRequiredError`, `ClientFileError` | hold the channel until sign-in |
| `SetupError` | hold the channel for 1 hour |
| `SessionExpiredError` | start again |
| `OutcomeUnknownError` | fail, needs check |
| `PermanentUploadError` | fail; a passed publication time instead asks for new metadata |
| `WrongChannelError` | record the video ID, fail, hold the channel |
| `UploadStopped` | keep the session |
| `StateNotSavedError`, anything else | retry up to `max_retries` |

## Decisions

- **External + In production** for the Google sign-in (2026-12-03), replacing the
  earlier Personal user type: Testing-mode tokens expire after 7 days. Production
  needs a home page and privacy policy, which a free GitHub Pages site provides.
- **`youtube.upload` only.** The app cannot read videos, so `PUBLISHED` after a
  schedule is inferred and the channel is verified from the `videos.insert`
  response.
- **Resume** sets the private `_in_error_state` of the Google library so that it
  queries the session first. Tests cover it; the dependency stays below version 3.
- **No retries inside `uploader.py`**: one call is one attempt.
- **Channels are folders**, so adding one needs no code or database change.
- **Agents behind adapters** (2026-12-04): the app and the agent talk through files
  (`studio.json`), so only starting a process and reading its output differ per agent.
  Agents that cannot resume a conversation get self-contained follow-ups.
- **Sequential uploads** keep quota, limits and state simple. Parallel uploads
  would need per-thread database connections.
