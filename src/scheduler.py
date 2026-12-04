"""When to upload, and the timers that wake the worker.

Each upload time opens room for one upload that day. Counting passed times
against finished uploads, instead of firing once per time, means a PC that was
off at 12:00 catches up when it starts, still within the daily maximum.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.config import Channel, Settings
from src.database import Video, from_text

# YouTube's daily quotas reset at midnight here
_QUOTA_ZONE = "America/Los_Angeles"


def _local(settings: Settings, day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=settings.tzinfo)


def day_bounds(settings: Settings, now: datetime) -> tuple[datetime, datetime]:
    """The start and end of the local day that contains ``now``."""
    today = now.astimezone(settings.tzinfo).date()
    return (_local(settings, today, time()),
            _local(settings, today + timedelta(days=1), time()))


def slots_on(settings: Settings, day: date) -> list[datetime]:
    return [_local(settings, day, time.fromisoformat(text))
            for text in settings.upload_times]


def slots_passed(settings: Settings, now: datetime) -> int:
    today = now.astimezone(settings.tzinfo).date()
    return sum(slot <= now for slot in slots_on(settings, today))


def next_slot(settings: Settings, now: datetime) -> datetime:
    today = now.astimezone(settings.tzinfo).date()
    upcoming = [*slots_on(settings, today),
                *slots_on(settings, today + timedelta(days=1))]
    return next(slot for slot in upcoming if slot > now)


def queue_order(video: Video) -> tuple:
    """Earliest publication first, then unscheduled videos as they arrived."""
    return (video.publish_at is None, video.publish_at or "", video.detected_at, video.id)


def cannot_wait(video: Video, settings: Settings, now: datetime) -> bool:
    """Would waiting for the next upload time miss the publication time?"""
    if video.publish_at is None:
        return False
    lead = timedelta(minutes=settings.min_publish_lead_minutes)
    return from_text(video.publish_at) - lead <= next_slot(settings, now)


def next_video(queued: Iterable[Video], settings: Settings, now: datetime,
               used_today: int) -> Video | None:
    """The video to upload now, if the schedule allows one.

    ``used_today`` counts uploads finished today plus those still unfinished.
    """
    if used_today >= settings.max_uploads_per_day:
        return None
    ready = sorted(
        (video for video in queued
         if video.next_attempt_at is None or from_text(video.next_attempt_at) <= now),
        key=queue_order)
    if not ready:
        return None
    if settings.upload_at_once or settings.require_approval:
        # starting the uploader (or approving a file by hand) is the go-ahead;
        # each video stays private until its own publication time
        return ready[0]
    allowed = min(slots_passed(settings, now), settings.max_uploads_per_day)
    if used_today < allowed or cannot_wait(ready[0], settings, now):
        return ready[0]
    return None


def next_quota_reset(now: datetime) -> datetime:
    zone = ZoneInfo(_QUOTA_ZONE)
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), tzinfo=zone).astimezone(timezone.utc)


class Timers:
    """APScheduler jobs that only wake the worker; the worker decides what to do."""

    def __init__(self, wake: Callable[[], None], rescan: Callable[[], None]):
        self._wake = wake
        self._rescan = rescan
        self._signature: tuple | None = None
        self.scheduler = BackgroundScheduler(
            timezone=timezone.utc,
            job_defaults={"coalesce": True, "max_instances": 1,
                          "misfire_grace_time": 3600})

    def start(self) -> None:
        self.scheduler.start()

    def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def sync(self, channels: Iterable[Channel], rescan_seconds: int) -> None:
        """Rebuild the jobs when channels or their upload times have changed."""
        channels = list(channels)
        signature = (rescan_seconds, *(
            (c.name, c.settings.timezone, c.settings.upload_times) for c in channels))
        if signature == self._signature:
            return
        self._signature = signature
        self.scheduler.remove_all_jobs()
        self.scheduler.add_job(self._rescan, IntervalTrigger(seconds=rescan_seconds),
                               id="rescan")
        for channel in channels:
            for text in channel.settings.upload_times:
                hour, minute = text.split(":")
                self.scheduler.add_job(
                    self._wake, id=f"{channel.name}@{text}",
                    trigger=CronTrigger(hour=int(hour), minute=int(minute),
                                        timezone=channel.settings.tzinfo))
