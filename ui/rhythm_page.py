"""Rhythm Practice page: studio-lit circular Groove Wheel & animated Strumming Hand pendulum,
BPM / Tap Tempo / meter / subdivision / swing / count-in / volume / chord / Speed Trainer controls,
an interactive 5-lane step sequencer, song rhythm extraction, Save As & JSON export, and the
Web Rhythm Packs & Import dialog (GTK4 port of maprisma-chords/flutter_app/lib/rhythm_page.dart,
laid out like ``ui/tuner_page.py``: one permanent vertical ScrolledWindow, size hysteresis between
the wide two-pane / full-page layout and the narrow stacked one).
"""
from __future__ import annotations

import os
import re
import stat
import sys
import threading
import time
from typing import Callable
from urllib.parse import urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from chords.rhythm import (  # noqa: E402
    CURATED_WEB_RHYTHM_PACKS,
    MAX_RHYTHM_BPM,
    MAX_RHYTHM_DOWNLOAD_BYTES,
    MAX_RHYTHM_NAME_CHARS,
    MAX_RHYTHM_SWING,
    MAX_RHYTHM_URL_CHARS,
    MIN_RHYTHM_BPM,
    MIN_RHYTHM_SWING,
    RhythmPreset,
    RhythmSource,
    StrumStroke,
    WebRhythmPack,
    export_preset_json,
    fetch_rhythm_presets_from_url,
    parse_rhythm_import_json,
)
from chords.files import atomic_private_write_bytes  # noqa: E402
from chords.song import TimeSignature  # noqa: E402
from ui import theme  # noqa: E402
from ui.app_look import (  # noqa: E402
    AppSpace,
    button,
    clear,
    css,
    guard_text_field,
    icon,
    label,
    scrolled,
    set_button_label,
    window_header,
)
from ui.core_bridge import tr, trf  # noqa: E402
from ui.labels import style_label  # noqa: E402
from ui.model import spawn  # noqa: E402
from ui.rhythm_painter import (  # noqa: E402
    RhythmMiniStripWidget,
    RhythmStageWidget,
    rhythm_absolute_step,
)

__all__ = ["RhythmPage", "show_web_rhythm_packs_dialog"]

#: the sequencer lanes, top to bottom
LANES = ("strum", "kick", "snare", "hat", "click")
#: steps per beat offered by the subdivision selector (1 quarter, 2 eighths, 3 triplets, 4 sixteenths)
SUBDIVISIONS = (1, 2, 3, 4)
#: pattern lengths offered by the bars selector
BAR_CHOICES = (1, 2)
COUNT_IN_CHOICES = (0, 1, 2)
RAMP_EVERY_CHOICES = (2, 4, 8)
RAMP_STEP_CHOICES = (2, 4, 5, 10)
#: Tap Tempo: taps further apart than this start a new measurement
TAP_RESET_MS = 2500.0
TAP_MIN_MS = 150.0
TAP_MAX_TAPS = 5


def _lane_label(lane: str) -> str:
    return {
        "strum": tr("Strum"),
        "kick": tr("Kick"),
        "snare": tr("Snare"),
        "hat": tr("Hi-Hat"),
        "click": tr("Click"),
    }[lane]


def _bpm_text(bpm: float) -> str:
    return trf("{0} BPM", [int(round(bpm))])


def _preset_choice_label(p: RhythmPreset) -> str:
    return f"{p.name} ({p.time_signature_label} · {_bpm_text(p.bpm)})"


def _step_header_label(index: int, per_bar: int, sub: int) -> str:
    in_bar = index % max(1, per_bar)
    beat = in_bar // max(1, sub) + 1
    sub_idx = in_bar % max(1, sub)
    if sub <= 1:
        return str(beat)
    if sub == 2:
        return str(beat) if sub_idx == 0 else "&"
    if sub == 3:
        return str(beat) if sub_idx == 0 else ("&" if sub_idx == 1 else "a")
    return str(beat) if sub_idx == 0 else ("e" if sub_idx == 1 else ("&" if sub_idx == 2 else "a"))


def _cycle_step(step, lane: str):
    """The next value of one lane of ``step`` (click order of the sequencer pads) and the preview
    sound it makes (None for silence)."""
    if lane == "strum":
        nxt, preview = {
            StrumStroke.REST: (StrumStroke.DOWN, "strum_d"),
            StrumStroke.DOWN: (StrumStroke.UP, "strum_u"),
            StrumStroke.UP: (StrumStroke.MUTE, "strum_x"),
            StrumStroke.MUTE: (StrumStroke.REST, None),
        }[step.strum]
        return step.copy_with(strum=nxt), preview
    if lane in ("kick", "snare"):
        cur = getattr(step, lane)
        nxt = 0.85 if cur < 0.1 else (1.0 if cur < 0.95 else 0.0)
    elif lane == "hat":
        cur = step.hat
        nxt = 0.55 if cur < 0.1 else (0.90 if cur < 0.80 else 0.0)
    elif lane == "click":
        cur = step.click
        nxt = 0.65 if cur < 0.1 else (1.0 if cur < 0.90 else 0.0)
    else:
        return step, None
    return step.copy_with(**{lane: nxt}), (lane if nxt > 0 else None)


def _pad_state(step, lane: str) -> tuple[str, str]:
    """(glyph, css level) of one sequencer pad: level is '', 'soft' or 'full' (strum: 'd'/'u'/'x')."""
    if lane == "strum":
        s = step.strum
        if s is StrumStroke.DOWN:
            return "D", "d"
        if s is StrumStroke.UP:
            return "U", "u"
        if s is StrumStroke.MUTE:
            return "X", "x"
        return "", ""
    v = float(getattr(step, lane))
    if v <= 0.05:
        return "", ""
    if lane in ("kick", "snare"):
        return ("●", "full") if v >= 0.95 else ("•", "soft")
    if lane == "hat":
        return ("×", "full") if v >= 0.80 else ("·", "soft")
    return ("!", "full") if v >= 0.90 else ("·", "soft")


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name or "").strip("-").lower()
    return s[:48] or "rhythm"


def _is_test_or_headless() -> bool:
    env = os.environ
    return bool(env.get("OMARCHY_CHORDS_TEST") or env.get("CHORDS_OFFSCREEN") == "1"
                or env.get("CHORDS_NO_ANIMATION"))


class _TooLarge(Exception):
    pass


def read_regular_file_capped(path: str, max_bytes: int = MAX_RHYTHM_DOWNLOAD_BYTES) -> str:
    """Reads a small UTF-8 text file without following a symlink at ``path``, refusing anything
    that is not a regular file (FIFOs, devices, directories) and anything over ``max_bytes``.

    Raises ``_TooLarge``, ``OSError`` (unreadable / symlink / not a regular file) or
    ``UnicodeDecodeError``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        if st.st_size > max_bytes:
            raise _TooLarge(path)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _TooLarge(path)
            chunks.append(chunk)
            if total == max_bytes + 1:
                break
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="strict")


# --- page-local stylesheet (sequencer pads, running Play button) ----------------------------------
_CSS_PROVIDER: Gtk.CssProvider | None = None
_CSS_USERS = 0


def _rhythm_css() -> str:
    sc = theme.color_scheme()
    pr, on_pr = sc["primary"], sc["on_primary"]
    at = sc.get("primary_text", pr)
    run, warm, fresh = sc["running"], sc["update"], sc["fresh"]
    on_run = theme.on_color(run)
    on_warm = theme.on_color(warm)
    on_fresh = theme.on_color(fresh)
    cont, high, outline = sc["surface_container"], sc["surface_container_high"], sc["outline_variant"]
    fg, dim, err = sc["on_surface"], sc["on_surface_variant"], sc["error"]
    on_dim = theme.on_color(dim)
    return f"""
.chords-root button.rhythm-pad {{ min-width: 24px; min-height: 24px; padding: 0; margin: 0;
    border-radius: 5px; background: {cont}; border: 1px solid alpha({outline}, 0.55); color: {dim};
    font-size: 11px; font-weight: 800; }}
