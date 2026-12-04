"""The whole pipeline: folders, queue, schedule, uploads and filing.

Real files, a real database and the real Google client library, against a
pretend YouTube and a clock the test controls.
"""

import json
from datetime import timedelta

import pytest

from src import auth, commands
from src.database import (THUMB_FAILED, THUMB_PENDING, THUMB_SET, Database, Status,
                          to_text)
from src.watcher import Intake
from src.worker import Worker, channel_scope
from tests.fake_youtube import FakeYouTube, error, reply
from tests.helpers import (CHANNEL_A, CHANNEL_B, Clock, drop, load, make_channel,
                           make_home, mp4, pretend_uploader)


class World:
    """A project folder with channels, one pretend YouTube per channel."""

    def __init__(self, folder, **settings):
        self.paths = make_home(folder, file_stable_seconds=30, **settings)
        self.clock = Clock(9, 0)
        self.channels = []
        self.youtube = {}
        self.projects = {}
        self.connect_errors = {}
        self.db = None
        self.restart()

    def add(self, name="stories", channel_id=CHANNEL_A, project="project:shared",
            **overrides):
        channel = make_channel(self.paths, name, channel_id, **overrides)
        self.channels.append(channel)
        self.youtube[name] = FakeYouTube(channel=channel_id)
        self.projects[name] = project
        return channel

    def restart(self):
        """What a reboot does: only the files and the database survive."""
        if self.db:
            self.db.close()
        self.db = Database(self.paths.database)
        self.worker = Worker(
            self.db, Intake(self.db), connect=self._connect,
            project_of=lambda channel: self.projects[channel.name], clock=self.clock)
        self.worker.recover()

    def _connect(self, channel):
        if channel.name in self.connect_errors:
            raise self.connect_errors[channel.name]
        return pretend_uploader(self.youtube[channel.name], channel.channel_id,
                                self.clock)

    def run(self, times=20):
        """Run until nothing more is due at this moment."""
        for _ in range(times):
            if not self.worker.run_once(self.channels):
                break

    def settle(self):
        """Let new files stop changing, then act."""
        self.worker.rescan_all()
        self.worker.run_once(self.channels)
        self.clock.advance(seconds=31)
        self.worker.rescan_all()
        self.run()

    def later(self, **amount):
        self.clock.advance(**amount)
        self.worker.rescan_all()
        self.run()

    def at(self, hour, minute=0, day=1):
        self.clock.set(hour, minute, day)
        self.worker.rescan_all()
        self.run()

    def one(self, name="story", channel="stories"):
        rows = [v for v in self.db.videos(channel) if v.filename == f"{name}.mp4"]
        assert len(rows) == 1, rows
        return rows[0]

    def uploads(self, channel="stories"):
        return len(self.youtube[channel].videos)


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    yield world
    world.db.close()


# --- the normal path -------------------------------------------------------

def test_video_goes_from_folder_to_scheduled_with_thumbnail(world):
    channel = world.add()
    publish = world.clock().replace(day=5, hour=12)
    video = drop(channel, publish=publish)

    world.settle()
    row = world.one()
    assert row.status is Status.QUEUED and world.uploads() == 0  # 12:00 not reached

    world.at(12, 0)
    row = world.one()
    assert row.status is Status.SCHEDULED
    assert row.youtube_url == "https://youtube.com/shorts/testVideo01"
    assert row.publish_at == to_text(publish)
    assert row.upload_started_at and row.upload_completed_at
    assert row.thumbnail_status == THUMB_PENDING
    assert row.session is None
    sent = world.youtube["stories"].metadata["status"]
    assert sent["privacyStatus"] == "private"
    assert sent["publishAt"] == "2026-12-05T04:00:00Z"
    folder = channel.paths.root / row.folder
    assert {p.name for p in folder.iterdir()} == {
        "story.json", "story.jpg", "story.mp4"}
    assert not video.exists()
    assert list(channel.paths.metadata.iterdir()) == []
    assert list(channel.paths.thumbnails.iterdir()) == []
    assert world.youtube["stories"].thumbnails == []  # waits for processing

    world.later(minutes=11)
    assert world.one().thumbnail_status == THUMB_SET
    assert [v for v, _ in world.youtube["stories"].thumbnails] == ["testVideo01"]

    world.at(12, 1, day=5)
    assert world.one().status is Status.PUBLISHED
    assert world.uploads() == 1


