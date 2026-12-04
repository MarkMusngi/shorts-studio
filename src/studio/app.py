"""Shorts Studio: one window to track, generate, approve and measure Shorts.

Tabs: Videos, Generate, Approve, Insights, Notes, Settings.
Long work (agent runs, Google requests) happens on other threads; they only put
results on queues, and the Tk thread picks them up every half second.
"""

from __future__ import annotations

import logging
import os
import queue
import statistics
import subprocess
import threading
import time
import tkinter as tk
import uuid
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk

from src import config, service
from src.config import Channel, ProjectPaths
from src.database import Database
from src.studio import agents, frames, pipeline, runner, stats, theme, views
from src.studio.agents import RunRequest
from src.studio.widgets import ScrolledText, Sidebar, Stepper, header as _header, step_of, table as _table
from src.studio import settings as studio_settings
from src.studio.store import (APPROVED, BUILDING, CHANGING, GENERAL_NOTE, NEW, REJECTED,
                              REVIEW, RUNNING_STAGES, SCRIPT_READY, STOPPED, WRITING,
                              Project, StudioStore)

log = logging.getLogger(__name__)

POLL_MS = 500
META = "__"  # note keys starting with this are app bookkeeping, not shown


def _local(text: str) -> str:
    if not text:
        return "–"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return f"{moment.astimezone():%a %d %b, %I:%M %p}".replace(" 0", " ")


def _fmt(value, kind: str = "int", blank: bool = False) -> str:
    if value is None:
        return "" if blank else "–"
    if kind == "pct":
        return f"{value:.0f}%"
    if kind == "sec":
        return f"{value:.0f}s"
    return f"{value:,}"


def _open(target) -> None:
    try:
        os.startfile(str(target))  # noqa: S606 - opening the user's own files/links
    except OSError as error:
        messagebox.showerror("Could not open", str(error))


