"""A window that lists every Short, when it publishes and what needs attention.

It only looks: nothing here uploads, changes or deletes a video.
"""

from __future__ import annotations

import logging
import os
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from src import config, scheduler, service, uploader, worker
from src.config import Channel, ProjectPaths
from src.database import (THUMB_FAILED, THUMB_PENDING, THUMB_SET, Database, Status,
                          Video, from_text)
from src.logging_setup import redact

log = logging.getLogger(__name__)

US_ZONE = ZoneInfo("America/New_York")
REFRESH_SECONDS = 10
ALL_CHANNELS = "All channels"
# name of a filter -> the groups it shows
FILTERS = {
    "Everything": ("waiting", "scheduled", "public", "problem", "other"),
    "Not yet public": ("waiting", "scheduled", "problem"),
    "Public": ("public",),
    "Needs attention": ("problem",),
}


@dataclass(frozen=True)
class Row:
    key: int
    channel: str
    filename: str
    title: str
    state: str
    group: str  # waiting, scheduled, public, problem or other
    moment: datetime | None  # when it is or was published
    thumbnail: str
    link: str
    note: str

    @property
    def local_time(self) -> str:
        return _clock(self.moment, None)

    @property
    def us_time(self) -> str:
        return _clock(self.moment, US_ZONE)


@dataclass(frozen=True)
class Snapshot:
    worker: str
    running: bool
    notes: tuple[str, ...]  # one line per channel
    channels: tuple[str, ...]
    rows: tuple[Row, ...]


def _clock(moment: datetime | None, zone: ZoneInfo | None) -> str:
    if moment is None:
        return "-"
    # zone None means the time zone of this PC
    return f"{moment.astimezone(zone):%a %d %b, %I:%M %p}"


def describe(video: Video, now: datetime) -> Row:
    """Turn a database row into what a person wants to read."""
    publish = from_text(video.publish_at) if video.publish_at else None
    done = (from_text(video.upload_completed_at)
            if video.upload_completed_at else None)
    note = video.last_error or ""
    moment = publish

    match video.status:
        case Status.DETECTED:
            state, group = "Not ready", "problem"
        case Status.QUEUED:
            state, group = "Waiting to upload", "waiting"
            if video.next_attempt_at:
                state = "Will try again"
        case Status.UPLOADING:
            state, group = "Uploading", "waiting"
            if video.next_attempt_at:
                state = "Upload paused"
        case Status.SCHEDULED:
            state, group = "Scheduled", "scheduled"
        case Status.PUBLISHED:
            group, moment = "public", publish or done
            # the upload permission cannot ask YouTube, so a schedule is trusted
            state = "Published (expected)" if publish else "Public"
        case Status.UPLOADED if done is None:
            state, group = "Already on YouTube", "other"
        case Status.UPLOADED:
            state, group = "Uploaded, not scheduled", "other"
        case _:
            state, group = "Failed", "problem"
            if video.needs_check:
                state = "Check YouTube Studio"

    thumbnail = {THUMB_PENDING: "Waiting", THUMB_SET: "Set",
                 THUMB_FAILED: "Failed"}.get(video.thumbnail_status, "")
    if not thumbnail and video.thumbnail and group in ("waiting", "problem"):
        thumbnail = "Ready"
    if video.thumbnail_status == THUMB_FAILED:
        group = "problem"
    return Row(video.id, video.channel, video.filename,
               video.title or video.filename, state, group, moment, thumbnail,
               uploader.video_url(video.youtube_id) if video.youtube_id else "",
               redact(note))


def row_order(row: Row) -> tuple:
    far = datetime.max.replace(tzinfo=timezone.utc)
    return (row.moment or far, row.channel, row.key)


