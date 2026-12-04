"""The background worker as a real process and through its real loop."""

import os
import subprocess
import sys
import threading
import time
from datetime import timedelta

import pytest

from src import commands, config, service
from src.database import Database, Status
from src.watcher import watch_folders
from src.worker import Worker
from tests.fake_youtube import FakeYouTube
from tests.helpers import CHANNEL_A, drop, make_channel, make_home, pretend_uploader


def wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


def run_cli(paths, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "src.main", *arguments], cwd=config.CODE_ROOT,
        env={**os.environ, "AIYT_HOME": str(paths.home)}, capture_output=True,
        text=True, timeout=120)


@pytest.fixture
def background(tmp_path):
    """Starts real worker processes and makes sure none is left behind."""
    paths = make_home(tmp_path, file_stable_seconds=5)
    started = []

    def start():
        process = subprocess.Popen(
            [sys.executable, "-m", "src.main", "start"], cwd=config.CODE_ROOT,
            env={**os.environ, "AIYT_HOME": str(paths.home)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started.append(process)
        return process

    yield paths, start
    for process in started:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_worker_process_starts_queues_a_video_and_stops(background):
    paths, start = background
    # automatic upload off: this process must never try to reach YouTube
    channel = make_channel(paths, auto_upload=False)
    process = start()
    assert wait_for(lambda: service.is_running(paths))
    with Database(paths.database) as database:
        assert wait_for(lambda: database.get_value(service.HEARTBEAT_KEY))

        assert "already running" in run_cli(paths, "start").stdout
        drop(channel)
        assert wait_for(lambda: [v.status for v in database.videos()]
                        == [Status.QUEUED])

        listed = run_cli(paths, "status")
        assert listed.returncode == 0 and "Worker: running" in listed.stdout
        assert "1 QUEUED" in listed.stdout
        assert "story.mp4" in run_cli(paths, "queue").stdout

        stopped = run_cli(paths, "stop")
        assert stopped.returncode == 0, stopped.stderr
        assert "has stopped" in stopped.stdout
        assert process.wait(timeout=15) == 0
        assert database.get_value(service.HEARTBEAT_KEY) is None
    assert "Worker: not running" in run_cli(paths, "status").stdout
    log = (paths.logs / "uploader.log").read_text(encoding="utf-8")
    assert "Worker started" in log and "Worker stopped" in log


def test_killed_worker_can_be_started_again(background):
    paths, start = background
    first = start()
    assert wait_for(lambda: service.is_running(paths))
    first.kill()
    first.wait(timeout=10)
    assert wait_for(lambda: not service.is_running(paths))
    start()
    assert wait_for(lambda: service.is_running(paths))
    assert run_cli(paths, "stop").returncode == 0


def test_stop_without_a_worker(tmp_path, capsys):
    assert commands.stop(make_home(tmp_path)) == 0
    assert "not running" in capsys.readouterr().out


def test_full_service_loop_uploads_a_dropped_video(tmp_path, restore_logging):
    paths = make_home(tmp_path, file_stable_seconds=5, thumbnail_delay_minutes=0)
    # midnight has always passed, so the upload is due as soon as it is queued
    channel = make_channel(paths, upload_times=["00:00"])
    youtube = FakeYouTube(channel=CHANNEL_A)

    def make_worker(database, **options):
        return Worker(database, connect=lambda c: pretend_uploader(youtube, c.channel_id),
                      project_of=lambda c: "project:test", **options)

    result = []
    thread = threading.Thread(target=lambda: result.append(service.run(
        paths, console=False, poll_seconds=0.5, make_worker=make_worker)))
    thread.start()
    try:
        assert wait_for(lambda: service.is_running(paths))
        time.sleep(1)
        drop(channel)
        assert wait_for(lambda: youtube.thumbnails, seconds=45)
    finally:
        with Database(paths.database) as database:
            database.set_value(service.STOP_KEY, "1")
        thread.join(timeout=20)
    assert result == [0] and not thread.is_alive()
    with Database(paths.database) as database:
        row, = database.videos()
    assert row.status is Status.UPLOADED and row.thumbnail_status == "SET"
    assert len(youtube.videos) == 1
    assert (channel.paths.root / row.folder / "story.mp4").is_file()


def test_changes_in_input_folders_are_noticed(tmp_path):
    paths = make_home(tmp_path)
    channel = make_channel(paths)
    seen = []
    observer = watch_folders(paths.channels, seen.append)
    try:
        time.sleep(0.5)
        (channel.paths.uploaded / "ignored.txt").write_text("x")
        time.sleep(0.5)
        assert seen == []
        (channel.paths.videos / "new.mp4").write_bytes(b"x")
        assert wait_for(lambda: "stories" in seen, seconds=10)
    finally:
        observer.stop()
        observer.join(timeout=5)
