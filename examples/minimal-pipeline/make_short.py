"""A tiny video pipeline for trying Shorts Studio: text cards + a tone, rendered by ffmpeg.

An agent reads README.md here, writes cards.json in the project folder, then runs:

    python make_short.py scripts/01_rain v1

which renders scripts/01_rain/out/01_rain_v1.mp4 (1080x1920) and a thumbnail
scripts/01_rain/out/thumb.jpg. Only Python and ffmpeg are needed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

WIDTH, HEIGHT = 1080, 1920
DEFAULT_COLOURS = ("#1f3a93", "#c0392b", "#16a085", "#8e44ad", "#d35400", "#2c3e50")


def _escape(text: str) -> str:
    """Text for ffmpeg's drawtext filter."""
    return (text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\u2019")
            .replace("%", "\\%").replace(",", "\\,"))


def _font() -> str:
    for candidate in (Path("C:/Windows/Fonts/arialbd.ttf"), Path("C:/Windows/Fonts/segoeuib.ttf"),
                      Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                      Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf")):
        if candidate.is_file():
            return candidate.as_posix().replace(":", "\\:")
    return ""


def _wrap(text: str, width: int = 18) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    return lines + ([line] if line else [])


def _card_filter(card: dict, font: str) -> str:
    size = int(card.get("size", 96))
    lines = _wrap(card["text"], int(card.get("wrap", 18)))
    top = (HEIGHT - len(lines) * size * 1.25) / 2
    font_part = f"fontfile='{font}':" if font else ""
    parts = []
    for index, line in enumerate(lines):
        parts.append(f"drawtext={font_part}text='{_escape(line)}':fontcolor=white:"
                     f"fontsize={size}:borderw=6:bordercolor=black@0.6:"
                     f"x=(w-text_w)/2:y={top + index * size * 1.25:.0f}")
    return ",".join(parts) or "null"


def render(project: Path, version: str) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        sys.exit("ffmpeg was not found on PATH.")
    cards = json.loads((project / "cards.json").read_text(encoding="utf-8"))["cards"]
    if not cards:
        sys.exit("cards.json has no cards.")
    out = project / "out"
    out.mkdir(parents=True, exist_ok=True)
    font = _font()
    inputs, chains, labels = [], [], []
    for index, card in enumerate(cards):
        colour = card.get("colour", DEFAULT_COLOURS[index % len(DEFAULT_COLOURS)])
        seconds = float(card.get("seconds", 3))
        inputs += ["-f", "lavfi", "-i", f"color=c={colour}:s={WIDTH}x{HEIGHT}:d={seconds}:r=30"]
        chains.append(f"[{index}:v]{_card_filter(card, font)},format=yuv420p[v{index}]")
        labels.append(f"[v{index}]")
    total = sum(float(card.get("seconds", 3)) for card in cards)
    inputs += ["-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=48000:duration={total}"]
    graph = ";".join(chains) + f";{''.join(labels)}concat=n={len(cards)}:v=1:a=0[v];" \
        f"[{len(cards)}:a]volume=0.08,afade=t=out:st={max(total - 1, 0)}:d=1[a]"
    video = out / f"{project.name}_{version}.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-y", *inputs, "-filter_complex", graph,
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
                    "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(video)],
                   check=True)
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(video), "-frames:v", "1",
                    "-q:v", "3", str(out / "thumb.jpg")], check=True)
    return video


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python make_short.py <project folder> <version, e.g. v1>")
    print(render(Path(sys.argv[1]), sys.argv[2]))