@pytest.mark.parametrize("privacy, expected", [
    ("private", Status.UPLOADED), ("unlisted", Status.UPLOADED),
    ("public", Status.PUBLISHED),
])
def test_unscheduled_videos(world, privacy, expected):
    drop(world.add(), privacy_status=privacy, thumbnail=False)
    world.settle()
    world.at(12, 0)
    assert world.one().status is expected
    assert world.one().thumbnail_status == ""


# --- the schedule ----------------------------------------------------------

def test_one_upload_per_time_in_publication_order(world):
    channel = world.add()
    for number, day in ((1, 9), (2, 7), (3, 8)):
        drop(channel, f"v{number}", publish=world.clock().replace(day=day))
    world.settle()
    titles = lambda: [d["snippet"]["title"] for d in
                      world.youtube["stories"].details.values()]
    world.at(12, 0)
    assert titles() == ["v2"]
    world.at(17, 59)
    assert titles() == ["v2"]
    world.at(18, 0)
    assert titles() == ["v2", "v3"]
    world.at(21, 0)
    assert titles() == ["v2", "v3", "v1"]


def test_missed_times_are_caught_up_within_the_daily_maximum(world):
    channel = world.add()
    for number in range(5):
        drop(channel, f"v{number}", thumbnail=False)
    world.clock.set(22, 0)  # the PC was off all day
    world.settle()
    assert world.uploads() == 3
    world.at(23, 59)
    assert world.uploads() == 3
    world.at(12, 0, day=2)
    assert world.uploads() == 4


def test_daily_maximum_survives_a_restart(world):
    channel = world.add(max_uploads_per_day=1)
    drop(channel, "a", thumbnail=False)
    drop(channel, "b", thumbnail=False)
    world.clock.set(22, 0)
    world.settle()
    world.restart()
    world.settle()
    assert world.uploads() == 1


def test_video_that_cannot_wait_is_uploaded_at_once(world):
    channel = world.add()
    drop(channel, publish=world.clock() + timedelta(hours=2), thumbnail=False)
    world.settle()
    assert world.uploads() == 1


def test_publication_time_that_passed_while_off_is_held(world):
    channel = world.add()
    drop(channel, publish=world.clock().replace(day=2))
    world.settle()
    world.clock.set(13, 0, day=3)
    world.restart()
    world.settle()
    row = world.one()
    assert row.status is Status.DETECTED
    assert "in the past" in row.last_error
    assert world.uploads() == 0

    drop(channel, publish=world.clock().replace(day=6))  # the user picks a new time
    world.settle()
    world.later(hours=10)
    assert world.one().status is Status.SCHEDULED


def test_automatic_upload_can_be_turned_off(world):
    drop(world.add(auto_upload=False))
    world.settle()
    world.at(22, 0)
    assert world.one().status is Status.QUEUED and world.uploads() == 0


def test_disabled_channel_is_left_alone(world):
    drop(world.add(enabled=False))
    world.settle()
    assert world.db.videos() == []


# --- intake ----------------------------------------------------------------

def test_file_is_not_taken_while_it_is_still_growing(world):
    video = drop(world.add())
    complete = video.read_bytes()
    video.write_bytes(complete[:100])
    world.worker.run_once(world.channels)
    world.later(seconds=20)
    video.write_bytes(complete[:500])
    world.later(seconds=20)
    assert world.db.videos() == []
    video.write_bytes(complete)
    world.settle()
    assert world.one().status is Status.QUEUED


def test_file_open_in_another_program_is_not_taken(world):
    video = drop(world.add())
    with video.open("ab"):
        world.settle()
        assert world.db.videos() == []
    world.settle()
    assert world.one().status is Status.QUEUED