.chords-root button.rhythm-pad.rhythm-beat {{ background: {high}; }}
.chords-root button.rhythm-pad:hover {{ border-color: {pr}; }}
.chords-root button.rhythm-pad:focus-visible {{ outline: 2px solid {pr}; outline-offset: 1px; }}
.chords-root button.rhythm-pad.rhythm-active {{ border: 2px solid {run}; }}
.chords-root button.rhythm-pad.rhythm-lane-strum.rhythm-lvl-d {{ background: alpha({pr}, 0.9); color: {on_pr}; }}
.chords-root button.rhythm-pad.rhythm-lane-strum.rhythm-lvl-u {{ background: alpha({run}, 0.9); color: {on_run}; }}
.chords-root button.rhythm-pad.rhythm-lane-strum.rhythm-lvl-x {{ background: alpha({warm}, 0.9); color: {on_warm}; }}
.chords-root button.rhythm-pad.rhythm-lane-kick.rhythm-lvl-soft {{ background: alpha({pr}, 0.55); color: {on_pr}; }}
.chords-root button.rhythm-pad.rhythm-lane-kick.rhythm-lvl-full {{ background: alpha({pr}, 0.92); color: {on_pr}; }}
.chords-root button.rhythm-pad.rhythm-lane-snare.rhythm-lvl-soft {{ background: alpha({warm}, 0.55); color: {on_warm}; }}
.chords-root button.rhythm-pad.rhythm-lane-snare.rhythm-lvl-full {{ background: alpha({warm}, 0.92); color: {on_warm}; }}
.chords-root button.rhythm-pad.rhythm-lane-hat.rhythm-lvl-soft {{ background: alpha({dim}, 0.45); color: {fg}; }}
.chords-root button.rhythm-pad.rhythm-lane-hat.rhythm-lvl-full {{ background: alpha({dim}, 0.8); color: {on_dim}; }}
.chords-root button.rhythm-pad.rhythm-lane-click.rhythm-lvl-soft {{ background: alpha({fresh}, 0.5); color: {on_fresh}; }}
.chords-root button.rhythm-pad.rhythm-lane-click.rhythm-lvl-full {{ background: alpha({fresh}, 0.9); color: {on_fresh}; }}
.chords-root button.rhythm-pad.rhythm-muted {{ opacity: 0.4; }}
.rhythm-head {{ border-radius: 5px; padding: 1px 0; font-size: 11px; color: {dim}; }}
.rhythm-head.rhythm-beat {{ color: {fg}; font-weight: 800; }}
.rhythm-head.rhythm-downbeat {{ background: alpha({pr}, 0.14); color: {at}; font-weight: 800; }}
.rhythm-head.rhythm-active {{ background: {run}; color: {on_run}; }}
.rhythm-head.rhythm-active.rhythm-downbeat {{ background: {warm}; color: {on_warm}; }}
.rhythm-lane-name.rhythm-muted {{ color: alpha({dim}, 0.5); text-decoration: line-through; }}
.chords-root button.rhythm-mute.rhythm-muted, .chords-root button.rhythm-mute.rhythm-muted image {{ color: {err}; }}
.chords-root button.chords-filled.rhythm-running {{ background: {run}; color: {on_run}; }}
.chords-card.rhythm-stage-playing {{ border-color: alpha({run}, 0.6); }}
.rhythm-bpm {{ font-size: 30px; font-weight: 900; font-family: monospace; }}
.rhythm-bpm.rhythm-running-text {{ color: {run}; }}
"""


def _css_acquire() -> None:
    global _CSS_PROVIDER, _CSS_USERS
    _CSS_USERS += 1
    display = Gdk.Display.get_default()
    if display is None:
        return
    if _CSS_PROVIDER is None:
        _CSS_PROVIDER = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(display, _CSS_PROVIDER,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_reload()


def _css_reload(*_a) -> None:
    if _CSS_PROVIDER is None:
        return
    try:
        _CSS_PROVIDER.load_from_string(_rhythm_css())
    except Exception as e:  # noqa: BLE001 - an odd palette must not stop the page
        print(f"chords: rhythm css: {e!r}", file=sys.stderr)


def _css_release() -> None:
    global _CSS_USERS
    _CSS_USERS = max(0, _CSS_USERS - 1)


# --- small widget helpers ---------------------------------------------------------------------------
class _SizeBox(Gtk.Box):
    """Container reporting its allocated (width, height) after layout.

    The ``size_allocate`` override is not reached on every PyGObject/GTK build, so the frame
    clock's ``layout`` phase (connected while realized) reports size changes too."""

    def __init__(self, on_size, **kw):
        super().__init__(**kw)
        self._on_size = on_size
        self._last = (-1, -1)
        self._clock = None
        self._clock_id = 0
        self.connect("realize", self._on_realize)
        self._unrealize_id = self.connect("unrealize", self._on_unrealize)

    def do_size_allocate(self, width, height, baseline):
        Gtk.Box.do_size_allocate(self, width, height, baseline)
        self._report(width, height)

    def _report(self, width: int, height: int) -> None:
        if (width, height) != self._last and width > 0 and height > 0:
            self._last = (width, height)
            self._on_size(width, height)

    def _on_realize(self, _w) -> None:
        clock = self.get_frame_clock()
        if clock is not None and not self._clock_id:
            self._clock = clock
            self._clock_id = clock.connect("layout", lambda *_a: self._report(self.get_width(), self.get_height()))

    def _on_unrealize(self, _w) -> None:
        self.release_clock()

    def release_clock(self) -> None:
        if self._clock is not None and self._clock_id:
            self._clock.disconnect(self._clock_id)
        self._clock = None
        self._clock_id = 0


def _disable_flow_child_focus(flow: Gtk.FlowBox) -> None:
    child = flow.get_first_child()
    while child is not None:
        child.set_focusable(False)
        child = child.get_next_sibling()


def _flow(*children: Gtk.Widget, spacing: int = AppSpace.sm, max_per_line: int = 12) -> Gtk.FlowBox:
    f = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                    column_spacing=spacing, row_spacing=AppSpace.xs)
    f.set_max_children_per_line(max_per_line)
    f.set_activate_on_single_click(False)
    for c in children:
        f.append(c)
    _disable_flow_child_focus(f)
    return f


def _ellipsizing_dropdown(choices: list[tuple[object, str]], value, on_changed, *, max_chars: int = 30,
                          name: str | None = None) -> Gtk.DropDown:
    """A drop-down over (value, label) pairs whose closed button ellipsizes long labels (the open
    list shows them in full); ``on_changed(value)`` only for user picks (``dd.ready``)."""
    labels = [c[1] for c in choices]
    values = [c[0] for c in choices]
    dd = Gtk.DropDown.new_from_strings(labels)

    def setup(_f, item, ellipsize):
        lbl = Gtk.Label(xalign=0.0, use_markup=False)
        if ellipsize:
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_max_width_chars(max_chars)
            lbl.set_width_chars(min(8, max_chars))
        item.set_child(lbl)

    def bind(_f, item):
        obj = item.get_item()
        child = item.get_child()
        if obj is not None and isinstance(child, Gtk.Label):
            child.set_label(obj.get_string())

    button_factory = Gtk.SignalListItemFactory()
    button_factory.connect("setup", setup, True)
    button_factory.connect("bind", bind)
    list_factory = Gtk.SignalListItemFactory()
    list_factory.connect("setup", setup, False)
    list_factory.connect("bind", bind)
    dd.set_factory(button_factory)
    dd.set_list_factory(list_factory)
    dd.values = values
    dd.ready = False
    if value in values:
        dd.set_selected(values.index(value))
    elif values:
        dd.set_selected(0)
    dd.ready = True
    if name:
        dd.set_name(name)

    def changed(w, _p):
        if not getattr(w, "ready", False):
            return
        i = w.get_selected()
        if 0 <= i < len(values):
            on_changed(values[i])
    dd.connect("notify::selected", changed)
    return dd


def _select_quietly(dd: Gtk.DropDown | None, value) -> bool:
    """Selects ``value`` without calling the drop-down's handler; False when it is not offered."""
    if dd is None:
        return False
    vals = getattr(dd, "values", ())
    if value not in vals:
        return False
    idx = vals.index(value)
    if dd.get_selected() != idx:
        dd.ready = False
        dd.set_selected(idx)
        dd.ready = True
    return True


def _segmented(options: list[tuple[object, str]], on_pick, *, name_prefix: str,
               tooltip: str | None = None) -> tuple[Gtk.Box, dict]:
    box = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
    box.add_css_class("linked")
    buttons: dict = {}
    for value, text in options:
        b = button(text, kind="outlined", on_click=lambda v=value: on_pick(v))
        b.set_name(f"{name_prefix}-{value}")
        if tooltip:
            b.set_tooltip_text(tooltip)
        box.append(b)
        buttons[value] = b
    return box, buttons


def _set_segment(buttons: dict, value) -> None:
    for v, b in buttons.items():
        if v == value:
            b.add_css_class("chords-filled")
            b.remove_css_class("chords-outlined")
        else:
            b.remove_css_class("chords-filled")
            b.add_css_class("chords-outlined")


def _button_text(btn: Gtk.Button) -> str:
    child = btn.get_child()
    if isinstance(child, Gtk.Label):
        return child.get_label()
    w = child.get_first_child() if child is not None else None
    while w is not None:
        if isinstance(w, Gtk.Label):
            return w.get_label()
        w = w.get_next_sibling()
    return ""


def _relabel(btn: Gtk.Button, text: str | None, icon_name: str | None) -> None:
    """Replaces a button's icon + text only when they change (a new child re-lays out the row)."""
    want = (text, icon_name)
    if getattr(btn, "_rhythm_label", None) == want:
        return
    btn._rhythm_label = want
    set_button_label(btn, text, icon_name)


def _set_classes(widget: Gtk.Widget, on: dict[str, bool]) -> None:
    for cls, want in on.items():
        if want:
            widget.add_css_class(cls)
        else:
            widget.remove_css_class(cls)


def _focus_is_text(widget: Gtk.Widget | None) -> bool:
    w = widget
    while w is not None:
        if isinstance(w, (Gtk.Text, Gtk.Entry, Gtk.TextView, Gtk.SpinButton, Gtk.SearchEntry, Gtk.Editable)):
            return True
        w = w.get_parent()
    return False


