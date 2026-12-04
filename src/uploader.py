"""Resumable video uploads and thumbnails through the YouTube Data API.

One call makes one attempt. When it fails, the exception says what kind of
failure it was, and the last session passed to ``on_session`` lets a later call
continue where this one stopped. Waiting and retrying belong to the caller.
"""

from __future__ import annotations

import http.client
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import google_auth_httplib2
import httplib2
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, build_http

from src import auth

log = logging.getLogger(__name__)

PRIVACY_STATUSES = ("private", "unlisted", "public")
THUMBNAIL_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
_MAX_STALLS = 5  # chunks in a row that move nothing forward
_NETWORK_ERRORS = (httplib2.HttpLib2Error, http.client.HTTPException, OSError,
                   TransportError)

_QUOTA = {"quotaExceeded", "dailyLimitExceeded"}
_UPLOAD_LIMIT = {"uploadLimitExceeded", "uploadRateLimitExceeded"}
_BUSY = {"rateLimitExceeded", "userRateLimitExceeded", "backendError", "internalError"}
_SETUP = {"accessNotConfigured", "SERVICE_DISABLED", "youtubeSignupRequired"}


class UploadError(Exception):
    """Base class. ``reason`` is YouTube's short error code, when there is one."""

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


class TransientUploadError(UploadError):
    """Network or server trouble: try again after a pause."""

    def __init__(self, message: str, reason: str | None = None, network: bool = False):
        super().__init__(message, reason)
        self.network = network  # true when YouTube could not be reached at all


class QuotaExceededError(UploadError):
    """The API project's daily quota is used up."""


class UploadLimitError(UploadError):
    """The channel has reached its own upload limit."""


class SetupError(UploadError):
    """Something in the Google project or channel needs the user's attention."""


class PermanentUploadError(UploadError):
    """This video cannot be uploaded as it is."""


class SessionExpiredError(UploadError):
    """The saved session is unusable and no video was created: start again."""


class OutcomeUnknownError(UploadError):
    """The video may exist on YouTube. Never upload it again automatically."""


class StateNotSavedError(UploadError):
    """The session could not be recorded, so sending was stopped."""


class UploadStopped(UploadError):
    """Stopped on request; the session can be resumed."""


class WrongChannelError(UploadError):
    """The video went to another channel than the expected one."""

    def __init__(self, message: str, result: "UploadResult"):
        super().__init__(message, "wrongChannel")
        self.result = result


@dataclass(frozen=True)
class UploadRequest:
    video: Path
    title: str
    made_for_kids: bool
    contains_synthetic_media: bool
    description: str = ""
    tags: tuple[str, ...] = ()
    category_id: str = "1"
    privacy_status: str = "private"
    publish_at: datetime | None = None


@dataclass(frozen=True)
class UploadSession:
    """What is needed to continue an upload. ``uri`` grants access: keep it secret."""

    uri: str
    file_size: int
    final_chunk_sent: bool = False


@dataclass(frozen=True)
class UploadResult:
    video_id: str
    url: str
    channel_id: str | None
    privacy_status: str | None
    publish_at: str | None
    warnings: tuple[str, ...] = ()


def video_url(video_id: str) -> str:
    # YouTube sends this on to the normal page if the video is not a Short
    return f"https://youtube.com/shorts/{video_id}"


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def request_body(request: UploadRequest) -> dict:
    status = {
        "privacyStatus": request.privacy_status,
        "selfDeclaredMadeForKids": request.made_for_kids,
        "containsSyntheticMedia": request.contains_synthetic_media,
    }
    if request.publish_at is not None:
        status["publishAt"] = _rfc3339(request.publish_at)
    return {
        "snippet": {
            "title": request.title,
            "description": request.description,
            "tags": list(request.tags),
            "categoryId": request.category_id,
        },
        "status": status,
    }


