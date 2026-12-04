"""What each command does. Parsing the command line is in main.py."""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone
from importlib import metadata as installed
from pathlib import Path

from src import config
from src.config import Channel, ConfigError, ProjectPaths, Settings
from src.logging_setup import redact, setup_logging

# Modules that need the installed packages are imported inside the commands, so
# that "check" can report missing packages instead of crashing.

log = logging.getLogger(__name__)

DEPENDENCIES = (
    "google-api-python-client", "google-auth", "google-auth-oauthlib",
    "google-auth-httplib2", "APScheduler", "watchdog", "tzdata", "pytest",
)
EXIT_OK, EXIT_PROBLEM, EXIT_USAGE, EXIT_TRY_LATER = 0, 1, 2, 3
STOP_WAIT_SECONDS = 90
COMMAND_LOG = "commands.log"


class CommandError(Exception):
    """Stop the command and show this message."""


def _problem(text: str) -> None:
    print(f"PROBLEM: {redact(text)}", file=sys.stderr)


def _settings(paths: ProjectPaths, logs: bool = False) -> Settings:
    settings = config.load_settings(paths.settings)
    if logs:
        # a separate file: Windows cannot rotate a log the worker has open
        setup_logging(paths.logs, settings.log_level, settings.log_max_mb,
                      settings.log_backups, console=False, name=COMMAND_LOG)
    return settings


def _channel(paths: ProjectPaths, settings: Settings, name: str | None) -> Channel:
    if name is None:
        names = config.channel_names(paths)
        if len(names) != 1:
            known = ", ".join(names) or "none yet; use: channel add <name>"
            raise CommandError(f"Say which channel with --channel. Channels: {known}")
        name = names[0]
    channel = config.load_channel(paths, name, settings)
    channel.paths.create_directories()
    return channel


def _channels(paths: ProjectPaths, settings: Settings,
              name: str | None) -> list[Channel]:
    if name is not None:
        return [_channel(paths, settings, name)]
    return [config.load_channel(paths, each, settings)
            for each in config.channel_names(paths)]


def _database(paths: ProjectPaths):
    from src.database import Database

    return Database(paths.database)


def _local(text: str | None, settings: Settings) -> str:
    if not text:
        return "-"
    moment = datetime.fromisoformat(text).astimezone(settings.tzinfo)
    return f"{moment:%Y-%m-%d %H:%M}"


# --- setup ------------------------------------------------------------------

def missing_dependencies() -> list[str]:
    missing = []
    for name in DEPENDENCIES:
        try:
            installed.version(name)
        except installed.PackageNotFoundError:
            missing.append(name)
    return missing


def check(paths: ProjectPaths) -> int:
    """Create missing folders and report whether the installation is usable."""
    problems = []
    if sys.version_info < (3, 12):
        problems.append("Python 3.12 or newer is required")
    paths.create_directories()
    print(f"Project folder: {paths.home}")
    missing = missing_dependencies()
    if missing:
        problems.append("packages not installed: " + ", ".join(missing))

    try:
        settings = config.load_settings(paths.settings)
    except ConfigError as error:
        problems.append(str(error))
    else:
        print(f"Defaults: {settings.timezone}, uploads at "
              f"{', '.join(settings.upload_times)}, "
              f"at most {settings.max_uploads_per_day} a day per channel")
        names = config.channel_names(paths)
        if not names:
            print("No channels yet. Add one with: channel add <name>")
        for name in names:
            try:
                channel = config.load_channel(paths, name, settings)
                channel.paths.create_directories()
            except ConfigError as error:
                problems.append(str(error))
                continue
            print(f"Channel {name}: {_sign_in_state(channel)}")

    for problem in problems:
        print(f"PROBLEM: {problem}")
    if not problems:
        print("Setup looks good.")
    return EXIT_PROBLEM if problems else EXIT_OK


def _sign_in_state(channel: Channel) -> str:
    if missing_dependencies():
        return "sign-in not checked"
    from src import auth

    try:
        auth.client_config(channel.paths.credentials,
                           channel.paths.shared_credentials)
    except auth.ClientFileError:
        return "no OAuth client file"
    try:
        auth.token_store(channel.paths.credentials).load()
    except auth.AuthRequiredError:
        return f"not signed in (run: auth --channel {channel.name})"
    return "signed in"