class StudioApp:
    def __init__(self, root: tk.Tk, paths: ProjectPaths):
        self.root = root
        self.paths = paths
        self.store = StudioStore(paths.home / "database" / "studio.db")
        self.store.recover_interrupted()
        self.settings = studio_settings.load(paths)
        self.channels = self._load_channels()
        self.run: runner.AgentRun | None = None
        self.run_agent = ""
        self.test_run: runner.AgentRun | None = None
        self.run_project: int | None = None
        self.run_started = 0.0
        self.background: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self.stats_busy = False
        self.note_key = GENERAL_NOTE
        self.note_dirty = False
        self.thumb_image = None

        root.title("Shorts Studio")
        root.geometry("1280x820")
        root.minsize(1000, 640)
        self.palette = theme.apply(root, self.settings.theme)

        content = ttk.Frame(root)
        self.tabs = ttk.Notebook(content, style="Hidden.TNotebook")
        self.status = ttk.Label(content, padding=(16, 6), anchor="w", style="Muted.TLabel")
        self.status.pack(side="bottom", fill="x")
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self._build_videos()
        self._build_generate()
        self._build_approve()
        self._build_insights()
        self._build_notes()
        self._build_settings()
        self.sidebar = Sidebar(root, self.tabs, ["Videos", "Generate", "Approve", "Insights",
                                                 "Notes", "Settings"], self.palette,
                               subtitle=" · ".join(sorted(self.channels)) or "No channels yet")
        self.sidebar.pack(side="left", fill="y")
        content.pack(side="left", fill="both", expand=True)
        self.tabs.bind("<<NotebookTabChanged>>", lambda _e: self._tab_changed(), add="+")
        root.protocol("WM_DELETE_WINDOW", self._close)
        for number in range(1, 7):
            root.bind_all(f"<Control-Key-{number}>",
                          lambda _e, n=number - 1: self.tabs.select(n))
        root.bind_all("<F5>", lambda _e: self.refresh_all())
        root.bind_all("<Control-f>", lambda _e: (self.show_tab("Videos"),
                                                 self.video_search_box.focus_set()))
        self.gen_idea.text.bind("<Control-Return>", lambda _e: (self.generate(), "break")[1])

        self.refresh_all()
        self.refresh_approve_list()
        root.after(POLL_MS, self._poll)
        root.after(3000, self._auto_stats)

    # ---------------------------------------------------------------- helpers
    def _load_channels(self) -> dict[str, Channel]:
        defaults = config.load_settings(self.paths.settings)
        found = {}
        for name in config.channel_names(self.paths):
            try:
                found[name] = config.load_channel(self.paths, name, defaults)
            except config.ConfigError as error:
                log.warning("%s", error)
        return found

    def say(self, text: str) -> None:
        self.status.configure(text=text)

    def pipeline_for(self, channel: str) -> Path:
        return studio_settings.pipeline_dir(self.paths, self.settings, channel)

    def refresh_all(self) -> None:
        self.refresh_videos()
        self.refresh_projects()
        self.refresh_approve_list()
        self.refresh_insights()
        self.refresh_note_list()

    def show_tab(self, name: str) -> None:
        for index in range(self.tabs.index("end")):
            if self.tabs.tab(index, "text").split(" (")[0] == name:
                self.tabs.select(index)
                return

    def select_first_insight(self) -> None:
        items = self.insights.get_children()
        if items:
            self.insights.selection_set(items[0])
            self.draw_chart()

    def _tab_changed(self) -> None:
        self._save_note()
        name = self.tabs.tab(self.tabs.select(), "text")
        if name == "Videos":
            self.refresh_videos()
        elif name == "Approve":
            self.refresh_approve_list()
        elif name == "Insights":
            self.refresh_insights()
        elif name == "Notes":
            self.refresh_note_list()

    # ------------------------------------------------------------------ Videos
    def _build_videos(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Videos")
        top = _header(tab, "Videos", "Everything you are making, waiting to upload or already on YouTube")
        ttk.Button(top, text="Refresh", command=self.refresh_videos).pack(side="right")
        ttk.Button(top, text="Start uploader", command=self.start_uploader).pack(
            side="right", padx=6)

        cards = ttk.Frame(tab)
        cards.pack(fill="x", pady=(0, 12))
        self.cards = {}
        for key, label in (("needs", "Need you"), ("progress", "In progress"),
                           ("scheduled", "Scheduled"), ("public", "Public"),
                           ("views", "Public views")):
            card = ttk.Frame(cards, style="Card.TFrame", padding=(16, 10))
            card.pack(side="left", fill="x", expand=True, padx=(0, 10))
            value = ttk.Label(card, text="0", style="CardValue.TLabel")
            value.pack(anchor="w")
            ttk.Label(card, text=label, style="CardLabel.TLabel").pack(anchor="w")
            if key in views.GROUP_LABELS.values():
                for widget in (card, value):
                    widget.bind("<Button-1>", lambda _e, k=key: self._filter_group(k))
            self.cards[key] = value

        bar = ttk.Frame(tab)
        bar.pack(fill="x", pady=(0, 8))
        self.video_search = tk.StringVar()
        ttk.Label(bar, text="Search").pack(side="left", padx=(0, 6))
        search = ttk.Entry(bar, textvariable=self.video_search, width=32)
        self.video_search_box = search
        search.pack(side="left")
        search.insert(0, "")
        self.video_search.trace_add("write", lambda *_: self._render_videos())
        ttk.Label(bar, text="  Channel").pack(side="left")
        self.video_channel = tk.StringVar(value="All channels")
        ttk.Combobox(bar, textvariable=self.video_channel, state="readonly", width=18,
                     values=["All channels", *sorted(self.channels)]).pack(side="left", padx=6)
        self.video_channel.trace_add("write", lambda *_: self._render_videos())
        ttk.Label(bar, text="Show").pack(side="left", padx=(6, 0))
        self.video_group = tk.StringVar(value="All")
        ttk.Combobox(bar, textvariable=self.video_group, state="readonly", width=14,
                     values=list(views.GROUP_LABELS)).pack(side="left", padx=6)
        self.video_group.trace_add("write", lambda *_: self._render_videos())
        self.worker_label = ttk.Label(bar, style="Muted.TLabel")

        self.videos = _table(tab, {"Title": 300, "Channel": 115, "Status": 190,
                                   "Publishes": 160, "Views": 70, "Likes": 55,
                                   "YouTube": 115})
        self.videos.bind("<Double-1>", lambda _e: self._open_video_row())
        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", pady=(8, 0))
        ttk.Button(bottom, text="Open on YouTube", command=self.open_selected_video).pack(
            side="left")
        ttk.Button(bottom, text="Open project folder",
                   command=self.open_selected_folder).pack(side="left", padx=6)
        ttk.Button(bottom, text="Notes for this video",
                   command=self.notes_for_selected).pack(side="left")
        ttk.Label(bottom, text="Double-click a row: review it (Studio) or open it on YouTube",
                  style="Muted.TLabel").pack(side="right")
        self.video_keys: dict[str, tuple[str, str]] = {}  # row -> (note key, youtube id)
        self.video_rows: list[views.VideoRow] = []
        self.video_projects: dict[str, int | None] = {}

    def _filter_group(self, group: str) -> None:
        label = next((name for name, value in views.GROUP_LABELS.items() if value == group), "All")
        self.video_group.set("All" if self.video_group.get() == label else label)

    def refresh_videos(self) -> None:
        running = service.is_running(self.paths)
        if hasattr(self, "sidebar"):
            self.sidebar.status(("● Uploader running" if running else "○ Uploader stopped")
                                + "\nCtrl+1–6 switch pages · F5 refresh")
        self.worker_label.configure(
            text="● Uploader running" if running else
            "○ Uploader stopped: approved videos wait until you start it")
        latest = self.store.latest_stats()
        uploads = []
        try:
            with Database(self.paths.database) as database:
                uploads = database.videos()
        except Exception as error:  # the uploader database is optional here
            log.warning("uploader database: %s", error)
        projects = self.store.projects()
        self.video_rows = views.build_rows(self.store.youtube_videos(), uploads, projects,
                                           latest)
        known = {project.id: project for project in projects}
        for row in self.video_rows:  # remember the YouTube ID once a Studio video is up
            project = known.get(row.project_id) if row.project_id else None
            if project and row.youtube_id and not project.youtube_id:
                self.store.update_project(project.id, youtube_id=row.youtube_id)
        counts = views.summary(self.video_rows)
        for key, label in self.cards.items():
            label.configure(text=f"{counts[key]:,}")
        self.cards["needs"].configure(style="CardWarn.TLabel" if counts["needs"] else
                                      "CardValue.TLabel")
        self._render_videos()
        taken = max((value[3] for value in latest.values()), default="")
        self.say(f"{len(self.video_rows)} videos · views updated {_local(taken)}")

    def _render_videos(self) -> None:
        if not hasattr(self, "videos"):
            return
        self.videos.delete(*self.videos.get_children())
        self.video_keys.clear()
        self.video_projects.clear()
        group = views.GROUP_LABELS.get(self.video_group.get())
        for row in self.video_rows:
            if not views.matches(row, self.video_search.get(), self.video_channel.get(), group):
                continue
            tags = ("bad",) if row.stage in ("Stopped", "Upload failed") else \
                ("needs",) if row.group == views.NEEDS else \
                ("muted",) if row.group == views.OTHER else ()
            item = self.videos.insert("", "end", tags=tags, values=(
                row.title, row.channel, row.label, _local(row.when) if row.when else "",
                _fmt(row.views, blank=True), _fmt(row.likes, blank=True), row.youtube_id))
            self.video_keys[item] = (row.note_key, row.youtube_id)
            self.video_projects[item] = row.project_id

    def _open_video_row(self) -> None:
        chosen = self.videos.selection()
        if not chosen:
            return
        project_id = self.video_projects.get(chosen[0])
        if project_id and project_id in self.approve_ids:
            self.show_tab("Approve")
            self.pick_approval(self.approve_ids.index(project_id))
        else:
            self.open_selected_video()

    def _selected_video(self) -> tuple[str, str] | None:
        chosen = self.videos.selection()
        return self.video_keys.get(chosen[0]) if chosen else None

    def open_selected_video(self) -> None:
        selected = self._selected_video()
        if selected and selected[1]:
            _open(f"https://www.youtube.com/shorts/{selected[1]}")

    def open_selected_folder(self) -> None:
        selected = self._selected_video()
        chosen = self.videos.selection()
        project_id = self.video_projects.get(chosen[0]) if chosen else None
        if not project_id:
            messagebox.showinfo("Shorts Studio", "Pick a video made in the Studio.")
            return
        project = self.store.project(project_id)
        _open(self.pipeline_for(project.channel) / project.folder)

    def notes_for_selected(self) -> None:
        selected = self._selected_video()
        if selected:
            self.open_note(selected[0])

    def start_uploader(self) -> None:
        if service.is_running(self.paths):
            messagebox.showinfo("Shorts Studio", "The uploader is already running: waiting "
                                "videos go up within a few seconds.")
            return
        if not messagebox.askyesno(
                "Start uploader",
                "Start uploading now?\n\nWaiting videos upload right away (at most the daily "
                "maximum per channel); each stays private until its publication time. "
                "Channels with require_approval take only files approved here."):
            return
        script = self.paths.home / "scripts" / "start.ps1"
        subprocess.Popen(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                         cwd=self.paths.home,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.root.after(6000, self.refresh_videos)

    # ---------------------------------------------------------------- Generate
    def _build_generate(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Generate")
        _header(tab, "Generate", "Type an idea. Your agent writes the script, builds the video and refines it 5 times")
        left = ttk.Frame(tab)
        left.pack(side="left", fill="both", expand=False, padx=(0, 8))
        right = ttk.Frame(tab)
        right.pack(side="left", fill="both", expand=True)

        form = ttk.LabelFrame(left, text="New video", padding=12)
        form.pack(fill="x")
        ttk.Label(form, text="Channel").grid(row=0, column=0, sticky="w")
        names = sorted(self.settings.pipelines) or sorted(self.channels)
        self.gen_channel = tk.StringVar(value=names[0] if names else "")
        self.gen_channel.trace_add("write", lambda *_: self._update_budget_label())
        ttk.Combobox(form, textvariable=self.gen_channel, values=names, state="readonly",
                     width=22).grid(row=0, column=1, sticky="we", pady=2)
        ttk.Label(form, text="Working title").grid(row=1, column=0, sticky="w")
        self.gen_title = tk.StringVar()
        ttk.Entry(form, textvariable=self.gen_title, width=44).grid(row=1, column=1,
                                                                    sticky="we", pady=2)
        ttk.Label(form, text="Your idea (type anything)").grid(row=2, column=0,
                                                               columnspan=2, sticky="w")
        self.gen_idea = ScrolledText(form, height=7)
        self.gen_idea.grid(row=3, column=0, columnspan=2, sticky="we")
        ttk.Label(form, style="Muted.TLabel", wraplength=600, justify="left",
                  text="Example: In this town, rain falls up every Tuesday. Grandpa Lou keeps "
                       "his umbrella upside down.").grid(row=4, column=0, columnspan=2,
                                                        sticky="w", pady=(4, 0))
        self.gen_gate = tk.BooleanVar(value=self.settings.script_gate)
        ttk.Checkbutton(form, text="Stop after the script so I can OK it first",
                        variable=self.gen_gate).grid(row=5, column=0, columnspan=2,
                                                     sticky="w", pady=4)
        self.gen_budget = ttk.Label(form)
        self.gen_budget.grid(row=6, column=0, columnspan=2, sticky="w")
        ttk.Button(form, text="Generate", style="Accent.TButton",
                   command=self.generate).grid(row=7, column=0, columnspan=2,
                                               sticky="we", pady=(6, 0))

        listing = ttk.LabelFrame(left, text="Projects", padding=12)
        listing.pack(fill="both", expand=True, pady=(8, 0))
        buttons = ttk.Frame(listing)
        buttons.pack(side="bottom", fill="x", pady=(8, 0))
        self.projects = _table(listing, {"#": 40, "Title": 230, "Stage": 170, "Cost": 60},
                               height=6)
        ttk.Button(buttons, text="Continue stopped run",
                   command=self.continue_run).pack(side="left")
        ttk.Button(buttons, text="Show run log", command=self.show_run_log).pack(
            side="left", padx=6)

        head = ttk.Frame(right)
        head.pack(fill="x")
        self.run_label = ttk.Label(head, text="Nothing running.", style="Section.TLabel")
        self.run_label.pack(side="left")
        ttk.Button(head, text="Stop run", command=self.stop_run).pack(side="right")
        self.run_log = ScrolledText(right, height=30, readonly=True)
        self.run_log.pack(fill="both", expand=True, pady=(6, 0))
        log_text = self.run_log.text
        log_text.tag_configure("tool", foreground=self.palette.muted)
        log_text.tag_configure("error", foreground=self.palette.bad)
        log_text.tag_configure("done", foreground=self.palette.good)
        log_text.tag_configure("head", foreground=self.palette.accent)
        self.run_log.set(
            "The agent's progress shows here while it works.\n\n"
            "1. Script: the agent writes SCRIPT.md and stops for your OK (Approve tab).\n"
            "2. Build: voice, scenes and the first render.\n"
            "3. Refine 5 rounds: check frames, fix the 3 biggest problems, render again.\n"
            "4. Thumbnail, title and description, then it waits for your approval.\n\n"
            "You can switch tabs; the run keeps going while the app is open.")
        self._update_budget_label()

    def _update_budget_label(self) -> None:
        channel = self.gen_channel.get() if hasattr(self, "gen_channel") else ""
        try:
            agent = studio_settings.agent_for(self.settings, channel)
        except ValueError as error:
            self.gen_budget.configure(text=str(error))
            return
        limit = (f"budget ${agent.config.max_budget_usd:g} per run" if agent.enforces_budget
                 else "no budget limit for this agent")
        self.gen_budget.configure(text=f"Agent: {agent.name} ({agent.label}), {limit}  "
                                       "(change in Settings)")

    def refresh_projects(self) -> None:
        self.projects.delete(*self.projects.get_children())
        for project in self.store.projects():
            label = views.project_stage_label(project.stage)
            self.projects.insert("", "end", iid=str(project.id), tags=(project.stage,), values=(
                project.id, project.title, label,
                f"${project.cost_usd:.2f}" if project.cost_usd else "–"))

    def _selected_project(self) -> Project | None:
        chosen = self.projects.selection()
        return self.store.project(int(chosen[0])) if chosen else None

    def generate(self) -> None:
        if self.run and not self.run.finished:
            messagebox.showinfo("Shorts Studio", "The agent is already working on a video. "
                                "Wait for it, or press Stop run.")
            return
        channel = self.gen_channel.get()
        idea = self.gen_idea.get().strip()
        title = self.gen_title.get().strip() or views.title_from_idea(idea)
        if not channel or not idea:
            messagebox.showinfo("Shorts Studio", "Pick a channel and type your idea.")
            return
        try:
            folder_root = self.pipeline_for(channel)
            prompt = studio_settings.full_prompt(self.paths, self.settings, channel)
            agent_name = studio_settings.agent_name(self.settings, channel)
            project = self.store.add_project(channel, title, idea)
            project = self.store.update_project(project.id, agent=agent_name)
            folder = pipeline.new_project_folder(folder_root, title)
            project = self.store.update_project(project.id, folder=folder)
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not start", str(error))
            return
        note = self.store.note(GENERAL_NOTE)
        message = pipeline.first_message(prompt, project, note, self.gen_gate.get())
        stage = WRITING if self.gen_gate.get() else BUILDING
        if self._start_run(project, message, resume=False, stage=stage):
            self.gen_idea.set("")
            self.gen_title.set("")

    def _start_run(self, project: Project, message: str, resume: bool, stage: str) -> bool:
        if self.run and not self.run.finished:
            messagebox.showinfo("Shorts Studio", "Another run is still going.")
            return False
        try:
            agent = studio_settings.agent_for(self.settings, project.channel, project.agent)
            cwd = self.pipeline_for(project.channel)
            continues = resume and agent.supports_resume and bool(project.session_id)
            if resume and not continues:
                # a fresh conversation: the project folder carries the memory
                prompt = studio_settings.full_prompt(self.paths, self.settings, project.channel)
                message = pipeline.standalone_message(
                    prompt, project, self.store.note(GENERAL_NOTE), message)
            session = (project.session_id if continues else
                       str(uuid.uuid4()) if agent.picks_session_id else "")
            log_dir = self._ensure(self.paths.logs / "studio")
            prompt_file = log_dir / f"project_{project.id}_prompt.md"
            prompt_file.write_text(message, encoding="utf-8")
            command = agent.command(RunRequest(session, continues, cwd, project.folder,
                                               prompt_file))
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not start the agent", str(error))
            return False
        self.run = runner.AgentRun(command, cwd, message, log_dir / f"project_{project.id}.jsonl",
                                   agent.parser(), agent.stdin_prompt())
        try:
            self.run.start()
        except OSError as error:
            messagebox.showerror("Could not start the agent", str(error))
            self.run = None
            return False
        self.run_project = project.id
        self.run_agent = agent.name
        self.run_started = time.monotonic()
        self.store.update_project(project.id, stage=stage, session_id=session,
                                  agent=agent.name, last_message="")
        self.run_log.set("")
        self.run_log.append(f"#{project.id} {project.title}\n", "head")
        self.run_log.append(f"{views.project_stage_label(stage)} · {agent.name} · started "
                            f"{time.strftime('%H:%M')}\n", "tool")
        self.run_label.configure(text=f"{agent.name} is working on #{project.id}: {stage}")
        self.tabs.select(1)
        self.refresh_projects()
        return True

    def stop_run(self) -> None:
        if self.run and not self.run.finished:
            if messagebox.askyesno("Stop run", "Stop the agent now? You can continue later."):
                self.run.stop()

    def continue_run(self) -> None:
        project = self._selected_project()
        if not project:
            messagebox.showinfo("Shorts Studio", "Pick a project in the list.")
            return
        if project.stage not in (STOPPED, NEW):
            messagebox.showinfo("Shorts Studio", f"#{project.id} is '{project.stage}'. "
                                "Only stopped runs can be continued here.")
            return
        prompt = studio_settings.full_prompt(self.paths, self.settings, project.channel)
        if project.session_id:
            message = ("Continue this video where you stopped, following the standard "
                       "prompt. Check SCRIPT.md, LOG.md and studio.json to see how far you got.\n")
        else:
            message = pipeline.first_message(prompt, project, self.store.note(GENERAL_NOTE),
                                             self.settings.script_gate)
        self._start_run(project, message, resume=True, stage=BUILDING)

    def show_run_log(self) -> None:
        project = self._selected_project()
        if project:
            path = self.paths.logs / "studio" / f"project_{project.id}.jsonl"
            if path.is_file():
                _open(path)
            else:
                messagebox.showinfo("Shorts Studio", "No run log yet.")

    def _drain_run(self) -> None:
        run = self.run
        if not run:
            return
        while True:
            try:
                event = run.events.get_nowait()
            except queue.Empty:
                break
            if event.kind == "session" and event.session_id and self.run_project:
                self.store.update_project(self.run_project, session_id=event.session_id)
            elif event.kind == "text":
                self.run_log.append(f"\n{time.strftime('%H:%M')}  {event.text}\n")
            elif event.kind == "tool":
                self.run_log.append(f"        {event.text}\n", "tool")
            elif event.kind == "error":
                self.run_log.append(f"\n⚠ {event.text}\n", "error")
            elif event.kind == "result":
                self._finish_run(event)
        if run is self.run and not run.finished:
            quiet = (time.monotonic() - run.last_output) / 60
            minutes = (time.monotonic() - self.run_started) / 60
            text = f"{self.run_agent} is working on #{self.run_project} ({minutes:.0f} min)"
            if quiet >= self.settings.stall_minutes:
                text += f". No output for {quiet:.0f} min: it may be stuck (Stop run)."
            self.run_label.configure(text=text)

    def _finish_run(self, event: runner.Event) -> None:
        project = self.store.project(self.run_project) if self.run_project else None
        if not project:
            return
        cost = project.cost_usd + (event.cost_usd or 0)
        manifest = pipeline.read_manifest(self.pipeline_for(project.channel), project)
        if event.failed:
            stage = STOPPED
        elif manifest and manifest.stage == "script":
            stage = SCRIPT_READY
        elif manifest and manifest.stage == "review":
            stage = REVIEW
        else:
            stage = STOPPED
        message = event.text if stage == STOPPED else event.text[:500]
        self.store.update_project(project.id, stage=stage, cost_usd=cost,
                                  last_message=message)
        ready = stage in (SCRIPT_READY, REVIEW)
        self.run_log.append(f"\n{'✓' if ready else '■'}  {views.project_stage_label(stage)}"
                            + (f" · this run ${event.cost_usd:.2f}" if event.cost_usd else "")
                            + "\n", "done" if ready else "error")
        self.run_log.append(f"{event.text}\n")
        self.run_label.configure(text=f"#{project.id}: {stage}")
        self.run_project = None
        self.refresh_projects()
        self.refresh_approve_list()
        if stage in (SCRIPT_READY, REVIEW):
            self.say(f"#{project.id} is ready for you in the Approve tab.")
            self.root.bell()

    # ----------------------------------------------------------------- Approve
    def _build_approve(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Approve")
        _header(tab, "Approve", "Nothing reaches YouTube until you approve it here")
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        queue_side = ttk.Frame(body, width=250)
        queue_side.pack(side="left", fill="y", padx=(0, 16))
        ttk.Label(queue_side, text="Waiting for you", style="Section.TLabel").pack(
            anchor="w", pady=(0, 6))
        self.approve_queue = _table(queue_side, {"Title": 170, "Step": 60}, height=10)
        self.approve_queue.bind("<<TreeviewSelect>>", lambda _e: self.show_approval())
        self.approve_empty = ttk.Label(queue_side, style="Muted.TLabel", wraplength=280,
                                       text="Nothing is waiting. New scripts and finished "
                                            "videos appear here.")
        main = ttk.Frame(body)
        main.pack(side="left", fill="both", expand=True)
        self.approve_title = ttk.Label(main, style="Section.TLabel")
        self.approve_title.pack(anchor="w")
        self.stepper = Stepper(main)
        self.stepper.pack(anchor="w", pady=(4, 6))
        self.approve_info = ttk.Label(main, style="Muted.TLabel", wraplength=900, justify="left")
        self.approve_info.pack(fill="x", pady=(0, 8))
        self.approve_body = ttk.Frame(main)
        self.approve_body.pack(fill="both", expand=True)

        # script review
        self.script_panel = ttk.Frame(self.approve_body)
        script_actions = ttk.Frame(self.script_panel)
        script_actions.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(script_actions, text="Approve script · build and refine 5x",
                   style="Accent.TButton", command=self.approve_script).pack(side="left")
        ttk.Button(script_actions, text="Rewrite with my comments",
                   command=self.rewrite_script).pack(side="left", padx=6)
        ttk.Button(script_actions, text="Reject idea", command=self.reject_project).pack(
            side="right")
        self.script_comment = ScrolledText(self.script_panel, height=3)
        self.script_comment.pack(side="bottom", fill="x")
        ttk.Label(self.script_panel, text="Comments or changes (optional)",
                  style="Muted.TLabel").pack(side="bottom", anchor="w", pady=(8, 2))
        self.script_view = ScrolledText(self.script_panel, height=16, readonly=True)
        self.script_view.pack(fill="both", expand=True)

        # video review
        self.video_panel = ttk.Frame(self.approve_body)
        actions = ttk.Frame(self.video_panel)
        actions.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(actions, text="Approve and schedule", style="Accent.TButton",
                   command=self.approve_final).pack(side="left")
        ttk.Button(actions, text="Request changes", command=self.request_changes).pack(
            side="left", padx=6)
        ttk.Button(actions, text="Reject", command=self.reject_project).pack(side="right")
        right = ttk.Frame(self.video_panel)
        right.pack(side="right", fill="y", padx=(16, 0))
        left = ttk.Frame(self.video_panel)
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="Versions (double-click to play)", style="Muted.TLabel").pack(
            anchor="w")
        self.versions = _table(left, {"Round": 60, "Score": 70, "File": 150, "Notes": 420},
                               height=4)
        self.versions.bind("<Double-1>", lambda _e: self.play_version())
        self.version_paths: dict[str, str] = {}
        row = ttk.Frame(left)
        row.pack(fill="x", pady=(6, 10))
        ttk.Button(row, text="▶  Play final", style="Accent.TButton",
                   command=self.play_final).pack(side="left")
        ttk.Button(row, text="Play selected", command=self.play_version).pack(side="left", padx=6)
        ttk.Button(row, text="Build log", command=self.open_log).pack(side="left")
        form = ttk.Frame(left)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        self.ap_title = tk.StringVar()
        self.ap_tags = tk.StringVar()
        self.ap_when = tk.StringVar()
        self.ap_count = ttk.Label(form, style="Muted.TLabel")
        for index, (label, variable) in enumerate((("Title", self.ap_title),
                                                   ("Tags", self.ap_tags),
                                                   ("Publishes", self.ap_when))):
            ttk.Label(form, text=label).grid(row=index, column=0, sticky="w", pady=3, padx=(0, 10))
            ttk.Entry(form, textvariable=variable).grid(row=index, column=1, sticky="we", pady=3)
        self.ap_count.grid(row=0, column=2, sticky="w", padx=8)
        ttk.Label(form, text="channel time", style="Muted.TLabel").grid(
            row=2, column=2, sticky="w", padx=8)
        self.ap_title.trace_add("write", lambda *_: self.ap_count.configure(
            text=f"{len(self.ap_title.get())}/100"))
        ttk.Label(left, text="Description", style="Muted.TLabel").pack(anchor="w", pady=(8, 2))
        self.ap_description = ScrolledText(left, height=3)
        self.ap_description.pack(fill="x")
        ttk.Label(left, text="Changes you want (only for Request changes)",
                  style="Muted.TLabel").pack(anchor="w", pady=(8, 2))
        self.ap_changes = ScrolledText(left, height=2)
        self.ap_changes.pack(fill="x")
        ttk.Label(right, text="Thumbnail", style="Muted.TLabel").pack(anchor="w")
        self.thumb_label = ttk.Label(right, text="(no thumbnail)", style="Muted.TLabel",
                                     cursor="hand2")
        self.thumb_label.pack(anchor="w")
        self.thumb_label.bind("<Button-1>", lambda _e: self.open_thumbnail())
        ttk.Label(right, text="Frames from the final video", style="Muted.TLabel").pack(
            anchor="w", pady=(10, 2))
        self.frame_strip = ttk.Frame(right)
        self.frame_strip.pack(anchor="w")
        self.frame_images: list = []
        self.frame_for: str = ""
        self.approve_ids: list[int] = []
        self.manifest: pipeline.Manifest | None = None

    def refresh_approve_list(self) -> None:
        waiting = [p for p in self.store.projects() if p.stage in (SCRIPT_READY, REVIEW)]
        chosen = self.approve_queue.selection()
        keep = int(chosen[0]) if chosen else None
        self.approve_ids = [p.id for p in waiting]
        self.approve_queue.delete(*self.approve_queue.get_children())
        for project in waiting:
            step = "Script" if project.stage == SCRIPT_READY else "Video"
            self.approve_queue.insert("", "end", iid=str(project.id),
                                      values=(project.title, step))
        name = "Approve" + (f" ({len(waiting)})" if waiting else "")
        self.tabs.tab(2, text=name)
        if hasattr(self, "sidebar"):
            self.sidebar.badge("Approve", len(waiting))
        if waiting:
            self.approve_empty.pack_forget()
            target = keep if keep in self.approve_ids else self.approve_ids[0]
            self.approve_queue.selection_set(str(target))
        else:
            self.approve_empty.pack(anchor="w", pady=8)
        self.show_approval()

    def pick_approval(self, index: int) -> None:
        if index < len(self.approve_ids):
            self.approve_queue.selection_set(str(self.approve_ids[index]))
            self.show_approval()

    def _approve_project(self) -> Project | None:
        chosen = self.approve_queue.selection()
        if chosen and int(chosen[0]) in self.approve_ids:
            return self.store.project(int(chosen[0]))
        return None

    def show_approval(self) -> None:
        self.script_panel.pack_forget()
        self.video_panel.pack_forget()
        project = self._approve_project()
        if not project:
            self.approve_title.configure(text="Nothing to review")
            self.stepper.pack_forget()
            self.approve_info.configure(text="")
            return
        self.stepper.pack(anchor="w", pady=(4, 6), after=self.approve_title)
        self.stepper.show(step_of(project.stage), waiting_on_you=True)
        folder = self.pipeline_for(project.channel)
        self.approve_title.configure(text=f"#{project.id}  {project.title}")
        idea = " ".join(project.idea.split())
        self.approve_info.configure(
            text=f"{project.channel} · {project.folder} · {project.agent or 'agent'}"
                 + (f" · cost so far ${project.cost_usd:.2f}" if project.cost_usd else "")
                 + f"\nIdea: {idea[:260]}{'…' if len(idea) > 260 else ''}")
        if project.stage == SCRIPT_READY:
            self.script_view.show_markdown(pipeline.script_text(folder, project)
                                           or "(SCRIPT.md is empty)")
            self.script_panel.pack(fill="both", expand=True)
            return
        self.manifest = manifest = pipeline.read_manifest(folder, project)
        self.versions.delete(*self.versions.get_children())
        self.version_paths.clear()
        if not manifest:
            self.approve_info.configure(text="studio.json is missing; continue the run.")
            return
        for version in manifest.versions:
            score = version.get("score", "")
            bar = f"{score}/10" if isinstance(score, (int, float)) else str(score)
            path = str(version.get("video", ""))
            item = self.versions.insert("", "end", values=(
                version.get("round", ""), bar, Path(path).name,
                " ".join(str(version.get("notes", "")).split())))
            self.version_paths[item] = path
        self.ap_title.set(manifest.title)
        self.ap_tags.set(", ".join(manifest.tags))
        self.ap_description.set(manifest.description)
        self.ap_changes.set("")
        channel = self.channels.get(project.channel)
        if channel:
            when = pipeline.default_publish_time(channel, self.settings.publish_time,
                                                 datetime.now(timezone.utc))
            self.ap_when.set(f"{when:%Y-%m-%d %H:%M}")
        if manifest.problems:
            self.approve_info.configure(text=self.approve_info.cget("text") + "\nProblems: "
                                        + "; ".join(manifest.problems))
        self._show_thumbnail(manifest.thumbnail)
        self._show_frames(manifest.final_video)
        self.video_panel.pack(fill="both", expand=True)

    def _show_thumbnail(self, path: Path | None) -> None:
        self.thumb_image = None
        if not path:
            self.thumb_label.configure(image="", text="(no thumbnail)")
            return
        try:
            from PIL import Image, ImageTk
            with Image.open(path) as image:
                image.thumbnail((180, 320))
                self.thumb_image = ImageTk.PhotoImage(image)
            self.thumb_label.configure(image=self.thumb_image, text="")
        except Exception as error:
            self.thumb_label.configure(image="", text=f"(cannot preview: {error})")

    def _show_frames(self, video: Path | None) -> None:
        for child in self.frame_strip.winfo_children():
            child.destroy()
        self.frame_images = []
        if not video:
            return
        if not frames.ffmpeg_tools():
            ttk.Label(self.frame_strip, text="(install ffmpeg to see frames)",
                      style="Muted.TLabel").pack()
            return
        ttk.Label(self.frame_strip, text="Loading…", style="Muted.TLabel").pack()
        self.frame_for = str(video)
        cache = self.paths.logs / "studio" / "frames"

        def work():
            try:
                found = frames.extract(video, cache)
            except Exception as error:  # a broken file must not break the window
                log.warning("frames: %s", error)
                found = []
            self.background.put(("frames", "|".join([str(video)] + [str(p) for p in found])))
        threading.Thread(target=work, daemon=True).start()

    def _frames_ready(self, payload: str) -> None:
        video, *paths = payload.split("|")
        if video != self.frame_for:
            return  # the person moved on to another video
        for child in self.frame_strip.winfo_children():
            child.destroy()
        from PIL import Image, ImageTk
        self.frame_images = []
        for index, path in enumerate(paths):
            with Image.open(path) as image:
                image.thumbnail((58, 103))
                photo = ImageTk.PhotoImage(image)
            self.frame_images.append(photo)
            ttk.Label(self.frame_strip, image=photo).grid(row=index // 3, column=index % 3,
                                                          padx=(0, 3), pady=(0, 3))
        if not paths:
            ttk.Label(self.frame_strip, text="(no frames)", style="Muted.TLabel").pack()

    def _project_file(self, relative: str) -> Path | None:
        project = self._approve_project()
        if not project or not relative:
            return None
        return (self.pipeline_for(project.channel) / relative).resolve()

    def play_version(self) -> None:
        chosen = self.versions.selection()
        if chosen:
            path = self._project_file(self.version_paths.get(chosen[0], ""))
            if path and path.is_file():
                _open(path)

    def play_final(self) -> None:
        if self.manifest and self.manifest.final_video:
            _open(self.manifest.final_video)

    def open_thumbnail(self) -> None:
        if self.manifest and self.manifest.thumbnail:
            _open(self.manifest.thumbnail)

    def open_log(self) -> None:
        project = self._approve_project()
        if project:
            path = self.pipeline_for(project.channel) / project.folder / "LOG.md"
            if path.is_file():
                _open(path)

    def approve_script(self) -> None:
        project = self._approve_project()
        if project:
            message = pipeline.script_approved_message(self.script_comment.get())
            if self._start_run(project, message, resume=True, stage=BUILDING):
                self.script_comment.set("")

    def rewrite_script(self) -> None:
        project = self._approve_project()
        comment = self.script_comment.get().strip()
        if not project or not comment:
            messagebox.showinfo("Shorts Studio", "Write what to change first.")
            return
        message = (f"The user wants the script rewritten:\n\n{comment}\n\nDo Stage 1 again "
                   "(update SCRIPT.md and LINES.txt, studio.json stage script) and stop.\n")
        if self._start_run(project, message, resume=True, stage=WRITING):
            self.script_comment.set("")

    def request_changes(self) -> None:
        project = self._approve_project()
        request = self.ap_changes.get().strip()
        if not project or not request:
            messagebox.showinfo("Shorts Studio", "Write the changes you want first.")
            return
        self._start_run(project, pipeline.changes_message(request), resume=True,
                        stage=CHANGING)

    def reject_project(self) -> None:
        project = self._approve_project()
        if project and messagebox.askyesno("Reject", f"Reject #{project.id} {project.title}?"
                                           "\nIts files stay on disk."):
            self.store.update_project(project.id, stage=REJECTED)
            self.refresh_approve_list()
            self.refresh_projects()

    def approve_final(self) -> None:
        project = self._approve_project()
        manifest = self.manifest
        if not project or not manifest:
            return
        channel = self.channels.get(project.channel)
        if not channel:
            messagebox.showerror("Shorts Studio", f"No uploader channel '{project.channel}'.")
            return
        video = manifest.final_video
        chosen = self.versions.selection()
        if chosen:
            picked = self._project_file(self.version_paths.get(chosen[0], ""))
            if picked and picked.is_file():
                video = picked
        if not video:
            messagebox.showerror("Shorts Studio", "studio.json names no final video.")
            return
        try:
            local = datetime.strptime(self.ap_when.get().strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            messagebox.showerror("Shorts Studio", "Publish time must look like 2026-12-05 13:05")
            return
        publish = local.replace(tzinfo=channel.settings.tzinfo)
        title = self.ap_title.get().strip()
        tags = tuple(tag.strip() for tag in self.ap_tags.get().split(",") if tag.strip())
        if not messagebox.askyesno(
                "Approve and schedule",
                f"Approve {video.name} for {channel.name}?\n\n{title}\n"
                f"Publishes {publish:%a %d %b %Y %H:%M} ({channel.settings.timezone}), "
                "uploaded as private until then."):
            return
        now = datetime.now(timezone.utc)
        try:
            with Database(self.paths.database) as database:
                name = pipeline.approve_video(
                    database, channel, video, manifest.thumbnail, title,
                    self.ap_description.get(), tags, publish, now,
                    note=f"Shorts Studio project {project.id}")
        except (pipeline.ApprovalError, OSError) as error:
            messagebox.showerror("Not approved", str(error))
            return
        self.store.update_project(project.id, stage=APPROVED, approved_file=name,
                                  publish_at=publish.isoformat(), title=title)
        hints = []
        if not channel.settings.auto_upload:
            hints.append(f"Automatic upload is OFF for {channel.name}; turn it on in "
                         f"channels/{channel.name}/channel.json.")
        if not service.is_running(self.paths):
            hints.append("The uploader is not running: press Start uploader on the Videos tab.")
        messagebox.showinfo("Approved", f"{name} is approved and waiting for the uploader."
                            + ("\n\n" + "\n".join(hints) if hints else ""))
        self.refresh_approve_list()
        self.refresh_projects()
        self.refresh_videos()

    # ---------------------------------------------------------------- Insights
    def _build_insights(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Insights")
        top = _header(tab, "Insights", "Views every hour, YouTube Analytics once a day")
        ttk.Button(top, text="Sign in for insights", command=self.stats_sign_in).pack(
            side="right")
        ttk.Button(top, text="Refresh now", command=lambda: self.fetch_stats(True)).pack(
            side="right", padx=6)
        names = sorted(self.channels)
        self.in_channel = tk.StringVar(value=names[0] if names else "")
        box = ttk.Combobox(top, textvariable=self.in_channel, values=names,
                           state="readonly", width=18)
        box.pack(side="right", padx=6)
        box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_insights())
        self.in_label = ttk.Label(tab, style="Attention.TLabel")

        cards = ttk.Frame(tab)
        cards.pack(fill="x", pady=(0, 12))
        self.in_cards = {}
        for key, label in (("total", "Public views"), ("best", "Best video"),
                           ("median", "Median views per video"), ("pct", "Average % watched"),
                           ("subs", "Subscribers gained")):
            card = ttk.Frame(cards, style="Card.TFrame", padding=(16, 10))
            card.pack(side="left", fill="both", expand=True, padx=(0, 10))
            value = ttk.Label(card, text="-", style="CardValue.TLabel")
            value.pack(anchor="w")
            caption = ttk.Label(card, text=label, style="CardLabel.TLabel")
            caption.pack(anchor="w")
            self.in_cards[key] = (value, caption, label)

        self.insights = _table(tab, {"Title": 260, "Status": 80, "Published": 150,
                                     "Views": 70, "vs median": 80, "Engaged": 75,
                                     "Avg %": 60, "Avg s": 55, "Likes": 55,
                                     "Comments": 80, "Shares": 60, "Subs": 50},
                               height=7)
        self.insights.tag_configure("above", foreground=self.palette.good)
        self.insights.bind("<<TreeviewSelect>>", lambda _e: self.draw_chart())
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(10, 4))
        ttk.Label(row, text="First 7 days", style="Section.TLabel").pack(side="left")
        self.chart_legend = ttk.Label(row, style="Muted.TLabel")
        self.chart_legend.pack(side="left", padx=12)
        self.chart = tk.Canvas(tab, height=230, background=self.palette.surface,
                               highlightthickness=1, highlightbackground=self.palette.border)
        self.chart.pack(fill="x")
        self.chart.bind("<Configure>", lambda _e: self.draw_chart())
        self.chart.bind("<Motion>", self._chart_hover)
        self.chart.bind("<Leave>", lambda _e: self.chart.delete("hover"))
        self.insight_ids: dict[str, str] = {}
        self.chart_points: list[tuple[float, float, float, int]] = []

    def refresh_insights(self) -> None:
        channel_name = self.in_channel.get()
        channel = self.channels.get(channel_name)
        signed = channel is not None and stats.is_signed_in(channel)
        if signed:
            self.in_label.pack_forget()
        else:
            self.in_label.configure(text="Not signed in for insights yet: press "
                                         "Sign in for insights (read-only).")
            self.in_label.pack(anchor="w", pady=(0, 8), before=self.insights.master)
        self.insights.delete(*self.insights.get_children())
        self.insight_ids.clear()
        latest = self.store.latest_stats()
        analytics = self.store.analytics()
        videos = self.store.youtube_videos(channel_name)
        info = views.insight_summary(videos, latest, analytics)
        self._card("total", f"{info.total_views:,}", f"Public views · {info.public_count} videos")
        best = info.best_title if len(info.best_title) <= 34 else info.best_title[:33] + "…"
        self._card("best", views.short_number(info.best_views) if info.best_title else "-",
                   best or "Best video")
        self._card("median", views.short_number(info.median_views)
                   if info.median_views is not None else "-")
        self._card("pct", f"{info.avg_view_pct:.0f}%" if info.avg_view_pct is not None else "-",
                   "Average % watched" + ("" if analytics else " · after 1-2 days"))
        self._card("subs", f"+{info.subs_gained:,}" if analytics else "-")
        median = info.median_views
        for video in videos:
            views_now, likes, comments, _ = latest.get(video.youtube_id, (None, None, None, ""))
            data = analytics.get(video.youtube_id)
            public = video.privacy == "public"
            ratio = views_now / median if median and views_now is not None and public else None
            status = "scheduled" if video.privacy == "private" and video.publish_at else video.privacy
            tags = ("above",) if ratio and ratio >= 1.5 else ("muted",) if not public else ()
            item = self.insights.insert("", "end", tags=tags, values=(
                video.title, status, _local(video.publish_at or video.published_at),
                _fmt(views_now), f"{ratio:.1f}x" if ratio is not None else "-",
                _fmt(data.engaged_views if data else None),
                _fmt(data.avg_view_pct if data else None, "pct"),
                _fmt(data.avg_view_s if data else None, "sec"), _fmt(likes),
                _fmt(comments), _fmt(data.shares if data else None),
                _fmt(data.subs_gained if data else None)))
            self.insight_ids[item] = video.youtube_id
        self.draw_chart()

    def _card(self, key: str, value: str, caption: str | None = None) -> None:
        label, caption_label, default = self.in_cards[key]
        label.configure(text=value)
        caption_label.configure(text=caption or default)

    def draw_chart(self) -> None:
        canvas = self.chart
        canvas.delete("all")
        colours = self.palette
        width, height = max(canvas.winfo_width(), 300), max(canvas.winfo_height(), 120)
        left, right, top_pad, bottom = 56, 16, 14, 28
        plot_w, plot_h = width - left - right, height - top_pad - bottom
        chosen = self.insights.selection()
        selected = self.insight_ids.get(chosen[0]) if chosen else None
        titles, series = {}, {}
        for video in self.store.youtube_videos(self.in_channel.get()):
            points = stats.first_days(self.store.stats_history(video.youtube_id),
                                      video.published_at)
            if len(points) >= 2:
                series[video.youtube_id] = points
                titles[video.youtube_id] = video.title
        self.chart_points = []
        if not series:
            self.chart_legend.configure(text="")
            canvas.create_text(width / 2, height / 2, fill=colours.muted,
                               text="No history yet. Views are saved at every refresh; "
                                    "lines appear after two refreshes.")
            return
        if selected not in series:
            selected = max(series, key=lambda key: series[key][-1][1])
        peak = views.nice_top(max(v for points in series.values() for _, v in points))
        for fraction in (0, .25, .5, .75, 1):
            y = top_pad + plot_h * (1 - fraction)
            canvas.create_line(left, y, width - right, y, fill=colours.border,
                               dash=() if fraction == 0 else (2, 4))
            canvas.create_text(left - 8, y, text=views.short_number(peak * fraction),
                               anchor="e", fill=colours.muted)
        for day in range(8):
            x = left + plot_w * day / 7
            canvas.create_text(x, height - bottom + 14, text=f"day {day}" if day else "publish",
                               fill=colours.muted)

        def place(hours, count):
            return left + plot_w * min(hours, 168) / 168, top_pad + plot_h * (1 - count / peak)

        for ident, points in series.items():
            if ident == selected:
                continue
            coords = [c for hours, count in points for c in place(hours, count)]
            canvas.create_line(*coords, fill=colours.chart_other, width=1.5, smooth=True)
        coords = []
        for hours, count in series[selected]:
            x, y = place(hours, count)
            coords += [x, y]
            self.chart_points.append((x, y, hours, count))
        canvas.create_line(*coords, fill=colours.accent, width=3, smooth=True)
        for x, y, _, _ in self.chart_points:
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=colours.accent, outline="")
        name = titles[selected]
        self.chart_legend.configure(
            text=f"━ {name[:60]}{'…' if len(name) > 60 else ''}    ━ other videos (grey)"
                 "    · click a row to switch")

    def _chart_hover(self, event) -> None:
        canvas = self.chart
        canvas.delete("hover")
        if not self.chart_points:
            return
        x, y, hours, count = min(self.chart_points, key=lambda p: abs(p[0] - event.x))
        if abs(x - event.x) > 40:
            return
        colours = self.palette
        canvas.create_line(x, 14, x, canvas.winfo_height() - 28, fill=colours.border,
                           tags="hover")
        text = f"{count:,} views · {hours:.0f} h after publish"
        label = canvas.create_text(x + 10, y - 12, text=text, anchor="w", fill=colours.text,
                                   tags="hover")
        box = canvas.bbox(label)
        if box and box[2] > canvas.winfo_width() - 10:
            canvas.move(label, -(box[2] - box[0]) - 20, 0)
            box = canvas.bbox(label)
        if box:
            rect = canvas.create_rectangle(box[0] - 6, box[1] - 4, box[2] + 6, box[3] + 4,
                                           fill=colours.surface, outline=colours.border,
                                           tags="hover")
            canvas.tag_raise(label, rect)

    def stats_sign_in(self) -> None:
        channel = self.channels.get(self.in_channel.get())
        if not channel:
            return
        if not messagebox.askokcancel(
                "Sign in for insights",
                f"A browser opens. Pick the {channel.name} channel and allow read-only "
                "access to YouTube and YouTube Analytics.\n\nThis sign-in cannot upload "
                "or change anything."):
            return

        def work():
            try:
                stats.sign_in(channel)
                self.background.put(("stats", f"{channel.name}: signed in for insights."))
                self.background.put(("fetch", channel.name))
            except Exception as error:
                self.background.put(("error", f"Insights sign-in failed: {error}"))
        threading.Thread(target=work, daemon=True).start()
        self.say("Waiting for the browser sign-in…")

    def fetch_stats(self, analytics: bool, only: str | None = None) -> None:
        if self.stats_busy:
            return
        targets = [self.channels[name] for name in sorted(self.channels)
                   if (only is None or name == only) and stats.is_signed_in(self.channels[name])]
        if not targets:
            if only is None and analytics:
                self.say("No channel is signed in for insights yet.")
            return
        self.stats_busy = True
        home = self.paths.home

        def work():
            lines = []
            with StudioStore(home / "database" / "studio.db") as store:
                for channel in targets:
                    key = f"{META}analytics_at:{channel.name}"
                    last = store.note(key)
                    due = analytics or not last or (
                        datetime.now(timezone.utc) - datetime.fromisoformat(last)
                    ).total_seconds() > 86400
                    try:
                        lines.append(stats.refresh_channel(store, channel, with_analytics=due))
                        if due:
                            store.save_note(key, datetime.now(timezone.utc).isoformat())
                    except Exception as error:
                        lines.append(f"{channel.name}: {error}")
            self.background.put(("stats", " | ".join(lines)))
        threading.Thread(target=work, daemon=True).start()
        self.say("Refreshing stats…")

    def _auto_stats(self) -> None:
        self.fetch_stats(analytics=False)
        minutes = max(int(self.settings.stats_refresh_minutes), 10)
        self.root.after(minutes * 60 * 1000, self._auto_stats)

    # ------------------------------------------------------------------- Notes
    def _build_notes(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Notes")
        _header(tab, "Notes", "Saved as you type. The General note goes to the agent with every new idea")
        left = ttk.Frame(tab, width=360)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.note_list = ttk.Treeview(left, show="tree", selectmode="browse")
        self.note_list.column("#0", width=340)
        self.note_list.tag_configure("group", foreground=self.palette.muted)
        self.note_list.pack(fill="both", expand=True)
        self.note_list.bind("<<TreeviewSelect>>", lambda _e: self._note_picked())
        right = ttk.Frame(tab)
        right.pack(side="left", fill="both", expand=True, padx=(16, 0))
        self.note_title = ttk.Label(right, style="Section.TLabel")
        self.note_title.pack(anchor="w", pady=(0, 6))
        self.note_text = ScrolledText(right, height=30)
        self.note_text.pack(fill="both", expand=True)
        self.note_text.text.bind("<KeyRelease>", lambda _e: self._note_changed())
        self.note_saved = ttk.Label(right, style="Muted.TLabel")
        self.note_saved.pack(anchor="e", pady=(4, 0))
        self.note_labels: dict[str, str] = {}
        self._note_after = None

    def refresh_note_list(self) -> None:
        tree = self.note_list
        open_groups = {item for item in ("projects", "youtube") if tree.exists(item)
                       and tree.item(item, "open")}
        tree.delete(*tree.get_children())
        with_text = set(self.store.note_keys())
        self.note_labels = {GENERAL_NOTE: "General"}
        tree.insert("", "end", iid=GENERAL_NOTE, text="✎  General" if GENERAL_NOTE in
                    with_text else "    General")
        groups = (("projects", "Studio projects",
                   [(f"project:{p.id}", f"#{p.id} {p.title}") for p in self.store.projects()]),
                  ("youtube", "On YouTube",
                   [(f"yt:{v.youtube_id}", f"{v.title}  ({v.channel})")
                    for v in self.store.youtube_videos()]))
        for iid, label, entries in groups:
            tree.insert("", "end", iid=iid, text=f"{label}  ({len(entries)})", tags=("group",),
                        open=iid in open_groups or not open_groups)
            for key, text in entries:
                self.note_labels[key] = text
                tree.insert(iid, "end", iid=key, text=("✎  " if key in with_text else "    ") + text)
        if self.note_key not in self.note_labels:
            self.note_key = GENERAL_NOTE
        parent = tree.parent(self.note_key)
        if parent:
            tree.item(parent, open=True)
        tree.selection_set(self.note_key)
        tree.see(self.note_key)
        self.note_title.configure(text=self.note_labels[self.note_key])
        self.note_text.set(self.store.note(self.note_key))
        self.note_dirty = False

    def _note_picked(self) -> None:
        chosen = self.note_list.selection()
        if not chosen or chosen[0] not in self.note_labels or chosen[0] == self.note_key:
            return
        self._save_note()
        self.note_key = chosen[0]
        self.note_title.configure(text=self.note_labels[self.note_key])
        self.note_text.set(self.store.note(self.note_key))
        self.note_saved.configure(text="")
        self.note_dirty = False

    def _note_changed(self) -> None:
        self.note_dirty = True
        if self._note_after:
            self.root.after_cancel(self._note_after)
        self._note_after = self.root.after(800, self._save_note)

    def _save_note(self) -> None:
        if self.note_dirty:
            self.store.save_note(self.note_key, self.note_text.get())
            self.note_dirty = False
            self.note_saved.configure(text=f"Saved {time.strftime('%H:%M')}")

    def open_note(self, key: str) -> None:
        self._save_note()
        self.note_key = key
        self.tabs.select(4)
        self.refresh_note_list()

    # ---------------------------------------------------------------- Settings
    def _build_settings(self) -> None:
        tab = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(tab, text="Settings")
        actions = _header(tab, "Settings", "Your agent, the script check, publishing and the standard prompt")
        ttk.Button(actions, text="Save settings", style="Accent.TButton",
                   command=self.save_settings).pack(side="right")
        s = self.settings
        self.set_agent = tk.StringVar(value=s.agent)
        self.set_budget = tk.StringVar()
        self.set_gate = tk.BooleanVar(value=s.script_gate)
        self.set_model = tk.StringVar()
        self.set_time = tk.StringVar(value=s.publish_time)
        self.set_command = tk.StringVar()
        self.set_tools = tk.StringVar()
        self.set_theme = tk.StringVar(value=s.theme)
        columns = ttk.Frame(tab)
        columns.pack(fill="x")

        def card(title, column):
            frame = ttk.LabelFrame(columns, text=title, padding=14)
            frame.grid(row=0, column=column, sticky="nsew", padx=(0, 12))
            columns.columnconfigure(column, weight=1, uniform="cards")
            frame.columnconfigure(1, weight=1)
            return frame

        def field(frame, row, label, widget, hint=""):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4, padx=(0, 12))
            widget.grid(row=row, column=1, sticky="we", pady=4)
            if hint:
                ttk.Label(frame, text=hint, style="Muted.TLabel").grid(
                    row=row + 1, column=1, sticky="w")

        agent_card = card("Agent", 0)
        names = list(agents.all_configs(s.agents))
        picker = ttk.Combobox(agent_card, textvariable=self.set_agent, values=names,
                              state="readonly", width=16)
        field(agent_card, 0, "Agent", picker)
        self.set_agent_kind = ttk.Label(agent_card, style="Muted.TLabel")
        self.set_agent_kind.grid(row=1, column=1, sticky="w")
        field(agent_card, 2, "Command", ttk.Entry(agent_card, textvariable=self.set_command,
                                                  width=18))
        field(agent_card, 3, "Model", ttk.Entry(agent_card, textvariable=self.set_model, width=18),
              "Empty = the agent's default")
        self.set_budget_entry = ttk.Entry(agent_card, textvariable=self.set_budget, width=8)
        field(agent_card, 5, "Budget per run (USD)", self.set_budget_entry)
        self.set_budget_hint = ttk.Label(agent_card, style="Muted.TLabel")
        self.set_budget_hint.grid(row=6, column=1, sticky="w")
        self.set_tools_entry = ttk.Entry(agent_card, textvariable=self.set_tools, width=18)
        field(agent_card, 7, "Extra tools", self.set_tools_entry)
        self.set_tools_hint = ttk.Label(agent_card, style="Muted.TLabel", wraplength=230,
                                        justify="left")
        self.set_tools_hint.grid(row=8, column=1, sticky="w")
        buttons = ttk.Frame(agent_card)
        buttons.grid(row=9, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Test agent", command=self.test_agent).pack(side="left")
        self.set_test_result = ttk.Label(buttons, style="Muted.TLabel", wraplength=220)
        self.set_test_result.pack(side="left", padx=8)
        ttk.Checkbutton(agent_card, text="Stop after the script for my OK",
                        variable=self.set_gate).grid(row=10, column=0, columnspan=2, sticky="w",
                                                     pady=(8, 0))
        picker.bind("<<ComboboxSelected>>", lambda _e: self._show_agent_fields())
        self._show_agent_fields()
        publish = card("Publishing", 1)
        field(publish, 0, "Default publish time", ttk.Entry(publish, textvariable=self.set_time,
                                                            width=8), "HH:MM in the channel's time zone")
        ttk.Label(publish, style="Muted.TLabel", wraplength=300, justify="left", text=(
            "Videos go to the uploader only when you approve them. Channels with "
            "require_approval in channel.json refuse anything else.")).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        look = card("Look", 2)
        ttk.Label(look, text="Theme").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 12))
        choices = ttk.Frame(look)
        choices.grid(row=0, column=1, sticky="w")
        for value in ("light", "dark", "system"):
            ttk.Radiobutton(choices, text=value.title(), value=value,
                            variable=self.set_theme).pack(side="left", padx=(0, 10))
        ttk.Label(look, text="Applies the next time Shorts Studio opens.",
                  style="Muted.TLabel").grid(row=1, column=1, sticky="w")
        ttk.Label(look, style="Muted.TLabel", justify="left", text=(
            "Shortcuts\nCtrl+1…6  switch tabs\nF5  refresh\nCtrl+F  search videos\n"
            "Ctrl+Enter  generate (in the idea box)")).grid(row=2, column=0, columnspan=2,
                                                            sticky="w", pady=(12, 0))

        more = ttk.LabelFrame(tab, text="Files", padding=14)
        more.pack(fill="x", pady=(12, 0))
        row = ttk.Frame(more)
        row.pack(fill="x")
        ttk.Button(row, text="Edit the standard prompt (5 rounds)",
                   command=lambda: _open(studio_settings.prompt_path(self.paths, self.settings))
                   ).pack(side="left")
        ttk.Button(row, text="Open run logs folder",
                   command=lambda: _open(self._ensure(self.paths.logs / "studio"))
                   ).pack(side="left", padx=6)
        ttk.Button(row, text="Open settings file (pipelines, agents)",
                   command=lambda: _open(studio_settings.settings_path(self.paths))
                   ).pack(side="left")
        pipelines = "   ".join(f"{name}: {folder}" for name, folder in s.pipelines.items())
        ttk.Label(more, style="Muted.TLabel", text=f"Video pipelines: {pipelines}").pack(
            anchor="w", pady=(10, 0))

    @staticmethod
    def _ensure(folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _show_agent_fields(self) -> None:
        """Fill the Agent card from the chosen agent's settings."""
        name = self.set_agent.get()
        values = agents.all_configs(self.settings.agents).get(name, {})
        kind = values.get("type") or name
        agent_type = agents.TYPES.get(kind)
        self.set_agent_kind.configure(text=agent_type.label if agent_type else kind)
        if kind == "command":
            self.set_command.set(" ".join(values.get("args", [])))
        else:
            self.set_command.set(values.get("command", ""))
        self.set_model.set(values.get("model", ""))
        self.set_budget.set(f"{values.get('max_budget_usd', 15.0):g}")
        enforced = bool(agent_type and agent_type.enforces_budget)
        self.set_budget_entry.configure(state="normal" if enforced else "disabled")
        self.set_budget_hint.configure(
            text="A run stops when it is used up" if enforced else
            "This agent can't enforce a budget; Stop run still works")
        is_claude = kind == "claude"
        self.set_tools.set(", ".join(values.get("allowed_tools", [])))
        self.set_tools_entry.configure(state="normal" if is_claude else "disabled")
        self.set_tools_hint.configure(
            text="MCP servers or tools to allow, e.g. mcp__blender (comma separated)"
            if is_claude else "Set MCP tools in this agent's own configuration")
        self.set_test_result.configure(text="")

    def _agent_settings(self) -> dict:
        """The settings with the Agent card's values in place (not saved yet)."""
        name = self.set_agent.get()
        current = dict(agents.all_configs(self.settings.agents).get(name, {}))
        kind = current.get("type") or name
        entry = dict(self.settings.agents.get(name, {}))
        if kind == "command":
            entry["args"] = self.set_command.get().split()
        else:
            entry["command"] = self.set_command.get().strip() or agents.TYPES[kind].default_command
        entry["model"] = self.set_model.get().strip()
        if kind == "claude":
            tools = [tool.strip() for tool in self.set_tools.get().split(",") if tool.strip()]
            if tools:
                entry["allowed_tools"] = tools
            else:
                entry.pop("allowed_tools", None)
        if agents.TYPES[kind].enforces_budget:
            budget = float(self.set_budget.get())
            if not 0 < budget <= 200:
                raise ValueError("Budget must be between 0 and 200.")
            entry["max_budget_usd"] = budget
        return {**self.settings.agents, name: entry}

    def test_agent(self) -> None:
        """A one-line run, to check the agent is installed and signed in."""
        if self.test_run and not self.test_run.finished:
            return
        try:
            user = self._agent_settings()
            agent = agents.make(self.set_agent.get(), user)
            folder = self._ensure(self.paths.logs / "studio" / "agent_test")
            prompt = "Reply with the single word ok. Do not run tools or change any files."
            prompt_file = folder / "prompt.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            command = agent.command(RunRequest(
                str(uuid.uuid4()) if agent.picks_session_id else "", False, folder, "",
                prompt_file))
            self.test_run = runner.AgentRun(command, folder, prompt, folder / "test.jsonl",
                                            agent.parser(), agent.stdin_prompt())
            self.test_run.start()
        except (OSError, ValueError) as error:
            self.set_test_result.configure(text=f"✗ {error}")
            return
        self.set_test_result.configure(text="Testing…")
        self.test_started = time.monotonic()
        self.root.after(500, self._check_test)

    def _check_test(self) -> None:
        run = self.test_run
        if not run:
            return
        result = None
        while not run.events.empty():
            event = run.events.get()
            if event.kind in ("result", "error"):
                result = event
        if result and result.kind == "result":
            mark = "✗" if result.failed else "✓"
            self.set_test_result.configure(text=f"{mark} {result.text[:120]}")
            return
        if result:
            self.set_test_result.configure(text=f"✗ {result.text[:160]}")
        if run.finished and run.events.empty() and not result:
            return
        if time.monotonic() - self.test_started > 180:
            run.stop()
            self.set_test_result.configure(text="✗ No answer within 3 minutes")
            return
        self.root.after(500, self._check_test)

    def save_settings(self) -> None:
        try:
            user_agents = self._agent_settings()
            datetime.strptime(self.set_time.get().strip(), "%H:%M")
        except ValueError as error:
            messagebox.showerror("Settings", f"{error}\nThe publish time must look like 13:05.")
            return
        from dataclasses import replace
        try:
            updated = studio_settings.validate(replace(
                self.settings, agent=self.set_agent.get(), agents=user_agents,
                script_gate=self.set_gate.get(), publish_time=self.set_time.get().strip(),
                theme=self.set_theme.get()))
        except ValueError as error:
            messagebox.showerror("Settings", str(error))
            return
        self.settings = updated
        studio_settings.save(self.paths, self.settings)
        self.gen_gate.set(self.settings.script_gate)
        self._update_budget_label()
        self.say("Settings saved." + (" The theme changes the next time the app opens."
                                      if self.settings.theme != self.palette.mode
                                      and self.settings.theme != "system" else ""))

    # -------------------------------------------------------------------- loop
    def _poll(self) -> None:
        try:
            self._drain_run()
            while True:
                try:
                    kind, text = self.background.get_nowait()
                except queue.Empty:
                    break
                if kind == "frames":
                    self._frames_ready(text)
                    continue
                if kind == "fetch":
                    self.stats_busy = False
                    self.fetch_stats(True, only=text)
                    continue
                self.stats_busy = False if kind in ("stats", "error") else self.stats_busy
                self.say(text)
                if kind == "error":
                    messagebox.showerror("Shorts Studio", text)
                self.refresh_insights()
                if self.tabs.tab(self.tabs.select(), "text") == "Videos":
                    self.refresh_videos()
        except Exception:
            log.exception("poll")
        self.root.after(POLL_MS, self._poll)

    def _close(self) -> None:
        if self.run and not self.run.finished:
            if not messagebox.askyesno(
                    "Close Shorts Studio",
                    "The agent is still working. Closing stops the run (you can continue it "
                    "later). Close anyway?"):
                return
            self.run.stop()
        self._save_note()
        self.store.close()
        self.root.destroy()


def run(paths: ProjectPaths) -> int:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    StudioApp(root, paths)
    root.mainloop()
    return 0
