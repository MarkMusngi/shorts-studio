"""Finds new videos in the input folders and puts the ready ones in the queue.

A file is touched only after it has stopped changing. Watchdog notices changes at
once; a periodic rescan catches whatever it missed, for example while the
program was not running.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from src import files, metadata
from src.config import Channel
from src.database import PENDING, WAITING, Database, Status, Video, to_text

log = logging.getLogger(__name__)

# "folder" of a video whose file disappeared before it could be uploaded
REMOVED = "removed"
APPROVAL_NEEDED = "waiting for approval in Shorts Studio (this exact file was not approved)"


def videos_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir()
                  if path.suffix.lower() == ".mp4" and path.is_file())


class Intake:
    def __init__(self, database: Database,
                 in_use: Callable[[Path], bool] = files.is_in_use):
        self._db = database
        self._in_use = in_use
        # path -> (size and time, when they were first seen like that)
        self._seen: dict[Path, tuple[tuple[int, int], datetime]] = {}

    def _settled(self, path: Path, now: datetime, seconds: int) -> bool:
        try:
            current = files.signature(path)
        except FileNotFoundError:
            self._seen.pop(path, None)
            return True  # an absent file is not changing; validation reports it
        except OSError:
            return False
        previous = self._seen.get(path)
        if previous is None or previous[0] != current:
            self._seen[path] = (current, now)
            return False
        return (now - previous[1]).total_seconds() >= seconds

    def scan(self, channel: Channel, now: datetime) -> bool:
        """Look at one channel. Returns True if some file is not settled yet."""
        unsettled = False
        wait = channel.settings.file_stable_seconds
        # a file that comes back must stop changing all over again
        for path in [path for path in self._seen
                     if path.is_relative_to(channel.paths.root) and not path.exists()]:
            del self._seen[path]
        # start timing the companion files now, alongside their videos
        for folder in (channel.paths.metadata, channel.paths.thumbnails):
            if folder.is_dir():
                for path in folder.iterdir():
                    self._settled(path, now, wait)
        for path in videos_in(channel.paths.videos):
            try:
                if not self._settled(path, now, wait):
                    unsettled = True
                    continue
                if path.stat().st_size == 0 or self._in_use(path):
                    unsettled = True
                    continue
                unsettled |= self._take(channel, path, now)
            except OSError as error:
                log.warning("%s/%s: %s; will look again", channel.name, path.name, error)
                unsettled = True
        self._note_removed(channel, now)
        return unsettled

    def _take(self, channel: Channel, path: Path, now: datetime) -> bool:
        row = self._db.pending_by_name(channel.name, path.name)
        if row and row.status is Status.UPLOADING:
            return False  # the uploader is responsible for it now
        size, mtime_ns = files.signature(path)
        if row and (row.file_size, row.mtime_ns) == (size, mtime_ns):
            return self._validate(channel, row, path, now)

        digest = files.sha256(path)
        if files.signature(path) != (size, mtime_ns):
            return True
        facts = {"filename": path.name, "file_size": size, "mtime_ns": mtime_ns}
        same = self._db.by_hash(channel.name, digest)

        if (same and not same.folder and same.status not in PENDING
                and same.filename.lower() == path.name.lower()):
            return False  # finished or failed, and still waiting to be moved away

        if same and (row is None or same.id != row.id):
            renamed = (same.status in WAITING
                       and not (channel.paths.videos / same.filename).is_file())
            returned = (same.status is Status.FAILED and same.folder != ""
                        and not same.youtube_id and not same.needs_check)
            if row:
                # this name now holds a file that is already known
                self._db.delete(row.id)
            if renamed:
                row = self._db.update(same.id, now, **facts)
            elif returned:
                log.info("%s/%s: back in the input folder", channel.name, path.name)
                row = self._db.update(
                    same.id, now, **facts, folder="", status=Status.DETECTED,
                    retry_count=0, network_retries=0, next_attempt_at=None,
                    last_error=None, session=None, session_final=0)
            else:
                self._set_aside_duplicate(channel, path, same)
                return False
        elif row:
            changed = {"file_hash": digest} if row.file_hash != digest else {}
            row = self._db.update(row.id, now, **facts, **changed,
                                  status=Status.DETECTED)
        else:
            row = self._db.add(channel.name, file_hash=digest, now=now, **facts)
            log.info("%s/%s: detected", channel.name, path.name)
        return self._validate(channel, row, path, now)

    def _validate(self, channel: Channel, row: Video, path: Path,
                  now: datetime) -> bool:
        wait = channel.settings.file_stable_seconds
        described = metadata.metadata_path(path, channel.paths)
        if not self._settled(described, now, wait):
            return True
        try:
            package = metadata.load_package(path, channel.paths, channel.settings, now)
            if package.thumbnail and not self._settled(package.thumbnail, now, wait):
                return True
            problem = files.video_problem(path, channel.settings.shorts_only)
        except metadata.MetadataError as error:
            problem = str(error)
        if (not problem and channel.settings.require_approval
                and not self._db.is_approved(channel.name, row.file_hash)):
            problem = APPROVAL_NEEDED
        if problem:
            if row.status is not Status.DETECTED or row.last_error != problem:
                log.warning("%s/%s: not ready: %s", channel.name, path.name, problem)
                self._db.update(row.id, now, status=Status.DETECTED,
                                last_error=problem)
            return False

        request = package.request
        values = {
            "status": Status.QUEUED, "last_error": None, "title": request.title,
            "privacy_status": request.privacy_status,
            "publish_at": to_text(request.publish_at) if request.publish_at else None,
            "thumbnail": package.thumbnail.name if package.thumbnail else None,
        }
        if any(getattr(row, name) != value for name, value in values.items()):
            if row.status is not Status.QUEUED:
                log.info("%s/%s: queued", channel.name, path.name)
            self._db.update(row.id, now, **values)
        return False

    def _note_removed(self, channel: Channel, now: datetime) -> None:
        for row in self._db.videos(channel.name, PENDING):
            # an interrupted upload is left for the uploader to judge
            if row.status is Status.UPLOADING or row.folder:
                continue
            if not (channel.paths.videos / row.filename).exists():
                log.warning("%s/%s: removed before upload", channel.name, row.filename)
                self._db.update(
                    row.id, now, status=Status.FAILED, next_attempt_at=None,
                    folder=REMOVED,
                    last_error="the file was removed from input/videos before upload")

    def _set_aside_duplicate(self, channel: Channel, path: Path, original: Video) -> None:
        folder = files.unused_folder(channel.paths.failed, f"duplicate-{path.stem}")
        where = original.youtube_url or f"status {original.status}"
        note = (f"{path.name} is the same file as {original.filename} "
                f"(entry {original.id}, {where}). It was not uploaded again.\n")
        files.move(path, folder / path.name)
        described = metadata.metadata_path(path, channel.paths)
        shared = path.name.lower() == original.filename.lower()
        # the original still needs its metadata if both have the same name
        if described.is_file() and not (shared and original.status in PENDING):
            files.move(described, folder / described.name)
        (folder / "error.txt").write_text(note, encoding="utf-8")
        log.warning("%s: %s", channel.name, note.strip())


class _Changes(FileSystemEventHandler):
    def __init__(self, channels_folder: Path, notify: Callable[[str], None]):
        self._root = channels_folder
        self._notify = notify

    def on_any_event(self, event) -> None:
        if event.is_directory or event.event_type in ("opened", "closed_no_write"):
            return
        for text in (event.src_path, getattr(event, "dest_path", "")):
            if not text:
                continue
            try:
                parts = Path(text).relative_to(self._root).parts
            except ValueError:
                continue
            if len(parts) > 2 and parts[1] == "input":
                self._notify(parts[0])


def watch_folders(channels_folder: Path, notify: Callable[[str], None]):
    """Start watching; ``notify`` gets the channel name. Call .stop() to end."""
    channels_folder.mkdir(parents=True, exist_ok=True)
    observer = Observer()
    observer.schedule(_Changes(channels_folder, notify), str(channels_folder),
                      recursive=True)
    observer.daemon = True
    observer.start()
    return observer