def channel_add(paths: ProjectPaths, name: str, channel_id: str) -> int:
    _settings(paths)
    paths.create_directories()
    added = config.add_channel(paths, name, channel_id)
    print(f"Added channel {name}.")
    print(f"Put videos in:     {added.videos}")
    print(f"Metadata in:       {added.metadata}")
    print(f"Thumbnails in:     {added.thumbnails}")
    print(f"Schedule settings: {added.config}")
    print(f"Next, sign in:     python -m src.main auth --channel {name}")
    if not channel_id:
        print("No channel ID given, so a sign-in to the wrong channel cannot be "
              "detected. Add \"channel_id\" to channel.json.")
    return EXIT_OK


def channel_list(paths: ProjectPaths) -> int:
    settings = _settings(paths)
    names = config.channel_names(paths)
    if not names:
        print("No channels yet. Add one with: channel add <name>")
    for name in names:
        try:
            channel = config.load_channel(paths, name, settings)
        except ConfigError as error:
            _problem(str(error))
            continue
        own = channel.settings
        state = "enabled" if channel.enabled else "disabled"
        print(f"{name}: {state}, {_sign_in_state(channel)}, "
              f"{channel.channel_id or 'no channel ID'}")
        print(f"    uploads at {', '.join(own.upload_times)} {own.timezone}, "
              f"at most {own.max_uploads_per_day} a day"
              f"{'' if own.auto_upload else ', automatic upload off'}")
    return EXIT_OK


# --- sign-in and manual upload ----------------------------------------------

def authorize(paths: ProjectPaths, name: str | None, check_only: bool) -> int:
    """Sign in with the browser, or test the saved sign-in without one."""
    settings = _settings(paths, logs=True)
    channel = _channel(paths, settings, name)

    from src import auth
    from src.worker import channel_scope

    folder, shared = channel.paths.credentials, channel.paths.shared_credentials
    try:
        if check_only:
            auth.get_credentials(folder, force_refresh=True, shared=shared)
            saved = auth.token_store(folder).load().get("authorized_at")
            print(f"{channel.name}: the saved sign-in works. Google issued a new "
                  "access token.")
            if saved:
                print(f"Signed in on {_local(saved, channel.settings)} "
                      f"({channel.settings.timezone}).")
        else:
            print(f"Signing in for channel {channel.name}. Choose that channel in "
                  "the browser.")
            auth.sign_in(folder, shared=shared)
            with _database(paths) as database:
                database.clear_holds(channel_scope(channel))
                now = datetime.now(timezone.utc)
                for video in database.videos(channel.name):
                    if video.next_attempt_at:
                        database.update(video.id, now, next_attempt_at=None)
            print("Signed in. The token is saved, encrypted for this Windows user.")
            print(f"Test it any time with: auth --channel {channel.name} --check")
    except auth.AuthError as error:
        log.error("%s: %s", channel.name, error)
        _problem(str(error))
        temporary = isinstance(error, auth.AuthTemporaryError)
        return EXIT_TRY_LATER if temporary else EXIT_PROBLEM
    except OSError as error:
        log.error("Sign-in files: %s", error)
        _problem(f"could not read or save the sign-in: {error}")
        return EXIT_PROBLEM
    return EXIT_OK


def test_upload(paths: ProjectPaths, name: str | None, video: Path,
                title: str | None, thumbnail: Path | None) -> int:
    """Upload one file as private, to prove that uploading works."""
    settings = _settings(paths, logs=True)
    channel = _channel(paths, settings, name)

    from src import auth, files, uploader, worker

    request = uploader.UploadRequest(
        video=video, title=title or video.stem[:100], privacy_status="private",
        description="Private test upload.", made_for_kids=False,
        contains_synthetic_media=False,
    )
    shown = -1

    def progress(sent: int, total: int) -> None:
        nonlocal shown
        percent = sent * 100 // total
        if percent // 10 > shown // 10:
            shown = percent
            print(f"Uploading: {percent}%", flush=True)

    result = None
    try:
        for file in (video, thumbnail):
            if file is not None and not file.is_file():
                raise uploader.PermanentUploadError(f"file not found: {file}")
        if channel.settings.shorts_only:
            problem = files.shorts_problem(video)
            if problem:
                raise uploader.PermanentUploadError(problem)
        session = worker.connect(channel)
        result = session.upload(request, on_progress=progress)
        print(f"Uploaded as {result.privacy_status}: {result.url}")
        print(f"Channel ID: {result.channel_id}")
        for warning in result.warnings:
            print(f"WARNING: {warning}")
        if thumbnail is not None:
            session.set_thumbnail(result.video_id, thumbnail)
            print("Thumbnail sent. On a Short it may not apply until YouTube has "
                  "processed the video.")
    except uploader.WrongChannelError as error:
        log.error("%s", error)
        _problem(str(error))
        print("The video is private. Delete it in YouTube Studio, then sign in "
              "again and pick the right channel.", file=sys.stderr)
        return EXIT_PROBLEM
    except (auth.AuthError, uploader.UploadError) as error:
        log.error("%s", error)
        _problem(str(error))
        if result is not None:
            print(f"The video itself was uploaded: {result.url}", file=sys.stderr)
        temporary = isinstance(error, (
            auth.AuthTemporaryError, uploader.TransientUploadError,
            uploader.QuotaExceededError, uploader.UploadLimitError))
        return EXIT_TRY_LATER if temporary else EXIT_PROBLEM
    except OSError as error:
        log.error("File problem: %s", error)
        _problem(str(error))
        return EXIT_PROBLEM
    except KeyboardInterrupt:
        print("Cancelled. Check YouTube Studio before uploading this file again.",
              file=sys.stderr)
        return EXIT_PROBLEM
    return EXIT_OK


