"""Files, the database and the channel folders."""

import sqlite3

import pytest

from src import config, files
from src.config import ConfigError
from src.database import Database, SessionUnreadable, Status
from src.uploader import UploadSession
from tests.helpers import (CHANNEL_A, CHANNEL_B, Clock, box, index, make_home,
                           mp4)

NOW = Clock()()


# --- MP4 completeness ------------------------------------------------------

def problem_of(tmp_path, content):
    path = tmp_path / "a.mp4"
    path.write_bytes(content)
    return files.mp4_problem(path)


def test_whole_mp4_passes(tmp_path):
    assert problem_of(tmp_path, mp4()) is None


def test_64_bit_and_open_ended_boxes_pass(tmp_path):
    large = b"\0\0\0\x01mdat" + (20).to_bytes(8, "big") + b"abcd"
    start = box(b"ftyp", b"isom") + box(b"moov", b"")
    assert problem_of(tmp_path, start + large) is None
    assert problem_of(tmp_path, start + b"\0\0\0\0mdat" + b"x" * 30) is None


@pytest.mark.parametrize("content, expected", [
    (mp4()[:-1], "incomplete"),
    (mp4()[:50], "incomplete"),
    (box(b"ftyp", b"isom") + box(b"mdat", b"data"), "moov"),
    (b"", "moov"),
    (b"not a video at all", "does not look like"),
    (box(b"ftyp", b"isom") + b"\0\0\0\x03abcd", "damaged"),
    (box(b"ftyp", b"isom") + b"\0\0", "incomplete"),
])
def test_broken_mp4_is_described(tmp_path, content, expected):
    assert expected in problem_of(tmp_path, content)


@pytest.mark.parametrize("shape, expected", [
    ({}, None),
    ({"width": 1080, "height": 1080}, None),
    ({"seconds": 180}, None),
    ({"width": 1920, "height": 1080, "turned": True}, None),  # a phone held upright
    ({"width": 1920, "height": 1080}, "wider than tall"),
    ({"width": 1080, "height": 1920, "turned": True}, "wider than tall"),
    ({"seconds": 180.5}, "limit is 180"),
])
def test_what_counts_as_a_short(tmp_path, shape, expected):
    path = tmp_path / "a.mp4"
    path.write_bytes(mp4(**shape))
    found = files.shorts_problem(path)
    assert found is None if expected is None else expected in found


