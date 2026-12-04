"""Command line entry point: python -m src.main <command>"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src import commands
from src.config import ConfigError, project_paths


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.main",
        description="Local YouTube upload manager for one or more channels")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str, channel: bool = True) -> argparse.ArgumentParser:
        sub = subparsers.add_parser(name, help=text, description=text)
        if channel:
            sub.add_argument("--channel", help="channel name")
        return sub

    command("check", "create folders and verify the installation", channel=False)

    channel = command("channel", "add or list channels", channel=False)
    actions = channel.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="create a channel's folders")
    add.add_argument("name", help="short lower-case name, such as chess-stories")
    add.add_argument("--channel-id", default="",
                     help="YouTube channel ID (UC...), to catch a wrong sign-in")
    actions.add_parser("list", help="show every channel")

    sign_in = command("auth", "sign in to Google, or sign in again")
    sign_in.add_argument("--check", action="store_true",
                         help="test the saved sign-in without opening a browser")

    checker = command("validate", "check videos, metadata and thumbnails")
    checker.add_argument("videos", type=Path, nargs="*",
                         help="default: every MP4 in the input folders")

    test = command("test-upload", "upload one MP4 as private, to try the connection")
    test.add_argument("video", type=Path)
    test.add_argument("--title", help="default: the file name")
    test.add_argument("--thumbnail", type=Path, help="JPG or PNG")

    command("start", "run the background worker", channel=False)
    command("stop", "ask the background worker to stop", channel=False)
    command("status", "show the worker and every channel")
    command("queue", "show videos waiting to upload")
    command("dashboard", "open a window that lists every video", channel=False)
    command("studio", "open Shorts Studio (track, generate, approve, insights, notes)",
            channel=False)

    again = command("retry", "retry failed videos and thumbnails")
    again.add_argument("ids", type=int, nargs="*", help="default: everything failed")
    again.add_argument("--checked", action="store_true",
                       help="you looked in YouTube Studio and no copy is there")

    mark = command("mark-uploaded",
                   "record files that are already on YouTube, to prevent duplicates")
    mark.add_argument("videos", type=Path, nargs="+")
    mark.add_argument("--video-id", help="YouTube ID, when marking one file")
    return parser


def _dispatch(arguments: argparse.Namespace) -> int:
    paths = project_paths()
    match arguments.command:
        case "check":
            return commands.check(paths)
        case "channel" if arguments.action == "add":
            return commands.channel_add(paths, arguments.name, arguments.channel_id)
        case "channel":
            return commands.channel_list(paths)
        case "auth":
            return commands.authorize(paths, arguments.channel, arguments.check)
        case "validate":
            return commands.validate(paths, arguments.channel, arguments.videos)
        case "test-upload":
            return commands.test_upload(paths, arguments.channel, arguments.video,
                                        arguments.title, arguments.thumbnail)
        case "start":
            return commands.start(paths)
        case "stop":
            return commands.stop(paths)
        case "status":
            return commands.status(paths, arguments.channel)
        case "dashboard":
            return commands.show_dashboard(paths)
        case "studio":
            return commands.show_studio(paths)
        case "queue":
            return commands.queue(paths, arguments.channel)
        case "retry":
            return commands.retry(paths, arguments.channel, arguments.ids,
                                  arguments.checked)
        case "mark-uploaded":
            return commands.mark_uploaded(paths, arguments.channel, arguments.videos,
                                          arguments.video_id)
    raise AssertionError(f"unhandled command {arguments.command}")


def main(argv: list[str] | None = None) -> int:
    # a title with unusual characters must not crash redirected output
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    arguments = build_parser().parse_args(argv)
    try:
        return _dispatch(arguments)
    except (ConfigError, commands.CommandError) as error:
        print(f"PROBLEM: {error}", file=sys.stderr)
        return commands.EXIT_PROBLEM
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return commands.EXIT_PROBLEM


if __name__ == "__main__":
    sys.exit(main())
