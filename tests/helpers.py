"""Builds throwaway project folders, channels and videos for the tests."""

import json
import struct
from datetime import datetime, timedelta, timezone

from googleapiclient.discovery import build

from src import config, uploader
from src.config import ProjectPaths

MANILA = timezone(timedelta(hours=8))
CHANNEL_A = "UCaaaaaaaaaaaaaaaaaaaaaa"
CHANNEL_B = "UCbbbbbbbbbbbbbbbbbbbbbb"
JPEG = b"\xff\xd8\xff\xe0 made-up image"
CHUNK = 256 * 1024


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def index(width=1080, height=1920, seconds=30.0, turned=False) -> bytes:
    """A moov box describing one picture track."""
    header = bytes(12) + struct.pack(">II", 1000, int(seconds * 1000)) + bytes(80)
    one, matrix_a, matrix_b = 0x10000, 0x10000, 0
    if turned:
        matrix_a, matrix_b = 0, one
    track_header = (bytes(40) + struct.pack(">ii", matrix_a, matrix_b) + bytes(28)
                    + struct.pack(">II", width << 16, height << 16))
    handler = box(b"hdlr", bytes(8) + b"vide" + bytes(13))
    track = box(b"tkhd", track_header) + box(b"mdia", handler)
    return box(b"moov", box(b"mvhd", header) + box(b"trak", track))


def mp4(content: str = "video", size: int = 1000, **shape) -> bytes:
    """A tiny well-formed vertical MP4; different content gives a different file."""
    payload = (content.encode() * size)[:size]
    return (box(b"ftyp", b"isom\0\0\0\0isom") + box(b"mdat", payload)
            + index(**shape))


def make_home(folder, **settings) -> ProjectPaths:
    paths = ProjectPaths(folder)
    paths.create_directories()
    data = json.loads(
        (config.CODE_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
    data.update(settings)
    paths.settings.parent.mkdir(exist_ok=True)
    paths.settings.write_text(json.dumps(data), encoding="utf-8")
    return paths


def load(paths, name="stories"):
    return config.load_channel(paths, name, config.load_settings(paths.settings))


def make_channel(paths, name="stories", channel_id=CHANNEL_A, **overrides):
    added = config.add_channel(paths, name, channel_id)
    if overrides:
        data = json.loads(added.config.read_text(encoding="utf-8"))
        data.update(overrides)
        added.config.write_text(json.dumps(data), encoding="utf-8")
    return load(paths, name)


def drop(channel, name="story", content=None, thumbnail=True, publish=None, **metadata):
    """Put a video, its metadata and thumbnail into a channel's input folders."""
    data = {"title": name, "privacy_status": "private", "made_for_kids": False,
            "contains_synthetic_media": True}
    if publish is not None:
        data["scheduled_publish_time"] = publish.isoformat()
    if thumbnail:
        data["thumbnail"] = thumbnail if isinstance(thumbnail, str) else f"{name}.jpg"
        (channel.paths.thumbnails / data["thumbnail"]).write_bytes(JPEG)
    data.update(metadata)
    (channel.paths.metadata / f"{name}.json").write_text(json.dumps(data),
                                                         encoding="utf-8")
    video = channel.paths.videos / f"{name}.mp4"
    video.write_bytes(content if isinstance(content, bytes) else mp4(content or name))
    return video


class Clock:
    def __init__(self, hour=9, minute=0, day=1):
        self.set(hour, minute, day)

    def __call__(self):
        return self.now

    def advance(self, **amount):
        self.now += timedelta(**amount)

    def set(self, hour, minute=0, day=1):
        self.now = datetime(2026, 12, day, hour, minute, tzinfo=MANILA)


def pretend_uploader(fake, channel_id: str, clock=None):
    youtube = build("youtube", "v3", http=fake, cache_discovery=False,
                    static_discovery=True)
    options = {} if clock is None else {"clock": clock}
    return uploader.Uploader(youtube, fake, CHUNK, timedelta(minutes=60), channel_id,
                             **options)
