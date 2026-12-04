"""What the Videos tab shows, worked out without any window code (so it can be tested)."""

from __future__ import annotations

from dataclasses import dataclass

from src.database import Status, Video
from src.studio.store import (APPROVED, BUILDING, CHANGING, NEW, REJECTED, REVIEW,
                              SCRIPT_READY, STOPPED, WRITING, Project, YouTubeVideo)

NEEDS, PROGRESS, SCHEDULED, PUBLIC, OTHER = "needs", "progress", "scheduled", "public", "other"
GROUP_LABELS = {"All": None, "Needs you": NEEDS, "In progress": PROGRESS,
                "Scheduled": SCHEDULED, "Public": PUBLIC}

_PROJECT = {
    SCRIPT_READY: ("Script ready for you", NEEDS), REVIEW: ("Video ready for you", NEEDS),
    STOPPED: ("Stopped", NEEDS), WRITING: ("Writing script", PROGRESS),
    BUILDING: ("Building", PROGRESS), CHANGING: ("Making changes", PROGRESS),
    APPROVED: ("Approved, waiting to upload", PROGRESS), NEW: ("New", PROGRESS),
    REJECTED: ("Rejected", OTHER),
}
_UPLOADER = {
    Status.DETECTED: ("Not ready to upload", NEEDS), Status.QUEUED: ("Waiting to upload", PROGRESS),
    Status.UPLOADING: ("Uploading", PROGRESS), Status.UPLOADED: ("On YouTube (private)", OTHER),
    Status.SCHEDULED: ("Scheduled", SCHEDULED), Status.PUBLISHED: ("Public", PUBLIC),
    Status.FAILED: ("Upload failed", NEEDS),
}
DOTS = {NEEDS: "●", PROGRESS: "◐", SCHEDULED: "◷", PUBLIC: "●", OTHER: "○"}


@dataclass(frozen=True)
class VideoRow:
    title: str
    channel: str
    stage: str
    group: str
    when: str          # ISO time it publishes or was published, "" if none
    views: int | None
    likes: int | None
    youtube_id: str
    note_key: str
    project_id: int | None

    @property
    def label(self) -> str:
        return f"{DOTS[self.group]}  {self.stage}"


def build_rows(youtube: list[YouTubeVideo], uploads: list[Video], projects: list[Project],
               latest: dict) -> list[VideoRow]:
    """One row per video; YouTube beats the uploader, which beats the Studio project."""
    rows: dict[str, dict] = {}
    for video in youtube:
        if video.privacy == "public":
            stage, group = "Public", PUBLIC
        elif video.publish_at:
            stage, group = "Scheduled", SCHEDULED
        else:
            stage, group = video.privacy.title() or "Private", OTHER
        rows[video.youtube_id] = dict(title=video.title, channel=video.channel, stage=stage,
                                      group=group, when=video.publish_at or video.published_at,
                                      youtube_id=video.youtube_id,
                                      note_key=f"yt:{video.youtube_id}", project_id=None)
    by_file = {}
    for video in uploads:
        by_file[(video.channel, video.filename)] = video
        if video.youtube_id and video.youtube_id in rows:
            continue
        stage, group = _UPLOADER.get(video.status, (video.status.value.lower(), OTHER))
        key = video.youtube_id or f"upload:{video.id}"
        rows[key] = dict(title=video.title or video.filename, channel=video.channel,
                         stage=stage, group=group, when=video.publish_at or "",
                         youtube_id=video.youtube_id or "",
                         note_key=f"yt:{video.youtube_id}" if video.youtube_id else key,
                         project_id=None)
    for project in projects:
        upload = by_file.get((project.channel, project.approved_file))
        youtube_id = project.youtube_id or (upload.youtube_id if upload else "") or ""
        if youtube_id and youtube_id in rows:
            rows[youtube_id].update(note_key=f"project:{project.id}", project_id=project.id)
            continue
        if upload and f"upload:{upload.id}" in rows:
            rows[f"upload:{upload.id}"].update(note_key=f"project:{project.id}",
                                               project_id=project.id)
            continue
        stage, group = _PROJECT.get(project.stage, (project.stage, OTHER))
        rows[f"project:{project.id}"] = dict(
            title=project.title, channel=project.channel, stage=stage, group=group,
            when=project.publish_at, youtube_id=youtube_id,
            note_key=f"project:{project.id}", project_id=project.id)
    result = []
    for data in rows.values():
        views, likes = (latest.get(data["youtube_id"]) or (None, None))[:2]
        result.append(VideoRow(**data, views=views, likes=likes))
    order = {NEEDS: 0, PROGRESS: 1, SCHEDULED: 2, PUBLIC: 3, OTHER: 4}
    # needs-you first, then in progress, ...; newest first inside each group
    result.sort(key=lambda row: row.when or "", reverse=True)
    result.sort(key=lambda row: order[row.group])
    return result


def matches(row: VideoRow, text: str, channel: str, group: str | None) -> bool:
    if group and row.group != group:
        return False
    if channel not in ("", "All channels") and row.channel != channel:
        return False
    needle = text.strip().lower()
    return not needle or needle in row.title.lower() or needle in row.youtube_id.lower()


def summary(rows: list[VideoRow]) -> dict[str, int]:
    counts = {NEEDS: 0, PROGRESS: 0, SCHEDULED: 0, PUBLIC: 0}
    views = 0
    for row in rows:
        if row.group in counts:
            counts[row.group] += 1
        if row.group == PUBLIC and row.views:
            views += row.views
    return {**counts, "views": views}


@dataclass(frozen=True)
class InsightSummary:
    total_views: int
    best_title: str
    best_views: int
    median_views: float | None
    avg_view_pct: float | None  # weighted by views
    subs_gained: int
    public_count: int


def insight_summary(videos: list, latest: dict, analytics: dict) -> InsightSummary:
    public = [video for video in videos if video.privacy == "public"]
    views = {video.youtube_id: (latest.get(video.youtube_id) or (None,))[0] or 0
             for video in public}
    total = sum(views.values())
    best = max(public, key=lambda video: views[video.youtube_id], default=None)
    ordered = sorted(views.values())
    median = None
    if ordered:
        middle = len(ordered) // 2
        median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    weighted = [(analytics[v].avg_view_pct, analytics[v].views or 0) for v in views
                if v in analytics and analytics[v].avg_view_pct is not None]
    weight = sum(count for _, count in weighted)
    average = (sum(pct * count for pct, count in weighted) / weight) if weight else None
    subs = sum(analytics[v].subs_gained or 0 for v in views if v in analytics)
    return InsightSummary(total, best.title if best else "", views[best.youtube_id] if best else 0,
                          median, average, subs, len(public))


def nice_top(value: float) -> float:
    """A round axis maximum at or above value (1, 2, 2.5, 5 x 10^n)."""
    if value <= 0:
        return 1
    magnitude = 10 ** (len(str(int(value))) - 1)
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * magnitude:
            return step * magnitude
    return 10 * magnitude


def short_number(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        return f"{value / 1_000:.1f}K".replace(".0K", "K")
    return f"{value:.0f}"


def project_stage_label(stage: str) -> str:
    return _PROJECT.get(stage, (stage.capitalize(), OTHER))[0]


def title_from_idea(idea: str, limit: int = 70) -> str:
    """First sentence of the idea, cut on a word boundary."""
    first = " ".join(idea.strip().split("\n")[0].split())
    for mark in (". ", "! ", "? "):
        if mark in first:
            first = first.split(mark)[0]
            break
    if len(first) <= limit:
        return first.rstrip(".") or "Untitled idea"
    cut = first[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + "…"
