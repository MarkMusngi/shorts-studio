"""The scheduling and retry rules on their own."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src import auth, config, retry, scheduler, uploader
from src.database import Status, Video, to_text
from src.retry import Action
from tests.helpers import Clock

SETTINGS = config.load_settings(config.CODE_ROOT / "config" / "settings.json")
NOW = Clock(12, 30)()


def video(number=1, publish=None, next_attempt=None, detected=NOW):
    blank = dict.fromkeys(Video.__dataclass_fields__)
    blank.update(id=number, status=Status.QUEUED, detected_at=to_text(detected),
                 publish_at=to_text(publish) if publish else None,
                 next_attempt_at=to_text(next_attempt) if next_attempt else None)
    return Video(**blank)


# --- schedule --------------------------------------------------------------

def test_day_is_the_local_day():
    start, end = scheduler.day_bounds(SETTINGS, NOW)
    assert (start, end) == (Clock(0, 0)(), Clock(0, 0, day=2)())


@pytest.mark.parametrize("hour, minute, passed", [
    (0, 0, 0), (11, 59, 0), (12, 0, 1), (18, 0, 2), (23, 59, 3),
])
def test_passed_upload_times(hour, minute, passed):
    assert scheduler.slots_passed(SETTINGS, Clock(hour, minute)()) == passed


@pytest.mark.parametrize("hour, expected", [
    (9, Clock(12)()), (12, Clock(18)()), (22, Clock(12, day=2)()),
])
def test_next_upload_time(hour, expected):
    assert scheduler.next_slot(SETTINGS, Clock(hour)()) == expected


def test_upload_times_follow_daylight_saving():
    eastern = replace(SETTINGS, timezone="America/New_York", upload_times=("12:00",))
    winter = scheduler.next_slot(eastern, datetime(2026, 3, 7, 18, tzinfo=timezone.utc))
    summer = scheduler.next_slot(eastern, datetime(2026, 3, 8, 12, tzinfo=timezone.utc))
    assert winter.astimezone(timezone.utc).hour == 16
    assert summer.astimezone(timezone.utc).hour == 16
    before = scheduler.next_slot(eastern, datetime(2026, 3, 6, 12, tzinfo=timezone.utc))
    assert before.astimezone(timezone.utc).hour == 17


def test_earliest_publication_goes_first_and_unscheduled_last():
    rows = [video(1), video(2, publish=Clock(9, day=9)()),
            video(3, publish=Clock(9, day=7)())]
    assert scheduler.next_video(rows, SETTINGS, NOW, 0).id == 3
    assert [v.id for v in sorted(rows, key=scheduler.queue_order)] == [3, 2, 1]


def test_no_upload_when_the_times_are_used_up():
    assert scheduler.next_video([video()], SETTINGS, NOW, 1) is None


def test_urgent_video_may_go_early_but_not_past_the_maximum():
    soon = video(publish=NOW + timedelta(hours=3))
    assert scheduler.next_video([soon], SETTINGS, NOW, 1) is soon
    assert scheduler.next_video([soon], SETTINGS, NOW, 3) is None


def test_approved_video_goes_at_once_but_not_past_the_maximum():
    gated = replace(SETTINGS, require_approval=True)
    early = Clock(0, 45)()
    approved = video(publish=Clock(13, 5)())
    assert scheduler.next_video([approved], SETTINGS, early, 0) is None
    assert scheduler.next_video([approved], gated, early, 0) is approved
    assert scheduler.next_video([approved], gated, early, 3) is None


def test_upload_at_once_ignores_upload_times_but_not_the_maximum():
    now_mode = replace(SETTINGS, upload_at_once=True)
    early = Clock(0, 45)()
    waiting = video()
    assert scheduler.next_video([waiting], SETTINGS, early, 0) is None
    assert scheduler.next_video([waiting], now_mode, early, 0) is waiting
    assert scheduler.next_video([waiting], now_mode, early, 3) is None


def test_video_waiting_after_a_failure_is_skipped():
    rows = [video(1, publish=Clock(9, day=2)(), next_attempt=NOW + timedelta(minutes=5)),
            video(2)]
    assert scheduler.next_video(rows, SETTINGS, NOW, 0).id == 2
    assert scheduler.next_video(rows[:1], SETTINGS, NOW, 0) is None


@pytest.mark.parametrize("now, expected", [
    ("2026-12-01T04:00:00+00:00", "2026-12-01T08:00:00+00:00"),
    ("2026-12-01T09:00:00+00:00", "2026-12-02T08:00:00+00:00"),
    ("2026-07-01T09:00:00+00:00", "2026-07-02T07:00:00+00:00"),
])
def test_quota_resets_at_pacific_midnight(now, expected):
    assert scheduler.next_quota_reset(datetime.fromisoformat(now)) == \
        datetime.fromisoformat(expected)


def test_timers_follow_the_channels(tmp_path):
    from tests.helpers import make_channel, make_home

    paths = make_home(tmp_path)
    one = make_channel(paths, "one", upload_times=["08:15"])
    timers = scheduler.Timers(lambda: None, lambda: None)
    timers.sync([one], 300)
    assert {job.id for job in timers.scheduler.get_jobs()} == {"rescan", "one@08:15"}
    timers.sync([], 300)
    assert {job.id for job in timers.scheduler.get_jobs()} == {"rescan"}
    timers.start()
    timers.stop()


# --- retries ---------------------------------------------------------------

@pytest.mark.parametrize("attempt, low, high", [
    (1, 30, 60), (2, 60, 120), (5, 480, 960), (20, 10800, 21600), (10_000, 10800, 21600),
])
def test_backoff_doubles_with_jitter_up_to_the_cap(attempt, low, high):
    assert retry.backoff(attempt, 60, 21600, lambda: 0).total_seconds() == low
    assert retry.backoff(attempt, 60, 21600, lambda: 1).total_seconds() == high


def decide(error, retries=0, network=0, final=False):
    return retry.decide(error, SETTINGS, NOW, retries, network, final, lambda: 0.5)


@pytest.mark.parametrize("error, action, kind", [
    (uploader.TransientUploadError("x"), Action.RETRY, ""),
    (auth.AuthTemporaryError("x"), Action.RETRY, ""),
    (auth.AuthRequiredError("x"), Action.HOLD, "auth"),
    (auth.ClientFileError("x"), Action.HOLD, "auth"),
    (uploader.QuotaExceededError("x"), Action.HOLD, "quota"),
    (uploader.UploadLimitError("x"), Action.HOLD, "upload limit"),
    (uploader.SetupError("x"), Action.HOLD, "setup"),
    (uploader.PermanentUploadError("x"), Action.FAIL, ""),
    (uploader.PermanentUploadError("x", "publishTimeTooClose"), Action.NEW_DETAILS, ""),
    (uploader.OutcomeUnknownError("x"), Action.FAIL, ""),
    (uploader.SessionExpiredError("x"), Action.RETRY, ""),
    (uploader.StateNotSavedError("x"), Action.RETRY, ""),
    (uploader.UploadStopped("x"), Action.STOPPED, ""),
    (RuntimeError("x"), Action.RETRY, ""),
])
def test_each_failure_has_a_decision(error, action, kind):
    decision = decide(error)
    assert (decision.action, decision.hold_kind) == (action, kind)


def test_only_a_quota_pauses_the_whole_project():
    assert decide(uploader.QuotaExceededError("x")).hold_project
    assert not decide(uploader.UploadLimitError("x")).hold_project


@pytest.mark.parametrize("error", [
    uploader.TransientUploadError("x"), uploader.SessionExpiredError("x"),
    RuntimeError("x"),
])
def test_repeated_failures_end(error):
    assert decide(error, retries=SETTINGS.max_retries).action is Action.FAIL


def test_network_failures_never_end():
    error = uploader.TransientUploadError("x", network=True)
    decision = decide(error, retries=99, network=99)
    assert decision.action is Action.RETRY and decision.network


@pytest.mark.parametrize("error", [
    uploader.TransientUploadError("x"), uploader.PermanentUploadError("x"),
    RuntimeError("x"),
])
def test_failure_after_the_last_piece_asks_for_a_check(error):
    decision = decide(error, retries=99, final=True)
    assert decision.action is Action.FAIL and decision.needs_check


def test_late_publication_after_the_last_piece_asks_for_a_check():
    decision = decide(uploader.PermanentUploadError("x", "publishTimeTooClose"),
                      final=True)
    assert decision.action is Action.FAIL and decision.needs_check
