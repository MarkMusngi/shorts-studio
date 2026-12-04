"""Shorts Studio's own data: projects, notes, YouTube videos and their stats.

Kept in database/studio.db, apart from the uploader's queue. Approvals live in the
uploader's database instead, because the uploader is the one that enforces them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2

# project stages, in order
NEW = "new"                      # typed in, nothing run yet
WRITING = "writing script"       # the agent is writing the script
SCRIPT_READY = "script ready"    # waiting for the person to OK the script
BUILDING = "building"            # the agent is building and refining
REVIEW = "waiting for approval"  # versions are done; the person decides
CHANGING = "making changes"      # the agent is working on requested changes
APPROVED = "approved"            # handed to the uploader
REJECTED = "rejected"
STOPPED = "stopped"              # a run failed or was stopped; can be run again

RUNNING_STAGES = (WRITING, BUILDING, CHANGING)
STAGES = (NEW, WRITING, SCRIPT_READY, BUILDING, REVIEW, CHANGING, APPROVED,
          REJECTED, STOPPED)

GENERAL_NOTE = "general"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    title TEXT NOT NULL,
    idea TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    last_message TEXT NOT NULL DEFAULT '',
    youtube_id TEXT NOT NULL DEFAULT '',
    approved_file TEXT NOT NULL DEFAULT '',
    publish_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS youtube_videos (
    youtube_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    privacy TEXT NOT NULL DEFAULT '',
    publish_at TEXT NOT NULL DEFAULT '',
    duration_s INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stats (
    youtube_id TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    views INTEGER,
    likes INTEGER,
    comments INTEGER,
    PRIMARY KEY (youtube_id, taken_at)
);
CREATE TABLE IF NOT EXISTS analytics (
    youtube_id TEXT PRIMARY KEY,
    until_date TEXT NOT NULL,
    views INTEGER,
    engaged_views INTEGER,
    avg_view_s REAL,
    avg_view_pct REAL,
    likes INTEGER,
    shares INTEGER,
    comments INTEGER,
    subs_gained INTEGER,
    updated_at TEXT NOT NULL
);
"""


