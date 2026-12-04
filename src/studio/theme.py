"""Look and feel: the Sun Valley (Windows 11) ttk theme plus colours for plain tk widgets.

sv_ttk styles ttk widgets only, so Text, Listbox and Canvas get their colours here.
If sv_ttk is missing the app still runs with the default ttk look.
"""

from __future__ import annotations

import ctypes
import logging
import tkinter as tk
from dataclasses import dataclass
from tkinter import font as tkfont
from tkinter import ttk

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Palette:
    mode: str
    bg: str        # window background
    surface: str   # cards, text boxes
    text: str
    muted: str
    border: str
    accent: str
    good: str
    warn: str
    bad: str
    info: str
    chart_other: str
    selection: str
    sidebar: str = "#f3f3f3"
    sidebar_hover: str = "#eaeaea"
    sidebar_selected: str = "#e3e3e3"


LIGHT = Palette("light", bg="#fafafa", surface="#ffffff", text="#1c1c1c", muted="#5f6368",
                border="#e0e0e0", accent="#005fb8", good="#0f7b0f", warn="#9d5d00",
                bad="#c42b1c", info="#005fb8", chart_other="#c9ccd1", selection="#cce4f7",
                sidebar="#fafafa", sidebar_hover="#efefef", sidebar_selected="#e5ecf4")
DARK = Palette("dark", bg="#1c1c1c", surface="#2b2b2b", text="#ffffff", muted="#a6a6a6",
               border="#3d3d3d", accent="#60cdff", good="#6ccb5f", warn="#f2c14e",
               bad="#ff99a4", info="#60cdff", chart_other="#4a4a4a", selection="#264f78",
               sidebar="#1c1c1c", sidebar_hover="#272727", sidebar_selected="#2d333b")

# stage -> (colour name in the palette, short label)
STAGE_COLOURS = {
    "waiting for approval": "warn", "script ready": "warn", "building": "info",
    "writing script": "info", "making changes": "info", "approved": "good",
    "rejected": "muted", "stopped": "bad", "new": "muted",
    "Public": "good", "Scheduled": "info", "Private": "muted", "Unlisted": "muted",
}


ICON_FONT = "Segoe Fluent Icons"
ICONS = {"Videos": "\ue714", "Generate": "\ue945", "Approve": "\ue73e",
         "Insights": "\ue9d2", "Notes": "\ue70b", "Settings": "\ue713"}


def icon_font(root) -> str:
    families = tkfont.families(root)
    return next((name for name in (ICON_FONT, "Segoe MDL2 Assets") if name in families), "")


def system_mode() -> str:
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if light else "dark"
    except OSError:
        return "light"


def _dark_title_bar(root: tk.Tk, dark: bool) -> None:
    try:
        hwnd = int(root.wm_frame(), 16)
        value = ctypes.c_int(1 if dark else 0)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 10 20H1 and later)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value),
                                                   ctypes.sizeof(value))
    except Exception:
        pass


def apply(root: tk.Tk, mode: str) -> Palette:
    """Apply 'light', 'dark' or 'system'; returns the colours in use."""
    if mode == "system":
        mode = system_mode()
    palette = DARK if mode == "dark" else LIGHT
    try:
        import sv_ttk
        sv_ttk.set_theme(palette.mode, root)
    except Exception as error:  # the app must still open without the theme
        log.warning("Sun Valley theme not available: %s", error)
    family = "Segoe UI Variable Text" if "Segoe UI Variable Text" in tkfont.families(root) \
        else "Segoe UI"
    display = "Segoe UI Variable Display" if "Segoe UI Variable Display" in \
        tkfont.families(root) else "Segoe UI"
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        try:
            tkfont.nametofont(name).configure(family=family, size=10)
        except tk.TclError:
            pass
    _styles(root, palette, family, display)
    # sv_ttk finishes loading later and resets styles; apply them again then
    root.after_idle(lambda: _styles(root, palette, family, display))
    root.bind("<<ThemeChanged>>", lambda _e: _styles(root, palette, family, display), add="+")
    root.configure(background=palette.bg)
    _dark_title_bar(root, palette.mode == "dark")
    root.palette = palette  # type: ignore[attr-defined]
    return palette


def _styles(root: tk.Tk, palette: Palette, family: str, display: str) -> None:
    style = ttk.Style(root)
    style.configure("Treeview", rowheight=30)
    style.configure("Treeview.Heading", font=(family, 10, "bold"))
    style.configure("Title.TLabel", font=(display, 18, "bold"), foreground=palette.text)
    style.configure("Subtitle.TLabel", font=(family, 10), foreground=palette.muted)
    style.configure("Section.TLabel", font=(family, 11, "bold"), foreground=palette.text)
    style.configure("Muted.TLabel", foreground=palette.muted)
    style.configure("Big.TButton", font=(family, 10, "bold"))
    for colour in ("good", "warn", "bad", "info"):
        style.configure(f"{colour.title()}.TLabel", foreground=getattr(palette, colour))
    style.layout("Hidden.TNotebook.Tab", [])
    style.configure("Hidden.TNotebook", borderwidth=0, tabmargins=0)
    style.configure("CardValue.TLabel", font=(display, 20, "bold"), foreground=palette.text)
    style.configure("CardWarn.TLabel", font=(display, 20, "bold"), foreground=palette.warn)
    style.configure("CardLabel.TLabel", font=(family, 9), foreground=palette.muted)
    style.configure("Attention.TLabel", font=(family, 10, "bold"), foreground=palette.warn)
    style.configure("Current.TLabel", font=(family, 10, "bold"), foreground=palette.accent)
    style.configure("Good.TLabel", font=(family, 10), foreground=palette.good)


def style_text(widget: tk.Text | tk.Listbox, palette: Palette) -> None:
    options = dict(background=palette.surface, foreground=palette.text,
                   selectbackground=palette.selection, selectforeground=palette.text,
                   highlightthickness=1, highlightbackground=palette.border,
                   highlightcolor=palette.accent, borderwidth=0, relief="flat")
    if isinstance(widget, tk.Text):
        options.update(insertbackground=palette.text, padx=10, pady=8)
    widget.configure(**options)


def tag_stages(table: ttk.Treeview, palette: Palette) -> None:
    """Rows stay neutral; only rows that need the person stand out."""
    bold = tkfont.nametofont("TkDefaultFont").copy()
    bold.configure(weight="bold")
    table._bold_font = bold  # keep a reference, or Tk forgets the font
    table.tag_configure("needs", foreground=palette.warn, font=bold)
    table.tag_configure("muted", foreground=palette.muted)
    table.tag_configure("bad", foreground=palette.bad, font=bold)
    for stage, colour in STAGE_COLOURS.items():
        if colour in ("warn", "bad"):
            table.tag_configure(stage, foreground=getattr(palette, colour), font=bold)
        elif colour == "muted":
            table.tag_configure(stage, foreground=palette.muted)
