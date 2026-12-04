"""Safe handling of the video files: completeness, hashing, moving and locking."""

from __future__ import annotations

import ctypes
import hashlib
import msvcrt
import os
import struct
from ctypes import wintypes
from pathlib import Path

_MAX_BOXES = 100_000
_MAX_INDEX_BYTES = 64 * 1024 * 1024
# YouTube treats square or vertical videos up to this long as Shorts
SHORT_MAX_SECONDS = 180


def signature(path: Path) -> tuple[int, int]:
    """Size and modification time: cheap to read, changes when the file does."""
    info = path.stat()
    return info.st_size, info.st_mtime_ns


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def is_in_use(path: Path) -> bool:
    """True while another program has the file open for writing."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    generic_read, share_read_only, open_existing = 0x80000000, 0x1, 3
    # Windows refuses this while a writer holds the file
    handle = create(str(path), generic_read, share_read_only, None, open_existing, 0x80,
                    None)
    if handle == wintypes.HANDLE(-1).value:
        return True
    close(handle)
    return False


def mp4_problem(path: Path) -> str | None:
    """Why the file is not a whole MP4, or None.

    An MP4 is a chain of boxes that state their own length. A file that is still
    being written, or was cut off, ends inside a box or has no index (moov).
    """
    try:
        size = path.stat().st_size
        found: set[bytes] = set()
        offset = 0
        with path.open("rb") as file:
            for number in range(_MAX_BOXES):
                if offset >= size:
                    break
                file.seek(offset)
                header = file.read(16)
                if len(header) < 8:
                    return "the MP4 is incomplete"
                length, kind = struct.unpack(">I4s", header[:8])
                header_length = 8
                if length == 1:  # the real length follows as 64 bits
                    if len(header) < 16:
                        return "the MP4 is incomplete"
                    length = struct.unpack(">Q", header[8:16])[0]
                    header_length = 16
                elif length == 0:  # runs to the end of the file
                    length = size - offset
                if number == 0 and kind != b"ftyp":
                    return "the file does not look like an MP4"
                if length < header_length:
                    return "the MP4 is damaged"
                if offset + length > size:
                    return "the MP4 is incomplete"
                found.add(kind)
                offset += length
            else:
                return "the MP4 is damaged"
    except OSError as error:
        return f"the file cannot be read ({type(error).__name__})"
    if b"moov" not in found:
        return "the MP4 has no index (moov): unfinished or damaged"
    return None


def _children(data: bytes):
    offset = 0
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if length == 1:
            length, header = struct.unpack_from(">Q", data, offset + 8)[0], 16
        elif length == 0:
            length = len(data) - offset
        if length < header or offset + length > len(data):
            raise ValueError("damaged box")
        yield kind, data[offset + header:offset + length]
        offset += length


def _child(data: bytes, kind: bytes) -> bytes | None:
    return next((body for found, body in _children(data) if found == kind), None)


def _index(path: Path) -> bytes:
    """The contents of the moov box, wherever it is in the file."""
    size = path.stat().st_size
    offset = 0
    with path.open("rb") as file:
        for _ in range(_MAX_BOXES):
            file.seek(offset)
            header = file.read(16)
            if len(header) < 8:
                break
            length, kind = struct.unpack(">I4s", header[:8])
            header_length = 8
            if length == 1:
                length, header_length = struct.unpack(">Q", header[8:16])[0], 16
            elif length == 0:
                length = size - offset
            if length < header_length:
                break
            if kind == b"moov":
                if length > _MAX_INDEX_BYTES:
                    break
                file.seek(offset + header_length)
                return file.read(length - header_length)
            offset += length
    raise ValueError("no index")


def video_shape(path: Path) -> tuple[int, int, float]:
    """Width and height as shown (rotation applied) and the length in seconds."""
    moov = _index(path)
    header = _child(moov, b"mvhd")
    if header[0] == 1:
        scale, duration = struct.unpack_from(">IQ", header, 20)
    else:
        scale, duration = struct.unpack_from(">II", header, 12)
    seconds = duration / scale
    for kind, track in _children(moov):
        if kind != b"trak":
            continue
        handler = _child(_child(track, b"mdia"), b"hdlr")
        if handler[8:12] != b"vide":
            continue
        track_header = _child(track, b"tkhd")
        # the last 44 bytes: a 3x3 matrix, then width and height as 16.16 numbers
        a, b = struct.unpack_from(">ii", track_header, len(track_header) - 44)
        width, height = struct.unpack_from(">II", track_header, len(track_header) - 8)
        width, height = width >> 16, height >> 16
        if a == 0 and b != 0:  # turned a quarter
            width, height = height, width
        if width and height:
            return width, height, seconds
    raise ValueError("no picture")


def shorts_problem(path: Path) -> str | None:
    """Why YouTube would not treat this file as a Short, or None."""
    try:
        width, height, seconds = video_shape(path)
    except (OSError, ValueError, TypeError, IndexError, struct.error,
            ZeroDivisionError):
        return "cannot read the picture size and length, so it may not be a Short"
    if width > height:
        return (f"not a Short: the picture is {width}x{height} (wider than tall). "
                "A Short is vertical or square")
    if seconds > SHORT_MAX_SECONDS:
        return (f"not a Short: it is {seconds:.0f} seconds long and the limit is "
                f"{SHORT_MAX_SECONDS}")
    return None


def video_problem(path: Path, shorts_only: bool) -> str | None:
    """Everything about the file itself that stops it from being uploaded."""
    return mp4_problem(path) or (shorts_problem(path) if shorts_only else None)


def unused_folder(parent: Path, name: str) -> Path:
    folder, number = parent / name, 2
    while folder.exists():
        folder, number = parent / f"{name}-{number}", number + 1
    return folder


def move(source: Path, destination: Path) -> None:
    """Rename within the same drive. Never overwrites and never half-copies."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, destination)


class SingleInstance:
    """A lock only one process can hold. Windows frees it if the process dies."""

    def __init__(self, path: Path):
        self.path = path
        self._file = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = self.path.open("a+b")
        try:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            file.close()
            return False
        self._file = file
        return True

    def release(self) -> None:
        if self._file is None:
            return
        self._file.seek(0)
        msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        self._file.close()
        self._file = None

    def held_elsewhere(self) -> bool:
        if self.acquire():
            self.release()
            return False
        return True
