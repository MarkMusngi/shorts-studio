"""Still frames for the Approve screen (needs ffmpeg; skipped without it)."""

import subprocess

import pytest

from src.studio import frames


@pytest.mark.skipif(frames.ffmpeg_tools() is None, reason="ffmpeg not installed")
def test_frames_are_made_once_and_reused(tmp_path):
    video = tmp_path / "clip.mp4"
    ffmpeg = frames.ffmpeg_tools()[0]
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=size=108x192:rate=10:duration=3", "-pix_fmt", "yuv420p",
                    str(video)], check=True, timeout=60)
    first = frames.extract(video, tmp_path / "cache", count=4, height=64)
    assert len(first) == 4 and all(path.stat().st_size > 0 for path in first)
    stamps = [path.stat().st_mtime_ns for path in first]
    again = frames.extract(video, tmp_path / "cache", count=4, height=64)
    assert again == first and [p.stat().st_mtime_ns for p in again] == stamps


def test_missing_video_gives_no_frames(tmp_path):
    assert frames.extract(tmp_path / "nope.mp4", tmp_path / "cache") == []
