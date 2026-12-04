"""Uploads through the real Google client library against a pretend YouTube."""

import http.client
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import google_auth_httplib2
import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from src import auth, uploader
from src.uploader import UploadRequest, UploadSession
from tests.fake_youtube import CHANNEL, VIDEO_ID, FakeYouTube, error, reply

CHUNK = 256 * 1024
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CONTENT = bytes(range(256)) * 2500  # 640 000 bytes: three pieces


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "story.mp4"
    path.write_bytes(CONTENT)
    return path


def request_for(video, **changes):
    values = {"video": video, "title": "A story", "made_for_kids": False,
              "contains_synthetic_media": True}
    values.update(changes)
    return UploadRequest(**values)


def make(fake, channel="", clock=lambda: NOW):
    youtube = build("youtube", "v3", http=fake, cache_discovery=False,
                    static_discovery=True)
    return uploader.Uploader(youtube, fake, CHUNK, timedelta(minutes=60), channel, clock)


def attempt(fake, request, session=None, **options):
    """One upload attempt, returning every session that was recorded."""
    saved = []
    try:
        result = make(fake, **options).upload(request, session, on_session=saved.append)
    except Exception as caught:
        return caught, saved
    return result, saved


def puts(fake):
    return [call[2] for call in fake.calls if call[0] == "PUT"]


# --- a normal upload -------------------------------------------------------

def test_file_arrives_complete_in_pieces(video):
    fake = FakeYouTube()
    progress = []
    result = make(fake).upload(request_for(video),
                               on_progress=lambda *p: progress.append(p))
    assert fake.videos == [CONTENT]
    assert result.video_id == VIDEO_ID
    assert result.url == f"https://youtube.com/shorts/{VIDEO_ID}"
    assert result.channel_id == CHANNEL
    assert result.privacy_status == "private"
    assert result.warnings == ()
    assert len(puts(fake)) == 3
    size = len(CONTENT)
    assert progress == [(CHUNK, size), (2 * CHUNK, size), (size, size)]


def test_metadata_is_sent(video):
    fake = FakeYouTube()
    manila = timezone(timedelta(hours=8))
    make(fake).upload(request_for(
        video, description="About", tags=("animation", "cartoon"), category_id="24",
        publish_at=datetime(2026, 12, 5, 12, 0, tzinfo=manila)))
    assert fake.metadata == {
        "snippet": {"title": "A story", "description": "About",
                    "tags": ["animation", "cartoon"], "categoryId": "24"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": True,
                   "publishAt": "2026-12-05T04:00:00Z"},
    }
    query = fake.calls[0][1]
    assert "uploadType=resumable" in query and "part=snippet%2Cstatus" in query


@pytest.mark.parametrize("privacy", ["private", "unlisted", "public"])
def test_each_visibility_can_be_used_without_a_schedule(video, privacy):
    fake = FakeYouTube()
    result = make(fake).upload(request_for(video, privacy_status=privacy))
    assert result.privacy_status == privacy
    assert "publishAt" not in fake.metadata["status"]


@pytest.mark.parametrize("changes", [
    {"privacy_status": "secret"},
    {"publish_at": NOW + timedelta(days=1), "privacy_status": "public"},
    {"publish_at": datetime(2026, 12, 5, 12, 0)},
    {"publish_at": NOW - timedelta(days=1)},
    {"publish_at": NOW + timedelta(minutes=59)},
])
def test_dangerous_schedules_send_nothing(video, changes):
    fake = FakeYouTube()
    with pytest.raises(uploader.PermanentUploadError):
        make(fake).upload(request_for(video, **changes))
    assert fake.calls == []


@pytest.mark.parametrize("content", [None, b""])
def test_missing_or_empty_video_sends_nothing(tmp_path, content):
    path = tmp_path / "bad.mp4"
    if content is not None:
        path.write_bytes(content)
    fake = FakeYouTube()
    with pytest.raises(uploader.PermanentUploadError):
        make(fake).upload(request_for(path))
    assert fake.calls == []


