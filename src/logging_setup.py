"""Rotating log files with secrets removed before anything is written."""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

REDACTED = "[REDACTED]"
LOG_NAME = "uploader.log"
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# These log request details, including sign-in codes and tokens, below WARNING.
_QUIET_LOGGERS = (
    "google.auth", "google_auth_httplib2", "google_auth_oauthlib",
    "googleapiclient", "oauthlib", "requests_oauthlib", "urllib3",
    # these only report routine timer and folder events
    "apscheduler", "watchdog",
)
_SECRET_NAMES = (
    "access_token|refresh_token|client_secret|id_token|code_verifier|code|upload_id"
)

_PATTERNS = (
    # Authorization headers
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1" + REDACTED),
    # name=value in URLs and form bodies
    (re.compile(rf"(?i)\b((?:{_SECRET_NAMES})=)[^&\s'\"]+"), r"\1" + REDACTED),
    # "name": "value" in JSON and Python reprs
    (re.compile(rf"""(?i)((['"])(?:{_SECRET_NAMES}|token)\2\s*:\s*(['"]))(?:(?!\3).)+"""),
     r"\1" + REDACTED),
    # bare Google access tokens, refresh tokens and client secrets
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+"), REDACTED),
    (re.compile(r"(?<![A-Za-z0-9])1//[A-Za-z0-9_-]{20,}"), REDACTED),
    (re.compile(r"\bGOCSPX-[A-Za-z0-9_-]+"), REDACTED),
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Redacts the finished line, so exception tracebacks are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(directory: Path, level: str, max_mb: int, backups: int,
                  console: bool = True, name: str = LOG_NAME) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [RotatingFileHandler(
        directory / name, maxBytes=max_mb * 1024 * 1024,
        backupCount=backups, encoding="utf-8",
    )]
    # pythonw.exe, used for background running, has no console streams
    if console and sys.stderr is not None:
        handlers.append(logging.StreamHandler())

    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
        old.close()
    for handler in handlers:
        handler.setFormatter(RedactingFormatter(_FORMAT))
        root.addHandler(handler)
    root.setLevel(level)
    for quiet in _QUIET_LOGGERS:
        logging.getLogger(quiet).setLevel(logging.WARNING)
