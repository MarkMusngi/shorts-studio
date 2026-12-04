"""Still frames from a video for the Approve screen, made with ffmpeg and cached."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg_tools() -> tuple[str, str] | None:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    return (ffmpeg, ffprobe) if ffmpeg and ffprobe else None


def duration(video: Path, ffprobe: str) -> float:
    answer = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
         "default=noprint_wrappers=1:nokey=1", str(video)],
        capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
    return float(answer.stdout.strip() or 0)


def extract(video: Path, cache: Path, count: int = 6, height: int = 220) -> list[Path]:
    """`count` evenly spaced frames (JPG); reuses earlier ones while the video is unchanged."""
    tools = ffmpeg_tools()
    if not tools or not video.is_file():
        return []
    stat = video.stat()
    key = hashlib.sha1(f"{video.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:16]
    folder = cache / key
    done = sorted(folder.glob("frame_*.jpg")) if folder.is_dir() else []
    if len(done) == count:
        return done
    folder.mkdir(parents=True, exist_ok=True)
    ffmpeg, ffprobe = tools
    seconds = duration(video, ffprobe)
    if seconds <= 0:
        return []
    frames = []
    for index in range(count):
        moment = seconds * (index + 0.5) / count
        target = folder / f"frame_{index}.jpg"
        subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{moment:.2f}", "-i", str(video),
                        "-frames:v", "1", "-vf", f"scale=-2:{height}", "-q:v", "4", str(target)],
                       capture_output=True, timeout=60, creationflags=_NO_WINDOW)
        if target.is_file():
            frames.append(target)
    return frames
