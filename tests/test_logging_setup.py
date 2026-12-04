import logging

import pytest

from src.logging_setup import LOG_NAME, redact, setup_logging

# Made-up values in the shape of Google secrets
SECRET = "SECRETVALUE1234567890abcdefgh"


@pytest.mark.parametrize("text", [
    f"Authorization: Bearer {SECRET}",
    f"POST body refresh_token={SECRET}&grant_type=refresh_token",
    f"http://127.0.0.1:5000/?code={SECRET}&scope=x",
    f"https://www.googleapis.com/upload/youtube/v3/videos?upload_id={SECRET}",
    f'{{"access_token": "{SECRET}"}}',
    f"{{'client_secret': '{SECRET}'}}",
    f'{{"token": "{SECRET}"}}',
    f"got ya29.{SECRET} back",
    f"stored 1//{SECRET}",
    f"secret GOCSPX-{SECRET}",
])
def test_secrets_are_removed(text):
    cleaned = redact(text)
    assert SECRET not in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.parametrize("text", [
    "Uploaded video 01 Two Dead Flies",
    "HTTP error code 503, retrying in 60 s",
    "https://youtu.be/fw9CAEqNtng",
])
def test_ordinary_text_is_unchanged(text):
    assert redact(text) == text


def test_log_file_and_tracebacks_are_redacted(tmp_path, restore_logging):
    setup_logging(tmp_path, "INFO", max_mb=1, backups=1, console=False)
    log = logging.getLogger("test")
    log.info("header Bearer %s", SECRET)
    try:
        raise RuntimeError(f"refresh_token={SECRET}")
    except RuntimeError:
        log.exception("request failed")
    written = (tmp_path / LOG_NAME).read_text(encoding="utf-8")
    assert "request failed" in written
    assert SECRET not in written


def test_sign_in_libraries_stay_quiet_at_debug_level(tmp_path, restore_logging):
    setup_logging(tmp_path, "DEBUG", max_mb=1, backups=1, console=False)
    logging.getLogger("requests_oauthlib.oauth2_session").debug("request body")
    logging.getLogger("google_auth_oauthlib.flow").info('"GET /?code=x" 200')
    assert (tmp_path / LOG_NAME).read_text(encoding="utf-8") == ""


def test_log_files_rotate(tmp_path, restore_logging):
    setup_logging(tmp_path, "INFO", max_mb=1, backups=2, console=False)
    for _ in range(40):
        logging.getLogger("test").info("x" * 100_000)
    names = sorted(path.name for path in tmp_path.iterdir())
    assert names == [LOG_NAME, f"{LOG_NAME}.1", f"{LOG_NAME}.2"]


def test_repeated_setup_does_not_duplicate_lines(tmp_path, restore_logging):
    for _ in range(2):
        setup_logging(tmp_path, "INFO", max_mb=1, backups=1, console=False)
    logging.getLogger("test").info("only once")
    assert (tmp_path / LOG_NAME).read_text(encoding="utf-8").count("only once") == 1