def take_snapshot(paths: ProjectPaths, now: datetime) -> Snapshot:
    settings = config.load_settings(paths.settings)
    running = service.is_running(paths)
    notes, rows = [], []
    with Database(paths.database) as database:
        if not running:
            state = "Uploader is NOT running. Nothing new will upload."
        else:
            age = service.heartbeat_age_seconds(database)
            state = "Uploader is running."
            if age is not None and age > 300:
                state = "Uploader may be stuck: no activity for several minutes."
        names = config.channel_names(paths)
        for name in names:
            try:
                channel = config.load_channel(paths, name, settings)
            except config.ConfigError as error:
                notes.append(str(error))
                continue
            notes.append(_channel_note(database, channel, now))
        rows = [describe(video, now) for video in database.videos()]
    return Snapshot(state, running, tuple(notes), tuple(names),
                    tuple(sorted(rows, key=row_order)))


def _channel_note(database: Database, channel: Channel, now: datetime) -> str:
    own = channel.settings
    start, end = scheduler.day_bounds(own, now)
    done = database.completed_between(channel.name, start, end)
    if not channel.enabled:
        return f"{channel.name}: disabled"
    scopes = [worker.channel_scope(channel)]
    try:
        scopes.append(worker.project_of(channel))
    except Exception:
        return f"{channel.name}: the OAuth client file is missing or unusable"
    for scope in scopes:
        hold = database.hold(scope, now)
        if hold:
            until = (f"until {_clock(from_text(hold.until), None)}" if hold.until
                     else "until you sign in again")
            return f"{channel.name}: PAUSED ({hold.kind}) {until}"
    if not own.auto_upload:
        return f"{channel.name}: automatic upload is off"
    text = f"{channel.name}: {done} of {own.max_uploads_per_day} uploads today"
    if done < own.max_uploads_per_day and (own.upload_at_once or own.require_approval):
        text += ", uploads at once"
    elif done < own.max_uploads_per_day:
        upcoming = scheduler.next_slot(own, now)
        text += f", next upload time {_clock(upcoming, None)}"
    return text


def visible(rows: tuple[Row, ...], channel: str, chosen: str) -> list[Row]:
    groups = FILTERS[chosen]
    return [row for row in rows
            if row.group in groups and channel in (ALL_CHANNELS, row.channel)]