def check_schedule(request: UploadRequest, now: datetime, min_lead: timedelta) -> None:
    """Refuse visibility and publication times that could publish by accident."""
    if request.privacy_status not in PRIVACY_STATUSES:
        raise PermanentUploadError(
            f"privacy status must be one of {', '.join(PRIVACY_STATUSES)}",
            "invalidPrivacy")
    if request.publish_at is None:
        return
    if request.publish_at.utcoffset() is None:
        raise PermanentUploadError("the publication time has no timezone",
                                   "invalidPublishAt")
    if request.privacy_status != "private":
        raise PermanentUploadError("a scheduled video must be private",
                                   "invalidPublishAt")
    # YouTube publishes at once when the time is already past
    if request.publish_at - now < min_lead:
        minutes = int(min_lead.total_seconds() // 60)
        raise PermanentUploadError(
            f"the publication time {request.publish_at.isoformat()} is less than "
            f"{minutes} minutes away", "publishTimeTooClose")


def _error_reason(error: HttpError) -> str | None:
    try:
        detail = json.loads(error.content.decode("utf-8"))["error"]
        for key in ("errors", "details"):
            for item in detail.get(key) or []:
                if item.get("reason"):
                    return item["reason"]
        return detail.get("status")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def explain_http_error(error: HttpError) -> Exception:
    status = error.resp.status
    reason = _error_reason(error)
    # error.reason is Google's sentence; str(error) would include the session address
    message = f"YouTube answered HTTP {status}"
    message += f" ({reason})" if reason else ""
    message += f": {error.reason}" if error.reason else ""

    if reason in _UPLOAD_LIMIT:
        return UploadLimitError(message, reason)
    if reason in _QUOTA:
        return QuotaExceededError(message, reason)
    if reason in _SETUP:
        return SetupError(message, reason)
    if status == 401 or reason == "insufficientPermissions":
        return auth.AuthRequiredError(f"{message}. Run: {auth.AUTH_COMMAND}")
    if reason in _BUSY or status in (408, 429) or status >= 500:
        return TransientUploadError(message, reason)
    if status == 403:
        return SetupError(message, reason)
    return PermanentUploadError(message, reason)


def _explain(error: Exception, session: UploadSession | None) -> Exception | None:
    if isinstance(error, HttpError):
        if session and error.resp.status in (404, 410):
            return _lost_session(session, "YouTube no longer knows the upload session")
        return explain_http_error(error)
    if isinstance(error, RefreshError):
        return auth.explain_refresh_error(error)
    if isinstance(error, _NETWORK_ERRORS):
        return TransientUploadError(f"network problem ({type(error).__name__})",
                                    network=True)
    return None


def _lost_session(session: UploadSession, why: str) -> UploadError:
    if session.final_chunk_sent:
        return OutcomeUnknownError(
            f"{why} after the whole file had been sent. The video may be on the "
            "channel: check YouTube Studio before uploading it again.")
    return SessionExpiredError(f"{why}. No video was created; start again.")


class _SessionRecorder:
    """Sits between the library and the network and records the session in time.

    The session is saved as soon as YouTube creates it, and marked before the
    last piece of the file leaves, so that a crash at any moment is recoverable.
    """

    def __init__(self, inner, file_size: int, session: UploadSession | None, on_session):
        self._inner = inner
        self._file_size = file_size
        self._on_session = on_session
        self.session = session

    def _save(self, session: UploadSession) -> None:
        if self._on_session is not None:
            try:
                self._on_session(session)
            except Exception as error:
                raise StateNotSavedError(
                    f"could not record the upload session ({type(error).__name__})"
                ) from error
        self.session = session

    def request(self, uri, method="GET", body=None, headers=None, **options):
        content_range = (headers or {}).get("Content-Range", "")
        last_byte = f"-{self._file_size - 1}/{self._file_size}"
        if (method == "PUT" and self.session and not self.session.final_chunk_sent
                and content_range.endswith(last_byte)):
            self._save(replace(self.session, final_chunk_sent=True))
        response, content = self._inner.request(
            uri, method, body=body, headers=headers, **options)
        location = response.get("location")
        if location and method == "POST" and response.status == 200:
            self._save(UploadSession(location, self._file_size))
        elif location and response.status == 308 and self.session:
            self._save(replace(self.session, uri=location))
        return response, content


class Uploader:
    def __init__(self, youtube, transport, chunk_size: int, min_publish_lead: timedelta,
                 expected_channel_id: str = "",
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._youtube = youtube
        self._transport = transport
        self._chunk_size = chunk_size
        self._min_lead = min_publish_lead
        self._expected_channel = expected_channel_id
        self._clock = clock

    @classmethod
    def connect(cls, credentials, settings, channel_id: str = "") -> "Uploader":
        transport = google_auth_httplib2.AuthorizedHttp(credentials, http=build_http())
        # the description of the API ships with the library; nothing is downloaded
        youtube = build("youtube", "v3", http=transport, cache_discovery=False,
                        static_discovery=True)
        return cls(youtube, transport, settings.upload_chunk_mb * 1024 * 1024,
                   timedelta(minutes=settings.min_publish_lead_minutes),
                   channel_id)

    def upload(self, request: UploadRequest, session: UploadSession | None = None,
               on_session: Callable[[UploadSession], None] | None = None,
               on_progress: Callable[[int, int], None] | None = None,
               should_stop: Callable[[], bool] | None = None) -> UploadResult:
        """Upload one video, or continue the given session."""
        try:
            size = request.video.stat().st_size
        except FileNotFoundError:
            if session:
                raise _lost_session(session, "The video file is gone") from None
            raise PermanentUploadError(f"video not found: {request.video.name}",
                                       "fileMissing") from None
        if size == 0:
            raise PermanentUploadError(f"{request.video.name} is empty", "fileEmpty")
        if session and session.file_size != size:
            raise _lost_session(session, "The file changed since the upload started")

        try:
            check_schedule(request, self._clock(), self._min_lead)
        except PermanentUploadError:
            if session is None:
                raise
            # Too late to send more, but the video may already be complete.
            finished = self._ask_if_complete(session)
            if finished is None:
                raise
            return self._result(request, finished)

        response = self._send(request, size, session, on_session, on_progress,
                              should_stop)
        if on_progress:
            on_progress(size, size)
        return self._result(request, response)

    def _send(self, request, size, session, on_session, on_progress, should_stop) -> dict:
        media = MediaFileUpload(str(request.video), mimetype="video/mp4",
                                chunksize=self._chunk_size, resumable=True)
        try:
            insert = self._youtube.videos().insert(
                part="snippet,status", body=request_body(request), media_body=media)
            recorder = _SessionRecorder(self._transport, size, session, on_session)
            if session:
                insert.resumable_uri = session.uri
                # makes the library ask how much arrived before it sends anything
                insert._in_error_state = True
            furthest, stalls, response = -1, 0, None
            while response is None:
                if should_stop and should_stop():
                    raise UploadStopped("upload stopped on request")
                try:
                    status, response = insert.next_chunk(http=recorder)
                except UploadError:
                    raise
                except Exception as error:
                    explained = _explain(error, recorder.session)
                    if explained is None:
                        raise
                    raise explained from error
                if response is None:
                    done = status.resumable_progress
                    stalls = 0 if done > furthest else stalls + 1
                    furthest = max(furthest, done)
                    if stalls >= _MAX_STALLS:
                        raise TransientUploadError("the upload stopped making progress")
                    if on_progress:
                        on_progress(done, size)
            return response
        finally:
            # Windows cannot move a file that is still open
            media.stream().close()

    def _ask_if_complete(self, session: UploadSession) -> dict | None:
        """Ask about a session without sending any of the file."""
        try:
            response, content = self._transport.request(
                session.uri, "PUT",
                headers={"Content-Range": f"bytes */{session.file_size}",
                         "content-length": "0"})
            if response.status in (200, 201):
                return json.loads(content.decode("utf-8"))
            if response.status == 308:
                return None
            raise HttpError(response, content)
        except Exception as error:
            explained = _explain(error, session)
            if explained is None:
                raise
            raise explained from error

    def _result(self, request: UploadRequest, response: dict) -> UploadResult:
        video_id = response.get("id") if isinstance(response, dict) else None
        if not video_id:
            raise OutcomeUnknownError(
                "YouTube accepted the file but returned no video ID. Check YouTube "
                "Studio before uploading it again.")
        status = response.get("status") or {}
        channel = (response.get("snippet") or {}).get("channelId")
        privacy, publish_at = status.get("privacyStatus"), status.get("publishAt")

        warnings = []
        if privacy and privacy != request.privacy_status:
            warnings.append(f"YouTube set the visibility to {privacy}, "
                            f"not {request.privacy_status}")
        if request.publish_at is not None and not publish_at:
            warnings.append("YouTube did not confirm the publication time")
        if self._expected_channel and not channel:
            warnings.append("YouTube did not say which channel received the video")
        result = UploadResult(video_id, video_url(video_id), channel, privacy,
                              publish_at, tuple(warnings))
        for warning in warnings:
            log.warning("%s: %s", video_id, warning)
        log.info("Uploaded %s as %s", request.video.name, video_id)
        if self._expected_channel and channel and channel != self._expected_channel:
            raise WrongChannelError(
                f"video {video_id} went to channel {channel}, not "
                f"{self._expected_channel}", result)
        return result

    def set_thumbnail(self, video_id: str, image: Path) -> None:
        mimetype = THUMBNAIL_TYPES.get(image.suffix.lower())
        if mimetype is None:
            raise PermanentUploadError("a thumbnail must be a JPG or PNG file",
                                       "invalidImage")
        if not image.is_file() or image.stat().st_size == 0:
            raise PermanentUploadError(f"thumbnail missing or empty: {image.name}",
                                       "fileMissing")
        media = MediaFileUpload(str(image), mimetype=mimetype, resumable=False)
        try:
            self._youtube.thumbnails().set(videoId=video_id, media_body=media).execute(
                http=self._transport)
        except HttpError as error:
            if error.resp.status == 404:
                # a just-uploaded video can be unknown to this method for a while
                raise TransientUploadError(
                    f"YouTube cannot find video {video_id} yet", "videoNotFound"
                ) from error
            raise explain_http_error(error) from error
        except (RefreshError, *_NETWORK_ERRORS) as error:
            raise _explain(error, None) from error
        finally:
            media.stream().close()
        log.info("Set the thumbnail of %s", video_id)