def test_file_is_released_afterwards(video):
    make(FakeYouTube()).upload(request_for(video))
    video.rename(video.with_name("moved.mp4"))  # fails on Windows if still open


# --- the saved session -----------------------------------------------------

def test_session_is_saved_before_data_and_marked_before_the_last_piece(video):
    fake = FakeYouTube()
    events = []
    make(fake).upload(request_for(video),
                      on_session=lambda s: events.append((len(fake.calls), s)))
    assert [(calls, s.final_chunk_sent) for calls, s in events] == [
        (1, False),  # right after YouTube created it
        (3, True),   # two pieces gone, the third not yet
    ]


def test_single_piece_upload_is_marked_before_sending(tmp_path):
    path = tmp_path / "small.mp4"
    path.write_bytes(b"x" * 1000)
    fake = FakeYouTube()
    events = []
    make(fake).upload(request_for(path),
                      on_session=lambda s: events.append((len(fake.calls), s)))
    assert [(calls, s.final_chunk_sent) for calls, s in events] == [(1, False), (1, True)]


def test_nothing_is_sent_if_the_session_cannot_be_saved(video):
    fake = FakeYouTube()

    def full_disk(_):
        raise OSError("disk full")

    with pytest.raises(uploader.StateNotSavedError):
        make(fake).upload(request_for(video), on_session=full_disk)
    assert puts(fake) == []


@pytest.mark.parametrize("failure", [
    ConnectionResetError(), TimeoutError(), http.client.IncompleteRead(b""),
    httplib2.ServerNotFoundError("offline"), TransportError("offline"),
    reply(500), reply(502), reply(503), reply(504), error(429, "rateLimitExceeded"),
])
def test_interrupted_upload_resumes_where_it_stopped(video, failure):
    fake = FakeYouTube({3: failure})  # fails on the second piece
    caught, saved = attempt(fake, request_for(video))
    assert isinstance(caught, uploader.TransientUploadError)

    result, _ = attempt(fake, request_for(video), saved[-1])
    assert result.video_id == VIDEO_ID
    assert fake.videos == [CONTENT]
    assert len(fake.sessions) == 1
    # first it asks, then it continues from the first piece
    assert puts(fake)[2] == f"bytes */{len(CONTENT)}"
    assert puts(fake)[3].startswith(f"bytes {CHUNK}-")


def test_lost_answer_to_the_last_piece_does_not_upload_twice(video):
    def accept_then_disconnect(fake, normal):
        normal()
        raise ConnectionResetError()

    fake = FakeYouTube({4: accept_then_disconnect})
    caught, saved = attempt(fake, request_for(video))
    assert isinstance(caught, uploader.TransientUploadError)
    assert saved[-1].final_chunk_sent

    result, _ = attempt(fake, request_for(video), saved[-1])
    assert result.video_id == VIDEO_ID
    assert len(fake.videos) == 1 and len(fake.sessions) == 1
    assert puts(fake)[-1] == f"bytes */{len(CONTENT)}"


@pytest.mark.parametrize("status", [404, 410])
def test_expired_session_before_the_end_may_start_again(video, status):
    fake = FakeYouTube({3: reply(500)})
    _, saved = attempt(fake, request_for(video))
    fake.script[4] = reply(status)
    caught, _ = attempt(fake, request_for(video), saved[-1])
    assert isinstance(caught, uploader.SessionExpiredError)


def test_expired_session_after_the_end_is_never_resent(video):
    fake = FakeYouTube({4: ConnectionResetError()})
    _, saved = attempt(fake, request_for(video))
    fake.script[5] = reply(404)
    caught, _ = attempt(fake, request_for(video), saved[-1])
    assert isinstance(caught, uploader.OutcomeUnknownError)
    assert len(fake.sessions) == 1