def test_shape_is_read_when_the_index_comes_first(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(box(b"ftyp", b"isom") + index(720, 1280, 12) + box(b"mdat", b"x"))
    assert files.video_shape(path) == (720, 1280, 12.0)


@pytest.mark.parametrize("content", [
    b"", b"junk" * 10, box(b"ftyp", b"isom") + box(b"moov", b"\0" * 16),
    box(b"ftyp", b"isom") + box(b"moov", box(b"mvhd", b"\0" * 100)),
])
def test_unreadable_shape_is_not_assumed_to_be_a_short(tmp_path, content):
    path = tmp_path / "a.mp4"
    path.write_bytes(content)
    assert "cannot read" in files.shorts_problem(path)


def test_open_for_writing_is_noticed(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x")
    assert not files.is_in_use(path)
    with path.open("ab"):
        assert files.is_in_use(path)
    with path.open("rb"):
        assert not files.is_in_use(path)


def test_move_never_overwrites(tmp_path):
    (tmp_path / "a").write_text("new")
    (tmp_path / "b").write_text("old")
    with pytest.raises(OSError):
        files.move(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text() == "old"


def test_only_one_instance(tmp_path):
    first, second = (files.SingleInstance(tmp_path / "lock") for _ in range(2))
    assert first.acquire()
    assert not second.acquire() and second.held_elsewhere()
    first.release()
    assert not second.held_elsewhere()
    assert second.acquire()
    second.release()


# --- database --------------------------------------------------------------

@pytest.fixture
def database(tmp_path):
    with Database(tmp_path / "uploads.db") as database:
        yield database


def add(database, channel="a", name="v.mp4", digest="h1"):
    return database.add(channel, name, digest, 10, 20, NOW)


def test_rows_survive_reopening(tmp_path):
    with Database(tmp_path / "uploads.db") as first:
        number = add(first).id
        first.set_hold("channel:a", "auth", "why", None, NOW)
    with Database(tmp_path / "uploads.db") as second:
        assert second.get(number).filename == "v.mp4"
        assert second.hold("channel:a", NOW).kind == "auth"


def test_same_file_is_stored_once_per_channel(database):
    add(database)
    add(database, channel="b")
    with pytest.raises(sqlite3.IntegrityError):
        add(database, name="other.mp4")


def test_unknown_status_and_columns_are_refused(database):
    number = add(database).id
    with pytest.raises(sqlite3.IntegrityError):
        database.update(number, NOW, status="DONE")
    with pytest.raises(ValueError, match="unknown columns"):
        database.update(number, NOW, **{"status = 'x' --": 1})


def test_rows_that_reached_youtube_cannot_be_deleted(database):
    keep = add(database, digest="h1")
    database.update(keep.id, NOW, youtube_id="abc")
    unsure = add(database, name="u.mp4", digest="h2")
    database.update(unsure.id, NOW, needs_check=1)
    gone = add(database, name="g.mp4", digest="h3")
    for row in (keep, unsure, gone):
        database.delete(row.id)
    assert [row.id for row in database.videos()] == [keep.id, unsure.id]


def test_session_is_encrypted_and_restored(database):
    number = add(database).id
    session = UploadSession("https://upload.test/secret", 10, True)
    database.save_session(number, session, NOW)
    row = database.get(number)
    assert b"secret" not in row.session and row.session_final == 1
    assert database.load_session(row) == session


def test_unreadable_session_is_reported(database):
    number = add(database).id
    row = database.update(number, NOW, session=b"damaged")
    with pytest.raises(SessionUnreadable):
        database.load_session(row)


def test_timed_holds_expire(database):
    clock = Clock(9)
    database.set_hold("p", "quota", "why", Clock(10)(), clock())
    assert database.hold("p", Clock(9, 59)())
    assert database.hold("p", Clock(10)()) is None
    database.set_hold("p", "auth", "why", None, clock())
    database.clear_holds("p", timed_only=True)
    assert database.hold("p", Clock(23)())


def test_uploads_are_counted_within_the_period(database):
    row = add(database)
    database.update(row.id, NOW, status=Status.UPLOADED,
                    upload_completed_at=NOW.astimezone().isoformat())
    database.update(row.id, NOW,
                    upload_completed_at="2026-12-01T01:00:00+00:00")
    assert database.completed_between("a", Clock(0)(), Clock(0, day=2)()) == 1
    assert database.completed_between("a", Clock(0, day=2)(), Clock(0, day=3)()) == 0


def test_newer_database_is_not_touched(tmp_path):
    path = tmp_path / "uploads.db"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(RuntimeError, match="newer version"):
        Database(path)


# --- channels --------------------------------------------------------------

def test_channel_gets_its_own_folders_and_overrides(tmp_path):
    paths = make_home(tmp_path)
    added = config.add_channel(paths, "chess-1", CHANNEL_A)
    assert all(folder.is_dir() for folder in added.directories())
    added.config.write_text(
        '{"channel_id": "", "upload_times": ["09:00"], "timezone": "Asia/Tokyo"}',
        encoding="utf-8")
    channel = config.load_channel(paths, "chess-1",
                                  config.load_settings(paths.settings))
    assert channel.settings.upload_times == ("09:00",)
    assert channel.settings.timezone == "Asia/Tokyo"
    assert channel.settings.max_uploads_per_day == 3
    assert channel.enabled and config.channel_names(paths) == ["chess-1"]


@pytest.mark.parametrize("name", [
    "", "Chess", "a b", "../x", "a/b", "-a", "con", "lpt1", "x" * 41,
])
def test_unsafe_channel_names_are_refused(tmp_path, name):
    with pytest.raises(ConfigError, match="channel name"):
        config.add_channel(make_home(tmp_path), name)


def test_channels_are_never_overwritten_or_doubled(tmp_path):
    paths = make_home(tmp_path)
    config.add_channel(paths, "one", CHANNEL_A)
    with pytest.raises(ConfigError, match="already exists"):
        config.add_channel(paths, "one", CHANNEL_B)
    with pytest.raises(ConfigError, match="already belongs to one"):
        config.add_channel(paths, "two", CHANNEL_A)
    config.add_channel(paths, "three")
    config.add_channel(paths, "four")


@pytest.mark.parametrize("content", [
    "{", "[]", '{"surprise": 1}', '{"channel_id": "chess"}', '{"enabled": "no"}',
    '{"upload_times": []}', '{"max_retries": 1}', '{"timezone": "Mars/Base"}',
])
def test_bad_channel_file_is_refused(tmp_path, content):
    paths = make_home(tmp_path)
    added = config.add_channel(paths, "one")
    added.config.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load_channel(paths, "one", config.load_settings(paths.settings))


def test_unknown_channel_names_the_known_ones(tmp_path):
    paths = make_home(tmp_path)
    config.add_channel(paths, "one")
    with pytest.raises(ConfigError, match="Channels: one"):
        config.load_channel(paths, "two", config.load_settings(paths.settings))
