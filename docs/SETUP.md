# Setup guide

Everything needed to connect Shorts Studio to YouTube, from a new Google Cloud project to the first upload. Back to the [README](../README.md).

## Contents

1. [Prerequisites](#1-prerequisites)
2. [Python setup](#2-python-setup)
3. [Google Cloud project](#3-google-cloud-project)
4. [Enable the YouTube Data API](#4-enable-the-youtube-data-api-v3)
5. [Google Auth Platform](#5-google-auth-platform)
6. [Audience: Personal or External](#6-audience-personal-or-external)
7. [Publishing "In production"](#7-publishing-in-production)
8. [Desktop credentials](#8-desktop-credentials)
9. [Channels and the credentials file](#9-channels-and-the-credentials-file)
10. [First sign-in and test](#10-first-sign-in-and-test)
11. [Testing that the sign-in lasts](#11-testing-that-the-sign-in-lasts)
12. [Adding videos](#12-adding-videos)
13. [Running the uploader](#13-running-the-uploader)
14. [Windows Task Scheduler](#14-windows-task-scheduler)
15. [Troubleshooting](#15-troubleshooting)
16. [Secrets and `.env`](#secrets-and-env)
17. [Settings](#settings-configsettingsjson)

Commands below are run in the project folder (PowerShell).

## 1. Prerequisites

- Windows 10 or 11
- Python 3.12 or newer
- The Google account that owns each YouTube channel
- Internet access (about 25 MB of packages from PyPI at setup)
- The PC on and signed in at the times uploads should happen. Videos already
  scheduled on YouTube publish even when the PC is off.

## 2. Python setup

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

This creates `.venv`, installs the packages, checks the installation and runs the
tests. It is safe to run again. Check the installation at any time:

```powershell
.venv\Scripts\python.exe -m src.main check
```

## 3. Google Cloud project

Open <https://console.cloud.google.com/>. With the recommended Personal mode,
step 6 creates the project for you.

## 4. Enable the YouTube Data API v3

In your project, open
<https://console.cloud.google.com/apis/library/youtube.googleapis.com> and click
**Enable**. Check the project name at the top first.

## 5. Google Auth Platform

This is where the console keeps **Audience** (who may sign in), **Branding** (app
name and contact email), **Data access** (permissions) and **Clients**
(credentials). The program asks for one permission only:
`https://www.googleapis.com/auth/youtube.upload`.

## 6. Audience: Personal or External

Google's pages as read on 30 November 2026. The console is the authority.

| | Personal (used here) | External, In production | External, Testing |
|---|---|---|---|
| Who can sign in | Only the account that created it | Any Google account | Listed test users |
| 7-day token expiry | No | No | **Yes** |
| "Unverified app" warning | No | Yes, until verified | Yes |
| 100-user cap | No | Yes, until verified | Yes |
| Home page and privacy policy on your own domain | None stated | **Required** | Not required |

This project was set up with **Personal**, because it meets "no domain" and has no
7-day expiry. It cannot be changed later, and an existing External project cannot
be converted.

1. Open <https://console.cloud.google.com/auth/overview/personal>, signed in with
   the account that owns the channel.
2. Continue with a new Personal mode project.
3. Choose application type **Desktop app**, read and accept the terms if you
   agree, and continue (step 8).

Sources: [audience](https://support.google.com/cloud/answer/15549945),
[quick setup](https://support.google.com/cloud/answer/15544987),
[when verification is not needed](https://support.google.com/cloud/answer/13464323).

**External** instead: on **Google Auth Platform > Audience** choose user type
**External**. In Testing, add yourself as a test user; the sign-in then expires
every seven days.

## 7. Publishing "In production"

Not applicable to Personal mode: there is no publishing status.

For External: complete **Branding**, then **Audience > Publish app**. Google
states that external production apps need a public home page and privacy policy
on a domain you own, and that apps using sensitive permissions such as this one
should be submitted for verification; it also lists apps with fewer than 100
users as not required to verify. Do not enter a domain you do not own. If
**Publish app** is greyed out, the Branding page is incomplete. Sign in again
after publishing: a token issued during Testing keeps its 7-day limit.
Sources: [branding](https://support.google.com/cloud/answer/15549049),
[production policies](https://developers.google.com/identity/protocols/oauth2/production-readiness/policy-compliance).

## 8. Desktop credentials

Application type **Desktop app**, never Web application. In Personal mode the
quick setup creates it; otherwise **Clients > Create client**. Click
**Download JSON** immediately: Google shows the secret only then.

## 9. Channels and the credentials file

Save the download as `credentials\client_secret.json` (Google's long file name
also works). It is shared by all channels. Never share or commit it.

Each channel has a short name, its own folders and its own sign-in:

```powershell
.venv\Scripts\python.exe -m src.main channel add my-channel --channel-id UCxxxxxxxxxxxxxxxxxxxxxx
```

The channel ID (YouTube Studio > Settings > Channel > Advanced) lets the program
notice a sign-in to the wrong channel. It is optional but recommended.

```
channels\my-channel\
  channel.json          this channel's schedule
  input\videos\         put MP4 files here
  input\metadata\       one JSON file per video, same name
  input\thumbnails\     JPG or PNG
  uploaded\             finished videos are moved here
  failed\               videos that could not be uploaded, with error.txt
credentials\my-channel\token.dpapi     the saved sign-in
```

`channel.json` may override `timezone`, `upload_times`, `max_uploads_per_day`,
`auto_upload`, `shorts_only`, `min_publish_lead_minutes` and
`thumbnail_delay_minutes`:

```json
{
  "channel_id": "UCxxxxxxxxxxxxxxxxxxxxxx",
  "enabled": true,
  "timezone": "America/New_York",
  "upload_times": ["09:00", "17:00"],
  "max_uploads_per_day": 2
}
```

Changes are picked up while the worker runs.

### Several channels

- Add each with `channel add`, then `auth --channel <name>` and choose that
  channel in the browser.
- Channels managed by **one Google account** can share the one client file.
  Whether Personal mode accepts a particular Brand Account channel is only known
  by signing in.
- A channel on **another Google account** needs its own Personal mode project.
  Save that client file as `credentials\<name>\client_secret.json`.
- The API quota (100 uploads a day) belongs to the Google project, so channels
  sharing a client share it. Each channel also has YouTube's own upload limit.
- One worker serves all channels, one upload at a time. A problem with one channel
  pauses only that channel; a used-up quota pauses the channels of that project.

## 10. First sign-in and test

```powershell
.venv\Scripts\python.exe -m src.main auth --channel my-channel
```

Your browser opens. Choose the channel, allow the upload permission, and close the
tab when it says the sign-in was received. The program waits five minutes on a
temporary `http://localhost` address. The token is saved encrypted with Windows
DPAPI, readable only by your Windows user on this PC. Run the same command to sign
in again; the old sign-in is replaced only if the new one works.

Then send one real video, always **private** and never scheduled:

```powershell
.venv\Scripts\python.exe -m src.main test-upload --channel my-channel "C:\path\to\video.mp4"
```

Optional: `--title`, `--thumbnail`. The video is declared not made for kids and
without synthetic content. It uses one of the channel's uploads for the day.
Delete it in YouTube Studio afterwards. This command keeps no record, so running
it twice uploads twice.

## 11. Testing that the sign-in lasts

```powershell
.venv\Scripts\python.exe -m src.main auth --channel my-channel --check
```

No browser opens: Google must issue a new access token from the saved one. Run it
after signing in, after restarting Windows, and again after more than seven days.

Personal mode removes the 7-day Testing expiry. It does **not** make a token
permanent. It can stop working when you revoke access, after six months unused,
when more than 100 tokens exist for one account and client, when time-limited
access ends, under administrator or session policies, or on a password change for
Gmail permissions (not used here). The program then pauses that channel and asks
you to run `auth` again.
Source: <https://developers.google.com/identity/protocols/oauth2>.

## 12. Adding videos

Put `story.mp4` in `input\videos`, `story.json` in `input\metadata`, and the
thumbnail in `input\thumbnails`, in any order. Example
(also in `config\metadata.example.json`):

```json
{
  "title": "Example AI Animation",
  "description": "An original animated story.",
  "tags": ["animation", "AI animation", "cartoon"],
  "category_id": "1",
  "privacy_status": "private",
  "scheduled_publish_time": "2026-12-05T12:00:00+08:00",
  "thumbnail": "example.jpg",
  "made_for_kids": false,
  "contains_synthetic_media": true
}
```

| Field | Required | Rules |
|---|---|---|
| `title` | yes | up to 100 characters, no `<` `>` |
| `privacy_status` | yes | `private`, `unlisted` or `public` |
| `made_for_kids` | yes | `true` or `false` |
| `contains_synthetic_media` | yes | YouTube's altered or synthetic content disclosure |
| `description` | no | up to 5000 bytes, no `<` `>` |
| `tags` | no | 500 characters in total, counting commas and quotes around tags with spaces |
| `category_id` | no | default `"1"` (Film & Animation) |
| `scheduled_publish_time` | no | needs `private`. Without an offset it means the channel's time zone |
| `thumbnail` | no | file name only; JPG or PNG up to 50 MB |

Unknown or misspelled fields are refused. `public` without a publication time
becomes public **as soon as it is uploaded**.

Check without uploading:

```powershell
.venv\Scripts\python.exe -m src.main validate
```

**Shorts only.** With `shorts_only` on (the default) a file is accepted only if it
is vertical or square and at most 180 seconds, which is how YouTube decides that
an upload is a Short ([YouTube Help](https://support.google.com/youtube/answer/15424877)).
There is no separate "Short" setting in the upload API. Anything else stays
`DETECTED` with the reason. Set `"shorts_only": false` in a channel's
`channel.json` to upload long videos there. Google says a Short longer than a
minute with a copyright claim is blocked.

A video is taken only when its files have stopped changing, no program is writing
to it, and the MP4 is complete. A video with missing or invalid details stays in
`input` as `DETECTED` with the reason, and is queued once you fix it.

**Duplicates.** The same file is never uploaded twice to one channel, under any
name. A copy is moved to `failed\duplicate-...`. A re-rendered video is a
different file and is uploaded.

**Videos already on YouTube** (for example from another tool) must be recorded
before you put them in the folder:

```powershell
.venv\Scripts\python.exe -m src.main mark-uploaded --channel my-channel "C:\path\a.mp4" "C:\path\b.mp4"
```

The record is of the exact file. Stop the other tool uploading the same videos.

## 13. Running the uploader

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

### The list of Shorts

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dashboard.ps1
```

This opens a window listing every Short of every channel: when it publishes (your
time and US Eastern), its status, thumbnail and any problem. It also shows whether
the uploader is running. It refreshes every ten seconds and changes nothing.
Double-click a Short to open it on YouTube. Filters show one channel, only what is
not public yet, or only what needs attention. To get a double-clickable icon:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dashboard.ps1 -Shortcut
```

"Published (expected)" means the publication time has passed. The window reads the
uploader's own records, so changes you make in YouTube Studio do not appear.

| Command (`.venv\Scripts\python.exe -m src.main ...`) | Does |
|---|---|
| `start` | runs the worker in this window (Ctrl+C stops it) |
| `stop` | stops the worker after the current piece of an upload |
| `status` | worker, each channel, pauses, failures, latest uploads |
| `queue` | waiting videos and why any are held |
| `dashboard` | the window with the list of Shorts |
| `retry [numbers]` | retries failed videos and thumbnails, ends timed pauses |
| `channel list` | channels and their schedules |

`status`, `queue`, `validate`, `auth`, `retry` accept `--channel`. Exit codes:
`0` fine, `1` needs you, `2` wrong command usage, `3` try later.

### How scheduling works

- Videos are uploaded **ahead** of publication as private with a publication time;
  YouTube publishes them.
- Channels with `"upload_at_once": true` or `"require_approval": true` upload as soon as the
  uploader runs (still at most `max_uploads_per_day`). The rest of this list is for channels that use
  upload times.
- Each upload time allows one upload that day, up to `max_uploads_per_day`.
  The video that publishes soonest goes first.
- Times missed while the PC was off are caught up the same day, within the
  maximum.
- A video that would miss its publication time by waiting is uploaded at once
  (still within the maximum).
- A publication time closer than `min_publish_lead_minutes` or already past is
  never published immediately: the video is held until you change the time.

### Statuses

| Status | Meaning |
|---|---|
| `DETECTED` | seen but not ready; the reason is shown |
| `QUEUED` | waiting to upload (at once, or at the next upload time) |
| `UPLOADING` | in progress or waiting to resume |
| `UPLOADED` | on YouTube, private or unlisted, not scheduled |
| `SCHEDULED` | on YouTube, waiting to publish |
| `PUBLISHED` | public, or its publication time has passed |
| `FAILED` | needs you; moved to `failed\` |

`PUBLISHED` after a schedule is **assumed**: the upload permission cannot read
videos back.

### Failures

Network loss, server errors and restarts resume the same upload. Waits double
each time. An offline PC never fails a video; repeated server errors do after
`max_retries`. Quota, upload limit and sign-in problems pause uploads without
counting against the video.

If the program cannot tell whether YouTube received a video, it marks it
`[check YouTube Studio]` and never re-sends it by itself. Look in Studio, delete
any copy, then:

```powershell
.venv\Scripts\python.exe -m src.main retry 12 --checked
```

Changing a JSON file after the upload has **no** effect on YouTube. Edit the video
in YouTube Studio.

## 14. Windows Task Scheduler

See what would be registered (changes nothing):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Show
```

Install, so the worker starts at every Windows sign-in, including after a reboot:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1
```

Remove:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1 -Remove
```

The task runs as you, without a window, because only your user can read the saved
sign-ins. It does not run before you sign in to Windows. `stop` stops it until the
next sign-in or until you run `start.ps1`. If Windows answers "access is denied",
run the install once from PowerShell opened as administrator. If you move the
folder, install again.

Sleeping PCs do not upload. Set Windows to stay awake if uploads must happen on
time.

## 15. Troubleshooting

Logs: `logs\uploader.log` (worker), `logs\commands.log` (commands) and
`logs\dashboard.log` (the window). They rotate,
and tokens and codes are removed.

### Sign-in

| Message | What to do |
|---|---|
| No OAuth client file | Save the JSON in `credentials\` |
| is a Web application client | Create a **Desktop app** client |
| Keep only one client file | Remove the extra `client_secret*.json` in that folder |
| `client_user_mismatch` in the browser | Use the account that created the Personal project; with a Brand Account, try the other entry |
| No answer from the browser in time | Run `auth` again and finish within five minutes |
| `access_denied`, permission not granted | Run `auth` again and allow uploading |
| `invalid_grant` | Run `auth` again |
| Google rejected the OAuth client | The client was deleted or changed: new JSON, then `auth` |
| saved sign-in cannot be read | Run `auth` as the Windows user who runs the worker |
| client file changed | Run `auth` again |

### Uploads

| Message contains | Meaning and action |
|---|---|
| `uploadLimitExceeded` | Channel limit. The worker tries again every 3 hours |
| `quotaExceeded` | API quota. Resumes after midnight Pacific Time |
| `accessNotConfigured` | Enable the API in the project of this client file |
| `youtubeSignupRequired` | That account has no channel: sign in with the right one |
| went to channel ... not ... | Wrong channel at sign-in. Delete the video in Studio, `auth`, then `retry <number> --checked` |
| thumbnail, HTTP 403 | Channel may not set custom thumbnails; verify it in Studio, then `retry` |
| in the past or less than N minutes | Set a later `scheduled_publish_time` |
| the MP4 is incomplete / no index | Render or copy the file again |
| removed from input/videos | Put the file back |
| Worker: not running | Run `start.ps1`; see the log |

### Thumbnails on Shorts

Google says a Short's custom thumbnail may not apply if set before YouTube
finishes processing, and the program cannot check that. It waits
`thumbnail_delay_minutes`. If one did not appear, raise that value.

## Secrets and `.env`

Nothing secret is committed. Copy `.env.example` to `.env` and put the OAuth client ID and secret there
(`AIYT_CLIENT_ID`, `AIYT_CLIENT_SECRET`, or per channel `AIYT_<CHANNEL>_CLIENT_ID`/`_SECRET`).
A `client_secret.json` in `credentials\` still works and wins. Tokens, the databases, logs and channel
folders are ignored by git.

## Settings (`config\settings.json`)

| Setting | Meaning |
|---|---|
| `timezone`, `upload_times`, `max_uploads_per_day` | default schedule |
| `auto_upload` | `false` queues without uploading |
| `shorts_only` | accept only vertical or square videos up to 180 seconds |
| `min_publish_lead_minutes` | closest allowed publication time |
| `thumbnail_delay_minutes` | wait before setting a thumbnail |
| `file_stable_seconds` | how long files must stay unchanged |
| `rescan_interval_seconds` | full recheck of the folders |
| `max_retries`, `retry_base_seconds`, `retry_max_seconds` | retry behaviour |
| `upload_chunk_mb` | size of each upload piece |
| `log_level`, `log_max_mb`, `log_backups` | logging (restart to apply) |

## YouTube limits

- `videos.insert`: 100 uploads a day per Google project.
- `thumbnails.set`: about 50 of the 10,000 daily units.
- Quotas reset at midnight Pacific Time.
- Channels have their own daily upload limit, often much lower.
- Google's `videos.insert` page says uploads from unverified API projects are not
  restricted to private viewing.

## Security and backup

`credentials\`, `database\`, `logs\`, `channels\` and `.env` are excluded from
git. Tokens and unfinished upload addresses are encrypted for your Windows user.
Copying the project to another PC requires signing in again.

Back up `database\uploads.db` (with the worker stopped): it is the record that
prevents duplicate uploads. Deleting it removes that protection.

## Known limits

- Windows only.
- One upload at a time across all channels.
- Cannot edit, delete or check videos on YouTube (upload permission only).
- Resuming uploads relies on one internal setting of Google's Python library, so
  `requirements.txt` stays below its next major version.

## Development

```powershell
.venv\Scripts\python.exe -m pytest
```

Tests never contact Google. Design notes: [ARCHITECTURE.md](ARCHITECTURE.md).