def write_export_file(path: str, data: bytes) -> None:
    """Writes an export to ``path``, which the file chooser (portal) picked and whose overwrite the
    user confirmed there. An existing entry must be this user's own regular file with a single link
    (no symlink, FIFO, device, directory, hard link or another account's file); the bytes go to a
    new 0600 temp file next to it (``O_EXCL|O_NOFOLLOW``, every byte written, fsynced) that is then
    renamed over ``path`` — never truncated or written in place."""
    if not path or path.endswith(os.sep):
        raise IsADirectoryError(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        if st.st_uid != os.getuid() or st.st_nlink != 1:
            raise PermissionError(f"refusing to replace {path}")
    if not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        raise FileNotFoundError(path)
    atomic_private_write_bytes(path, bytes(data))


def _modal_window(parent: Gtk.Window | None, title: str, *, width: int, height: int = -1) -> Gtk.Window:
    win = Gtk.Window(title=title, modal=True)
    if parent is not None:
        win.set_transient_for(parent)
    win.set_default_size(width, height)
    win.add_css_class("chords-window")
    win.set_destroy_with_parent(True)
    # like the main window: a text field that gets focus here is guarded (bounded paste, no drop
    # target of its own) even when it was not guarded where it was made
    win.connect("notify::focus-widget", _guard_focused_text)
    return win


def _guard_focused_text(win: Gtk.Window, _pspec=None) -> None:
    w = win.get_focus()
    if isinstance(w, (Gtk.Text, Gtk.TextView)):
        guard_text_field(w)


def _add_escape(win: Gtk.Window, on_escape: Callable[[], None]) -> None:
    keys = Gtk.EventControllerKey()

    def pressed(_c, keyval, _code, _state):
        if keyval == Gdk.KEY_Escape:
            on_escape()
            return True
        return False
    keys.connect("key-pressed", pressed)
    win.add_controller(keys)


# =====================================================================================================
# Rhythm Practice page
# =====================================================================================================
class RhythmPage(Gtk.Box):
    """Interactive Rhythm Practice page (groove stage, transport, step sequencer)."""

    WIDE_ENTER = 860
    WIDE_EXIT = 800
    FILL_HEIGHT = 600

    def __init__(self, model, *, on_back: Callable[[], None] | None = None,
                 on_ask_ai_rhythm: Callable[[], None] | None = None,
                 now: Callable[[], float] | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self.model = model
        #: ChordsHome hosts pages through `.widget`
        self.widget = self
        self.set_name("rhythm-page")
        self._on_back = on_back
        self._on_ask_ai_rhythm = on_ask_ai_rhythm
        self._now = now or time.monotonic
        self._tap_times: list[float] = []
        self._disposed = False
        self._hidden = False
        self._subscribed = False
        self._wide = False
        self._fill_page = False
        self._tick_id = 0
        self._last_frame_us = 0
        self._layout_idle_id = 0
        self._sync_idle_id = 0
        self._updating = False
        self._ramp_last_bars = 4
        self._preset_dd: Gtk.DropDown | None = None
        self._preset_key: tuple | None = None
        self._meter_dd: Gtk.DropDown | None = None
        self._meter_key: tuple | None = None
        self._chord_dd: Gtk.DropDown | None = None
        self._chord_key: tuple | None = None
        self._kit_dd: Gtk.DropDown | None = None
        self._kit_key: tuple | None = None
        self._grid_key: tuple | None = None
        self._head_cells: list[Gtk.Label] = []
        self._pads: dict[str, list[Gtk.Button]] = {}
        self._pad_state: dict[tuple[str, int], tuple] = {}
        self._mute_buttons: dict[str, Gtk.Button] = {}
        self._lane_names: dict[str, Gtk.Label] = {}
        self._active_col = -1
        self.save_dialog: Gtk.Window | None = None
        self.save_entry: Gtk.Entry | None = None
        self.packs_dialog: Gtk.Window | None = None

        _css_acquire()
        self._theme_cb = self._on_theme_changed
        theme.on_change(self._theme_cb)

        # --- header: Back, title, live subtitle, Save / Save As, Export ------------------------
        self._save_btn = button(tr("Save As"), "document-save-as-symbolic", kind="outlined",
                                on_click=self._on_save_clicked)
        self._save_btn.set_name("rhythm-save-btn")
        self._export_btn = button(tr("Export"), "document-send-symbolic", kind="outlined",
                                  on_click=self._on_export_clicked)
        self._export_btn.set_name("rhythm-export-btn")
        self._header = window_header(tr("Rhythm"), actions=(self._save_btn, self._export_btn),
                                     on_back=self._back)
        self._header.back_button.set_visible(on_back is not None)
        self._subtitle_lbl = self._add_subtitle(self._header)
        self.append(self._header)

        # --- toolbar: preset selector + quick actions (wraps on narrow windows) ------------------
        self._preset_wrap = Gtk.Box(valign=Gtk.Align.CENTER)
        self._ask_btn = button(tr("Ask AI"), "starred-symbolic", kind="outlined",
                               on_click=self._ask_ai, tooltip=tr("Create with Ask AI"))
        self._ask_btn.set_name("rhythm-ask-ai")
        self._ask_btn.set_sensitive(on_ask_ai_rhythm is not None)
        self._web_btn = button(tr("Web Packs & Import"), "folder-download-symbolic", kind="outlined",
                               on_click=self._open_web_packs)
        self._web_btn.set_name("rhythm-web-packs")
        self._extract_btn = button(tr("Extract from song"), "audio-x-generic-symbolic", kind="outlined",
                                   on_click=self._extract_from_song, tooltip=tr("Extract rhythm preset"))
        self._extract_btn.set_name("rhythm-extract-song")
        self._toolbar = _flow(self._preset_wrap, self._ask_btn, self._web_btn, self._extract_btn)

        # --- error banner ---------------------------------------------------------------------
        # (vertical: a wrapping label beside an icon in a horizontal box trips GTK's
        # height-for-width "min > natural" warning)
        self._error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._error_box.add_css_class("chords-card-error")
        self._error_box.set_name("rhythm-error")
        self._error_lbl = label("", "chords-small", wrap=True)
        self._error_box.append(self._error_lbl)
        self._error_box.set_visible(False)

        self._build_stage_card()
        self._build_transport_card()
        self._build_sequencer_card()

        self._panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=AppSpace.md,
                              hexpand=True, vexpand=True)
        self._panes.append(self._stage_card)
        self._panes.append(self._transport_card)

        self._inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, hexpand=True,
                              vexpand=True, margin_start=AppSpace.lg, margin_end=AppSpace.lg,
                              margin_top=AppSpace.md, margin_bottom=AppSpace.lg)
        self._inner.append(self._toolbar)
        self._inner.append(self._error_box)
        self._inner.append(self._panes)
        self._inner.append(self._seq_card)
        # One permanent vertical-only ScrolledWindow: resizing never reparents or steals focus, and
        # short windows scroll cleanly instead of overflowing.
        self._scroller = scrolled(self._inner)
        self._scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._body = _SizeBox(self._schedule_layout_check, orientation=Gtk.Orientation.VERTICAL,
                              hexpand=True, vexpand=True)
        self._body.append(self._scroller)
        self.append(self._body)
        # Start compact: the two-pane layout's minimum width must never widen a narrow window
        # (a homogeneous Gtk.Stack measures every page); the first allocation widens it.
        self._apply_layout_mode(wide=False)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        keys.connect("key-pressed", lambda _c, kv, _code, st: self.on_key(kv, st))
        self.add_controller(keys)

        self._subscribe()
        self._sync()
        self._on_rhythm()

    # --- construction ---------------------------------------------------------------------------
    @staticmethod
    def _add_subtitle(header: Gtk.Box) -> Gtk.Label | None:
        row = header.get_first_child()
        heading = row.get_first_child() if isinstance(row, Gtk.Box) else None
        if not isinstance(heading, Gtk.Box):
            return None
        lbl = label("", "chords-subtitle chords-small", ellipsize=True)
        lbl.set_name("rhythm-subtitle")
        heading.append(lbl)
        return lbl

    def _build_stage_card(self) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True, vexpand=True)
        card.add_css_class("chords-card")
        hdr = Gtk.Box(spacing=AppSpace.xs, margin_start=AppSpace.md, margin_end=AppSpace.md,
                      margin_top=AppSpace.sm)
        hdr.append(icon("media-playlist-repeat-symbolic", 16))
        self._stage_title = label("", "chords-strong", ellipsize=True)
        self._stage_title.set_hexpand(True)
        self._stage_title.set_name("rhythm-stage-title")
        self._edited_lbl = label(tr("Edited"), "chords-count chords-count-accent")
        self._edited_lbl.set_name("rhythm-edited")
        self._style_lbl = label("", "chords-count")
        hdr.append(self._stage_title)
        hdr.append(self._edited_lbl)
        hdr.append(self._style_lbl)
        card.append(hdr)

        self._stage = RhythmStageWidget(preset=self.model.active_rhythm, min_height=240)
        self._stage.set_name("rhythm-stage")
        self._stage.set_margin_start(AppSpace.sm)
        self._stage.set_margin_end(AppSpace.sm)
        card.append(self._stage)

        self._desc_lbl = label("", "chords-dim chords-small", wrap=True, lines=2)
        self._desc_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._desc_lbl.set_margin_start(AppSpace.md)
        self._desc_lbl.set_margin_end(AppSpace.md)
        self._desc_lbl.set_margin_bottom(AppSpace.sm)
        card.append(self._desc_lbl)
        self._stage_card = card

    def _build_transport_card(self) -> None:
        m = self.model
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, hexpand=True)
        card.add_css_class("chords-card")
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, margin_start=AppSpace.md,
                       margin_end=AppSpace.md, margin_top=AppSpace.md, margin_bottom=AppSpace.md)
        card.append(body)

        # Play / Stop + big BPM readout + -/+ + Tap Tempo.
        self._play_btn = button(tr("Play"), "media-playback-start-symbolic", kind="filled",
                                on_click=self._toggle_play, tooltip=tr("Play (Space)"))
        self._play_btn.set_name("rhythm-play-btn")
        readout = Gtk.Box(spacing=AppSpace.xs, valign=Gtk.Align.CENTER)
        self._bpm_lbl = label("", "rhythm-bpm")
        self._bpm_lbl.set_name("rhythm-bpm-display")
        readout.append(self._bpm_lbl)
        bpm_unit = label("BPM", "chords-dim chords-small chords-strong")
        bpm_unit.set_valign(Gtk.Align.END)
        bpm_unit.set_margin_bottom(6)
        readout.append(bpm_unit)
        lead = Gtk.Box(spacing=AppSpace.md)
        lead.append(self._play_btn)
        lead.append(readout)

        self._bpm_minus = button(None, "list-remove-symbolic", kind="icon", tooltip=tr("Slower"),
                                 on_click=lambda: self.model.set_rhythm_bpm(round(self.model.rhythm_bpm) - 1))
        self._bpm_minus.set_name("rhythm-bpm-minus")
        self._bpm_plus = button(None, "list-add-symbolic", kind="icon", tooltip=tr("Faster"),
                                on_click=lambda: self.model.set_rhythm_bpm(round(self.model.rhythm_bpm) + 1))
        self._bpm_plus.set_name("rhythm-bpm-plus")
        self._tap_btn = button(tr("Tap"), "input-touchpad-symbolic", kind="tonal",
                               on_click=self.tap_tempo, tooltip=f"{tr('Tap')} (T)")
        self._tap_btn.set_name("rhythm-tap-tempo")
        trail = Gtk.Box(spacing=AppSpace.xs, valign=Gtk.Align.CENTER)
        trail.append(self._bpm_minus)
        trail.append(self._bpm_plus)
        trail.append(self._tap_btn)
        body.append(_flow(lead, trail, spacing=AppSpace.md))

        self._bpm_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, MIN_RHYTHM_BPM, MAX_RHYTHM_BPM, 1)
        self._bpm_scale.set_draw_value(False)
        self._bpm_scale.set_hexpand(True)
        self._bpm_scale.set_name("rhythm-bpm-slider")
        self._bpm_scale.set_increments(1, 10)
        self._bpm_scale.connect("value-changed", self._on_bpm_scale)
        body.append(self._bpm_scale)

        grid = Gtk.Grid(column_spacing=AppSpace.md, row_spacing=AppSpace.sm)
        row = 0

        def add_row(head: Gtk.Widget, control: Gtk.Widget) -> None:
            nonlocal row
            head.set_valign(Gtk.Align.CENTER)
            control.set_hexpand(True)
            control.set_valign(Gtk.Align.CENTER)
            grid.attach(head, 0, row, 1, 1)
            grid.attach(control, 1, row, 1, 1)
            row += 1

        def head(text: str) -> Gtk.Label:
            return label(text, "chords-small chords-dim chords-strong")

        # Meter, subdivision and pattern length.
        self._meter_wrap = Gtk.Box(valign=Gtk.Align.CENTER)
        self._meter_wrap.set_tooltip_text(tr("Time signature"))
        self._sub_box, self._sub_buttons = _segmented(
            [(s, f"{s}×") for s in SUBDIVISIONS], lambda v: self.model.set_rhythm_subdivision(v),
            name_prefix="rhythm-sub")
        self._bars_box, self._bars_buttons = _segmented(
            [(1, f"1 {tr('bar')}"), (2, f"2 {tr('bars')}")], lambda v: self.model.set_rhythm_bars(v),
            name_prefix="rhythm-bars")
        add_row(head(tr("Time signature")), _flow(self._meter_wrap, self._sub_box, self._bars_box))

        # Swing.
        swing_row = Gtk.Box(spacing=AppSpace.sm)
        self._swing_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, MIN_RHYTHM_SWING,
                                                     MAX_RHYTHM_SWING, 0.02)
        self._swing_scale.set_draw_value(False)
        self._swing_scale.set_hexpand(True)
        self._swing_scale.set_name("rhythm-swing-slider")
        self._swing_scale.connect("value-changed", self._on_swing_scale)
        self._swing_lbl = label("", "chords-small chords-mono")
        self._swing_lbl.set_width_chars(4)
        self._swing_lbl.set_name("rhythm-swing-value")
        swing_row.append(self._swing_scale)
        swing_row.append(self._swing_lbl)
        add_row(head(tr("Swing")), swing_row)

        # Count-in.
        self._count_box, self._count_buttons = _segmented(
            [(n, str(n)) for n in COUNT_IN_CHOICES], lambda v: self.model.set_rhythm_count_in_bars(v),
            name_prefix="rhythm-count-in", tooltip=tr("Count one bar in before playing"))
        count_row = Gtk.Box(spacing=AppSpace.sm)
        count_row.append(self._count_box)
        self._count_lbl = label("", "chords-small chords-dim")
        count_row.append(self._count_lbl)
        add_row(head(tr("Count-in")), count_row)

        # Volume (icon head: every language reads a speaker).
        vol_row = Gtk.Box(spacing=AppSpace.sm)
        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.05)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_hexpand(True)
        self._vol_scale.set_name("rhythm-volume-slider")
        self._vol_scale.connect("value-changed", self._on_volume_scale)
        self._vol_lbl = label("", "chords-small chords-mono")
        self._vol_lbl.set_width_chars(4)
        vol_row.append(self._vol_scale)
        vol_row.append(self._vol_lbl)
        add_row(icon("audio-volume-high-symbolic", 16), vol_row)

        # Strum chord.
        self._chord_wrap = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
        add_row(head(tr("Chords")), self._chord_wrap)

        # Percussion kit.
        self._kit_wrap = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
        add_row(head(tr("Percussion")), self._kit_wrap)

        # Speed Trainer (tempo ramp).
        self._ramp_switch = Gtk.Switch(valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
        self._ramp_switch.set_name("rhythm-ramp-switch")
        self._ramp_switch.connect("notify::active", self._on_ramp_switch)
        add_row(head(tr("Speed Trainer")), self._ramp_switch)
        body.append(grid)

        self._ramp_every_box, self._ramp_every_buttons = _segmented(
            [(n, trf("/ {0} bars", [n])) for n in RAMP_EVERY_CHOICES],
            lambda v: self._set_ramp(bars=v), name_prefix="rhythm-ramp-every")
        self._ramp_step_box, self._ramp_step_buttons = _segmented(
            [(n, f"+{n}") for n in RAMP_STEP_CHOICES], lambda v: self._set_ramp(step=v),
            name_prefix="rhythm-ramp-step")
        step_wrap = Gtk.Box(spacing=AppSpace.xs, valign=Gtk.Align.CENTER)
        step_wrap.append(self._ramp_step_box)
        step_wrap.append(label("BPM", "chords-small chords-dim"))
        max_wrap = Gtk.Box(spacing=AppSpace.xs, valign=Gtk.Align.CENTER)
        max_wrap.append(label(f"{tr('Max')} →", "chords-small chords-dim"))
        self._ramp_max_spin = Gtk.SpinButton.new_with_range(MIN_RHYTHM_BPM, MAX_RHYTHM_BPM, 5)
        self._ramp_max_spin.set_digits(0)
        self._ramp_max_spin.set_numeric(True)
        self._ramp_max_spin.set_name("rhythm-ramp-max")
        guard_text_field(self._ramp_max_spin, max_chars=3)
        self._ramp_max_spin.connect("value-changed", self._on_ramp_max)
        max_wrap.append(self._ramp_max_spin)
        max_wrap.append(label("BPM", "chords-small chords-dim"))
        self._ramp_controls = _flow(self._ramp_every_box, step_wrap, max_wrap)
        self._ramp_controls.set_name("rhythm-ramp-controls")
        self._ramp_controls.add_css_class("chords-card-accent")
        body.append(self._ramp_controls)
        self._transport_card = card

    def _build_sequencer_card(self) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, hexpand=True)
        card.add_css_class("chords-card")
        card.set_name("rhythm-sequencer")
        hdr = Gtk.Box(spacing=AppSpace.sm, margin_start=AppSpace.md, margin_end=AppSpace.md,
                      margin_top=AppSpace.sm)
        hdr.append(icon("view-grid-symbolic", 16))
        hdr.append(label(tr("Step Sequencer"), "chords-strong"))
        self._seq_summary = label("", "chords-dim chords-small chords-mono", ellipsize=True)
        self._seq_summary.set_hexpand(True)
        hdr.append(self._seq_summary)
        card.append(hdr)

        body = Gtk.Box(spacing=AppSpace.sm, margin_start=AppSpace.md, margin_end=AppSpace.md,
                       margin_bottom=AppSpace.md)
        # Fixed lane names + mute buttons at the left; the step grid scrolls sideways when it must.
        self._lane_col = Gtk.Grid(row_spacing=4, column_spacing=2)
        self._lane_col.set_size_request(104, -1)
        body.append(self._lane_col)
        self._steps_grid = Gtk.Grid(row_spacing=4, column_spacing=3, column_homogeneous=True, hexpand=True)
        self._steps_scroller = Gtk.ScrolledWindow(hexpand=True, vexpand=False)
        self._steps_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._steps_scroller.set_propagate_natural_height(True)
        self._steps_scroller.set_child(self._steps_grid)
        body.append(self._steps_scroller)
        card.append(body)
        self._seq_card = card

    # --- layout -----------------------------------------------------------------------------------
    def _apply_layout_mode(self, *, wide: bool, fill: bool | None = None) -> None:
        self._wide = wide
        self._fill_page = wide if fill is None else (wide and fill)
        if wide:
            self._panes.set_orientation(Gtk.Orientation.HORIZONTAL)
            # equal columns: the transport card's wrapping rows otherwise claim their natural width
            # (squeezing the stage) and make the row's height-for-width inconsistent
            self._panes.set_homogeneous(True)
            self._transport_card.set_size_request(340, -1)
            self._stage.set_content_height(300 if self._fill_page else 270)
            self._stage.set_vexpand(self._fill_page)
            self._stage_card.set_vexpand(self._fill_page)
            self._panes.set_vexpand(self._fill_page)
            self._inner.set_vexpand(self._fill_page)
        else:
            self._panes.set_orientation(Gtk.Orientation.VERTICAL)
            self._panes.set_homogeneous(False)
            self._transport_card.set_size_request(-1, -1)
            self._stage.set_content_height(240)
            self._stage.set_vexpand(False)
            self._stage_card.set_vexpand(False)
            self._panes.set_vexpand(False)
            self._inner.set_vexpand(False)

    def _schedule_layout_check(self, _w: int, _h: int) -> None:
        if self._disposed or self._layout_idle_id:
            return
        self._layout_idle_id = GLib.idle_add(self._check_layout_mode)

    def _check_layout_mode(self) -> bool:
        self._layout_idle_id = 0
        if self._disposed:
            return GLib.SOURCE_REMOVE
        w, h = self._body.get_width(), self._body.get_height()
        if w <= 0 or h <= 0:
            return GLib.SOURCE_REMOVE
        want_wide, want_fill = self.layout_for(w, h)
        if want_wide != self._wide or want_fill != self._fill_page:
            self._apply_layout_mode(wide=want_wide, fill=want_fill)
        return GLib.SOURCE_REMOVE

    def layout_for(self, width: int, height: int) -> tuple[bool, bool]:
        """(wide, fill page) for a body of ``width`` x ``height`` from the current mode (hysteresis)."""
        wide = (width >= self.WIDE_EXIT) if self._wide else (width >= self.WIDE_ENTER)
        return wide, wide and height >= self.FILL_HEIGHT

    # --- model subscriptions ----------------------------------------------------------------------
    def _subscribe(self) -> None:
        if self._subscribed or self._disposed:
            return
        self._subscribed = True
        self.model.add_listener(self._schedule_sync)
        self.model.add_rhythm_listener(self._on_rhythm)

    def _unsubscribe(self) -> None:
        if not self._subscribed:
            return
        self._subscribed = False
        self.model.remove_listener(self._schedule_sync)
        self.model.remove_rhythm_listener(self._on_rhythm)

    def _schedule_sync(self) -> None:
        # coalesced: a slider drag or several model changes in one turn cost one rebuild, and a
        # drop-down is never rebuilt from inside its own selection handler
        if self._disposed or self._hidden or self._sync_idle_id:
            return
        self._sync_idle_id = GLib.idle_add(self._sync_from_idle)

    def _sync_from_idle(self) -> bool:
        self._sync_idle_id = 0
        self._sync()
        return GLib.SOURCE_REMOVE

    def _reduced(self) -> bool:
        return theme.reduced_motion() or _is_test_or_headless()

    # --- full UI sync -----------------------------------------------------------------------------
    def _sync(self) -> None:
        if self._disposed or self._hidden:
            return
        m = self.model
        p = m.active_rhythm
        if p is None:
            return
        self._updating = True
        try:
            self._sync_header(p)
            self._sync_presets(p)
            self._sync_stage_card(p)
            self._sync_transport(p)
            self._sync_sequencer(p)
            if m.rhythm_error:
                self._error_lbl.set_label(m.rhythm_error)
                self._error_box.set_visible(True)
            else:
                self._error_box.set_visible(False)
        finally:
            self._updating = False
        self._on_rhythm()

    def _sync_header(self, p: RhythmPreset) -> None:
        m = self.model
        if self._subtitle_lbl is not None:
            self._subtitle_lbl.set_label(f"{p.name} · {p.time_signature_label} · {_bpm_text(p.bpm)}")
        in_place = (not p.is_built_in) and m.rhythm_dirty
        _relabel(self._save_btn, tr("Save") if in_place else tr("Save As"),
                 "document-save-symbolic" if in_place else "document-save-as-symbolic")
        self._extract_btn.set_sensitive(bool(m.has_song and m.current_id is not None and m.analysis is not None))

    def _sync_presets(self, p: RhythmPreset) -> None:
        m = self.model
        options = list(m.rhythms)
        if not any(o.id == p.id for o in options):
            options.insert(0, p)            # an unsaved (auditioned / Ask AI) groove stays selectable
        key = tuple((o.id, o.name, o.time_signature_label, round(o.bpm)) for o in options)
        if key != self._preset_key or self._preset_dd is None:
            self._preset_key = key
            by_id = {o.id: o for o in options}
            clear(self._preset_wrap)
            self._preset_dd = _ellipsizing_dropdown(
                [(o.id, _preset_choice_label(o)) for o in options], p.id,
                lambda pid: self._pick_preset(by_id.get(pid)), max_chars=34, name="rhythm-preset-dropdown")
            self._preset_dd.set_tooltip_text(tr("Rhythm presets"))
            self._preset_wrap.append(self._preset_dd)
        else:
            _select_quietly(self._preset_dd, p.id)

        ts = p.time_signature
        meters = list(TimeSignature.PRESETS)
        if ts not in meters:
            meters.insert(0, ts)
        mkey = tuple(t.label for t in meters)
        if mkey != self._meter_key or self._meter_dd is None:
            self._meter_key = mkey
            clear(self._meter_wrap)
            self._meter_dd = _ellipsizing_dropdown(
                [(t.label, t.label) for t in meters], ts.label,
                lambda lbl: self.model.set_rhythm_time_signature(lbl), max_chars=6, name="rhythm-meter-dropdown")
            self._meter_wrap.append(self._meter_dd)
        else:
            _select_quietly(self._meter_dd, ts.label)

        chords = list(m.RHYTHM_CHORD_CHOICES)
        if m.rhythm_chord not in chords:
            chords.insert(0, m.rhythm_chord)
        ckey = tuple(chords)
        if ckey != self._chord_key or self._chord_dd is None:
            self._chord_key = ckey
            clear(self._chord_wrap)
            self._chord_dd = _ellipsizing_dropdown(
                [(c, c) for c in chords], m.rhythm_chord, lambda c: self.model.set_rhythm_chord(c),
                max_chars=6, name="rhythm-chord-dropdown")
            self._chord_wrap.append(self._chord_dd)
        else:
            _select_quietly(self._chord_dd, m.rhythm_chord)

        kit_choices = (
            ("acoustic", tr("Acoustic Kit")),
            ("cajon", tr("Cajón & Shaker")),
            ("latin", tr("Latin Percussion")),
            ("jazz", tr("Jazz Brushes")),
            ("electronic", tr("Electronic 808")),
            ("woodblock", tr("Woodblock")),
            ("tabla", tr("Tabla & Manjira")),
            ("djembe", tr("Djembe & Shekere")),
            ("darbuka", tr("Darbuka & Riq")),
            ("taiko", tr("Taiko & Hyōshigi")),
        )
        cur_kit = getattr(m, "rhythm_kit", "acoustic")
        if kit_choices != self._kit_key or self._kit_dd is None:
            self._kit_key = kit_choices
            clear(self._kit_wrap)
            self._kit_dd = _ellipsizing_dropdown(
                list(kit_choices), cur_kit, lambda k: self.model.set_rhythm_kit(k),
                max_chars=18, name="rhythm-kit-dropdown")
            self._kit_wrap.append(self._kit_dd)
        else:
            _select_quietly(self._kit_dd, cur_kit)

    def _pick_preset(self, preset) -> None:
        if preset is not None and not self._disposed:
            self.model.select_rhythm(preset)

    def _sync_stage_card(self, p: RhythmPreset) -> None:
        m = self.model
        self._stage_title.set_label(p.name)
        self._edited_lbl.set_visible(bool(m.rhythm_dirty))
        st = style_label(getattr(p, "style", None))
        self._style_lbl.set_label(st)
        self._style_lbl.set_visible(bool(st))
        desc = (getattr(p, "description", "") or "").strip()
        self._desc_lbl.set_label(desc)
        self._desc_lbl.set_visible(bool(desc))
        _set_classes(self._stage_card, {"rhythm-stage-playing": bool(m.rhythm_playing)})

    def _sync_transport(self, p: RhythmPreset) -> None:
        m = self.model
        playing = bool(m.rhythm_playing)
        _relabel(self._play_btn, tr("Stop") if playing else tr("Play"),
                 "media-playback-stop-symbolic" if playing else "media-playback-start-symbolic")
        _set_classes(self._play_btn, {"rhythm-running": playing})
        self._play_btn.set_sensitive(not m.rhythm_busy)

        self._bpm_lbl.set_label(str(int(round(p.bpm))))
        _set_classes(self._bpm_lbl, {"rhythm-running-text": playing})
        self._bpm_minus.set_sensitive(p.bpm > MIN_RHYTHM_BPM)
        self._bpm_plus.set_sensitive(p.bpm < MAX_RHYTHM_BPM)
        if abs(self._bpm_scale.get_value() - p.bpm) >= 0.5:
            self._bpm_scale.set_value(p.bpm)

        _set_segment(self._sub_buttons, p.subdivision)
        _set_segment(self._bars_buttons, p.bars)

        if abs(self._swing_scale.get_value() - p.swing) >= 0.005:
            self._swing_scale.set_value(p.swing)
        self._swing_lbl.set_label(f"{int(round(p.swing * 100))}%")

        _set_segment(self._count_buttons, m.rhythm_count_in_bars)
        n = m.rhythm_count_in_bars
        self._count_lbl.set_label(
            tr("Count-in: Off") if n == 0 else (tr("Count-in: 1 bar") if n == 1 else f"{n} {tr('bars')}"))

        if abs(self._vol_scale.get_value() - m.rhythm_volume) >= 0.005:
            self._vol_scale.set_value(m.rhythm_volume)
        self._vol_lbl.set_label(f"{int(round(m.rhythm_volume * 100))}%")

        enabled = bool(m.rhythm_ramp_enabled)
        if m.rhythm_ramp_bars > 0:
            self._ramp_last_bars = m.rhythm_ramp_bars
        if self._ramp_switch.get_active() != enabled:
            self._ramp_switch.set_active(enabled)
        self._ramp_controls.set_visible(enabled)
        _set_segment(self._ramp_every_buttons, m.rhythm_ramp_bars)
        _set_segment(self._ramp_step_buttons, m.rhythm_ramp_step_bpm)
        if int(self._ramp_max_spin.get_value()) != int(m.rhythm_ramp_max_bpm):
            self._ramp_max_spin.set_value(m.rhythm_ramp_max_bpm)

    # --- sequencer --------------------------------------------------------------------------------
    def _sync_sequencer(self, p: RhythmPreset) -> None:
        m = self.model
        total = len(p.steps)
        per_bar = max(1, p.steps_per_bar)
        sub = max(1, p.subdivision)
        bar_word = tr("bar") if p.bars == 1 else tr("bars")
        self._seq_summary.set_label(f"{p.bars} {bar_word} · {p.strum_summary}")
        key = (total, per_bar, sub)
        if key != self._grid_key:
            self._grid_key = key
            self._rebuild_grid(total, per_bar, sub)
        for lane in LANES:
            muted = bool(m.rhythm_mutes.get(lane, False))
            mb = self._mute_buttons[lane]
            want = trf("Unmute {0}", [_lane_label(lane)]) if muted else trf("Mute {0}", [_lane_label(lane)])
            if mb.get_tooltip_text() != want:
                mb.set_tooltip_text(want)
            _relabel(mb, None, "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
            _set_classes(mb, {"rhythm-muted": muted})
            _set_classes(self._lane_names[lane], {"rhythm-muted": muted})
            pads = self._pads[lane]
            for i, pad in enumerate(pads):
                if i >= total:
                    break
                glyph, lvl = _pad_state(p.steps[i], lane)
                state = (glyph, lvl, muted)
                if self._pad_state.get((lane, i)) == state:
                    continue
                old = self._pad_state.get((lane, i))
                self._pad_state[(lane, i)] = state
                child = pad.get_child()
                if isinstance(child, Gtk.Label):
                    child.set_label(glyph)
                if old is not None and old[1]:
                    pad.remove_css_class(f"rhythm-lvl-{old[1]}")
                if lvl:
                    pad.add_css_class(f"rhythm-lvl-{lvl}")
                _set_classes(pad, {"rhythm-muted": muted})

    def _rebuild_grid(self, total: int, per_bar: int, sub: int) -> None:
        clear(self._steps_grid)
        clear(self._lane_col)
        self._head_cells = []
        self._pads = {lane: [] for lane in LANES}
        self._pad_state = {}
        self._mute_buttons = {}
        self._lane_names = {}
        self._active_col = -1
        groups = [Gtk.SizeGroup(mode=Gtk.SizeGroupMode.VERTICAL) for _ in range(len(LANES) + 1)]

        beat_head = label(tr("Beat"), "chords-small chords-dim chords-strong")
        self._lane_col.attach(beat_head, 0, 0, 2, 1)
        groups[0].add_widget(beat_head)
        for i in range(total):
            in_bar = i % per_bar
            h = label(_step_header_label(i, per_bar, sub), "rhythm-head", xalign=0.5)
            h.set_name(f"rhythm-head-{i}")
            css(h, "rhythm-beat" if in_bar % sub == 0 else "")
            if in_bar == 0:
                h.add_css_class("rhythm-downbeat")
                if i > 0:
                    h.set_margin_start(6)
                h.set_tooltip_text(f"{tr('Bar')} {i // per_bar + 1}")
            self._steps_grid.attach(h, i, 0, 1, 1)
            self._head_cells.append(h)
        if self._head_cells:
            groups[0].add_widget(self._head_cells[0])

        for r, lane in enumerate(LANES, start=1):
            mb = button(None, "audio-volume-high-symbolic", kind="icon",
                        on_click=lambda ln=lane: self.model.toggle_rhythm_mute(ln))
            mb.set_name(f"rhythm-mute-{lane}")
            mb.add_css_class("rhythm-mute")
            mb.set_valign(Gtk.Align.CENTER)
            name = label(_lane_label(lane), "chords-small chords-strong rhythm-lane-name", ellipsize=True)
            name.set_hexpand(True)
            name.set_valign(Gtk.Align.CENTER)
            self._lane_col.attach(mb, 0, r, 1, 1)
            self._lane_col.attach(name, 1, r, 1, 1)
            groups[r].add_widget(mb)
            self._mute_buttons[lane] = mb
            self._lane_names[lane] = name
            for i in range(total):
                in_bar = i % per_bar
                pad = Gtk.Button()
                pad.set_child(Gtk.Label(label="", use_markup=False))
                pad.set_name(f"rhythm-pad-{lane}-{i}")
                css(pad, f"rhythm-pad rhythm-lane-{lane}")
                if in_bar % sub == 0:
                    pad.add_css_class("rhythm-beat")
                if in_bar == 0 and i > 0:
                    pad.set_margin_start(6)
                pad.set_focus_on_click(False)
                pad.set_hexpand(True)
                pad.connect("clicked", lambda _w, idx=i, ln=lane: self.cycle_step(idx, ln))
                self._steps_grid.attach(pad, i, r, 1, 1)
                self._pads[lane].append(pad)
                if i == 0:
                    groups[r].add_widget(pad)
        self._size_groups = groups

    def cycle_step(self, index: int, lane: str) -> None:
        """A sequencer pad click: the lane's next value (with a preview hit while stopped)."""
        p = self.model.active_rhythm
        if p is None or not (0 <= index < len(p.steps)) or lane not in LANES:
            return
        nxt, preview = _cycle_step(p.steps[index], lane)
        self.model.update_rhythm_step(index, nxt, preview_kind=preview)

    def _set_active_col(self, idx: int) -> None:
        if idx == self._active_col:
            return
        old, self._active_col = self._active_col, idx
        for col, on in ((old, False), (idx, True)):
            if col < 0:
                continue
            if col < len(self._head_cells):
                _set_classes(self._head_cells[col], {"rhythm-active": on})
            for lane in LANES:
                pads = self._pads.get(lane, ())
                if col < len(pads):
                    _set_classes(pads[col], {"rhythm-active": on})

    @property
    def active_step(self) -> int:
        """The highlighted sequencer column (-1: none)."""
        return self._active_col

    # --- live ticks & animation -------------------------------------------------------------------
    def _on_rhythm(self) -> None:
        """Rhythm listener (30-60 Hz while playing): stage state + active column, no rebuilds."""
        if self._disposed or self._hidden:
            return
        m = self.model
        p = m.active_rhythm
        tick = m.rhythm_tick
        playing = bool(m.rhythm_playing)
        self._stage.set_state(preset=p, tick=tick, playing=playing, chord_name=m.rhythm_chord,
                              mutes=dict(m.rhythm_mutes), count_in_label=tr("Count-in"),
                              reduced_motion=self._reduced())
        idx = -1
        if playing and tick is not None and p is not None and not tick.counting_in and p.steps:
            idx = rhythm_absolute_step(p, tick)
        self._set_active_col(idx)
        self._update_ticker()

    def _should_animate(self) -> bool:
        if self._disposed or self._hidden or self._reduced():
            return False
        a = self._stage.anim
        return bool(self.model.rhythm_playing) or a.bloom > 0.02 or a.strum_glow > 0.02 or a.beat1_pulse > 0.02

    def _update_ticker(self) -> None:
        if self._should_animate():
            if not self._tick_id:
                self._last_frame_us = 0
                self._tick_id = self._stage.add_tick_callback(self._on_frame)
        else:
            self._stop_ticker()

    def _stop_ticker(self) -> None:
        if self._tick_id:
            self._stage.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _on_frame(self, _widget, clock) -> bool:
        if not self._should_animate():
            self._tick_id = 0
            return GLib.SOURCE_REMOVE
        now_us = clock.get_frame_time()
        dt = 0.016 if not self._last_frame_us else (now_us - self._last_frame_us) / 1e6
        self._last_frame_us = now_us
        self._stage.advance_frame(dt)
        return GLib.SOURCE_CONTINUE

    # --- transport actions ------------------------------------------------------------------------
    def _toggle_play(self) -> None:
        if self._disposed or self._hidden or self.model.rhythm_busy:
            return
        spawn(self.model.toggle_rhythm())

    def tap_tempo(self) -> float | None:
        """Tap Tempo: the average of the last taps (150-2500 ms apart) becomes the BPM; the new BPM
        or None while there are too few taps."""
        now = float(self._now())
        if self._tap_times and (now - self._tap_times[-1]) * 1000.0 > TAP_RESET_MS:
            self._tap_times.clear()
        self._tap_times.append(now)
        del self._tap_times[:-TAP_MAX_TAPS]
        if len(self._tap_times) < 2:
            return None
        deltas = [(b - a) * 1000.0 for a, b in zip(self._tap_times, self._tap_times[1:])]
        ok = [d for d in deltas if TAP_MIN_MS <= d <= TAP_RESET_MS]
        if not ok:
            return None
        bpm = float(min(MAX_RHYTHM_BPM, max(MIN_RHYTHM_BPM, round(60000.0 / (sum(ok) / len(ok))))))
        self.model.set_rhythm_bpm(bpm)
        return bpm

    def _on_bpm_scale(self, scale: Gtk.Scale) -> None:
        if not self._updating:
            self.model.set_rhythm_bpm(float(round(scale.get_value())))

    def _on_swing_scale(self, scale: Gtk.Scale) -> None:
        if not self._updating:
            self.model.set_rhythm_swing(round(scale.get_value(), 2))

    def _on_volume_scale(self, scale: Gtk.Scale) -> None:
        if not self._updating:
            self.model.set_rhythm_volume(round(scale.get_value(), 2))

    def _on_ramp_switch(self, sw: Gtk.Switch, _p) -> None:
        if self._updating:
            return
        m = self.model
        if sw.get_active():
            m.set_rhythm_ramp(self._ramp_last_bars or 4, m.rhythm_ramp_step_bpm or 5, m.rhythm_ramp_max_bpm)
        else:
            m.set_rhythm_ramp(0, m.rhythm_ramp_step_bpm, m.rhythm_ramp_max_bpm)

    def _on_ramp_max(self, spin: Gtk.SpinButton) -> None:
        if not self._updating:
            self._set_ramp(top=int(spin.get_value()))

    def _set_ramp(self, *, bars: int | None = None, step: int | None = None, top: int | None = None) -> None:
        m = self.model
        b = m.rhythm_ramp_bars if bars is None else bars
        m.set_rhythm_ramp(b, m.rhythm_ramp_step_bpm if step is None else step,
                          m.rhythm_ramp_max_bpm if top is None else top)

    # --- header & toolbar actions -----------------------------------------------------------------
    def _back(self) -> None:
        if self._on_back is not None:
            self._on_back()

    def _ask_ai(self) -> None:
        if self._on_ask_ai_rhythm is not None:
            self._on_ask_ai_rhythm()

    def _parent_window(self) -> Gtk.Window | None:
        root = self.get_root()
        return root if isinstance(root, Gtk.Window) else None

    def _open_web_packs(self) -> None:
        if self.packs_dialog is not None:
            self.packs_dialog.present()
            return
        win = show_web_rhythm_packs_dialog(self._parent_window(), self.model)
        self.packs_dialog = win

        def gone():
            if self.packs_dialog is win:
                self.packs_dialog = None
        win.rhythm_dialog.on_closed = gone

    def _extract_from_song(self) -> None:
        self.model.extract_rhythm_from_current_song(open_page=False)

    def _on_save_clicked(self) -> None:
        p = self.model.active_rhythm
        if p is None:
            return
        if not p.is_built_in and self.model.rhythm_dirty:
            self.model.save_active_rhythm()
            return
        self.show_save_as_dialog()

    def show_save_as_dialog(self) -> Gtk.Window | None:
        """The Save As name dialog (a new user preset); the dialog window."""
        p = self.model.active_rhythm
        if p is None:
            return None
        if self.save_dialog is not None:
            self.save_dialog.present()
            return self.save_dialog
        suffix = " (Custom)" if p.is_built_in else " Copy"
        suggested = f"{p.name[:max(1, MAX_RHYTHM_NAME_CHARS - len(suffix))].rstrip()}{suffix}"
        win = _modal_window(self._parent_window(), tr("Save Rhythm Preset"), width=400)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, margin_start=AppSpace.lg,
                       margin_end=AppSpace.lg, margin_top=AppSpace.lg, margin_bottom=AppSpace.lg)
        root.add_css_class("chords-root")
        root.append(label(tr("Save Rhythm Preset"), "chords-heading"))
        root.append(label(tr("Preset name"), "chords-small chords-dim"))
        entry = Gtk.Entry(hexpand=True)
        entry.set_name("rhythm-save-name-field")
        guard_text_field(entry, max_chars=MAX_RHYTHM_NAME_CHARS)
        entry.set_placeholder_text(tr("My groove"))
        entry.set_text(suggested[:MAX_RHYTHM_NAME_CHARS])
        root.append(entry)
        actions = Gtk.Box(spacing=AppSpace.sm, halign=Gtk.Align.END)
        cancel = button(tr("Cancel"), kind="text", on_click=lambda: close())
        confirm = button(tr("Save"), kind="filled", on_click=lambda: submit())
        confirm.set_name("rhythm-save-confirm")
        actions.append(cancel)
        actions.append(confirm)
        root.append(actions)
        win.set_child(root)

        def close():
            if self.save_dialog is win:
                self.save_dialog = None
                self.save_entry = None
            win.destroy()

        def submit():
            name = entry.get_text().strip()
            if not name:
                entry.grab_focus()
                return
            close()
            if not self._disposed:
                self.model.save_active_rhythm(name=name, as_new=True)

        entry.connect("activate", lambda *_a: submit())
        _add_escape(win, close)
        win.connect("close-request", lambda *_a: (close(), True)[1])
        self.save_dialog = win
        self.save_entry = entry
        win.present()
        entry.grab_focus()
        return win

    def _on_export_clicked(self) -> None:
        p = self.model.active_rhythm
        if p is None:
            return
        dialog = Gtk.FileDialog(title=tr("Export"), modal=True)
        dialog.set_initial_name(f"{_slug(p.name)}.rhythm.json")
        docs = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
        if docs and os.path.isdir(docs):
            dialog.set_initial_folder(Gio.File.new_for_path(docs))

        def chosen(d, result):
            try:
                f = d.save_finish(result)
            except GLib.Error:
                return              # cancelled
            path = f.get_path() if f is not None else None
            if path:
                self.export_to_path(path, p)
            else:
                self.model.notice(tr("Could not export the rhythm preset."))
        try:
            dialog.save(self._parent_window(), None, chosen)
        except Exception:  # noqa: BLE001 - no portal / file chooser
            self.model.notice(tr("Could not open the file chooser."))

    def export_to_path(self, path: str, preset: RhythmPreset | None = None):
        """Writes ``preset`` (the active one) as ``.rhythm.json`` to ``path`` (see
        :func:`write_export_file`) in the export worker, off the GTK loop (the JSON is made here);
        a notice says where. Returns a Task resolving to True when written."""
        from ui.export_worker import finished, write_off_loop
        p = preset or self.model.active_rhythm
        if p is None:
            return finished(False)
        model = self.model

        def failed(_e=None):
            model.notice(tr("Could not export the rhythm preset."))
            return False
        try:
            data = export_preset_json(p).encode("utf-8")
        except Exception:  # noqa: BLE001
            return finished(failed())

        def saved(_r):
            model.notice(trf("Exported rhythm to {0}", [path]))
            return True
        return write_off_loop(lambda: write_export_file(path, data), saved, failed)

    def _on_theme_changed(self, *_a) -> None:
        if not self._disposed:
            _css_reload()
            self._stage.queue_draw()

    # --- keyboard & page lifecycle (called by ChordsHome) ---------------------------------------
    def on_key(self, keyval: int, state) -> bool:
        if self._disposed or self._hidden:
            return False
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK)
        if mods:
            return False
        root = self.get_root()
        focused = root.get_focus() if isinstance(root, Gtk.Window) else None
        w = focused
        while w is not None:
            if isinstance(w, Gtk.Popover):
                return False
            w = w.get_parent()
        if _focus_is_text(focused):
            return False
        if keyval == Gdk.KEY_space:
            # a focused button / drop-down / switch keeps Space for its own activation
            if focused is not None and isinstance(focused, (Gtk.Button, Gtk.DropDown, Gtk.Switch, Gtk.Scale)):
                return False
            self._toggle_play()
            return True
        if keyval in (Gdk.KEY_t, Gdk.KEY_T):
            self.tap_tempo()
            return True
        return False

    def on_shown(self) -> None:
        self._hidden = False
        self._subscribe()
        self._sync()

    def on_hidden(self) -> None:
        self._hidden = True
        self._stop_ticker()
        if self._sync_idle_id:
            GLib.source_remove(self._sync_idle_id)
            self._sync_idle_id = 0
        self._stage.anim.reset()
        self._set_active_col(-1)
        # hiding the main window never leaves the save / packs dialogs floating on their own
        self._close_dialogs()
        spawn(self.model.stop_rhythm_session())

    def _close_dialogs(self) -> None:
        packs, save = self.packs_dialog, self.save_dialog
        self.packs_dialog = None
        self.save_dialog = None
        self.save_entry = None
        if packs is not None:
            packs.rhythm_dialog.close()
        if save is not None:
            save.destroy()

    def reset_for_close(self) -> None:
        self.on_hidden()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._stop_ticker()
        self._body.release_clock()
        for attr in ("_layout_idle_id", "_sync_idle_id"):
            sid = getattr(self, attr)
            if sid:
                GLib.source_remove(sid)
                setattr(self, attr, 0)
        self._unsubscribe()
        theme.off_change(self._theme_cb)
        _css_release()
        self._close_dialogs()


