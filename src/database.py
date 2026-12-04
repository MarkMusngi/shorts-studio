"""The persistent queue: one SQLite file shared by the worker and the commands.

Every change is a single statement, so a crash cannot leave a half-written row.
Times are stored as UTC text in one format, which also sorts correctly.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from src import dpapi
from src.uploader import UploadSession

SCHEMA_VERSION = 1


class Status(StrEnum):
    DETECTED = "DETECTED"    # seen, but not (or no longer) ready: see last_error
    QUEUED = "QUEUED"        # valid and waiting for an upload slot
    UPLOADING = "UPLOADING"
    UPLOADED = "UPLOADED"    # on YouTube, not scheduled and not public
    SCHEDULED = "SCHEDULED"  # on YouTube, waiting for its publication time
    PUBLISHED = "PUBLISHED"  # public, or its publication time has passed
    FAILED = "FAILED"


WAITING = (Status.DETECTED, Status.QUEUED)
PENDING = (Status.DETECTED, Status.QUEUED, Status.UPLOADING)
ON_YOUTUBE = (Status.UPLOADED, Status.SCHEDULED, Status.PUBLISHED)

# thumbnail_status values
THUMB_NONE, THUMB_PENDING, THUMB_SET, THUMB_FAILED = "", "PENDING", "SET", "FAILED"


@dataclass(frozen=True)
class Video:
    id: int
    channel: str
    filename: str
    folder: str  # "" while in input/, else a folder relative to the channel
    file_hash: str
    file_size: int
    mtime_ns: int
    status: Status
    detected_at: str
    updated_at: str
    title: str | None
    privacy_status: str | None
    publish_at: str | None
    youtube_id: str | None
    youtube_url: str | None
    upload_started_at: str | None
    upload_completed_at: str | None
    retry_count: int
    network_retries: int
    next_attempt_at: str | None
    last_error: str | None
    needs_check: int  # the video may be on YouTube: a person has to look
    session: bytes | None  # encrypted
    session_final: int  # the last piece of the file may have reached YouTube
    snapshot: str | None  # the metadata the running upload was started with
    thumbnail: str | None
    thumbnail_status: str
    thumbnail_retries: int
    thumbnail_next_at: str | None


@dataclass(frozen=True)
class Hold:
    """A reason why uploads for a channel or Google project are paused."""

    scope: str
    kind: str
    reason: str
    until: str | None  # None: until the user fixes it
    created_at: str


class SessionUnreadable(Exception):
    """A saved upload session exists but cannot be decrypted."""


def to_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_text(text: str) -> datetime:
    return datetime.fromisoformat(text)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    filename TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    file_hash TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('DETECTED','QUEUED','UPLOADING','UPLOADED','SCHEDULED','PUBLISHED','FAILED')),
    detected_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title TEXT,
    privacy_status TEXT,
    publish_at TEXT,
    youtube_id TEXT,
    youtube_url TEXT,
    upload_started_at TEXT,
    upload_completed_at TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    network_retries INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    needs_check INTEGER NOT NULL DEFAULT 0,
    session BLOB,
    session_final INTEGER NOT NULL DEFAULT 0,
    snapshot TEXT,
    thumbnail TEXT,
    thumbnail_status TEXT NOT NULL DEFAULT '',
    thumbnail_retries INTEGER NOT NULL DEFAULT 0,
    thumbnail_next_at TEXT,
    UNIQUE (channel, file_hash)  -- the same file is never uploaded twice
);
CREATE INDEX IF NOT EXISTS videos_by_status ON videos (channel, status);
CREATE TABLE IF NOT EXISTS holds (
    scope TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    until TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    channel TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    filename TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (channel, file_hash)
);
"""

_COLUMNS = {field.name for field in fields(Video)} - {"id"}