def test_cut_off_mp4_is_reported_not_uploaded(world):
    drop(world.add(), content=mp4()[:-5])
    world.settle()
    world.at(22, 0)
    row = world.one()
    assert row.status is Status.DETECTED and "incomplete" in row.last_error
    assert world.uploads() == 0


@pytest.mark.parametrize("shape, expected", [
    ({"width": 1920, "height": 1080}, "wider than tall"),
    ({"seconds": 181}, "181 seconds"),
])
def test_only_shorts_are_uploaded(world, shape, expected):
    drop(world.add(), content=mp4(**shape))
    world.settle()
    world.at(22, 0)
    row = world.one()
    assert row.status is Status.DETECTED and expected in row.last_error
    assert world.uploads() == 0


def test_a_channel_may_allow_long_videos(world):
    drop(world.add(shorts_only=False), content=mp4(width=1920, height=1080))
    world.settle()
    world.at(12, 0)
    assert world.uploads() == 1


def test_invalid_metadata_is_reported_and_can_be_fixed(world):
    channel = world.add()
    drop(channel, title="")
    world.settle()
    world.at(22, 0)
    assert world.one().status is Status.DETECTED
    assert "title" in world.one().last_error
    assert (channel.paths.videos / "story.mp4").exists()
    drop(channel, title="Fixed")
    world.settle()
    assert world.uploads() == 1


def test_late_metadata_and_thumbnail_are_waited_for(world):
    channel = world.add()
    video = channel.paths.videos / "story.mp4"
    video.write_bytes(mp4())
    world.settle()
    assert "story.json" in world.one().last_error
    (channel.paths.metadata / "story.json").write_text(json.dumps({
        "title": "T", "privacy_status": "private", "made_for_kids": False,
        "contains_synthetic_media": False, "thumbnail": "t.jpg"}), encoding="utf-8")
    world.settle()
    assert "t.jpg" in world.one().last_error
    (channel.paths.thumbnails / "t.jpg").write_bytes(b"\xff\xd8\xff image")
    world.settle()
    assert world.one().status is Status.QUEUED


def test_metadata_broken_just_before_the_slot_stops_the_upload(world):
    channel = world.add()
    drop(channel)
    world.settle()
    (channel.paths.metadata / "story.json").write_text("{", encoding="utf-8")
    world.clock.set(12, 0)
    world.run()  # no rescan: the check right before uploading must catch it
    assert world.uploads() == 0
    assert world.one().status is Status.DETECTED


def test_replaced_file_is_checked_again_and_the_new_one_uploaded(world):
    channel = world.add()
    video = drop(channel, content="old")
    world.settle()
    video.write_bytes(mp4("new, re-rendered"))
    world.settle()
    world.at(12, 0)
    assert world.youtube["stories"].videos == [mp4("new, re-rendered")]


def test_renamed_file_keeps_its_entry(world):
    channel = world.add()
    video = drop(channel, "draft")
    world.settle()
    number = world.one("draft").id
    video.rename(video.with_name("final.mp4"))
    (channel.paths.metadata / "draft.json").rename(
        channel.paths.metadata / "final.json")
    world.settle()
    assert world.one("final").id == number
    assert len(world.db.videos()) == 1


def test_removed_file_is_reported_and_taken_back_when_returned(world, tmp_path):
    video = drop(world.add())
    world.settle()
    aside = tmp_path / "aside.mp4"
    video.rename(aside)
    world.settle()
    assert world.one().status is Status.FAILED
    assert "removed" in world.one().last_error
    aside.rename(video)
    world.settle()
    assert world.one().status is Status.QUEUED


# --- duplicates ------------------------------------------------------------

def test_same_file_under_another_name_is_set_aside(world):
    channel = world.add()
    drop(channel, "first", content="same")
    world.settle()
    drop(channel, "second", content="same")
    world.settle()
    world.at(22, 0)
    assert world.uploads() == 1
    notes = list(channel.paths.failed.rglob("error.txt"))
    assert len(notes) == 1 and "first.mp4" in notes[0].read_text(encoding="utf-8")
    assert (notes[0].parent / "second.mp4").exists()