# =====================================================================================================
# Web Rhythm Packs & Import dialog
# =====================================================================================================
def _valid_https_url(raw: str) -> str | None:
    text = (raw or "").strip()
    # printable ASCII only (no spaces or control characters), at most MAX_RHYTHM_URL_CHARS
    if not text or len(text) > MAX_RHYTHM_URL_CHARS or not re.fullmatch(r"[\x21-\x7e]+", text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username is not None \
            or parts.password is not None:
        return None
    return text


class _WebRhythmPacksDialog:
    """Curated starter packs, an HTTPS download and a ``.rhythm.json`` file import."""

    def __init__(self, parent: Gtk.Window | None, model) -> None:
        self.model = model
        self.closed = False
        #: called once when the dialog closes (Escape, Close, Done, the window's close button)
        self.on_closed: Callable[[], None] | None = None
        self.installed: set[str] = set()
        self.pack_buttons: dict[str, Gtk.Button] = {}
        self._download_seq = 0
        self.downloading = False

        win = _modal_window(parent, tr("Web Rhythm Packs & Import"), width=680, height=620)
        win.set_name("rhythm-web-packs-dialog")
        self.window = win
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("chords-root")

        head = Gtk.Box(spacing=AppSpace.sm, margin_start=AppSpace.lg, margin_end=AppSpace.sm,
                       margin_top=AppSpace.md, margin_bottom=AppSpace.md)
        head.append(icon("folder-download-symbolic", 18))
        title = label(tr("Web Rhythm Packs & Import"), "chords-heading", ellipsize=True)
        title.set_hexpand(True)
        head.append(title)
        head.append(button(None, "window-close-symbolic", kind="icon", tooltip=tr("Close"), on_click=self.close))
        root.append(head)
        root.append(Gtk.Separator())

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, margin_start=AppSpace.lg,
                       margin_end=AppSpace.lg, margin_top=AppSpace.lg, margin_bottom=AppSpace.lg)
        body.append(label(tr("Curated Starter Packs"), "chords-strong"))
        for pack in CURATED_WEB_RHYTHM_PACKS:
            body.append(self._pack_card(pack))

        body.append(Gtk.Separator())
        body.append(label(tr("Import from HTTPS URL"), "chords-strong"))
        url_row = Gtk.Box(spacing=AppSpace.sm)
        self.url_entry = Gtk.Entry(hexpand=True)
        self.url_entry.set_name("web-pack-url-field")
        self.url_entry.set_placeholder_text("https://…/pack.rhythm.json")
        guard_text_field(self.url_entry, max_chars=MAX_RHYTHM_URL_CHARS)
        self.url_entry.set_input_purpose(Gtk.InputPurpose.URL)
        self.url_entry.connect("activate", lambda *_a: self.start_download())
        url_row.append(self.url_entry)
        self.download_btn = button(tr("Download"), "folder-download-symbolic", kind="tonal",
                                   on_click=self.start_download)
        self.download_btn.set_name("web-pack-url-download")
        url_row.append(self.download_btn)
        body.append(url_row)
        self.status_lbl = label("", "chords-small", wrap=True)
        self.status_lbl.set_name("web-pack-status")
        self.status_lbl.set_visible(False)
        body.append(self.status_lbl)

        self.file_btn = button(tr("Import .rhythm.json file"), "document-open-symbolic", kind="outlined",
                               on_click=self.choose_file)
        self.file_btn.set_name("web-pack-import-file")
        self.file_btn.set_halign(Gtk.Align.START)
        body.append(self.file_btn)
        root.append(scrolled(body))

        root.append(Gtk.Separator())
        foot = Gtk.Box(halign=Gtk.Align.END, margin_start=AppSpace.lg, margin_end=AppSpace.lg,
                       margin_top=AppSpace.sm, margin_bottom=AppSpace.sm)
        foot.append(button(tr("Done"), kind="text", on_click=self.close))
        root.append(foot)
        win.set_child(root)

        _add_escape(win, self.close)
        win.connect("close-request", self._on_close_request)
        win.present()

    # --- packs ----------------------------------------------------------------------------------------
    def _pack_card(self, pack: WebRhythmPack) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        card.add_css_class("chords-card")
        card.set_name(f"web-pack-{pack.id}")
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, margin_start=AppSpace.md,
                        margin_end=AppSpace.md, margin_top=AppSpace.md, margin_bottom=AppSpace.md)
        top = Gtk.Box(spacing=AppSpace.sm)
        name = label(pack.name, "chords-strong", wrap=True)
        name.set_hexpand(True)
        top.append(name)
        count = label(trf("{0} presets", [len(pack.preview_presets)]), "chords-count")
        count.set_valign(Gtk.Align.CENTER)
        top.append(count)
        add = button(tr("Add Pack to Library"), "list-add-symbolic", kind="tonal",
                     on_click=lambda pk=pack: spawn(self.add_pack(pk)))
        add.set_name(f"web-pack-install-{pack.id}")
        add.set_valign(Gtk.Align.CENTER)
        top.append(add)
        self.pack_buttons[pack.id] = add
        inner.append(top)
        inner.append(label(pack.description, "chords-small chords-dim", wrap=True))
        for p in pack.preview_presets:
            row = Gtk.Box(spacing=AppSpace.sm)
            line = label(f"{p.name} · {p.time_signature_label} · {_bpm_text(p.bpm)}", "chords-small",
                         ellipsize=True)
            line.set_hexpand(True)
            row.append(line)
            strip = RhythmMiniStripWidget(p, width=112, height=24)
            strip.set_valign(Gtk.Align.CENTER)
            row.append(strip)
            inner.append(row)
        card.append(inner)
        return card

    async def add_pack(self, pack: WebRhythmPack) -> list:
        """Saves the pack's presets into the library (fresh ids); the saved presets."""
        if self.closed:
            return []
        saved = await self.model.import_rhythm_presets_async(list(pack.preview_presets))
        if saved and not self.closed:
            self.installed.add(pack.id)
            b = self.pack_buttons.get(pack.id)
            if b is not None:
                set_button_label(b, tr("Added"), "object-select-symbolic")
                b.add_css_class("chords-chip-on")
        if saved:
            self.model.notice(trf("Added {0} rhythm presets from “{1}”.", [len(saved), pack.name]))
        return saved

    # --- HTTPS download -------------------------------------------------------------------------------
    def _status(self, text: str, *, error: bool = False) -> None:
        self.status_lbl.set_label(text)
        self.status_lbl.set_visible(bool(text))
        _set_classes(self.status_lbl, {"chords-error": error})

    def start_download(self) -> bool:
        """Validates the URL and downloads it on a worker thread; False when nothing started."""
        if self.closed or self.downloading:
            return False
        url = _valid_https_url(self.url_entry.get_text())
        if url is None:
            self._status(tr("Enter a valid https:// rhythm preset URL."), error=True)
            return False
        self._download_seq += 1
        seq = self._download_seq
        self.downloading = True
        self.download_btn.set_sensitive(False)
        self.url_entry.set_sensitive(False)
        self._status(tr("Downloading…"))
        fetch = fetch_rhythm_presets_from_url    # module global (tests replace it)

        def worker():
            presets, error = None, None
            try:
                presets = fetch(url)
            except BaseException as e:  # noqa: BLE001 - reported on the GTK thread
                error = e
            GLib.idle_add(self._download_done, seq, presets, error)
        threading.Thread(target=worker, name="rhythm-download", daemon=True).start()
        return True

    def _download_done(self, seq: int, presets, error) -> bool:
        if self.closed or seq != self._download_seq:
            return GLib.SOURCE_REMOVE
        self.downloading = False
        self.download_btn.set_sensitive(True)
        self.url_entry.set_sensitive(True)
        if error is not None or not presets:
            if error is not None:
                print(f"chords: rhythm download: {error!r}", file=sys.stderr)
            self._status(tr("Could not download rhythm presets from that URL."), error=True)
            return GLib.SOURCE_REMOVE
        spawn(self._save_downloaded(seq, presets))
        return GLib.SOURCE_REMOVE

    async def _save_downloaded(self, seq: int, presets) -> list:
        """Saves downloaded presets (library writes off the GTK loop), then reports."""
        saved = await self.model.import_rhythm_presets_async(presets)
        if self.closed or seq != self._download_seq:
            return saved
        if saved:
            self.url_entry.set_text("")
            msg = trf("Imported {0} rhythm preset(s) from web.", [len(saved)])
            self._status(msg)
            self.model.notice(msg)
        else:
            self._status(tr("Could not download rhythm presets from that URL."), error=True)
        return saved

    # --- file import ----------------------------------------------------------------------------------
    def choose_file(self) -> None:
        if self.closed:
            return
        dialog = Gtk.FileDialog(title=tr("Import rhythm preset"), modal=True)
        try:
            filters = Gio.ListStore.new(Gtk.FileFilter)
            f = Gtk.FileFilter()
            f.set_name(tr("Rhythm presets (*.json)"))
            f.add_pattern("*.rhythm.json")
            f.add_pattern("*.json")
            filters.append(f)
            dialog.set_filters(filters)
            dialog.set_default_filter(f)
        except Exception as e:  # noqa: BLE001 - the dialog works without filters
            print(f"chords: rhythm file filters: {e!r}", file=sys.stderr)

        def chosen(d, result):
            try:
                gf = d.open_finish(result)
            except GLib.Error:
                return          # cancelled
            path = gf.get_path() if gf is not None else None
            if not path:
                self.model.notice(tr("Could not read the selected file."))
                return
            spawn(self.import_file(path))
        try:
            dialog.open(self.window, None, chosen)
        except Exception:  # noqa: BLE001
            self.model.notice(tr("Could not open the file chooser."))

    async def import_file(self, path: str) -> list:
        """Imports a ``.rhythm.json`` preset or pack from ``path`` (a regular file, no symlink,
        at most 512 KiB); the saved presets ([] with a notice on failure)."""
        try:
            raw = read_regular_file_capped(path, MAX_RHYTHM_DOWNLOAD_BYTES)
        except _TooLarge:
            self.model.notice(tr("That rhythm file is too large."))
            return []
        except UnicodeDecodeError:
            self.model.notice(tr("That file is not a valid rhythm preset JSON."))
            return []
        except OSError:
            self.model.notice(tr("Could not read the selected file."))
            return []
        if not raw.strip():
            self.model.notice(tr("Could not read the selected file."))
            return []
        try:
            presets = parse_rhythm_import_json(raw, default_source=RhythmSource.FILE)
        except (ValueError, TypeError, KeyError):
            self.model.notice(tr("That file is not a valid rhythm preset JSON."))
            return []
        return await self.model.import_rhythm_presets_async(presets)

    # --- closing --------------------------------------------------------------------------------------
    def _on_close_request(self, *_a) -> bool:
        self.close()
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._download_seq += 1         # a running download is dropped
        cb, self.on_closed = self.on_closed, None
        self.window.destroy()
        if cb is not None:
            cb()


def show_web_rhythm_packs_dialog(parent: Gtk.Window | None, model) -> Gtk.Window:
    """Opens the modal Web Rhythm Packs & Import dialog (shared by the Rhythm and Library pages);
    the dialog window (its controller as ``window.rhythm_dialog``)."""
    dlg = _WebRhythmPacksDialog(parent, model)
    dlg.window.rhythm_dialog = dlg
    return dlg.window
