import io
import sys
from datetime import datetime

import pytest

from src import auth, commands, main, worker
from src.database import Database
from tests.fake_youtube import VIDEO_ID, FakeYouTube, error
from tests.helpers import (CHANNEL_A, CHANNEL_B, MANILA, Clock, drop, make_channel,
                           make_home, mp4, pretend_uploader)


@pytest.fixture
def home(tmp_path, monkeypatch):
    paths = make_home(tmp_path)
    monkeypatch.setenv("AIYT_HOME", str(paths.home))
    return paths


@pytest.fixture
def channel(home):
    return make_channel(home)


def run(capsys, *arguments):
    code = main.main(list(arguments))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


# --- check and channels ----------------------------------------------------

def test_check_without_channels(home, capsys, monkeypatch):
    monkeypatch.setattr(commands, "missing_dependencies", lambda: [])
    code, text = run(capsys, "check")
    assert code == 0 and "No channels yet" in text and "Setup looks good." in text


def test_check_reports_missing_packages(home, capsys, monkeypatch):
    monkeypatch.setattr(commands, "missing_dependencies", lambda: ["watchdog"])
    code, text = run(capsys, "check")
    assert code == 1 and "packages not installed: watchdog" in text


def test_check_reports_bad_settings(home, capsys):
    home.settings.write_text("{", encoding="utf-8")
    code, text = run(capsys, "check")
    assert code == 1 and "not valid JSON" in text


def test_check_shows_each_channel(home, channel, capsys):
    code, text = run(capsys, "check")
    assert code == 0 and "Channel stories: no OAuth client file" in text


def test_add_and_list_channels(home, capsys):
    code, text = run(capsys, "channel", "add", "chess", "--channel-id", CHANNEL_A)
    assert code == 0 and "auth --channel chess" in text
    assert (home.channels / "chess" / "input" / "videos").is_dir()
    code, text = run(capsys, "channel", "add", "second")
    assert code == 0 and "No channel ID" in text
    code, text = run(capsys, "channel", "list")
    assert code == 0 and "chess: enabled" in text and "second: enabled" in text


@pytest.mark.parametrize("arguments, message", [
    (["channel", "add", "Bad Name"], "not a usable channel name"),
    (["channel", "add", "x", "--channel-id", "abc"], "starting with UC"),
    (["auth", "--channel", "missing"], "no channel 'missing'"),
    (["auth"], "Say which channel"),
])
def test_mistakes_are_explained(home, capsys, arguments, message):
    code, text = run(capsys, *arguments)
    assert code == 1 and message in text


def test_channel_must_be_named_when_there_are_several(home, capsys):
    make_channel(home, "one")
    make_channel(home, "two", CHANNEL_B)
    code, text = run(capsys, "auth", "--check")
    assert code == 1 and "one, two" in text


# --- sign-in ---------------------------------------------------------------

@pytest.mark.parametrize("arguments, message", [
    (["auth"], "No OAuth client file"),
    (["auth", "--check"], "Not signed in"),
])
def test_auth_without_setup_explains_what_to_do(channel, restore_logging, capsys,
                                                arguments, message):
    code, text = run(capsys, *arguments)
    assert code == 1 and message in text


def test_each_channel_signs_in_to_its_own_folder(home, restore_logging, monkeypatch,
                                                 capsys):
    make_channel(home, "one")
    make_channel(home, "two", CHANNEL_B)
    seen = []
    monkeypatch.setattr(auth, "sign_in",
                        lambda folder, **options: seen.append((folder, options)))
    assert run(capsys, "auth", "--channel", "two")[0] == 0
    assert seen == [(home.credentials / "two", {"shared": home.credentials})]


def test_signing_in_ends_the_pause(channel, home, restore_logging, monkeypatch, capsys):
    with Database(home.database) as database:
        database.set_hold("channel:stories", "auth", "revoked", None, Clock()())
    monkeypatch.setattr(auth, "sign_in", lambda *_, **__: None)
    assert run(capsys, "auth")[0] == 0
    with Database(home.database) as database:
        assert database.hold("channel:stories", Clock()()) is None


def test_temporary_auth_problem_has_its_own_exit_code(channel, restore_logging,
                                                      monkeypatch, capsys):
    def offline(*_, **__):
        raise auth.AuthTemporaryError("Could not reach Google.")

    monkeypatch.setattr(auth, "get_credentials", offline)
    assert run(capsys, "auth", "--check")[0] == commands.EXIT_TRY_LATER


def test_unwritable_sign_in_is_reported_without_a_traceback(channel, restore_logging,
                                                            monkeypatch, capsys):
    def locked(*_, **__):
        raise PermissionError("locked")

    monkeypatch.setattr(auth, "sign_in", locked)
    code, text = run(capsys, "auth")
    assert code == 1 and "could not read or save" in text


# --- test-upload -----------------------------------------------------------

def test_missing_test_video_is_reported_before_signing_in(channel, restore_logging,
                                                          capsys):
    code, text = run(capsys, "test-upload", "nothing.mp4")
    assert code == 1 and "file not found" in text


@pytest.fixture
def pretend_youtube(home, channel, restore_logging, monkeypatch):
    """test-upload wired to the pretend YouTube instead of Google."""
    video = home.home / "clip.mp4"
    video.write_bytes(mp4(size=5000))

    def use(fake):
        monkeypatch.setattr(worker, "connect",
                            lambda c: pretend_uploader(fake, c.channel_id))
        return str(video)

    return use


