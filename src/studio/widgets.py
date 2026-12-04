"""Small reusable pieces of the Studio window."""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

from src.studio import theme
from src.studio.store import (APPROVED, BUILDING, CHANGING, NEW, REVIEW, SCRIPT_READY,
                              WRITING)

STEPS = ("Idea", "Script", "Build + 5 rounds", "Your approval", "Scheduled", "Public")
_STEP_OF = {NEW: 0, WRITING: 1, SCRIPT_READY: 1, BUILDING: 2, CHANGING: 2, REVIEW: 3,
            APPROVED: 4}
_BOLD = re.compile(r"\*\*(.+?)\*\*")


def step_of(stage: str, public: bool = False) -> int:
    return 5 if public else _STEP_OF.get(stage, 0)


class ScrolledText(ttk.Frame):
    def __init__(self, parent, height=10, readonly=False, **options):
        super().__init__(parent)
        self.text = tk.Text(self, height=height, wrap="word", undo=not readonly,
                            font="TkTextFont", **options)
        palette = getattr(parent.winfo_toplevel(), "palette", None)
        if palette:
            theme.style_text(self.text, palette)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=bar.set)
        self.text.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.readonly = readonly
        if readonly:
            self.text.configure(state="disabled")

    def get(self) -> str:
        return self.text.get("1.0", "end-1c")

    def set(self, value: str) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", value)
        if self.readonly:
            self.text.configure(state="disabled")

    def append(self, value: str, tag: str | None = None) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", value, (tag,) if tag else ())
        self.text.see("end")
        if self.readonly:
            self.text.configure(state="disabled")

    def show_markdown(self, source: str) -> None:
        """Headings, **bold** and list items, the way a person reads them."""
        widget = self.text
        base = tkfont.nametofont("TkTextFont")
        family = base.actual("family")
        widget.tag_configure("h1", font=(family, 16, "bold"), spacing1=6, spacing3=6)
        widget.tag_configure("h2", font=(family, 12, "bold"), spacing1=8, spacing3=2)
        widget.tag_configure("b", font=(family, base.actual("size"), "bold"))
        widget.tag_configure("li", lmargin1=12, lmargin2=28)
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        for line in source.splitlines():
            tags: tuple[str, ...] = ()
            stripped = line.lstrip()
            if stripped.startswith("# "):
                line, tags = stripped[2:], ("h1",)
            elif stripped.startswith(("## ", "### ")):
                line, tags = stripped.split(" ", 1)[1], ("h2",)
            elif re.match(r"^(\d+\.|[-*])\s", stripped):
                tags = ("li",)
                if stripped[0] in "-*":
                    line = "•  " + stripped[2:]
            position = 0
            for match in _BOLD.finditer(line):
                widget.insert("end", line[position:match.start()], tags)
                widget.insert("end", match.group(1), tags + ("b",))
                position = match.end()
            widget.insert("end", line[position:] + "\n", tags)
        if self.readonly:
            widget.configure(state="disabled")


class Stepper(ttk.Frame):
    """Idea → Script → Build → Your approval → Scheduled → Public."""

    def __init__(self, parent):
        super().__init__(parent)
        self.labels = []
        for index, name in enumerate(STEPS):
            if index:
                ttk.Label(self, text="  ›  ", style="Muted.TLabel").pack(side="left")
            label = ttk.Label(self, text=f"{index + 1}  {name}", style="Muted.TLabel")
            label.pack(side="left")
            self.labels.append(label)

    def show(self, current: int, waiting_on_you: bool) -> None:
        for index, label in enumerate(self.labels):
            if index < current:
                label.configure(style="Good.TLabel", text=f"✓  {STEPS[index]}")
            elif index == current:
                label.configure(style="Current.TLabel",
                                text=f"●  {STEPS[index]}" + ("  (you)" if waiting_on_you else ""))
            else:
                label.configure(style="Muted.TLabel", text=f"{index + 1}  {STEPS[index]}")


def table(parent, columns: dict[str, int], height=12, stretch=("Title", "Idea", "Notes")):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    view = ttk.Treeview(frame, columns=list(columns), show="headings", height=height,
                        selectmode="browse")
    for name, width in columns.items():
        view.heading(name, text=name, command=lambda n=name: sort(view, n))
        view.column(name, width=width, anchor="w", stretch=name in stretch)
    bar = ttk.Scrollbar(frame, orient="vertical", command=view.yview)
    view.configure(yscrollcommand=bar.set)
    view.pack(side="left", fill="both", expand=True)
    bar.pack(side="right", fill="y")
    palette = getattr(parent.winfo_toplevel(), "palette", None)
    if palette:
        theme.tag_stages(view, palette)
    return view