def test_uploaded_file_dropped_in_again_is_not_uploaded_again(world):
    channel = world.add()
    drop(channel)
    world.settle()
    world.at(12, 0)
    world.restart()
    drop(channel)
    world.settle()
    world.at(22, 0)
    assert world.uploads() == 1
    assert len(list(channel.paths.failed.rglob("story.mp4"))) == 1
    assert world.one().status is Status.UPLOADED


def test_marked_upload_is_never_sent(world):
    channel = world.add()
    video = drop(channel)
    world.settle()
    assert commands.mark_uploaded(world.paths, "stories", [video], "abc123") == 0
    world.at(22, 0)
    assert world.uploads() == 0
    row = world.one()
    assert row.status is Status.UPLOADED and row.youtube_id == "abc123"
    assert row.thumbnail_status == ""
    assert not video.exists()  # filed with the other uploaded videos
    assert (channel.paths.root / row.folder / "story.mp4").exists()
    assert list(channel.paths.failed.iterdir()) == []
    drop(channel, "copy", content="story")
    world.settle()
    assert world.uploads() == 0


def test_marked_file_outside_input_is_left_alone(world, tmp_path):
    channel = world.add()
    elsewhere = tmp_path / "archive.mp4"
    elsewhere.write_bytes(mp4("story"))
    assert commands.mark_uploaded(world.paths, None, [elsewhere], None) == 0
    drop(channel)  # the same content arrives in input/
    world.settle()
    world.at(22, 0)
    assert world.uploads() == 0 and elsewhere.exists()
    assert len(list(channel.paths.failed.rglob("story.mp4"))) == 1


def test_locked_file_stays_put_and_is_moved_later(world, monkeypatch):
    channel = world.add()
    drop(channel)
    world.settle()
    from src import files

    real_move = files.move

    def locked(source, destination):
        raise PermissionError("in use")

    monkeypatch.setattr("src.files.move", locked)
    world.at(12, 0)
    row = world.one()
    assert row.status is Status.UPLOADED and row.folder == ""
    assert list(channel.paths.uploaded.iterdir()) == []
    assert (channel.paths.metadata / "story.json").exists()
    world.later(minutes=11)  # the thumbnail still works from input/
    assert world.one().thumbnail_status == THUMB_SET
    monkeypatch.setattr("src.files.move", real_move)
    world.later(minutes=1)
    assert world.one().folder.startswith("uploaded/")
    assert world.uploads() == 1 and list(channel.paths.failed.iterdir()) == []


def test_shared_thumbnail_stays_for_the_next_video(world):
    channel = world.add()
    drop(channel, "a", thumbnail="shared.jpg")
    drop(channel, "b", thumbnail="shared.jpg")
    world.settle()
    world.at(12, 0)
    assert (channel.paths.thumbnails / "shared.jpg").exists()
    world.at(18, 0)
    assert not (channel.paths.thumbnails / "shared.jpg").exists()
    world.later(minutes=11)
    assert len(world.youtube["stories"].thumbnails) == 2


# --- failures and recovery -------------------------------------------------

def queued_at_noon(world, **overrides):
    channel = world.add(**overrides)
    drop(channel, content=mp4(size=600_000))  # three pieces
    world.settle()
    return channel


def test_network_loss_resumes_the_same_upload(world):
    queued_at_noon(world)
    world.youtube["stories"].script = {3: ConnectionResetError()}
    world.at(12, 0)
    row = world.one()
    assert row.status is Status.UPLOADING and row.session is not None
    assert row.network_retries == 1 and row.next_attempt_at
    assert b"upload.test" not in row.session  # stored encrypted
    world.later(hours=1)
    assert world.one().status is Status.UPLOADED
    assert world.uploads() == 1 and len(world.youtube["stories"].sessions) == 1


def test_reboot_in_the_middle_of_an_upload_resumes_it(world):
    queued_at_noon(world)

    class PowerCut(BaseException):
        pass

    world.youtube["stories"].script = {3: PowerCut()}
    with pytest.raises(PowerCut):
        world.at(12, 0)
    assert world.one().status is Status.UPLOADING
    world.restart()
    world.later(minutes=5)
    assert world.one().status is Status.UPLOADED
    assert world.uploads() == 1 and len(world.youtube["stories"].sessions) == 1