# --- looking at and managing the queue --------------------------------------

def validate(paths: ProjectPaths, name: str | None, videos: list[Path]) -> int:
    """Say which videos are ready to upload and what is wrong with the others."""
    settings = _settings(paths)

    from src import files, metadata, watcher

    if videos:
        work = [(_channel(paths, settings, name), videos)]
    else:
        work = [(channel, watcher.videos_in(channel.paths.videos))
                for channel in _channels(paths, settings, name)]
    if not any(found for _, found in work):
        print("No MP4 files to check.")
        return EXIT_OK

    now = datetime.now(timezone.utc)
    good = bad = 0
    for channel, found in work:
        for video in found:
            try:
                package = metadata.load_package(video, channel.paths,
                                                channel.settings, now)
                problem = files.video_problem(video, channel.settings.shorts_only)
                problems = (problem,) if problem else ()
            except metadata.MetadataError as error:
                problems = error.problems
            if problems:
                bad += 1
                print(f"PROBLEM  {channel.name}/{video.name}")
                for problem in problems:
                    print(f"         - {problem}")
                continue
            good += 1
            request = package.request
            zone = channel.settings.timezone
            if request.publish_at:
                local = request.publish_at.astimezone(channel.settings.tzinfo)
                when = f"publishes {local:%Y-%m-%d %H:%M} ({zone})"
            elif request.privacy_status == "private":
                when = "private, not scheduled"
            else:
                when = f"{request.privacy_status} as soon as it is uploaded"
            image = package.thumbnail.name if package.thumbnail else "none"
            print(f'OK       {channel.name}/{video.name}: "{request.title}"')
            print(f"         {when}; thumbnail: {image}; made for kids: "
                  f"{'yes' if request.made_for_kids else 'no'}; altered or synthetic: "
                  f"{'yes' if request.contains_synthetic_media else 'no'}")
    print(f"{good} ready, {bad} with problems. Nothing was uploaded.")
    return EXIT_PROBLEM if bad else EXIT_OK


def status(paths: ProjectPaths, name: str | None) -> int:
    settings = _settings(paths)

    from src import scheduler, service, worker
    from src.database import ON_YOUTUBE, THUMB_FAILED, Status

    now = datetime.now(timezone.utc)
    running = service.is_running(paths)
    with _database(paths) as database:
        if not running:
            print("Worker: not running")
        else:
            age = service.heartbeat_age_seconds(database)
            note = "" if age is None else f", last activity {age:.0f} s ago"
            if age is not None and age > 300:
                note += " (it may be stuck: stop and start it)"
            print(f"Worker: running{note}")
        channels = _channels(paths, settings, name)
        if not channels:
            print("No channels yet. Add one with: channel add <name>")
        for channel in channels:
            own = channel.settings
            start, end = scheduler.day_bounds(own, now)
            done = database.completed_between(channel.name, start, end)
            counts = database.counts(channel.name)
            summary = ", ".join(f"{counts[state]} {state}" for state in Status
                                if state in counts) or "no videos yet"
            print(f"\n{channel.name}: {_sign_in_state(channel)}"
                  f"{'' if channel.enabled else ', DISABLED'}")
            print(f"  {summary}")
            upcoming = scheduler.next_slot(own, now).astimezone(own.tzinfo)
            mode = ("automatic upload is off" if not own.auto_upload else
                    "uploads at once" if own.upload_at_once or own.require_approval else
                    f"next upload time {upcoming:%Y-%m-%d %H:%M}")
            print(f"  {done} of {own.max_uploads_per_day} uploads today; {mode} "
                  f"({own.timezone})")
            scopes = [worker.channel_scope(channel)]
            try:
                scopes.append(worker.project_of(channel))
            except Exception:  # shown above as a sign-in problem
                pass
            for scope in scopes:
                hold = database.hold(scope, now)
                if hold:
                    until = (f"until {_local(hold.until, own)}" if hold.until
                             else "until you sign in again")
                    print(f"  PAUSED ({hold.kind}) {until}: {redact(hold.reason)}")
            for video in database.videos(channel.name, [Status.FAILED]):
                check_note = " [check YouTube Studio]" if video.needs_check else ""
                print(f"  FAILED #{video.id} {video.filename}{check_note}: "
                      f"{redact(video.last_error or '')}")
            for video in database.videos(channel.name, ON_YOUTUBE):
                if video.thumbnail_status == THUMB_FAILED:
                    print(f"  THUMBNAIL FAILED #{video.id} {video.filename}: "
                          f"{redact(video.last_error or '')}")
            recent = [video for video in database.videos(channel.name, ON_YOUTUBE)
                      if video.upload_completed_at]
            recent.sort(key=lambda video: video.upload_completed_at, reverse=True)
            for video in recent[:3]:
                print(f"  {video.status} #{video.id} {video.filename}: "
                      f"{video.youtube_url}, publishes {_local(video.publish_at, own)}")
    return EXIT_OK