def sort(view: ttk.Treeview, column: str) -> None:
    def key(item):
        value = view.set(item, column).replace(",", "").rstrip("%sx")
        try:
            return (0, float(value))
        except ValueError:
            return (1, value.lower())
    items = list(view.get_children(""))
    reverse = getattr(view, "_sorted", None) == column
    items.sort(key=key, reverse=reverse)
    for index, item in enumerate(items):
        view.move(item, "", index)
    view._sorted = None if reverse else column  # type: ignore[attr-defined]


def header(tab, title: str, subtitle: str) -> ttk.Frame:
    """Page title on the left; returns a frame on the right for the page's buttons."""
    row = ttk.Frame(tab)
    row.pack(fill="x", pady=(0, 12))
    words = ttk.Frame(row)
    words.pack(side="left")
    ttk.Label(words, text=title, style="Title.TLabel").pack(anchor="w")
    ttk.Label(words, text=subtitle, style="Subtitle.TLabel").pack(anchor="w")
    actions = ttk.Frame(row)
    actions.pack(side="right", anchor="s")
    return actions


class Sidebar(tk.Frame):
    """Windows 11 style navigation: icon, name, optional count badge; drives a notebook."""

    def __init__(self, parent, notebook: ttk.Notebook, names: list[str], palette,
                 subtitle: str = ""):
        super().__init__(parent, background=palette.sidebar, width=220)
        self.pack_propagate(False)
        self.palette = palette
        self.notebook = notebook
        self.items: dict[str, tuple[tk.Frame, tk.Label, tk.Label, tk.Label, tk.Frame]] = {}
        base = tkfont.nametofont("TkDefaultFont").actual("family")
        icons = theme.icon_font(self)
        tk.Label(self, text="Shorts Studio", background=palette.sidebar, foreground=palette.text,
                 font=(base, 14, "bold"), anchor="w").pack(fill="x", padx=20, pady=(22, 2))
        tk.Label(self, text=subtitle, background=palette.sidebar,
                 foreground=palette.muted, font=(base, 9), anchor="w").pack(fill="x", padx=20,
                                                                            pady=(0, 18))
        for index, name in enumerate(names):
            row = tk.Frame(self, background=palette.sidebar, cursor="hand2")
            row.pack(fill="x", padx=8, pady=1)
            marker = tk.Frame(row, width=3, background=palette.sidebar)
            marker.pack(side="left", fill="y", pady=8)
            icon = tk.Label(row, text=theme.ICONS.get(name, "•") if icons else "•",
                            font=(icons or base, 13), background=palette.sidebar,
                            foreground=palette.text, width=2)
            icon.pack(side="left", padx=(10, 6), pady=8)
            text = tk.Label(row, text=name, font=(base, 10), background=palette.sidebar,
                            foreground=palette.text, anchor="w")
            text.pack(side="left", fill="x", expand=True)
            badge = tk.Label(row, text="", font=(base, 8, "bold"), background=palette.accent,
                             foreground=palette.bg, padx=6)
            for widget in (row, icon, text, badge, marker):
                widget.bind("<Button-1>", lambda _e, i=index: notebook.select(i))
                widget.bind("<Enter>", lambda _e, n=name: self._hover(n, True))
                widget.bind("<Leave>", lambda _e, n=name: self._hover(n, False))
            self.items[name] = (row, icon, text, badge, marker)
        self.footer = tk.Label(self, text="", background=palette.sidebar, foreground=palette.muted,
                               font=(base, 9), anchor="w", justify="left", wraplength=190)
        self.footer.pack(side="bottom", fill="x", padx=20, pady=16)
        notebook.bind("<<NotebookTabChanged>>", lambda _e: self.refresh(), add="+")
        self.refresh()

    def current(self) -> str:
        names = list(self.items)
        index = self.notebook.index(self.notebook.select())
        return names[index] if index < len(names) else ""

    def _paint(self, name: str, colour: str, selected: bool) -> None:
        row, icon, text, badge, marker = self.items[name]
        for widget in (row, icon, text):
            widget.configure(background=colour)
        marker.configure(background=self.palette.accent if selected else colour)
        weight = "bold" if selected else "normal"
        family = tkfont.nametofont("TkDefaultFont").actual("family")
        text.configure(font=(family, 10, weight))

    def _hover(self, name: str, inside: bool) -> None:
        if name == self.current():
            return
        self._paint(name, self.palette.sidebar_hover if inside else self.palette.sidebar, False)

    def refresh(self) -> None:
        chosen = self.current()
        for name in self.items:
            selected = name == chosen
            self._paint(name, self.palette.sidebar_selected if selected else self.palette.sidebar,
                        selected)

    def badge(self, name: str, count: int) -> None:
        badge = self.items[name][3]
        if count:
            badge.configure(text=str(count))
            badge.pack(side="right", padx=(0, 12))
        else:
            badge.pack_forget()

    def status(self, text: str) -> None:
        self.footer.configure(text=text)
