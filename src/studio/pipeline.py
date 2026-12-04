"""The glue between a Studio project, the video pipeline folder and the uploader."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from src import files, metadata
from src.config import Channel
from src.database import Database
from src.studio.store import Project

MANIFEST = "studio.json"
_FOLDER = re.compile(r"^(\d{2,3})_")


def slug(text: str, limit: int = 24) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", text.lower()).split()
    stop = {"in", "this", "town", "the", "a", "an", "of", "to", "every", "you", "your"}
    chosen = [word for word in words if word not in stop] or words or ["short"]
    return "_".join(chosen)[:limit].strip("_") or "short"


def new_project_folder(pipeline: Path, title: str) -> str:
    """scripts/NN_slug with the next free number; created empty."""
    scripts = pipeline / "scripts"
    numbers = [int(match.group(1)) for path in scripts.iterdir()
               if path.is_dir() and (match := _FOLDER.match(path.name))] if scripts.is_dir() else []
    number = max(numbers, default=0) + 1
    folder = scripts / f"{number:02d}_{slug(title)}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder.relative_to(pipeline).as_posix()


def _context(project: Project, note: str) -> str:
    lines = [f"Channel: {project.channel}", f"Working title: {project.title}",
             f"Project folder: {project.folder}  (write studio.json there)",
             "", "The user's idea:", project.idea.strip()]
    if note.strip():
        lines += ["", "The user's notes for this video:", note.strip()]
    return "\n".join(lines)


def first_message(standard_prompt: str, project: Project, note: str,
                  script_gate: bool) -> str:
    task = ("Do Stage 1 only (the script), then stop. The user will read SCRIPT.md in "
            "Shorts Studio first." if script_gate else
            "Do Stage 1 and then Stage 2 straight through (5 rounds), then stop.")
    return f"{standard_prompt.strip()}\n\n---\n\n{_context(project, note)}\n\n{task}\n"


def standalone_message(standard_prompt: str, project: Project, note: str,
                       request: str) -> str:
    """A follow-up for an agent that cannot continue its earlier conversation: the
    files in the project folder carry the memory instead."""
    return (f"{standard_prompt.strip()}\n\n---\n\n{_context(project, note)}\n\n"
            "This project was started earlier. Before anything else, read SCRIPT.md, "
            "LOG.md and studio.json in the project folder to see what was done.\n\n"
            f"{request.strip()}\n")


def script_approved_message(comment: str) -> str:
    text = "The user approved the script. Do Stage 2 now: build and refine exactly 5 rounds."
    if comment.strip():
        text += f"\n\nThe user's comments on the script (apply them):\n{comment.strip()}"
    return text + "\n"


def changes_message(request: str) -> str:
    return ("Stage 3. The user reviewed the video in Shorts Studio and asks for these "
            f"changes:\n\n{request.strip()}\n\nMake them as a new version, log it, update "
            "studio.json (stage review) and stop.\n")


def script_text(pipeline: Path, project: Project) -> str:
    path = pipeline / project.folder / "SCRIPT.md"
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def log_text(pipeline: Path, project: Project) -> str:
    path = pipeline / project.folder / "LOG.md"
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


@dataclass(frozen=True)
class Manifest:
    stage: str
    title: str
    description: str
    tags: tuple[str, ...]
    thumbnail: Path | None
    final_video: Path | None
    versions: tuple[dict, ...]
    problems: tuple[str, ...]


def read_manifest(pipeline: Path, project: Project) -> Manifest | None:
    path = pipeline / project.folder / MANIFEST
    if not path.is_file():
        return None
    problems: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as error:
        return Manifest("", "", "", (), None, None, (), (f"{MANIFEST} unreadable: {error}",))

    def file(key: str) -> Path | None:
        value = data.get(key)
        if not value:
            return None
        found = (pipeline / value).resolve()
        if not found.is_file():
            problems.append(f"{key} not found: {value}")
            return None
        return found

    tags = data.get("tags") or []
    versions = [item for item in data.get("versions") or [] if isinstance(item, dict)]
    return Manifest(str(data.get("stage", "")), str(data.get("title", "")),
                    str(data.get("description", "")),
                    tuple(str(tag) for tag in tags if isinstance(tag, str)),
                    file("thumbnail"), file("final_video"), tuple(versions), tuple(problems))


def default_publish_time(channel: Channel, time_of_day: str, now: datetime) -> datetime:
    """The next day at time_of_day (channel time zone) that is far enough ahead."""
    zone = channel.settings.tzinfo
    hour, minute = (int(part) for part in time_of_day.split(":"))
    local = now.astimezone(zone)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    lead = timedelta(minutes=channel.settings.min_publish_lead_minutes + 30)
    while candidate - local < lead:
        candidate += timedelta(days=1)
    return candidate


class ApprovalError(Exception):
    pass


def approve_video(database: Database, channel: Channel, video: Path, thumbnail: Path | None,
                  title: str, description: str, tags: tuple[str, ...],
                  publish_at: datetime, now: datetime, note: str = "") -> str:
    """Record approval of this exact file and hand it to the uploader's input folders.

    Returns the file name used in the input folder.
    """
    paths = channel.paths
    if not video.is_file():
        raise ApprovalError(f"Video not found: {video}")
    if publish_at - now < timedelta(minutes=channel.settings.min_publish_lead_minutes):
        raise ApprovalError("The publish time is too soon; pick a later one.")
    paths.create_directories()
    name = video.name
    if (paths.videos / name).exists() or (paths.metadata / f"{video.stem}.json").exists():
        raise ApprovalError(f"{name} is already waiting in the upload folder.")

    digest = files.sha256(video)
    thumb_name = None
    if thumbnail is not None:
        thumb_name = f"{video.stem}{thumbnail.suffix.lower()}"
        shutil.copy2(thumbnail, paths.thumbnails / thumb_name)
    data = {
        "title": title.strip(), "description": description.strip(), "tags": list(tags),
        "category_id": metadata.DEFAULT_CATEGORY, "privacy_status": "private",
        "scheduled_publish_time": publish_at.isoformat(timespec="minutes"),
        "made_for_kids": False, "contains_synthetic_media": False,
    }
    if thumb_name:
        data["thumbnail"] = thumb_name
    (paths.metadata / f"{video.stem}.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # the approval must exist before the uploader can see the video
    database.approve(channel.name, digest, name, now, note)
    partial = paths.videos / f"{name}.part"
    shutil.copy2(video, partial)
    if files.sha256(partial) != digest:
        partial.unlink(missing_ok=True)
        raise ApprovalError("The copy does not match the approved file; try again.")
    os.replace(partial, paths.videos / name)

    try:
        metadata.load_package(paths.videos / name, paths, channel.settings, now)
    except metadata.MetadataError as error:
        raise ApprovalError(f"Handed over, but the uploader will refuse it: {error}") from None
    return name