def test_test_upload_refuses_a_video_that_is_not_a_short(pretend_youtube, home,
                                                        capsys):
    fake = FakeYouTube(channel=CHANNEL_A)
    video = pretend_youtube(fake)
    (home.home / "clip.mp4").write_bytes(mp4(width=1920, height=1080))
    code, text = run(capsys, "test-upload", video)
    assert code == 1 and "not a Short" in text and fake.calls == []


def test_test_upload_is_private_and_never_scheduled(pretend_youtube, capsys):
    fake = FakeYouTube(channel=CHANNEL_A)
    code, text = run(capsys, "test-upload", pretend_youtube(fake))
    assert code == 0
    assert fake.metadata["status"]["privacyStatus"] == "private"
    assert "publishAt" not in fake.metadata["status"]
    assert fake.metadata["snippet"]["title"] == "clip"
    assert f"https://youtube.com/shorts/{VIDEO_ID}" in text and CHANNEL_A in text
    assert "Uploading: 100%" in text


def test_test_upload_reports_a_failed_thumbnail_and_the_video(pretend_youtube, home,
                                                              capsys):
    video = pretend_youtube(FakeYouTube({3: error(403, "forbidden")}, channel=CHANNEL_A))
    image = home.home / "cover.png"
    image.write_bytes(b"png")
    code, text = run(capsys, "test-upload", video, "--thumbnail", str(image))
    assert code == 1 and "video itself was uploaded" in text


def test_test_upload_limit_means_try_later(pretend_youtube, capsys):
    video = pretend_youtube(FakeYouTube({1: error(400, "uploadLimitExceeded")}))
    assert run(capsys, "test-upload", video)[0] == commands.EXIT_TRY_LATER


def test_test_upload_to_the_wrong_channel_says_what_to_do(pretend_youtube, capsys):
    video = pretend_youtube(FakeYouTube(channel=CHANNEL_B))
    code, text = run(capsys, "test-upload", video)
    assert code == 1 and "YouTube Studio" in text


# --- validate, status, queue, retry, mark-uploaded -------------------------

FAR_AWAY = datetime(2099, 1, 2, 12, 0, tzinfo=MANILA)


def test_validate_with_nothing_to_check(channel, capsys):
    code, text = run(capsys, "validate")
    assert code == 0 and "No MP4 files" in text


def test_validate_reports_each_video(channel, capsys):
    drop(channel, "good", publish=FAR_AWAY, title="A story ♞")
    (channel.paths.videos / "lonely.mp4").write_bytes(b"x")
    code, text = run(capsys, "validate")
    assert code == 1
    assert 'OK       stories/good.mp4: "A story ♞"' in text
    assert "publishes 2099-01-02 12:00 (Asia/Manila)" in text
    assert "PROBLEM  stories/lonely.mp4" in text and "lonely.json" in text
    assert "1 ready, 1 with problems. Nothing was uploaded." in text


def test_validate_covers_every_channel(home, capsys):
    drop(make_channel(home, "one"), "a")
    drop(make_channel(home, "two", CHANNEL_B), "b")
    code, text = run(capsys, "validate")
    assert code == 0 and "one/a.mp4" in text and "two/b.mp4" in text
    code, text = run(capsys, "validate", "--channel", "two")
    assert "one/a.mp4" not in text


def test_validate_one_chosen_video(channel, capsys):
    good = drop(channel, "good")
    (channel.paths.videos / "lonely.mp4").write_bytes(b"x")
    code, text = run(capsys, "validate", str(good))
    assert code == 0 and "lonely" not in text


def test_unusual_titles_do_not_crash_a_redirected_console(channel, monkeypatch):
    drop(channel, "good", title="A story ♞")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert main.main(["validate"]) == 0
    sys.stdout.flush()
    assert b"A story ?" in raw.getvalue()


def test_status_and_queue_when_empty(channel, capsys):
    code, text = run(capsys, "status")
    assert code == 0 and "Worker: not running" in text and "no videos yet" in text
    assert "next upload time" in text
    code, text = run(capsys, "queue")
    assert code == 0 and "The queue is empty." in text


def test_status_without_channels(home, capsys):
    code, text = run(capsys, "status")
    assert code == 0 and "No channels yet" in text


def test_retry_with_nothing_failed(channel, restore_logging, capsys):
    code, text = run(capsys, "retry")
    assert code == 0 and "Nothing needed retrying" in text
    code, text = run(capsys, "retry", "99")
    assert code == 1 and "no video #99" in text


def test_mark_uploaded(channel, restore_logging, capsys):
    video = drop(channel, "old")
    code, text = run(capsys, "mark-uploaded", str(video), "--video-id", "abc")
    assert code == 0 and "recorded as uploaded" in text
    code, text = run(capsys, "mark-uploaded", str(video))
    assert code == 0 and "already recorded" in text
    code, text = run(capsys, "mark-uploaded", "gone.mp4")
    assert code == 1
    code, text = run(capsys, "mark-uploaded", str(video), str(video), "--video-id", "a")
    assert code == 1 and "exactly one file" in text
    code, text = run(capsys, "status")
    assert "1 UPLOADED" in text


def test_unknown_command_is_rejected():
    with pytest.raises(SystemExit):
        main.main(["launch"])