def queue(paths: ProjectPaths, name: str | None) -> int:
    settings = _settings(paths)

    from src import scheduler
    from src.database import PENDING

    empty = True
    with _database(paths) as database:
        for channel in _channels(paths, settings, name):
            rows = sorted(database.videos(channel.name, PENDING),
                          key=scheduler.queue_order)
            for video in rows:
                empty = False
                print(f"#{video.id:<5}{channel.name}  {video.status:<9}  publishes "
                      f"{_local(video.publish_at, channel.settings)}  {video.filename}")
                if video.last_error:
                    print(f"      {redact(video.last_error)}")
                if video.next_attempt_at:
                    print(f"      next try "
                          f"{_local(video.next_attempt_at, channel.settings)}, "
                          f"{video.retry_count + video.network_retries} so far")
    if empty:
        print("The queue is empty.")
    return EXIT_OK


def retry(paths: ProjectPaths, name: str | None, ids: list[int],
          checked: bool) -> int:
    """Put failed videos and thumbnails back to work, and end temporary pauses."""
    settings = _settings(paths, logs=True)

    from src import worker
    from src.database import (ON_YOUTUBE, PENDING, THUMB_FAILED, THUMB_PENDING,
                              Status, to_text)

    now = datetime.now(timezone.utc)
    done = refused = 0
    with _database(paths) as database:
        channels = {channel.name: channel
                    for channel in _channels(paths, settings, name)}
        for video_id in ids:
            found = database.get(video_id)
            if found is None or found.channel not in channels:
                _problem(f"there is no video #{video_id}")
                refused += 1
        for channel in channels.values():
            for video in database.videos(channel.name):
                if ids and video.id not in ids:
                    continue
                if video.status is Status.FAILED:
                    reason = _bring_back(database, channel, video, checked, now)
                    if reason:
                        refused += 1
                        print(f"Not retried #{video.id} {video.filename}: {reason}")
                    else:
                        done += 1
                        print(f"Retrying #{video.id} {video.filename}")
                elif video.status in ON_YOUTUBE and video.thumbnail_status == THUMB_FAILED:
                    database.update(video.id, now, thumbnail_status=THUMB_PENDING,
                                    thumbnail_retries=0, thumbnail_next_at=to_text(now),
                                    last_error=None)
                    done += 1
                    print(f"Retrying the thumbnail of #{video.id} {video.filename}")
                elif video.status in PENDING and video.next_attempt_at:
                    database.update(video.id, now, next_attempt_at=None)
                    done += 1
                    print(f"Trying #{video.id} {video.filename} now")
            database.clear_holds(worker.channel_scope(channel), timed_only=True)
            try:
                database.clear_holds(worker.project_of(channel), timed_only=True)
            except Exception:
                pass
    if not done and not refused:
        print("Nothing needed retrying. Temporary pauses were cleared.")
    return EXIT_PROBLEM if refused else EXIT_OK