class Database:
    def __init__(self, path: Path, encrypt=dpapi.protect, decrypt=dpapi.unprotect):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._encrypt = encrypt
        self._decrypt = decrypt
        # autocommit; wait when the other process is writing
        self._connection = sqlite3.connect(path, timeout=30, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        try:
            version = self._connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    "The database was made by a newer version of this program.")
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.executescript(_SCHEMA)
            self._connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        except BaseException:
            self._connection.close()
            raise

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # --- videos ------------------------------------------------------------

    @staticmethod
    def _video(row: sqlite3.Row) -> Video:
        return Video(**{**dict(row), "status": Status(row["status"])})

    def _one(self, where: str, values: tuple) -> Video | None:
        row = self._connection.execute(
            f"SELECT * FROM videos WHERE {where} ORDER BY id LIMIT 1", values).fetchone()
        return self._video(row) if row else None

    def add(self, channel: str, filename: str, file_hash: str, file_size: int,
            mtime_ns: int, now: datetime, status: Status = Status.DETECTED,
            **extra) -> Video:
        values = {
            "channel": channel, "filename": filename, "file_hash": file_hash,
            "file_size": file_size, "mtime_ns": mtime_ns, "status": status,
            "detected_at": to_text(now), "updated_at": to_text(now), **extra,
        }
        self._check_columns(values)
        names = ", ".join(values)
        marks = ", ".join("?" * len(values))
        cursor = self._connection.execute(
            f"INSERT INTO videos ({names}) VALUES ({marks})", tuple(values.values()))
        return self.get(cursor.lastrowid)

    def get(self, video_id: int) -> Video | None:
        return self._one("id = ?", (video_id,))

    def by_hash(self, channel: str, file_hash: str) -> Video | None:
        return self._one("channel = ? AND file_hash = ?", (channel, file_hash))

    def pending_by_name(self, channel: str, filename: str) -> Video | None:
        """The unfinished upload of this file in input/ (names ignore case)."""
        marks = ", ".join("?" * len(PENDING))
        return self._one(
            "channel = ? AND folder = '' AND filename = ? COLLATE NOCASE "
            f"AND status IN ({marks})", (channel, filename, *PENDING))

    def videos(self, channel: str | None = None,
               statuses: Iterable[Status] | None = None) -> list[Video]:
        conditions, values = ["1"], []
        if channel is not None:
            conditions.append("channel = ?")
            values.append(channel)
        if statuses is not None:
            statuses = tuple(statuses)
            conditions.append(f"status IN ({', '.join('?' * len(statuses))})")
            values.extend(statuses)
        rows = self._connection.execute(
            f"SELECT * FROM videos WHERE {' AND '.join(conditions)} ORDER BY id",
            values).fetchall()
        return [self._video(row) for row in rows]

    @staticmethod
    def _check_columns(values: dict) -> None:
        unknown = set(values) - _COLUMNS
        if unknown:
            raise ValueError(f"unknown columns: {', '.join(sorted(unknown))}")

    def update(self, video_id: int, now: datetime, **values) -> Video:
        values["updated_at"] = to_text(now)
        self._check_columns(values)
        assignments = ", ".join(f"{name} = ?" for name in values)
        self._connection.execute(
            f"UPDATE videos SET {assignments} WHERE id = ?",
            (*values.values(), video_id))
        return self.get(video_id)

    def delete(self, video_id: int) -> None:
        """Only for rows of files that never reached YouTube."""
        self._connection.execute(
            "DELETE FROM videos WHERE id = ? AND youtube_id IS NULL "
            "AND needs_check = 0", (video_id,))

    def completed_between(self, channel: str, start: datetime, end: datetime) -> int:
        return self._connection.execute(
            "SELECT COUNT(*) FROM videos WHERE channel = ? "
            "AND upload_completed_at >= ? AND upload_completed_at < ?",
            (channel, to_text(start), to_text(end))).fetchone()[0]

    def counts(self, channel: str) -> dict[Status, int]:
        rows = self._connection.execute(
            "SELECT status, COUNT(*) FROM videos WHERE channel = ? GROUP BY status",
            (channel,)).fetchall()
        return {Status(status): count for status, count in rows}

    # --- upload sessions ---------------------------------------------------

    def save_session(self, video_id: int, session: UploadSession,
                     now: datetime) -> None:
        sealed = self._encrypt(json.dumps(asdict(session)).encode("utf-8"))
        self.update(video_id, now, session=sealed,
                    session_final=int(session.final_chunk_sent))

    def load_session(self, video: Video) -> UploadSession | None:
        if video.session is None:
            return None
        try:
            return UploadSession(**json.loads(self._decrypt(video.session)))
        except (OSError, ValueError, TypeError) as error:
            raise SessionUnreadable("the saved upload session cannot be read") from error

    # --- holds -------------------------------------------------------------

    def set_hold(self, scope: str, kind: str, reason: str, until: datetime | None,
                 now: datetime) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO holds VALUES (?, ?, ?, ?, ?)",
            (scope, kind, reason, to_text(until) if until else None, to_text(now)))

    def hold(self, scope: str, now: datetime) -> Hold | None:
        row = self._connection.execute(
            "SELECT * FROM holds WHERE scope = ?", (scope,)).fetchone()
        if row is None:
            return None
        if row["until"] is not None and row["until"] <= to_text(now):
            self.clear_holds(scope)
            return None
        return Hold(**dict(row))

    def clear_holds(self, scope: str, timed_only: bool = False) -> None:
        condition = " AND until IS NOT NULL" if timed_only else ""
        self._connection.execute(
            f"DELETE FROM holds WHERE scope = ?{condition}", (scope,))

    # --- small shared values (heartbeat, stop request) ----------------------

    def set_value(self, key: str, value: str) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO control VALUES (?, ?)", (key, value))

    def get_value(self, key: str) -> str | None:
        row = self._connection.execute(
            "SELECT value FROM control WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def approve(self, channel: str, file_hash: str, filename: str, now: datetime,
                note: str = "") -> None:
        """Record that a person approved this exact file for this channel."""
        self._connection.execute(
            "INSERT OR REPLACE INTO approvals (channel, file_hash, filename, approved_at,"
            " note) VALUES (?, ?, ?, ?, ?)",
            (channel, file_hash, filename, to_text(now), note))

    def is_approved(self, channel: str, file_hash: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM approvals WHERE channel = ? AND file_hash = ?",
            (channel, file_hash)).fetchone() is not None

    def delete_value(self, key: str) -> None:
        self._connection.execute("DELETE FROM control WHERE key = ?", (key,))
