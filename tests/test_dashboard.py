from datetime import timedelta

import pytest

from src import dashboard
from src.database import THUMB_FAILED, THUMB_SET, Database, Status, to_text
from tests.helpers import CHANNEL_B, Clock, make_channel, make_home

NOW = Clock(9)()


@pytest.fixture
def paths(tmp_path):
    return make_home(tmp_path)


def add(paths, number, status, channel="stories", **values):
    with Database(paths.database) as database:
        return database.add(channel, f"v{number}.mp4", f"hash{number}", 10, 20, NOW,
                            status=status, **values)


def one(paths, status, **values):
    add(paths, 1, status, **values)
    row, = dashboard.take_snapshot(paths, NOW).rows
    return row


SOON = to_text(NOW + timedelta(days=1))


@pytest.mark.parametrize("status, values, state, group", [
    (Status.DETECTED, {}, "Not ready", "problem"),
    (Status.QUEUED, {"publish_at": SOON}, "Waiting to upload", "waiting"),
    (Status.QUEUED, {"next_attempt_at": SOON}, "Will try again", "waiting"),
    (Status.UPLOADING, {}, "Uploading", "waiting"),
    (Status.UPLOADING, {"next_attempt_at": SOON}, "Upload paused", "waiting"),
    (Status.SCHEDULED, {"publish_at": SOON}, "Scheduled", "scheduled"),
    (Status.PUBLISHED, {"publish_at": to_text(NOW)}, "Published (expected)", "public"),
    (Status.PUBLISHED, {"upload_completed_at": to_text(NOW)}, "Public", "public"),
    (Status.UPLOADED, {}, "Already on YouTube", "other"),
    (Status.UPLOADED, {"upload_completed_at": to_text(NOW)},
     "Uploaded, not scheduled", "other"),
    (Status.FAILED, {}, "Failed", "problem"),
    (Status.FAILED, {"needs_check": 1}, "Check YouTube Studio", "problem"),
    (Status.SCHEDULED, {"publish_at": SOON, "thumbnail_status": THUMB_FAILED},
     "Scheduled", "problem"),
])
def test_each_state_is_described(paths, status, values, state, group):
    row = one(paths, status, **values)
    assert (row.state, row.group) == (state, group)


def test_times_are_shown_for_this_pc_and_us_eastern(paths):
    row = one(paths, Status.SCHEDULED, publish_at="2026-12-01T20:00:00+00:00",
              title="The Person in the Box", thumbnail_status=THUMB_SET,
              youtube_url="https://youtu.be/abc")
    assert row.us_time == "Tue 01 Dec, 03:00 PM"
    assert row.local_time != "-"
    assert (row.title, row.thumbnail) == ("The Person in the Box", "Set")


def test_untitled_unscheduled_video_still_reads_well(paths):
    row = one(paths, Status.DETECTED, thumbnail="a.jpg",
              last_error="refresh_token=SECRETVALUE")
    assert (row.title, row.us_time, row.thumbnail) == ("v1.mp4", "-", "Ready")
    assert "SECRETVALUE" not in row.note


def test_list_is_ordered_by_publication_time(paths):
    add(paths, 1, Status.DETECTED)
    add(paths, 2, Status.QUEUED, publish_at=to_text(NOW + timedelta(days=3)))
    add(paths, 3, Status.PUBLISHED, upload_completed_at=to_text(NOW))
    add(paths, 4, Status.SCHEDULED, publish_at=SOON)
    assert [row.key for row in dashboard.take_snapshot(paths, NOW).rows] == [3, 4, 2, 1]


def test_filters_by_channel_and_group(paths):
    make_channel(paths, "one")
    make_channel(paths, "two", CHANNEL_B)
    add(paths, 1, Status.QUEUED, channel="one")
    add(paths, 2, Status.FAILED, channel="two")
    snapshot = dashboard.take_snapshot(paths, NOW)
    keys = lambda channel, chosen: [
        row.key for row in dashboard.visible(snapshot.rows, channel, chosen)]
    assert snapshot.channels == ("one", "two")
    assert keys(dashboard.ALL_CHANNELS, "Everything") == [1, 2]
    assert keys("one", "Everything") == [1]
    assert keys(dashboard.ALL_CHANNELS, "Needs attention") == [2]
    assert keys(dashboard.ALL_CHANNELS, "Public") == []


def test_header_says_when_nothing_runs_and_why_a_channel_waits(paths):
    make_channel(paths, "stories")
    snapshot = dashboard.take_snapshot(paths, NOW)
    assert not snapshot.running and "NOT running" in snapshot.worker
    assert "OAuth client file" in snapshot.notes[0]
    (paths.credentials / "client_secret.json").write_text(
        '{"installed": {"client_id": "x", "client_secret": "y", '
        '"auth_uri": "https://accounts.google.com/a", '
        '"token_uri": "https://oauth2.googleapis.com/token"}}', encoding="utf-8")
    assert "0 of 3 uploads today" in dashboard.take_snapshot(paths, NOW).notes[0]
    with Database(paths.database) as database:
        database.set_hold("channel:stories", "auth", "revoked", None, NOW)
    assert "PAUSED (auth)" in dashboard.take_snapshot(paths, NOW).notes[0]


def test_window_lists_videos_and_keeps_the_selection(paths):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    try:
        root.withdraw()
        make_channel(paths, "stories")
        add(paths, 1, Status.SCHEDULED, publish_at=SOON, title="First",
            youtube_id="abc")
        window = dashboard.Window(root, paths, clock=lambda: NOW)
        window.refresh()
        assert window.table.get_children() == ("1",)
        window.table.selection_set("1")
        root.update()
        assert str(window.link_button["state"]) == "normal"
        assert window.selected().link == "https://youtube.com/shorts/abc"
        add(paths, 2, Status.FAILED, title="Second")
        window.refresh()
        assert window.table.get_children() == ("1", "2")
        assert window.selected().title == "First"
        window.chosen.set("Needs attention")
        window.fill()
        assert window.table.get_children() == ("2",)
        assert "Select a Short" in window.detail["text"]
        paths.settings.write_text("{", encoding="utf-8")
        window.refresh()
        assert "Cannot read" in window.worker_label["text"]
    finally:
        root.destroy()