@pytest.mark.parametrize("final, expected", [
    (False, uploader.SessionExpiredError), (True, uploader.OutcomeUnknownError),
])
def test_changed_or_missing_file_is_not_resumed(video, final, expected):
    session = UploadSession("https://upload.test/session/1", len(CONTENT), final)
    fake = FakeYouTube()
    video.write_bytes(CONTENT + b"more")
    assert isinstance(attempt(fake, request_for(video), session)[0], expected)
    video.unlink()
    assert isinstance(attempt(fake, request_for(video), session)[0], expected)
    assert fake.calls == []


def test_resume_after_the_publication_time_sends_no_more(video):
    request = request_for(video, publish_at=NOW + timedelta(hours=2))
    fake = FakeYouTube({3: reply(500)})
    _, saved = attempt(fake, request)
    sent = len(next(iter(fake.sessions.values())))

    caught, _ = attempt(fake, request, saved[-1], clock=lambda: NOW + timedelta(hours=3))
    assert isinstance(caught, uploader.PermanentUploadError)
    assert caught.reason == "publishTimeTooClose"
    assert len(next(iter(fake.sessions.values()))) == sent
    assert puts(fake)[-1] == f"bytes */{len(CONTENT)}"


def test_finished_upload_is_recognised_even_after_the_publication_time(video):
    def accept_then_disconnect(fake, normal):
        normal()
        raise ConnectionResetError()

    request = request_for(video, publish_at=NOW + timedelta(hours=2))
    fake = FakeYouTube({4: accept_then_disconnect})
    _, saved = attempt(fake, request)
    result, _ = attempt(fake, request, saved[-1], clock=lambda: NOW + timedelta(hours=3))
    assert result.video_id == VIDEO_ID
    assert len(fake.videos) == 1


def test_stop_request_leaves_a_resumable_session(video):
    fake = FakeYouTube()
    saved = []
    with pytest.raises(uploader.UploadStopped):
        make(fake).upload(request_for(video), on_session=saved.append,
                          should_stop=lambda: len(fake.calls) >= 2)
    result, _ = attempt(fake, request_for(video), saved[-1])
    assert result.video_id == VIDEO_ID and fake.videos == [CONTENT]


def test_upload_that_never_advances_gives_up(video):
    stuck = {number: reply(308) for number in range(2, 20)}
    caught, _ = attempt(FakeYouTube(stuck), request_for(video))
    assert isinstance(caught, uploader.TransientUploadError)


# --- refusals --------------------------------------------------------------

@pytest.mark.parametrize("answer, expected", [
    (error(403, "quotaExceeded"), uploader.QuotaExceededError),
    (error(400, "uploadLimitExceeded"), uploader.UploadLimitError),
    (error(403, "accessNotConfigured"), uploader.SetupError),
    (error(401, "youtubeSignupRequired"), uploader.SetupError),
    (error(403, "forbidden"), uploader.SetupError),
    (error(401, "authError"), auth.AuthRequiredError),
    (error(403, "insufficientPermissions"), auth.AuthRequiredError),
    (error(403, "userRateLimitExceeded"), uploader.TransientUploadError),
    (error(503, "backendError"), uploader.TransientUploadError),
    (error(400, "invalidTitle"), uploader.PermanentUploadError),
    (error(400, "invalidPublishAt"), uploader.PermanentUploadError),
    ((httplib2.Response({"status": "400"}), b"<html>"), uploader.PermanentUploadError),
])
def test_refusals_are_sorted(video, answer, expected):
    fake = FakeYouTube({1: answer})
    caught, saved = attempt(fake, request_for(video))
    assert type(caught) is expected
    assert saved == [] and puts(fake) == []


@pytest.mark.parametrize("failure, expected", [
    (RefreshError("x", {"error": "invalid_grant"}), auth.AuthRequiredError),
    (RefreshError("x", {"error": "server_error"}), auth.AuthTemporaryError),
])
def test_sign_in_failure_during_an_upload_is_explained(video, failure, expected):
    caught, _ = attempt(FakeYouTube({3: failure}), request_for(video))
    assert isinstance(caught, expected)


def test_error_messages_do_not_contain_the_session_address(video):
    caught, _ = attempt(FakeYouTube({3: reply(500)}), request_for(video))
    assert "upload.test" not in str(caught)


