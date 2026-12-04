"""Does the work for every channel: intake, uploads, thumbnails and filing.

``run_once`` performs whatever is due right now and returns, so the same code is
driven by the background service and by the tests.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import auth, files, metadata, retry, scheduler, uploader
from src.config import Channel
from src.database import (ON_YOUTUBE, THUMB_FAILED, THUMB_NONE, THUMB_PENDING,
                          THUMB_SET, Database, SessionUnreadable, Status, Video,
                          from_text, to_text)
from src.watcher import Intake

log = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def channel_scope(channel: Channel) -> str:
    return f"channel:{channel.name}"


def project_of(channel: Channel) -> str:
    """The Google project a channel uploads through; its quota is shared."""
    client = auth.client_config(channel.paths.credentials,
                                channel.paths.shared_credentials)
    return f"project:{client['client_id']}"


def connect(channel: Channel) -> uploader.Uploader:
    credentials = auth.get_credentials(channel.paths.credentials,
                                       shared=channel.paths.shared_credentials)
    return uploader.Uploader.connect(credentials, channel.settings, channel.channel_id)


def video_path(channel: Channel, video: Video) -> Path:
    folder = channel.paths.root / video.folder if video.folder else channel.paths.videos
    return folder / video.filename


def thumbnail_path(channel: Channel, video: Video) -> Path:
    folder = (channel.paths.root / video.folder if video.folder
              else channel.paths.thumbnails)
    return folder / video.thumbnail


def _snapshot(request: uploader.UploadRequest) -> str:
    data = asdict(request)
    del data["video"]
    if request.publish_at:
        data["publish_at"] = request.publish_at.isoformat()
    return json.dumps(data, ensure_ascii=False)


def _from_snapshot(text: str, video: Path) -> uploader.UploadRequest:
    data = json.loads(text)
    if data.get("publish_at"):
        data["publish_at"] = datetime.fromisoformat(data["publish_at"])
    data["tags"] = tuple(data["tags"])
    return uploader.UploadRequest(video=video, **data)


class Worker:
    def __init__(self, database: Database, intake: Intake | None = None,
                 connect: Callable[[Channel], uploader.Uploader] = connect,
                 project_of: Callable[[Channel], str] = project_of,
                 clock: Callable[[], datetime] = utc_now,
                 should_stop: Callable[[], bool] = lambda: False,
                 heartbeat: Callable[[], None] = lambda: None):
        self.db = database
        self.intake = intake or Intake(database)
        self._connect = connect
        self._project_of = project_of
        self._clock = clock
        self._should_stop = should_stop
        self._heartbeat = heartbeat
        self._changed: set[str] = set()
        self._scanned: dict[str, datetime] = {}
        self._unsettled: set[str] = set()

    # --- driving -----------------------------------------------------------

    def folder_changed(self, channel_name: str) -> None:
        self._changed.add(channel_name)

    def rescan_all(self) -> None:
        self._scanned.clear()

    def recover(self) -> None:
        """After a restart: uploads that never got a session go back in line."""
        for video in self.db.videos(statuses=[Status.UPLOADING]):
            if video.session is None:
                self.db.update(video.id, self._clock(), status=Status.QUEUED)
                log.info("%s/%s: interrupted before sending; queued again",
                         video.channel, video.filename)
            else:
                log.info("%s/%s: will resume", video.channel, video.filename)

    def run_once(self, channels: list[Channel]) -> bool:
        """Do what is due. Returns True if an upload or thumbnail was attempted."""
        busy = False
        for channel in channels:
            if not channel.enabled or self._should_stop():
                continue
            try:
                self._scan(channel)
                self._mark_published(channel)
                self._file_away(channel)
                if channel.settings.auto_upload:
                    busy |= self._upload_one(channel)
                busy |= self._thumbnail_one(channel)
            except Exception:
                # one channel's trouble must not stop the others
                log.exception("%s: unexpected problem", channel.name)
            self._heartbeat()
        return busy

    def _scan(self, channel: Channel) -> None:
        now = self._clock()
        last = self._scanned.get(channel.name)
        due = (last is None or channel.name in self._changed
               or channel.name in self._unsettled
               or (now - last).total_seconds() >= channel.settings.rescan_interval_seconds)
        if not due:
            return
        self._changed.discard(channel.name)
        self._scanned[channel.name] = now
        if self.intake.scan(channel, now):
            self._unsettled.add(channel.name)
        else:
            self._unsettled.discard(channel.name)

    def _mark_published(self, channel: Channel) -> None:
        now = self._clock()
        for video in self.db.videos(channel.name, [Status.SCHEDULED]):
            if video.publish_at and from_text(video.publish_at) <= now:
                # assumed: the upload permission cannot ask YouTube
                self.db.update(video.id, now, status=Status.PUBLISHED)

    def holds(self, channel: Channel) -> list:
        """What currently pauses this channel: its own hold and its project's."""
        now = self._clock()
        scopes = [channel_scope(channel)]
        try:
            scopes.append(self._project_of(channel))
        except auth.AuthError:
            pass  # connecting will report it properly
        return [hold for hold in (self.db.hold(scope, now) for scope in scopes) if hold]

    # --- uploading ---------------------------------------------------------

    def _upload_one(self, channel: Channel) -> bool:
        if self.holds(channel):
            return False
        now = self._clock()
        unfinished = self.db.videos(channel.name, [Status.UPLOADING])
        for video in unfinished:
            if video.next_attempt_at is None or from_text(video.next_attempt_at) <= now:
                self._upload(channel, video)
                return True
        start, end = scheduler.day_bounds(channel.settings, now)
        used = self.db.completed_between(channel.name, start, end) + len(unfinished)
        video = scheduler.next_video(
            self.db.videos(channel.name, [Status.QUEUED]), channel.settings, now, used)
        if video is None:
            return False
        self._upload(channel, video)
        return True

    def _upload(self, channel: Channel, video: Video) -> None:
        path = channel.paths.videos / video.filename
        try:
            session = self.db.load_session(video)
        except SessionUnreadable as error:
            kind = (uploader.OutcomeUnknownError if video.session_final
                    else uploader.SessionExpiredError)
            self._failed(channel, video, kind(str(error)))
            return

        if session:
            if self._replaced(path, video):
                self._abandon_changed_file(channel, video, session.final_chunk_sent)
                return
            request = _from_snapshot(video.snapshot, path)
        else:
            request = self._prepare(channel, video, path)
            if request is None:
                return
            video = self.db.get(video.id)

        log.info("%s/%s: %s", channel.name, video.filename,
                 "resuming" if session else "uploading")
        try:
            result = self._connect(channel).upload(
                request, session,
                on_session=lambda s: self.db.save_session(video.id, s, self._clock()),
                on_progress=self._progress(channel, video),
                should_stop=self._should_stop)
        except Exception as error:
            self._failed(channel, self.db.get(video.id), error)
        else:
            self._succeeded(channel, self.db.get(video.id), request, result)

    def _progress(self, channel: Channel, video: Video) -> Callable[[int, int], None]:
        reported = [0]

        def report(sent: int, total: int) -> None:
            self._heartbeat()
            quarter = sent * 4 // total
            if reported[0] < quarter < 4:
                reported[0] = quarter
                log.info("%s/%s: %d%% sent", channel.name, video.filename, quarter * 25)

        return report

    def _prepare(self, channel: Channel, video: Video,
                 path: Path) -> uploader.UploadRequest | None:
        """Check everything once more, right before the first byte is sent."""
        now = self._clock()
        try:
            if files.signature(path) != (video.file_size, video.mtime_ns):
                self.folder_changed(channel.name)
                self.db.update(video.id, now, status=Status.DETECTED,
                               last_error="the file changed; checking it again")
                return None
            package = metadata.load_package(path, channel.paths, channel.settings, now)
            problem = files.video_problem(path, channel.settings.shorts_only)
        except (OSError, metadata.MetadataError) as error:
            problem = str(error)
        if problem:
            log.warning("%s/%s: not uploaded: %s", channel.name, video.filename, problem)
            self.db.update(video.id, now, status=Status.DETECTED, last_error=problem)
            return None
        request = package.request
        self.db.update(
            video.id, now, status=Status.UPLOADING, snapshot=_snapshot(request),
            upload_started_at=to_text(now), next_attempt_at=None,
            title=request.title, privacy_status=request.privacy_status,
            publish_at=to_text(request.publish_at) if request.publish_at else None,
            thumbnail=package.thumbnail.name if package.thumbnail else None)
        return request

    @staticmethod
    def _replaced(path: Path, video: Video) -> bool:
        try:
            if files.signature(path) == (video.file_size, video.mtime_ns):
                return False
            return files.sha256(path) != video.file_hash
        except OSError:
            return False  # the uploader reports a missing file

    def _abandon_changed_file(self, channel: Channel, video: Video,
                              final_sent: bool) -> None:
        if final_sent:
            self._failed(channel, video, uploader.OutcomeUnknownError(
                "the file changed after the whole of it had been sent. The video "
                "may be on the channel: check YouTube Studio"))
            return
        self.folder_changed(channel.name)
        self.db.update(
            video.id, self._clock(), status=Status.DETECTED, session=None,
            session_final=0, snapshot=None,
            last_error="the file changed during the upload; checking it again")

    def _succeeded(self, channel: Channel, video: Video,
                   request: uploader.UploadRequest, result: uploader.UploadResult) -> None:
        now = self._clock()
        if request.publish_at and request.publish_at > now:
            status = Status.SCHEDULED
        elif request.publish_at or request.privacy_status == "public":
            status = Status.PUBLISHED
        else:
            status = Status.UPLOADED
        wanted = video.thumbnail is not None
        delay = timedelta(minutes=channel.settings.thumbnail_delay_minutes)
        self.db.update(
            video.id, now, status=status, youtube_id=result.video_id,
            youtube_url=result.url, upload_completed_at=to_text(now), session=None,
            session_final=0, retry_count=0, network_retries=0, next_attempt_at=None,
            last_error="; ".join(result.warnings) or None,
            thumbnail_status=THUMB_PENDING if wanted else THUMB_NONE,
            thumbnail_next_at=to_text(now + delay) if wanted else None)
        log.info("%s/%s: %s %s", channel.name, video.filename, status, result.url)
        self._file_away(channel)

    def _failed(self, channel: Channel, video: Video, error: Exception) -> None:
        now = self._clock()
        if not isinstance(error, (auth.AuthError, uploader.UploadError)):
            log.error("%s/%s: unexpected error", channel.name, video.filename,
                      exc_info=error)
        decision = retry.decide(
            error, channel.settings, now, video.retry_count, video.network_retries,
            bool(video.session_final))
        if decision.hold_kind:
            self._hold(channel, decision, now)

        keeps_session = video.session is not None and not decision.drop_session
        values = {"last_error": decision.reason}
        if not keeps_session:
            values.update(session=None, session_final=0)
        values["status"] = Status.UPLOADING if keeps_session else Status.QUEUED

        if decision.action is retry.Action.RETRY:
            counter = "network_retries" if decision.network else "retry_count"
            values[counter] = getattr(video, counter) + 1
            values["next_attempt_at"] = to_text(now + decision.wait)
            log.warning("%s/%s: %s; trying again in %d s", channel.name, video.filename,
                        decision.reason, decision.wait.total_seconds())
        elif decision.action is retry.Action.NEW_DETAILS:
            values["status"] = Status.DETECTED
            log.warning("%s/%s: %s", channel.name, video.filename, decision.reason)
        elif decision.action is retry.Action.FAIL:
            values.update(status=Status.FAILED, session=None, session_final=0,
                          next_attempt_at=None, needs_check=int(decision.needs_check))
            if isinstance(error, uploader.WrongChannelError):
                values.update(youtube_id=error.result.video_id,
                              youtube_url=error.result.url,
                              upload_completed_at=to_text(now))
            log.error("%s/%s: failed: %s", channel.name, video.filename, decision.reason)
        else:
            log.info("%s/%s: %s", channel.name, video.filename, decision.reason)

        video = self.db.update(video.id, now, **values)
        if video.status is Status.FAILED:
            self._file_away(channel)

    def _hold(self, channel: Channel, decision: retry.Decision, now: datetime) -> None:
        scope = channel_scope(channel)
        if decision.hold_project:
            try:
                scope = self._project_of(channel)
            except auth.AuthError:
                pass
        self.db.set_hold(scope, decision.hold_kind, decision.reason,
                         decision.hold_until, now)
        until = decision.hold_until.isoformat() if decision.hold_until else "fixed"
        log.warning("%s: paused (%s) until %s: %s", channel.name, decision.hold_kind,
                    until, decision.reason)

    # --- thumbnails --------------------------------------------------------

    def _thumbnail_one(self, channel: Channel) -> bool:
        # the daily upload limit says nothing about thumbnails
        if any(hold.kind != "upload limit" for hold in self.holds(channel)):
            return False
        now = self._clock()
        for video in self.db.videos(channel.name, ON_YOUTUBE):
            if (video.thumbnail_status != THUMB_PENDING
                    or from_text(video.thumbnail_next_at) > now):
                continue
            try:
                self._connect(channel).set_thumbnail(
                    video.youtube_id, thumbnail_path(channel, video))
            except Exception as error:
                self._thumbnail_failed(channel, video, error)
            else:
                self.db.update(video.id, now, thumbnail_status=THUMB_SET,
                               thumbnail_next_at=None, last_error=None)
                log.info("%s/%s: thumbnail set", channel.name, video.filename)
            return True
        return False

    def _thumbnail_failed(self, channel: Channel, video: Video,
                          error: Exception) -> None:
        now = self._clock()
        decision = retry.decide(error, channel.settings, now, video.thumbnail_retries,
                                video.network_retries, False)
        values = {"last_error": f"thumbnail: {decision.reason}"}
        if isinstance(error, uploader.UploadLimitError):
            values["thumbnail_next_at"] = to_text(decision.hold_until)
        elif decision.hold_kind in ("auth", "quota"):
            self._hold(channel, decision, now)
        elif decision.action is retry.Action.RETRY:
            counter = "network_retries" if decision.network else "thumbnail_retries"
            values[counter] = getattr(video, counter) + 1
            values["thumbnail_next_at"] = to_text(now + decision.wait)
        else:
            # not allowed for this channel, or a bad image: the video itself is fine
            values.update(thumbnail_status=THUMB_FAILED, thumbnail_next_at=None)
        self.db.update(video.id, now, **values)
        log.warning("%s/%s: thumbnail not set: %s", channel.name, video.filename,
                    decision.reason)

    # --- filing ------------------------------------------------------------

    def _file_away(self, channel: Channel) -> None:
        """Move finished and failed videos out of input/, with their files."""
        for video in self.db.videos(channel.name, [*ON_YOUTUBE, Status.FAILED]):
            if video.folder:
                continue
            source = channel.paths.videos / video.filename
            try:
                # never move a newer file that happens to have the same name
                if files.signature(source) != (video.file_size, video.mtime_ns):
                    if files.sha256(source) != video.file_hash:
                        continue
                self._move_files(channel, video, source)
            except FileNotFoundError:
                continue
            except OSError as error:
                log.warning("%s/%s: cannot move yet (%s)", channel.name,
                            video.filename, error)

    def _move_files(self, channel: Channel, video: Video, source: Path) -> None:
        """Copy the small files first, move the video, then tidy the originals.

        If the video cannot be moved, everything stays where it was.
        """
        failed = video.status is Status.FAILED
        parent = channel.paths.failed if failed else channel.paths.uploaded
        folder = files.unused_folder(parent, f"{video.id}-{source.stem}")
        folder.mkdir(parents=True)
        described = metadata.metadata_path(source, channel.paths)
        originals: list[Path] = []
        try:
            if described.is_file():
                shutil.copy2(described, folder / described.name)
                originals.append(described)
            elif video.snapshot:
                (folder / described.name).write_text(video.snapshot, encoding="utf-8")
            if video.thumbnail:
                image = channel.paths.thumbnails / video.thumbnail
                if image.is_file():
                    shutil.copy2(image, folder / image.name)
                    shared = any(
                        other.id != video.id and other.thumbnail == video.thumbnail
                        and not other.folder
                        for other in self.db.videos(channel.name))
                    if not shared:
                        originals.append(image)
            files.move(source, folder / video.filename)
        except OSError:
            # the folder was made a moment ago and holds only copies
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self.db.update(video.id, self._clock(),
                       folder=folder.relative_to(channel.paths.root).as_posix())
        if failed:
            (folder / "error.txt").write_text(f"{video.last_error}\n", encoding="utf-8")
        for path in originals:
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                log.warning("%s: %s was copied but not removed (%s)", channel.name,
                            path.name, error)