def now_text(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Project:
    id: int
    channel: str
    title: str
    idea: str
    folder: str  # relative to the pipeline folder, e.g. scripts/19_rain
    stage: str
    session_id: str
    cost_usd: float
    last_message: str
    youtube_id: str
    approved_file: str
    publish_at: str
    created_at: str
    updated_at: str
    agent: str = ""  # the agent that made it; follow-up runs use the same one


@dataclass(frozen=True)
class YouTubeVideo:
    youtube_id: str
    channel: str
    title: str
    published_at: str
    privacy: str
    publish_at: str
    duration_s: int
    updated_at: str


@dataclass(frozen=True)
class Analytics:
    youtube_id: str
    until_date: str
    views: int | None
    engaged_views: int | None
    avg_view_s: float | None
    avg_view_pct: float | None
    likes: int | None
    shares: int | None
    comments: int | None
    subs_gained: int | None
    updated_at: str


class StudioStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=30, isolation_level=None,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"{path.name} was made by a newer Shorts Studio.")
        self._db.executescript(_SCHEMA)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(projects)")}
        if "agent" not in columns:  # version 1 -> 2
            self._db.execute("ALTER TABLE projects ADD COLUMN agent TEXT NOT NULL DEFAULT ''")
        self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "StudioStore":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # projects ---------------------------------------------------------------
    def add_project(self, channel: str, title: str, idea: str) -> Project:
        stamp = now_text()
        cursor = self._db.execute(
            "INSERT INTO projects (channel, title, idea, stage, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)", (channel, title, idea, NEW, stamp, stamp))
        return self.project(cursor.lastrowid)

    def project(self, project_id: int) -> Project:
        row = self._db.execute("SELECT * FROM projects WHERE id = ?",
                               (project_id,)).fetchone()
        if row is None:
            raise KeyError(project_id)
        return Project(**dict(row))

    def projects(self) -> list[Project]:
        rows = self._db.execute("SELECT * FROM projects ORDER BY id DESC").fetchall()
        return [Project(**dict(row)) for row in rows]

    def update_project(self, project_id: int, **values) -> Project:
        allowed = {field.name for field in fields(Project)} - {"id", "created_at"}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"unknown project fields: {', '.join(sorted(unknown))}")
        if "stage" in values and values["stage"] not in STAGES:
            raise ValueError(f"unknown stage {values['stage']!r}")
        values["updated_at"] = now_text()
        names = ", ".join(f"{name} = ?" for name in values)
        self._db.execute(f"UPDATE projects SET {names} WHERE id = ?",
                         (*values.values(), project_id))
        return self.project(project_id)

    def recover_interrupted(self) -> int:
        """Runs cannot survive the app closing; mark them stopped."""
        cursor = self._db.execute(
            f"UPDATE projects SET stage = ?, last_message = ?, updated_at = ?"
            f" WHERE stage IN ({', '.join('?' * len(RUNNING_STAGES))})",
            (STOPPED, "The app closed while Claude was working. Run it again.",
             now_text(), *RUNNING_STAGES))
        return cursor.rowcount

    # notes ------------------------------------------------------------------
    def note(self, key: str) -> str:
        row = self._db.execute("SELECT text FROM notes WHERE key = ?", (key,)).fetchone()
        return row["text"] if row else ""

    def save_note(self, key: str, text: str) -> None:
        self._db.execute(
            "INSERT INTO notes (key, text, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET text = excluded.text,"
            " updated_at = excluded.updated_at", (key, text, now_text()))

    def note_keys(self) -> list[str]:
        rows = self._db.execute(
            "SELECT key FROM notes WHERE text != '' ORDER BY updated_at DESC").fetchall()
        return [row["key"] for row in rows]

    # YouTube videos and stats -------------------------------------------------
    def save_youtube_video(self, video: YouTubeVideo) -> None:
        values = {field.name: getattr(video, field.name) for field in fields(video)}
        names = ", ".join(values)
        updates = ", ".join(f"{name} = excluded.{name}" for name in values
                            if name != "youtube_id")
        self._db.execute(
            f"INSERT INTO youtube_videos ({names}) VALUES ({', '.join('?' * len(values))})"
            f" ON CONFLICT(youtube_id) DO UPDATE SET {updates}", tuple(values.values()))

    def youtube_videos(self, channel: str | None = None) -> list[YouTubeVideo]:
        query = "SELECT * FROM youtube_videos"
        values: tuple = ()
        if channel:
            query, values = query + " WHERE channel = ?", (channel,)
        rows = self._db.execute(query + " ORDER BY published_at DESC", values).fetchall()
        return [YouTubeVideo(**dict(row)) for row in rows]

    def add_stats(self, youtube_id: str, taken_at: str, views: int | None,
                  likes: int | None, comments: int | None) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO stats (youtube_id, taken_at, views, likes, comments)"
            " VALUES (?, ?, ?, ?, ?)", (youtube_id, taken_at, views, likes, comments))

    def stats_history(self, youtube_id: str) -> list[tuple[str, int | None]]:
        rows = self._db.execute(
            "SELECT taken_at, views FROM stats WHERE youtube_id = ? ORDER BY taken_at",
            (youtube_id,)).fetchall()
        return [(row["taken_at"], row["views"]) for row in rows]

    def latest_stats(self) -> dict[str, tuple[int | None, int | None, int | None, str]]:
        rows = self._db.execute(
            "SELECT s.youtube_id, s.views, s.likes, s.comments, s.taken_at FROM stats s"
            " JOIN (SELECT youtube_id, MAX(taken_at) AS latest FROM stats"
            " GROUP BY youtube_id) m ON s.youtube_id = m.youtube_id"
            " AND s.taken_at = m.latest").fetchall()
        return {row["youtube_id"]: (row["views"], row["likes"], row["comments"],
                                    row["taken_at"]) for row in rows}

    def save_analytics(self, item: Analytics) -> None:
        values = {field.name: getattr(item, field.name) for field in fields(item)}
        self._db.execute(
            f"INSERT OR REPLACE INTO analytics ({', '.join(values)})"
            f" VALUES ({', '.join('?' * len(values))})", tuple(values.values()))

    def analytics(self) -> dict[str, Analytics]:
        rows = self._db.execute("SELECT * FROM analytics").fetchall()
        return {row["youtube_id"]: Analytics(**dict(row)) for row in rows}