def test_answer_without_a_video_id_is_unknown_outcome(video):
    fake = FakeYouTube({4: reply(200, {"kind": "youtube#video"})})
    assert isinstance(attempt(fake, request_for(video))[0], uploader.OutcomeUnknownError)


def test_other_channel_is_reported_with_the_video(video):
    fake = FakeYouTube(channel="UCsomeoneElse0000000000a")
    caught, _ = attempt(fake, request_for(video), channel=CHANNEL)
    assert isinstance(caught, uploader.WrongChannelError)
    assert caught.result.video_id == VIDEO_ID


def test_expected_channel_passes(video):
    assert make(FakeYouTube(), channel=CHANNEL).upload(request_for(video)).warnings == ()


def test_unexpected_answers_from_youtube_become_warnings(video):
    fake = FakeYouTube(status_changes={"privacyStatus": "public", "publishAt": None})
    result = make(fake).upload(request_for(video, publish_at=NOW + timedelta(days=2)))
    assert len(result.warnings) == 2


def test_access_token_is_added_to_requests(video):
    fake = FakeYouTube()
    seen = []
    inner = fake.request

    def spy(uri, method="GET", body=None, headers=None, **options):
        seen.append(headers.get("authorization"))
        return inner(uri, method, body=body, headers=headers, **options)

    fake.request = spy
    transport = google_auth_httplib2.AuthorizedHttp(Credentials("test-access"), http=fake)
    youtube = build("youtube", "v3", http=transport, cache_discovery=False,
                    static_discovery=True)
    uploader.Uploader(youtube, transport, CHUNK, timedelta(minutes=60),
                      clock=lambda: NOW).upload(request_for(video))
    assert seen == ["Bearer test-access"] * 4


def test_connect_uses_the_settings_without_any_network(monkeypatch):
    from src.config import CODE_ROOT, load_settings
    settings = load_settings(CODE_ROOT / "config" / "settings.json")
    made = uploader.Uploader.connect(Credentials("test-access"), settings, CHANNEL)
    assert made._chunk_size == 8 * 1024 * 1024
    assert made._expected_channel == CHANNEL
    assert 308 not in made._transport.http.redirect_codes


# --- thumbnails ------------------------------------------------------------

@pytest.fixture
def image(tmp_path):
    path = tmp_path / "cover.jpg"
    path.write_bytes(b"\xff\xd8 made-up image")
    return path


def test_thumbnail_is_sent_for_the_video(image):
    fake = FakeYouTube()
    make(fake).set_thumbnail(VIDEO_ID, image)
    assert fake.thumbnails == [(VIDEO_ID, image.read_bytes())]
    image.rename(image.with_name("moved.jpg"))


@pytest.mark.parametrize("name, content", [
    ("cover.gif", b"x"), ("cover.jpg", b""), ("absent.png", None),
])
def test_unusable_thumbnails_send_nothing(tmp_path, name, content):
    path = tmp_path / name
    if content is not None:
        path.write_bytes(content)
    fake = FakeYouTube()
    with pytest.raises(uploader.PermanentUploadError):
        make(fake).set_thumbnail(VIDEO_ID, path)
    assert fake.calls == []


@pytest.mark.parametrize("failure, expected", [
    (error(404, "videoNotFound"), uploader.TransientUploadError),
    (error(429, "uploadRateLimitExceeded"), uploader.UploadLimitError),
    (error(403, "forbidden"), uploader.SetupError),
    (error(400, "invalidImage"), uploader.PermanentUploadError),
    (reply(500), uploader.TransientUploadError),
    (ConnectionResetError(), uploader.TransientUploadError),
    (RefreshError("x", {"error": "invalid_grant"}), auth.AuthRequiredError),
])
def test_thumbnail_failures_are_sorted(image, failure, expected):
    with pytest.raises(expected):
        make(FakeYouTube({1: failure})).set_thumbnail(VIDEO_ID, image)