class Window:
    COLUMNS = (("local", "Publishes (your time)", 175), ("us", "US Eastern", 175),
               ("state", "Status", 160), ("title", "Title", 300),
               ("channel", "Channel", 130), ("thumbnail", "Thumbnail", 85))

    def __init__(self, root, paths: ProjectPaths,
                 clock=lambda: datetime.now(timezone.utc)):
        import tkinter as tk
        from tkinter import ttk

        self.root, self.paths, self._clock = root, paths, clock
        self.snapshot: Snapshot | None = None
        self._shown: dict[str, Row] = {}
        scale = root.winfo_fpixels("1i") / 96  # follow the display scaling
        root.title("YouTube Shorts Uploader")
        root.geometry(f"{int(1100 * scale)}x{int(620 * scale)}")
        ttk.Style(root).configure("Treeview", rowheight=int(24 * scale))

        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")
        self.worker_label = ttk.Label(top, font=("Segoe UI", 11, "bold"))
        self.worker_label.pack(anchor="w")
        self.notes_label = ttk.Label(top, justify="left")
        self.notes_label.pack(anchor="w", pady=(2, 8))
        bar = ttk.Frame(top)
        bar.pack(fill="x")
        self.channel = tk.StringVar(value=ALL_CHANNELS)
        self.chosen = tk.StringVar(value="Everything")
        self.channel_box = ttk.Combobox(bar, textvariable=self.channel, width=24,
                                        state="readonly")
        filter_box = ttk.Combobox(bar, textvariable=self.chosen, width=18,
                                  state="readonly", values=list(FILTERS))
        for box in (self.channel_box, filter_box):
            box.pack(side="left", padx=(0, 8))
            box.bind("<<ComboboxSelected>>", lambda _: self.fill())
        ttk.Button(bar, text="Refresh", command=self.refresh).pack(side="left")
        self.count_label = ttk.Label(bar)
        self.count_label.pack(side="right")

        bottom = ttk.Frame(root, padding=10)
        bottom.pack(side="bottom", fill="x")
        self.detail = ttk.Label(bottom, justify="left", wraplength=int(780 * scale))
        self.detail.pack(side="left", anchor="w")
        self.folder_button = ttk.Button(bottom, text="Open channel folder",
                                        command=self.open_folder, state="disabled")
        self.folder_button.pack(side="right")
        self.link_button = ttk.Button(bottom, text="Open Short",
                                      command=self.open_link, state="disabled")
        self.link_button.pack(side="right", padx=8)

        middle = ttk.Frame(root, padding=(10, 0))
        middle.pack(fill="both", expand=True)
        self.table = ttk.Treeview(middle, show="headings", selectmode="browse",
                                  columns=[name for name, *_ in self.COLUMNS])
        for name, heading, width in self.COLUMNS:
            self.table.heading(name, text=heading, anchor="w")
            self.table.column(name, width=int(width * scale), anchor="w",
                              stretch=name == "title")
        self.table.tag_configure("problem", foreground="#b00020")
        self.table.tag_configure("public", foreground="#1b6e1b")
        self.table.tag_configure("other", foreground="#666666")
        scroll = ttk.Scrollbar(middle, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", lambda _: self.show_detail())
        self.table.bind("<Double-1>", lambda _: self.open_link())
        root.bind("<F5>", lambda _: self.refresh())

    def refresh(self) -> None:
        try:
            self.snapshot = take_snapshot(self.paths, self._clock())
        except Exception as error:  # keep the window open and say what is wrong
            log.exception("Could not read the uploader's state")
            self.worker_label.configure(text=f"Cannot read the uploader: {redact(str(error))}",
                                        foreground="#b00020")
            return
        self.worker_label.configure(
            text=self.snapshot.worker,
            foreground="#1b6e1b" if self.snapshot.running else "#b00020")
        self.notes_label.configure(
            text="\n".join(self.snapshot.notes) or "No channels yet.")
        self.channel_box.configure(values=[ALL_CHANNELS, *self.snapshot.channels])
        self.fill()

    def fill(self) -> None:
        """Update the table in place, keeping the selection and scroll position."""
        if self.snapshot is None:
            return
        rows = visible(self.snapshot.rows, self.channel.get(), self.chosen.get())
        self._shown = {str(row.key): row for row in rows}
        for item in self.table.get_children():
            if item not in self._shown:
                self.table.delete(item)
        for position, (item, row) in enumerate(self._shown.items()):
            values = (row.local_time, row.us_time, row.state, row.title, row.channel,
                      row.thumbnail)
            if self.table.exists(item):
                self.table.item(item, values=values, tags=(row.group,))
                self.table.move(item, "", position)
            else:
                self.table.insert("", position, iid=item, values=values,
                                  tags=(row.group,))
        self.count_label.configure(text=f"{len(rows)} Shorts")
        self.show_detail()

    def selected(self) -> Row | None:
        chosen = self.table.selection()
        return self._shown.get(chosen[0]) if chosen else None

    def show_detail(self) -> None:
        row = self.selected()
        if row is None:
            self.detail.configure(text="Select a Short to see its details.")
        else:
            lines = [f"#{row.key}  {row.filename}", row.link, row.note]
            self.detail.configure(text="\n".join(line for line in lines if line))
        self.link_button.configure(state="normal" if row and row.link else "disabled")
        self.folder_button.configure(state="normal" if row else "disabled")

    def open_link(self) -> None:
        row = self.selected()
        if row and row.link.startswith("https://youtube.com/shorts/"):
            webbrowser.open(row.link)

    def open_folder(self) -> None:
        row = self.selected()
        if row:
            os.startfile(self.paths.channel(row.channel).root)

    def keep_refreshing(self) -> None:
        self.refresh()
        self.root.after(REFRESH_SECONDS * 1000, self.keep_refreshing)


def run(paths: ProjectPaths) -> int:
    import ctypes
    import tkinter as tk

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on scaled screens
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    Window(root, paths).keep_refreshing()
    root.mainloop()
    return 0
