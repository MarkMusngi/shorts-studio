"""What to do after a failed upload: wait, pause, ask the user or give up."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from src import auth, uploader
from src.config import Settings
from src.scheduler import next_quota_reset

# the channel's upload limit is a rolling window, so look again every few hours
UPLOAD_LIMIT_WAIT = timedelta(hours=3)
SETUP_WAIT = timedelta(hours=1)


class Action(Enum):
    RETRY = "retry"          # try this video again later
    HOLD = "hold"            # pause the channel or project; the video is fine
    FAIL = "fail"            # give up on this video
    NEW_DETAILS = "details"  # the user has to change the metadata
    STOPPED = "stopped"      # we were asked to stop


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    wait: timedelta = timedelta()
    network: bool = False       # counted apart: an offline PC never fails a video
    drop_session: bool = False
    needs_check: bool = False
    hold_project: bool = False  # the hold covers every channel of the Google project
    hold_kind: str = ""
    hold_until: datetime | None = None


def backoff(attempt: int, base_seconds: int, cap_seconds: int,
            chance: Callable[[], float] = random.random) -> timedelta:
    """Exponential backoff with jitter: between half and all of the doubled delay."""
    full = min(cap_seconds, base_seconds * 2 ** min(max(attempt - 1, 0), 30))
    return timedelta(seconds=full / 2 + chance() * full / 2)


def decide(error: Exception, settings: Settings, now: datetime, retry_count: int,
           network_retries: int, final_sent: bool,
           chance: Callable[[], float] = random.random) -> Decision:
    reason = str(error) or type(error).__name__

    def hold(kind: str, until: datetime | None, **extra) -> Decision:
        return Decision(Action.HOLD, reason, hold_kind=kind, hold_until=until, **extra)

    def give_up(needs_check: bool = final_sent) -> Decision:
        if needs_check:
            return Decision(
                Action.FAIL, f"{reason}. The video may be on the channel: check "
                "YouTube Studio before retrying.", needs_check=True)
        return Decision(Action.FAIL, reason)

    if isinstance(error, uploader.UploadStopped):
        return Decision(Action.STOPPED, reason)
    if isinstance(error, (auth.AuthTemporaryError, uploader.TransientUploadError)):
        network = (isinstance(error, auth.AuthTemporaryError)
                   or getattr(error, "network", False))
        attempt = (network_retries if network else retry_count) + 1
        if not network and attempt > settings.max_retries:
            return give_up()
        return Decision(
            Action.RETRY, reason, network=network,
            wait=backoff(attempt, settings.retry_base_seconds,
                         settings.retry_max_seconds, chance))
    if isinstance(error, auth.AuthError):  # needs the user: sign-in or client file
        return hold("auth", None)
    if isinstance(error, uploader.QuotaExceededError):
        return hold("quota", next_quota_reset(now), hold_project=True)
    if isinstance(error, uploader.UploadLimitError):
        return hold("upload limit", now + UPLOAD_LIMIT_WAIT)
    if isinstance(error, uploader.SetupError):
        return hold("setup", now + SETUP_WAIT)
    if isinstance(error, uploader.WrongChannelError):
        return Decision(Action.FAIL, reason, needs_check=True, hold_kind="auth")
    if isinstance(error, uploader.OutcomeUnknownError):
        return Decision(Action.FAIL, reason, needs_check=True)
    if isinstance(error, uploader.PermanentUploadError):
        if error.reason == "publishTimeTooClose" and not final_sent:
            return Decision(Action.NEW_DETAILS, reason, drop_session=True)
        return give_up()

    # an expired session, a database problem or something unforeseen
    attempt = retry_count + 1
    drop = isinstance(error, uploader.SessionExpiredError)
    if attempt > settings.max_retries:
        return give_up(final_sent and not drop)
    return Decision(
        Action.RETRY, reason, drop_session=drop,
        wait=backoff(attempt, settings.retry_base_seconds, settings.retry_max_seconds,
                     chance))