def test_reboot_after_youtube_finished_but_before_we_knew(world):
    queued_at_noon(world)

    class PowerCut(BaseException):
        pass

    def finish_then_die(fake, normal):
        normal()
        raise PowerCut()

    world.youtube["stories"].script = {4: finish_then_die}
    with pytest.raises(PowerCut):
        world.at(12, 0)
    world.restart()
    world.later(minutes=5)
    assert world.one().status is Status.UPLOADED
    assert world.uploads() == 1 and len(world.youtube["stories"].sessions) == 1


def test_interrupted_row_without_a_session_goes_back_in_line(world):
    queued_at_noon(world)
    world.db.update(world.one().id, world.clock(), status=Status.UPLOADING)
    world.restart()
    assert world.one().status is Status.QUEUED


def test_unknown_outcome_is_never_resent(world):
    channel = queued_at_noon(world)
    world.youtube["stories"].script = {4: ConnectionResetError()}
    world.at(12, 0)
    world.youtube["stories"].script = {len(world.youtube["stories"].calls) + 1: reply(404)}
    world.later(hours=1)
    row = world.one()
    assert row.status is Status.FAILED and row.needs_check
    assert "YouTube Studio" in row.last_error
    folder = channel.paths.root / row.folder
    assert {"story.mp4", "story.json", "story.jpg", "error.txt"} == {
        p.name for p in folder.iterdir()}
    world.later(days=1)
    assert len(world.youtube["stories"].sessions) == 1

    assert commands.retry(world.paths, None, [row.id], checked=False) == 1
    assert world.one().status is Status.FAILED
    assert commands.retry(world.paths, None, [row.id], checked=True) == 0
    world.settle()
    world.at(12, 0, day=4)
    assert world.one().status is Status.UPLOADED


def test_refused_video_is_moved_to_failed_and_can_be_retried(world):
    channel = world.add()
    drop(channel)
    world.settle()
    world.youtube["stories"].script = {1: error(400, "invalidTitle", "bad title")}
    world.at(12, 0)
    row = world.one()
    assert row.status is Status.FAILED and not row.needs_check
    folder = channel.paths.root / row.folder
    assert folder.parent == channel.paths.failed
    assert "invalidTitle" in (folder / "error.txt").read_text(encoding="utf-8")
    assert (folder / "story.json").exists()

    assert commands.retry(world.paths, None, [], checked=False) == 0
    assert (channel.paths.videos / "story.mp4").exists()
    world.settle()
    world.at(18, 0)
    assert world.one().status is Status.UPLOADED


def test_server_errors_back_off_then_give_up(tmp_path):
    world = World(tmp_path, max_retries=2)
    channel = world.add()
    drop(channel)
    world.settle()
    world.youtube["stories"].script = {n: reply(503) for n in range(1, 10)}
    world.at(12, 0)
    first = world.one()
    assert first.status is Status.QUEUED and first.retry_count == 1
    world.run()
    assert len(world.youtube["stories"].calls) == 1  # waits before trying again
    world.at(18, 0)
    world.at(12, 0, day=2)
    assert world.one().status is Status.FAILED
    assert len(world.youtube["stories"].calls) == 3
    world.db.close()


def test_a_long_outage_never_fails_a_video(tmp_path):
    world = World(tmp_path, max_retries=1)
    drop(world.add(), publish=Clock(12, day=20)())
    world.settle()
    world.youtube["stories"].script = {n: ConnectionResetError() for n in range(1, 13)}
    world.at(12, 0)
    for day in range(1, 9):
        world.at(12, 0, day=day)
        world.at(21, 0, day=day)
    assert world.one().status is Status.SCHEDULED
    world.db.close()