def _bring_back(database, channel: Channel, video, checked: bool,
                now: datetime) -> str | None:
    """Move a failed video's files into input/ again. Returns why not, if not."""
    from src import files, metadata
    from src.database import Status

    if (video.needs_check or video.youtube_id) and not checked:
        where = f" ({video.youtube_url})" if video.youtube_url else ""
        return (f"it may already be on YouTube{where}. Look in YouTube Studio, delete "
                f"any copy, then run: retry {video.id} --checked")
    target = channel.paths.videos / video.filename
    folder = channel.paths.root / video.folder if video.folder else channel.paths.videos
    source = folder / video.filename
    if source != target:
        if not source.is_file():
            return "its file is gone; copy it into input/videos again"
        if target.exists():
            return "input/videos already has a file with this name"
        described = metadata.metadata_path(target, channel.paths)
        files.move(source, target)
        moves = [(folder / described.name, described)]
        if video.thumbnail:
            moves.append((folder / video.thumbnail,
                          channel.paths.thumbnails / video.thumbnail))
        for old, new in moves:
            # a file already in input/ is the newer, perhaps corrected, one
            if old.is_file() and not new.exists():
                files.move(old, new)
    elif not target.is_file():
        return "its file is gone; copy it into input/videos again"
    size, mtime_ns = files.signature(target)
    # youtube_id is cleared only after the user said they checked
    database.update(
        video.id, now, status=Status.DETECTED, folder="", file_size=size,
        mtime_ns=mtime_ns, retry_count=0, network_retries=0, next_attempt_at=None,
        last_error=None, needs_check=0, youtube_id=None, youtube_url=None,
        upload_completed_at=None, session=None, session_final=0, snapshot=None,
        thumbnail_status="", thumbnail_retries=0, thumbnail_next_at=None)
    return None


def mark_uploaded(paths: ProjectPaths, name: str | None, videos: list[Path],
                  video_id: str | None) -> int:
    """Record videos that are already on YouTube, so they are never sent again."""
    settings = _settings(paths, logs=True)
    channel = _channel(paths, settings, name)

    from src import files, uploader
    from src.database import Status

    if video_id and len(videos) != 1:
        raise CommandError("--video-id needs exactly one file")
    now = datetime.now(timezone.utc)
    problems = 0
    with _database(paths) as database:
        for video in videos:
            if not video.is_file():
                _problem(f"file not found: {video}")
                problems += 1
                continue
            digest = files.sha256(video)
            known = database.by_hash(channel.name, digest)
            size, mtime_ns = files.signature(video)
            # a file in input/videos is moved to uploaded/ by the worker;
            # one that is elsewhere is left where it is
            inside = video.resolve().parent == channel.paths.videos.resolve()
            facts = {
                "status": Status.UPLOADED, "youtube_id": video_id,
                "youtube_url": uploader.video_url(video_id) if video_id else None,
                "folder": "" if inside else "external", "filename": video.name,
                "file_size": size, "mtime_ns": mtime_ns,
            }
            if known and known.status in (Status.DETECTED, Status.QUEUED):
                database.update(known.id, now, **facts)
                print(f"{video.name}: removed from the queue, recorded as uploaded")
            elif known:
                print(f"{video.name}: already recorded as {known.status} (#{known.id})")
            else:
                database.add(channel.name, file_hash=digest, now=now, **facts)
                print(f"{video.name}: recorded as uploaded")
    return EXIT_PROBLEM if problems else EXIT_OK


def show_dashboard(paths: ProjectPaths) -> int:
    try:
        _settings(paths)
    except ConfigError as error:
        log.error("The dashboard did not open: %s", error)
        raise

    from src import dashboard

    setup_logging(paths.logs, "INFO", 5, 5, console=False, name="dashboard.log")
    return dashboard.run(paths)


def show_studio(paths: ProjectPaths) -> int:
    _settings(paths)  # a broken settings file is reported before any window opens
    from src.studio import app

    setup_logging(paths.logs, "INFO", 5, 5, console=False, name="studio.log")
    return app.run(paths)


# --- the background worker ---------------------------------------------------

def start(paths: ProjectPaths) -> int:
    try:
        _settings(paths)
    except ConfigError as error:
        # in the background there is no window to show this in
        setup_logging(paths.logs, "INFO", 5, 5, console=False, name=COMMAND_LOG)
        log.error("The worker did not start: %s", error)
        raise

    from src import service

    if sys.stdout is not None:
        print("Worker running. Stop it with Ctrl+C or the stop command.", flush=True)
    return service.run(paths, console=True)


def stop(paths: ProjectPaths, wait_seconds: float = STOP_WAIT_SECONDS) -> int:
    _settings(paths)

    from src import service

    if not service.is_running(paths):
        print("The worker is not running.")
        return EXIT_OK
    with _database(paths) as database:
        database.set_value(service.STOP_KEY, "1")
    print("Asked the worker to stop. It finishes the current piece of an upload first.")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not service.is_running(paths):
            print("The worker has stopped.")
            return EXIT_OK
        time.sleep(0.5)
    _problem("the worker is still running; run stop again or check the log")
    return EXIT_TRY_LATER
