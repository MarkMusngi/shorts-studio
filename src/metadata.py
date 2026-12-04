"""Reads and checks the JSON file and thumbnail that belong to a video.

A video is accepted only when everything about it is valid. All problems are
reported together, so one pass is enough to fix a file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.config import ProjectPaths, Settings
from src.uploader import PRIVACY_STATUSES, THUMBNAIL_TYPES, UploadRequest

# YouTube's limits for these properties
MAX_TITLE_CHARACTERS = 100
MAX_DESCRIPTION_BYTES = 5000
MAX_TAGS_CHARACTERS = 500
MAX_THUMBNAIL_BYTES = 50 * 1024 * 1024
DEFAULT_CATEGORY = "1"  # Film & Animation

REQUIRED = ("title", "privacy_status", "made_for_kids", "contains_synthetic_media")
OPTIONAL = ("description", "tags", "category_id", "scheduled_publish_time", "thumbnail")

_DATE_TIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?$")
_SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}


class MetadataError(ValueError):
    """The video must not be uploaded.

    ``only_missing_files`` is true when nothing is wrong except that a file has
    not arrived yet, so looking again later can succeed.
    """

    def __init__(self, problems: list[str], only_missing_files: bool = False):
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)
        self.only_missing_files = only_missing_files


@dataclass(frozen=True)
class VideoPackage:
    request: UploadRequest
    thumbnail: Path | None
    metadata_file: Path


def metadata_path(video: Path, paths: ProjectPaths) -> Path:
    """story.mp4 is described by input/metadata/story.json."""
    return paths.metadata / f"{video.stem}.json"


def load_package(video: Path, paths: ProjectPaths, settings: Settings,
                 now: datetime) -> VideoPackage:
    """Everything needed to upload ``video``, or MetadataError saying why not."""
    problems: list[str] = []
    if video.suffix.lower() != ".mp4":
        problems.append("the video must be an .mp4 file")
    elif not video.is_file():
        problems.append(f"video not found: {video.name}")
    elif video.stat().st_size == 0:
        problems.append(f"{video.name} is empty")

    source = metadata_path(video, paths)
    try:
        data = _read_json(source)
    except FileNotFoundError:
        missing = f"metadata file not found: {source.name}"
        raise MetadataError(problems + [missing], not problems) from None
    except MetadataError as error:
        raise MetadataError(problems + list(error.problems)) from None

    problems += [f"missing field: {name}" for name in REQUIRED if name not in data]
    # a misspelt optional field would otherwise be ignored without a word
    problems += [f"unknown field: {name}"
                 for name in sorted(data.keys() - {*REQUIRED, *OPTIONAL})]

    title = _check_title(data, problems)
    description = _check_description(data, problems)
    tags = _check_tags(data, problems)
    category = data.get("category_id", DEFAULT_CATEGORY)
    if not (isinstance(category, str) and re.fullmatch(r"[1-9]\d{0,2}", category)):
        problems.append('category_id must be a number in quotes, such as "1"')
    privacy = data.get("privacy_status")
    if "privacy_status" in data and privacy not in PRIVACY_STATUSES:
        problems.append(f"privacy_status must be one of {', '.join(PRIVACY_STATUSES)}")
    for name in ("made_for_kids", "contains_synthetic_media"):
        if name in data and type(data[name]) is not bool:
            problems.append(f"{name} must be true or false, without quotes")
    publish_at = _check_publish_time(data, privacy, settings, now, problems)

    thumbnail, thumbnail_missing = _check_thumbnail(data, paths)
    if thumbnail_missing:
        raise MetadataError(problems + [thumbnail_missing], not problems)
    if isinstance(thumbnail, str):
        problems.append(thumbnail)

    if problems:
        raise MetadataError(problems)
    request = UploadRequest(
        video=video, title=title, description=description, tags=tags,
        category_id=category, privacy_status=privacy, publish_at=publish_at,
        made_for_kids=data["made_for_kids"],
        contains_synthetic_media=data["contains_synthetic_media"],
    )
    return VideoPackage(request, thumbnail, source)


def _read_json(path: Path) -> dict:
    def no_repeats(pairs):
        names = [name for name, _ in pairs]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise MetadataError([f"field given twice: {', '.join(repeated)}"])
        return dict(pairs)

    try:
        text = path.read_text(encoding="utf-8-sig")
        data = json.loads(text, object_pairs_hook=no_repeats)
    except FileNotFoundError:
        raise
    except MetadataError:
        raise
    except UnicodeDecodeError:
        raise MetadataError([f"{path.name} is not saved as UTF-8"]) from None
    except json.JSONDecodeError as error:
        raise MetadataError(
            [f"{path.name} is not valid JSON (line {error.lineno}: {error.msg})"]
        ) from None
    except (OSError, RecursionError) as error:
        raise MetadataError(
            [f"cannot read {path.name} ({type(error).__name__})"]) from None
    if not isinstance(data, dict):
        raise MetadataError([f"{path.name} must contain one JSON object"])
    return data


def _text_problem(name: str, value: str) -> str | None:
    if "<" in value or ">" in value:
        return f"{name} must not contain < or >"
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return f"{name} contains a broken character"
    return None


def _check_title(data: dict, problems: list[str]) -> str:
    if "title" not in data:
        return ""
    title = data["title"]
    if not isinstance(title, str) or not title.strip():
        problems.append("title must be non-empty text")
        return ""
    title = title.strip()
    if len(title) > MAX_TITLE_CHARACTERS:
        problems.append(f"title is {len(title)} characters; "
                        f"the limit is {MAX_TITLE_CHARACTERS}")
    if any(ord(character) < 32 for character in title):
        problems.append("title must be a single line")
    problem = _text_problem("title", title)
    if problem:
        problems.append(problem)
    return title


def _check_description(data: dict, problems: list[str]) -> str:
    description = data.get("description", "")
    if not isinstance(description, str):
        problems.append("description must be text")
        return ""
    problem = _text_problem("description", description)
    if problem:
        problems.append(problem)
    else:
        size = len(description.encode("utf-8"))
        if size > MAX_DESCRIPTION_BYTES:
            problems.append(f"description is {size} bytes; "
                            f"the limit is {MAX_DESCRIPTION_BYTES}")
    return description


def _check_tags(data: dict, problems: list[str]) -> tuple[str, ...]:
    tags = data.get("tags", [])
    if not (isinstance(tags, list)
            and all(isinstance(tag, str) and tag.strip() for tag in tags)):
        problems.append("tags must be a list of non-empty texts")
        return ()
    tags = tuple(tag.strip() for tag in tags)
    for tag in tags:
        problem = _text_problem("a tag", tag)
        if problem:
            problems.append(problem)
    # YouTube counts the commas between tags, and quotes around tags with spaces
    length = sum(len(tag) + (2 if " " in tag else 0) for tag in tags)
    length += max(len(tags) - 1, 0)
    if length > MAX_TAGS_CHARACTERS:
        problems.append(f"tags count as {length} characters; "
                        f"the limit is {MAX_TAGS_CHARACTERS}")
    return tags


def _check_publish_time(data: dict, privacy, settings: Settings, now: datetime,
                        problems: list[str]) -> datetime | None:
    value = data.get("scheduled_publish_time")
    if value is None:
        return None
    example = 'such as "2026-12-05T12:00:00+08:00"'
    if not (isinstance(value, str) and _DATE_TIME.match(value)):
        problems.append(f"scheduled_publish_time must be a date and time {example}")
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        problems.append(f"scheduled_publish_time {value} is not a real date and time")
        return None
    zone: ZoneInfo = settings.tzinfo
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    if privacy in PRIVACY_STATUSES and privacy != "private":
        problems.append('a scheduled video needs privacy_status "private"; '
                        "YouTube makes it public at the scheduled time")
    lead = timedelta(minutes=settings.min_publish_lead_minutes)
    if moment - now < lead:
        problems.append(
            f"scheduled_publish_time {value} is in the past or less than "
            f"{settings.min_publish_lead_minutes} minutes away")
    return moment


def _check_thumbnail(data: dict, paths: ProjectPaths):
    """Returns (path or None or problem text, text if the file is simply absent)."""
    name = data.get("thumbnail")
    if name is None:
        return None, None
    # only a bare file name: metadata must not point at other places on the PC
    if not (isinstance(name, str) and name.strip() == name and name
            and not set(name) & set('/\\:') and name not in (".", "..")):
        return "thumbnail must be a file name inside input/thumbnails", None
    path = paths.thumbnails / name
    mimetype = THUMBNAIL_TYPES.get(path.suffix.lower())
    if mimetype is None:
        return "thumbnail must be a .jpg, .jpeg or .png file", None
    try:
        size = path.stat().st_size
        with path.open("rb") as file:
            start = file.read(8)
    except FileNotFoundError:
        return None, f"thumbnail not found: input/thumbnails/{name}"
    except OSError as error:
        return f"cannot read thumbnail {name} ({type(error).__name__})", None
    if size > MAX_THUMBNAIL_BYTES:
        return (f"thumbnail {name} is larger than "
                f"{MAX_THUMBNAIL_BYTES // (1024 * 1024)} MB"), None
    if not start.startswith(_SIGNATURES[mimetype]):
        return f"thumbnail {name} is not a real {mimetype.split('/')[1].upper()} image", None
    return path, None