def test_upload_limit_pauses_only_that_channel(world):
    first = world.add("first")
    second = world.add("second", CHANNEL_B)
    drop(first, "a")
    drop(second, "b")
    world.youtube["first"].script = {1: error(400, "uploadLimitExceeded")}
    world.settle()
    world.at(12, 0)
    assert world.one("a", "first").status is Status.QUEUED
    assert world.one("a", "first").retry_count == 0
    assert world.uploads("second") == 1
    assert world.db.hold("channel:first", world.clock()).kind == "upload limit"
    world.later(hours=1)
    assert world.uploads("first") == 0
    world.later(hours=3)
    assert world.uploads("first") == 1


def test_used_up_quota_pauses_every_channel_of_that_project(world):
    first = world.add("first")
    second = world.add("second", CHANNEL_B)
    third = world.add("third", "UCcccccccccccccccccccccc", project="project:other")
    for channel in (first, second, third):
        drop(channel, f"v-{channel.name}")
    world.youtube["first"].script = {1: error(403, "quotaExceeded")}
    world.settle()
    world.at(12, 0)
    assert [world.uploads(n) for n in ("first", "second", "third")] == [0, 0, 1]
    world.at(15, 59)  # midnight Pacific is 16:00 in Manila
    assert world.uploads("second") == 0
    world.at(16, 1)
    assert [world.uploads(n) for n in ("first", "second")] == [1, 1]


def test_lost_sign_in_pauses_until_signing_in_again(world):
    channel = world.add()
    drop(channel)
    world.settle()
    world.connect_errors["stories"] = auth.AuthRequiredError("invalid_grant")
    world.at(12, 0)
    assert world.one().status is Status.QUEUED
    assert world.db.hold(channel_scope(channel), world.clock()).until is None
    del world.connect_errors["stories"]
    world.later(days=2)
    assert world.uploads() == 0
    commands.retry(world.paths, None, [], checked=False)  # not a new sign-in
    world.later(minutes=1)
    assert world.uploads() == 0
    world.db.clear_holds(channel_scope(channel))  # what a successful sign-in does
    world.run()
    assert world.uploads() == 1


def test_wrong_channel_is_recorded_and_pauses(world):
    channel = world.add()
    drop(channel, "a")
    drop(channel, "b")
    world.youtube["stories"].channel = CHANNEL_B
    world.settle()
    world.at(22, 0)
    first = world.one("a")
    assert first.status is Status.FAILED and first.needs_check
    assert first.youtube_id == "testVideo01"
    assert world.one("b").status is Status.QUEUED and world.uploads() == 1


def test_one_broken_channel_does_not_stop_the_others(world, monkeypatch):
    broken = world.add("broken")
    fine = world.add("fine", CHANNEL_B)
    drop(fine, "ok")
    original = world.worker.intake.scan

    def scan(channel, now):
        if channel.name == broken.name:
            raise RuntimeError("disk trouble")
        return original(channel, now)

    monkeypatch.setattr(world.worker.intake, "scan", scan)
    world.settle()
    world.at(12, 0)
    assert world.uploads("fine") == 1


# --- multiple channels -----------------------------------------------------

def test_channels_have_their_own_schedule_and_may_share_a_file(world):
    early = world.add("early", upload_times=["10:00"])
    late = world.add("late", CHANNEL_B, upload_times=["20:00"],
                     timezone="Asia/Tokyo")  # 19:00 in Manila
    drop(early, "same", content="same")
    drop(late, "same", content="same")
    world.settle()
    world.at(10, 0)
    assert (world.uploads("early"), world.uploads("late")) == (1, 0)
    world.at(18, 59)
    assert world.uploads("late") == 0
    world.at(19, 0)
    assert world.uploads("late") == 1


def test_stop_request_during_an_upload_keeps_it_for_later(world):
    queued_at_noon(world)
    stop = []
    fake = world.youtube["stories"]

    def ask_to_stop(f, normal):
        stop.append(True)
        return normal()

    fake.script = {2: ask_to_stop}
    world.worker._should_stop = lambda: bool(stop)
    world.at(12, 0)
    assert world.one().status is Status.UPLOADING and world.one().retry_count == 0
    stop.clear()
    world.restart()
    world.later(minutes=1)
    assert world.one().status is Status.UPLOADED
    assert world.uploads() == 1 and len(fake.sessions) == 1


def test_file_replaced_during_an_interrupted_upload_is_started_over(world):
    channel = queued_at_noon(world)
    world.youtube["stories"].script = {3: ConnectionResetError()}
    world.at(12, 0)
    changed = mp4("rendered again", size=600_000)
    (channel.paths.videos / "story.mp4").write_bytes(changed)
    world.later(hours=1)
    world.settle()
    world.at(18, 0)
    assert world.youtube["stories"].videos == [changed]
    assert world.one().status is Status.UPLOADED


def test_file_replaced_after_everything_was_sent_needs_a_check(world):
    channel = queued_at_noon(world)
    world.youtube["stories"].script = {4: ConnectionResetError()}
    world.at(12, 0)
    (channel.paths.videos / "story.mp4").write_bytes(mp4("other", size=600_000))
    world.later(hours=1)
    rows = world.db.videos(statuses=[Status.FAILED])
    assert len(rows) == 1 and rows[0].needs_check
    assert len(world.youtube["stories"].sessions) == 1


def test_retry_after_wrong_channel_needs_the_check_and_survives_the_watcher(world):
    channel = world.add()
    drop(channel)
    world.youtube["stories"].channel = CHANNEL_B
    world.settle()
    world.at(12, 0)
    row = world.one()
    assert commands.retry(world.paths, None, [], checked=False) == 1
    world.youtube["stories"].channel = CHANNEL_A
    assert commands.retry(world.paths, None, [row.id], checked=True) == 0
    world.db.clear_holds(channel_scope(channel))
    world.worker.rescan_all()
    world.run()  # at once, before the file counts as settled again
    assert list(channel.paths.failed.rglob("story.mp4")) == []
    world.settle()
    world.at(12, 0, day=2)
    assert world.one().status is Status.UPLOADED and world.one().youtube_id


def test_progress_is_logged(world, caplog):
    queued_at_noon(world)
    with caplog.at_level("INFO", logger="src.worker"):
        world.at(12, 0)
    assert "% sent" in caplog.text


# --- thumbnails ------------------------------------------------------------

def uploaded(world):
    channel = world.add()
    drop(channel)
    world.settle()
    world.at(12, 0)
    return channel


def test_thumbnail_is_retried_without_uploading_the_video_again(world):
    uploaded(world)
    fake = world.youtube["stories"]
    fake.script = {len(fake.calls) + 1: error(404, "videoNotFound")}
    world.later(minutes=11)
    assert world.one().thumbnail_status == THUMB_PENDING
    world.later(hours=1)
    assert world.one().thumbnail_status == THUMB_SET
    assert world.uploads() == 1


def test_refused_thumbnail_leaves_the_video_fine_and_can_be_retried(world):
    uploaded(world)
    fake = world.youtube["stories"]
    fake.script = {len(fake.calls) + 1: error(403, "forbidden", "not allowed")}
    world.later(minutes=11)
    row = world.one()
    assert row.status is Status.UPLOADED and row.thumbnail_status == THUMB_FAILED
    assert world.db.hold("channel:stories", world.clock()) is None
    assert commands.retry(world.paths, None, [], checked=False) == 0
    world.clock.now = world.clock.now.replace(year=2099)  # past any real "now"
    world.run()
    assert world.one().thumbnail_status == THUMB_SET


def test_quota_pause_also_stops_thumbnails_during_an_upload_limit(world):
    uploaded(world)
    now = world.clock()
    world.db.set_hold("channel:stories", "upload limit", "x",
                      now + timedelta(hours=3), now)
    fake = world.youtube["stories"]
    fake.script = {len(fake.calls) + 1: error(403, "quotaExceeded")}
    before = len(fake.calls)
    world.later(minutes=11)
    assert len(fake.calls) == before + 1  # one refusal, then silence
    assert world.one().thumbnail_status == THUMB_PENDING


def test_missing_thumbnail_file_is_reported(world):
    channel = uploaded(world)
    (channel.paths.root / world.one().folder / "story.jpg").unlink()
    world.later(minutes=11)
    assert world.one().thumbnail_status == THUMB_FAILED
    assert world.one().status is Status.UPLOADED
