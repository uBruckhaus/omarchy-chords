"""Practice (port of practice_page.dart): the beginner replay, in two views kept per song.

Timeline (the default, timeline_view.py: chords, solo, notation, bass and drums lanes scrolling
under a play line) or Big chord, synced to the player's position:

- a chord lane scrolling right → left (blocks as long as the chords, a play line, the A–B loop
  shaded, beat ticks with bigger downbeats);
- the current chord as a big diagram whose finger dots pop in one after another, a soft flash
  on every change;
- the next chord small inside a countdown ring (beats until the change);
- the bar's beat dots (downbeat bigger) and the strum arrows of the pattern;
- speed in 5 % steps (presets 50 / 75 / 100 %, or 40 / 50 / 75 / 100 / 120 % with the Practice speed
  range "wide" in Settings) with the tempo it plays at, half/double time,
  A–B loop (button, L, or a drag across the chord lane), restart, an optional count-in (one bar
  counted before playing); Space = play/pause, ← / → = chord back / on, [ / ] (or − / +) =
  slower / faster, L = set A, set B, clear the loop (Shift+L clears it), Home or R = restart,
  P / N = previous / next phrase of the chosen instrument. A held Space or L acts once (the
  window's key releases are watched while the page shows).

A song without audio plays its chords to a clock at the song's tempo (the model's player).
Reduced motion: no pop or flash, only the highlight.
"""

from __future__ import annotations

import math
import time
from bisect import bisect_left

import cairo
from gi.repository import Gdk, GLib, Gtk

from ui.chord_diagram import (chord_name, circle, color_scheme, corner_radius, draw_text, duration_label, fill_rrect,
                              layout_size, line, naming_of, reduced_motion, rgba, set_color, stroke_rrect, text_accent,
                              text_layout, tr, trf)
from ui.sheet_page import _off_theme_change, _on_theme_change, _SizeBox, header, tempo_choice
from ui.timeline_view import (SPACE_LG, SPACE_MD, SPACE_SM, SPACE_XL, SPACE_XS, CountdownRing, GlowFrame,
                              TimelineView, WrapBox, _icon_button, _label, beats_per_bar, call, clear_box, diagram_for,
                              fit_in_ring, index_at, listen, paint_countdown_ring, paint_loop_preview, segmented,
                              set_player_loop, snap_loop, unlisten, visible_range)

#: The speed presets (buttons) of the "normal" range (50–100 %) and of the "wide" one (40–120 %,
#: Settings › Practice and export › Practice speed range); [ / ] step in SPEED_STEP between the range's ends.
SPEEDS = (.5, .75, 1.0)
WIDE_SPEEDS = (.4, .5, .75, 1.0, 1.2)
SPEED_STEP = .05
#: The widest range the page offers; the setting and the engine's own range narrow it (see speed_limits).
SPEED_MIN, SPEED_MAX = .4, 1.2
#: A held key repeats after the desktop's repeat delay (~0.6 s), then every ~40 ms. A key "down"
#: is a repeat within REPEAT_IDLE of its press, or while events keep coming closer than
#: REPEAT_STREAM; after that its next press counts again, also when its release was missed (the
#: window lost the focus while the key was down). The window never grows with swallowed taps.
REPEAT_IDLE = .9
REPEAT_STREAM = .15
#: The keys whose auto-repeat is ignored (one press, one action), by keyval.
_KEY_NAMES = {Gdk.KEY_space: "space", Gdk.KEY_l: "l", Gdk.KEY_L: "l"}


def _range_of(p) -> str:
    """The player's practice speed range ("normal" / "wide", Settings › Practice speed range);
    "normal" without one."""
    v = getattr(p, "speed_range", None)
    return v if v in ("normal", "wide") else "normal"


def speed_limits(p=None) -> tuple[float, float]:
    """The speeds that can be played: Settings › Practice speed range (50–100 %, or 40–120 % for
    "wide"), as far as the engine plays (``chords.engine.SPEED_MIN`` / ``SPEED_MAX``). The same for a
    song without audio (the model's clock)."""
    lo, hi = (.4, 1.2) if _range_of(p) == "wide" else (.5, 1.0)
    try:
        from chords import engine as core_engine
        lo = max(lo, float(getattr(core_engine, "SPEED_MIN", .5)))
        hi = min(hi, float(getattr(core_engine, "SPEED_MAX", 1.0)))
    except Exception:  # noqa: BLE001
        lo, hi = max(lo, .5), min(hi, 1.0)
    lo, hi = max(SPEED_MIN, lo), min(SPEED_MAX, hi)
    return (lo, hi) if lo < hi else (.5, 1.0)


def speed_presets(p=None) -> tuple[float, ...]:
    """The preset buttons: 50 / 75 / 100 %, with the wide range 40 / 50 / 75 / 100 / 120 % (as far as
    the limits go)."""
    lo, hi = speed_limits(p)
    presets = WIDE_SPEEDS if _range_of(p) == "wide" else SPEEDS
    return tuple(f for f in presets if lo - 1e-6 <= f <= hi + 1e-6) or SPEEDS


def step_speed(speed: float, by: int, limits: tuple[float, float] | None = None) -> float:
    """``speed`` moved ``by`` steps of 5 % (onto the 5 % grid first), kept in the limits."""
    lo, hi = limits or speed_limits()
    grid = round((speed or 1.0) / SPEED_STEP)
    v = (grid + by) * SPEED_STEP
    return round(max(lo, min(hi, v)), 2)


def speed_label(speed: float, tempo: float | None) -> str:
    """"75 %" and, with a tempo, the tempo it plays at: "75 % · 72 BPM"."""
    pct = f"{round(speed * 100)} %"
    if tempo:
        return trf("{0} · {1} BPM", [pct, round(tempo * speed)])
    return pct


def nearest_speed(s: float) -> float:
    best = SPEEDS[0]
    for v in SPEEDS:
        if abs(v - s) < abs(best - s) or (abs(v - s) == abs(best - s) and v < best):
            best = v
    return best


def _view_name(v) -> str:
    return f"{getattr(v, 'name', v)}".lower().split(".")[-1]


class ChordLanePainter:
    """The Big chord view's lane: chord blocks moving right → left past a play line at a third."""

    def __init__(self, timeline, beats, t: float, names, scheme: dict, *, radius: float = 10, name_size: float = 16,
                 loop_a=None, loop_b=None, pixels_per_second: float = 110, beats_per_bar_: int = 4, preview=None,
                 beat_phase: int = 0):
        self.timeline = timeline
        self.beats = beats
        self.t = t
        self.names = names
        self.scheme = scheme
        self.radius = radius
        self.name_size = name_size
        self.loop_a = loop_a
        self.loop_b = loop_b
        self.pixels_per_second = pixels_per_second
        self.bpb = max(1, int(beats_per_bar_ or 4))
        #: beat index of the first Beat 1 (bar ticks follow the song's meter and downbeats)
        self.beat_phase = int(beat_phase or 0)
        self.preview = preview

    @staticmethod
    def play_x(width: float) -> float:
        return width / 3

    def x_of(self, time_: float, width: float) -> float:
        return self.play_x(width) + (time_ - self.t) * self.pixels_per_second

    def time_at(self, x: float, width: float) -> float:
        return self.t + (x - self.play_x(width)) / max(1e-6, self.pixels_per_second)

    def should_repaint(self, old: "ChordLanePainter") -> bool:
        return (old.t != self.t or old.timeline is not self.timeline or old.loop_a != self.loop_a
                or old.loop_b != self.loop_b or old.scheme != self.scheme)

    def paint(self, cr, width: float, height: float) -> None:
        s = self.scheme
        lane_h = height - 18
        fill_rrect(cr, 0, 0, width, lane_h, self.radius, s["surface_container_low"])
        cr.save()
        cr.rectangle(0, 0, width, height)
        cr.clip()
        if self.loop_a is not None:
            a = self.x_of(self.loop_a, width)
            b = a + 3 if self.loop_b is None else self.x_of(self.loop_b, width)
            cr.rectangle(a, 0, b - a, lane_h)
            set_color(cr, s["tertiary"], .16)
            cr.fill()
            for x in ([a, b] if self.loop_b is not None else [a]):
                line(cr, x, 0, x, lane_h, s["tertiary"], 2)
        if self.preview:
            from types import SimpleNamespace
            paint_loop_preview(cr, lane_h, SimpleNamespace(x_of=lambda tt: self.x_of(tt, width)), self.preview, s)
        r = min(self.radius, 10)
        tl = self.timeline
        lo, hi = visible_range(tl, self.time_at(-10, width), self.time_at(width + 10, width))
        for i in range(lo, min(hi, len(tl))):
            c = tl[i]
            x1, x2 = self.x_of(c.start, width), self.x_of(c.end, width)
            if x2 < -10 or x1 > width + 10:
                continue
            now = c.start <= self.t < c.end
            past = c.end <= self.t
            bx, by, bw, bh = x1 + 2, 10, (x2 - 2) - (x1 + 2), lane_h - 20
            if bw <= 0:
                continue
            if c.chord is not None:
                fill_rrect(cr, bx, by, bw, bh, r, s["primary"] if now else
                           (rgba(s["surface_container_high"], .6) if past else s["surface_container_highest"]))
                if not now:
                    stroke_rrect(cr, bx, by, bw, bh, r, s["outline_variant"], 1)
            name = self.names[i] if i < len(self.names) else ""
            if name and bw > 18:
                lay = text_layout(cr, name, self.name_size, weight=700, max_width=max(0.0, bw - 12))
                tw, th = layout_size(lay)
                set_color(cr, s["on_primary"] if now else (s["on_surface_variant"] if past else s["on_surface"]))
                cr.move_to(max(bx + 8, min(8.0, bx + bw - tw - 8)), by + bh / 2 - th / 2)
                from gi.repository import PangoCairo
                PangoCairo.show_layout(cr, lay)
                cr.new_path()
        # beat ticks under the lane, the bar's first beat longer
        beats = self.beats
        k0 = max(0, bisect_left(beats, self.time_at(0, width)))
        for k in range(k0, len(beats)):
            b = beats[k]
            x = self.x_of(b, width)
            if x > width:
                break
            if x < 0:
                continue
            down = (k - self.beat_phase) % self.bpb == 0
            line(cr, x, lane_h + 4, x, lane_h + (16 if down else 9), s["on_surface_variant"], 2 if down else 1)
        cr.restore()
        px = self.play_x(width)
        line(cr, px, 0, px, lane_h, s["on_surface"], 2.5, cairo.LINE_CAP_ROUND)
        cr.new_path()
        cr.move_to(px - 7, 0)
        cr.line_to(px + 7, 0)
        cr.line_to(px, 9)
        cr.close_path()
        set_color(cr, s["on_surface"])
        cr.fill()


class CountdownRingPainter:
    """A ring that fills as the current chord runs out (amber on the last beat)."""

    def __init__(self, progress: float, color, track, urgent=None):
        self.progress = progress
        self.color = color
        self.track = track
        self.urgent = urgent

    def should_repaint(self, old: "CountdownRingPainter") -> bool:
        return old.progress != self.progress or old.color != self.color or old.urgent != self.urgent

    def paint(self, cr, width: float, height: float) -> None:
        paint_countdown_ring(cr, width, height, self.progress, self.color, self.track, self.urgent, 5)


class ActivityStripPainter:
    """A thin strip under the seek bar showing where the chosen instrument plays."""

    def __init__(self, duration: float, all_spans, active_spans, accent, muted):
        self.duration = duration
        self.all_spans = list(all_spans)
        self.active_spans = list(active_spans)
        self.accent = accent
        self.muted = muted

    def paint(self, cr, width: float, height: float) -> None:
        if self.duration <= 0:
            return
        fill_rrect(cr, 0, 0, width, height, 2, rgba(self.muted, .28))
        for spans, min_w, col in ((self.all_spans, 2.0, rgba(self.muted, .55)), (self.active_spans, 3.0, self.accent)):
            for s, e in spans:
                x1 = max(0.0, min(width, s / self.duration * width))
                x2 = max(x1 + min_w, max(0.0, min(width, e / self.duration * width)))
                fill_rrect(cr, x1, 0, x2 - x1, height, 2, col)


def _is_compound(p) -> bool:
    """x/8 meters (6/8, 7/8, 12/8): one strum slot per counted eighth instead of beat + `&`."""
    return getattr(p, "beat_unit", 4) == 8


def strum_slot_count(p) -> int:
    """Strum slots per bar: ``beats_per_bar * 2`` (beat and ``&``), ``beats_per_bar`` in x/8."""
    bpb = beats_per_bar(p)
    return bpb if _is_compound(p) else bpb * 2


def beats_and_strum_state(p, t: float):
    """(beat in bar (0-based, from Beat 1 of the song's meter), slot of the strum pattern) at ``t``:
    -1 before the first beat."""
    beat = p.beat_at(t)
    bpb = beats_per_bar(p)
    if beat < 0:
        return -1, -1
    fn = getattr(p, "beat_in_bar", None)
    in_bar = (int(fn(beat)) - 1) % bpb if callable(fn) else beat % bpb
    if _is_compound(p):
        return in_bar, in_bar
    # duplicate beat times make the beat length 0: never divide by it
    frac = max(0.0, min(.999, (t - p.beats[beat]) / max(.05, p.beat_length)))
    return in_bar, in_bar * 2 + (1 if frac >= .5 else 0)


_SEEK_CSS = {"provider": None, "data": None}


def install_seek_css(scheme: dict | None = None) -> None:
    """The seek slider and the count-in in the theme's colours (GTK's default blue otherwise)."""
    try:
        from gi.repository import Gdk as _Gdk
        display = _Gdk.Display.get_default()
        if display is None:
            return
        sc = scheme or color_scheme()
        from ui.chord_diagram import to_hex
        css = (f"scale#practice-seek trough {{ background-color: {to_hex(sc['surface_container_highest'])}; }}\n"
               f"scale#practice-seek highlight {{ background-color: {to_hex(sc['primary'])}; }}\n"
               f"scale#practice-seek slider {{ background-color: {to_hex(sc['primary'])}; "
               f"border-color: {to_hex(sc['primary'])}; }}\n"
               f"label#practice-count-in {{ color: {to_hex(sc['primary'])}; }}\n")
        if css == _SEEK_CSS["data"]:
            return
        prov = _SEEK_CSS["provider"]
        if prov is None:
            prov = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(display, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            _SEEK_CSS["provider"] = prov
        prov.load_from_string(css)
        _SEEK_CSS["data"] = css
    except Exception:  # noqa: BLE001 - only colours
        pass


class PracticePage:
    """The Practice page: ``PracticePage(model).widget``."""

    def __init__(self, model, *, on_back=None, on_setting=None):
        self.model = model
        self._on_back = on_back
        self._on_setting = on_setting
        self.c = None
        self.widget = _SizeBox(self._resized)
        self.widget.set_name("practice-page")
        self.widget.set_vexpand(True)
        self.widget.set_focusable(True)
        # built narrow first: a wide layout asks for more width than a half-screen window has, and
        # the page would then never be told its real (smaller) width (UX A7)
        self.width, self.height = 0, 700
        self._tooltips_hidden_locally = False
        self._shown = -2
        self._pop_start = None
        self._pop_timer = None
        self._body_sig = None
        self._lanes_sig = None
        self._pending = False
        self._stale = False
        self._visible = False
        self._disposed = False
        self._stage_key = None
        self._pulse_id = None
        self._count = None  # the count-in running: {"beat", "of", "source"}
        self._last_key = {}
        self._first_key = {}
        self._keys_down: set[str] = set()
        self._release_ctl = None
        self._active_hook = None
        self._stage_drag = None
        self._stage_preview = None
        self.timeline = None
        self.stage = None
        self.transport = None
        self.body = None
        self.count_label = None
        self._quiet_seek = False
        listen(model, self._model_changed)
        self._theme_hook = lambda: self.rebuild(force=True)
        _on_theme_change(self._theme_hook)
        install_seek_css()
        # keys come from the window (ui-shell's home.on_key → self.on_key), never twice.
        # Not shown yet: an open player is used, but none is made (that marks the song played).
        self._follow(open_new=False)
        self.rebuild()

    # --- hooks ----------------------------------------------------------------------------------

    def shown(self) -> None:
        self._visible = True
        self._watch_releases()
        self._follow()
        self._stale = False
        self.rebuild()
        GLib.idle_add(self._focus_later)

    def _focus_later(self) -> bool:
        if not self._disposed:
            self.widget.grab_focus()
        return False

    def hidden(self) -> None:
        self._visible = False
        self._unwatch_releases()
        self._cancel_count_in()
        self._stop_pop()
        if self.c is not None:
            call(getattr(self.c, "hold", None))

    def reset_for_close(self) -> None:
        # the window hides: the player stops (the page stays the shown one for the next time);
        # a key held while it hides is never seen released
        self._keys_down.clear()
        self._cancel_count_in()
        if self.c is not None:
            call(getattr(self.c, "hold", None))

    on_shown = shown
    on_hidden = hidden

    def on_back(self) -> None:
        fn = self._on_back or getattr(self.model, "on_back", None)
        if fn is not None:
            fn()
        elif callable(getattr(self.model, "on_open_page", None)):
            self.model.on_open_page("sheet")

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def _repeat(self, name: str) -> bool:
        """True for a held key's auto-repeat: the key was pressed and not released yet (the
        window's key releases are watched while the page shows; focus loss and hiding forget
        held keys). A missed release locks the key out for at most REPEAT_IDLE from its press:
        later presses only count as repeats while they come as fast as auto-repeat does."""
        now = self._now()
        last = self._last_key.get(name)
        self._last_key[name] = now
        if name in self._keys_down and last is not None:
            first = self._first_key.get(name, last)
            if now - last < REPEAT_STREAM or now - first < REPEAT_IDLE:
                return True
        self._keys_down.add(name)
        self._first_key[name] = now
        return False

    def _key_released(self, _ctl, keyval, _code, _state) -> None:
        name = _KEY_NAMES.get(keyval)
        if name is not None:
            self._keys_down.discard(name)

    def _watch_releases(self) -> None:
        root = self.widget.get_root()
        if root is None or self._release_ctl is not None:
            return
        ctl = Gtk.EventControllerKey()
        ctl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctl.connect("key-released", self._key_released)
        try:
            root.add_controller(ctl)
        except Exception:  # noqa: BLE001 - no window (tests): the idle fallback applies
            return
        self._release_ctl = (root, ctl)
        # the window loses the focus: its key releases go elsewhere, so held keys are forgotten
        try:
            self._active_hook = (root, root.connect("notify::is-active", self._active_changed))
        except Exception:  # noqa: BLE001 - not a window
            self._active_hook = None

    def _active_changed(self, root, _pspec=None) -> None:
        try:
            active = root.is_active()
        except Exception:  # noqa: BLE001
            active = False
        if not active:
            self._keys_down.clear()

    def _unwatch_releases(self) -> None:
        held, self._release_ctl = self._release_ctl, None
        hook, self._active_hook = self._active_hook, None
        self._keys_down.clear()
        if held is not None:
            try:
                held[0].remove_controller(held[1])
            except Exception:  # noqa: BLE001
                pass
        if hook is not None:
            try:
                hook[0].disconnect(hook[1])
            except Exception:  # noqa: BLE001
                pass

    def on_key(self, keyval, state=0) -> bool:
        p = self.c
        if p is None:
            return False
        if self._release_ctl is None and self._visible:
            self._watch_releases()   # not in a window yet when the page was shown
        mods = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK
        if state & mods:
            return False
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_space:
            if not self._repeat("space"):
                self.toggle_play()
            return True
        if keyval == Gdk.KEY_Left:
            call(p.step, -1)
            return True
        if keyval == Gdk.KEY_Right:
            call(p.step, 1)
            return True
        if keyval in (Gdk.KEY_bracketleft, Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self.change_speed(-1)
            return True
        if keyval in (Gdk.KEY_bracketright, Gdk.KEY_plus, Gdk.KEY_KP_Add, Gdk.KEY_equal):
            self.change_speed(1)
            return True
        if keyval in (Gdk.KEY_l, Gdk.KEY_L):
            if not self._repeat("l"):
                if shift:
                    call(p.clear_loop)
                else:
                    self.loop_key()
            return True
        if keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home, Gdk.KEY_r, Gdk.KEY_R):
            call(getattr(p, "restart", None))
            return True
        if keyval in (Gdk.KEY_n, Gdk.KEY_N, Gdk.KEY_p, Gdk.KEY_P):
            prev, nxt = p.adjacent_spans(getattr(self.model, "solo_instrument", "all"), self._position())
            target = nxt if keyval in (Gdk.KEY_n, Gdk.KEY_N) else prev
            if target is not None:
                call(p.seek, target)
                return True
        return False

    handle_key = on_key

    def dispose(self) -> None:
        self._disposed = True
        self._unwatch_releases()
        unlisten(self.model, self._model_changed)
        _off_theme_change(self._theme_hook)
        self._cancel_count_in()
        self._stop_pop()
        self._stop_pulse()
        self._detach()
        if self.timeline is not None:
            self.timeline.dispose()
            self.timeline = None
        if getattr(self, "current_frame", None) is not None:
            self.current_frame.stop()

    # --- settings -------------------------------------------------------------------------------

    @property
    def settings(self) -> dict:
        s = getattr(self.model, "settings", None)
        if isinstance(s, dict):
            return s
        try:
            return self.model.services.settings.read()
        except Exception:
            return {}

    def _set_setting(self, key: str, value) -> None:
        fn = self._on_setting or getattr(self.model, "on_setting", None)
        if fn is not None:
            fn(key, value)
            return
        try:
            self.model.services.settings.set(key, value)
        except Exception:  # noqa: BLE001
            pass

    @property
    def naming(self):
        return naming_of(self.settings.get("note_names"))

    @property
    def left_handed(self) -> bool:
        return self.settings.get("left_handed") is True

    @property
    def count_in_on(self) -> bool:
        """Settings › Practice: count one bar in before playing (off by default)."""
        return self.settings.get("practice_count_in") is True

    @property
    def show_timeline_tooltips(self) -> bool:
        return self.settings.get("timeline_tooltips") is not False and not self._tooltips_hidden_locally

    def hide_timeline_tooltips(self) -> None:
        fn = self._on_setting or getattr(self.model, "on_setting", None)
        if fn is not None:
            fn("timeline_tooltips", False)
        else:
            try:
                self.model.services.settings.set("timeline_tooltips", False)
            except Exception:  # noqa: BLE001
                # no settings store reached: hidden for this page only (a saved setting stays
                # in charge otherwise, so Settings can turn them back on)
                self._tooltips_hidden_locally = True
        call(getattr(self.model, "notice", None), tr("Timeline tooltips hidden. Turn them back on in Settings."))
        self.rebuild(force=True)

    # --- the player -----------------------------------------------------------------------------

    def _position(self) -> float:
        pos = getattr(self.c, "position", None)
        return float(getattr(pos, "value", 0.0) or 0.0)

    def _follow(self, open_new: bool | None = None) -> None:
        """Another song was opened while Practice shows: its player instead of the old one. A new
        player is only made while the page is shown (making one marks the song as practised)."""
        m = self.model
        if open_new is None:
            open_new = self._visible
        now = getattr(m, "practice", None)
        if now is None and open_new and getattr(m, "has_song", False):
            now = call(getattr(m, "open_practice", None))
        if now is None or now is self.c:
            return
        self._detach()
        self.c = now
        listen(now, self._player_changed)
        listen(now.position, self._moved)
        self._shown = -2
        self._stage_key = None
        if self.timeline is not None:
            self.timeline.set_controller(now)

    def _detach(self) -> None:
        if self.c is not None:
            unlisten(self.c, self._player_changed)
            unlisten(getattr(self.c, "position", None), self._moved)
        self._cancel_count_in(refresh=False)
        self.c = None

    def _release(self) -> None:
        """The song was closed: no player, no lanes (their clock stops), an empty page."""
        self._detach()
        self._stop_pop()
        self._stop_pulse()
        self._clear_stage_drag()
        if getattr(self, "current_frame", None) is not None:
            self.current_frame.stop()
        if self.timeline is not None:
            self.timeline.dispose()
            self.timeline = None
        self.stage = None
        self.transport = None
        self._body_sig = None
        clear_box(self.widget)

    def _model_changed(self) -> None:
        if self._disposed:
            return
        m = self.model
        now = getattr(m, "practice", None)
        if not getattr(m, "has_song", False):
            if self.c is not None or self.widget.get_first_child() is not None:
                self._release()
            return
        if now is None and self.c is not None and getattr(self.c, "_disposed", False):
            # another song was opened: the old player is gone. Hidden: the page lets go (a player
            # is made when it shows); shown: the new song's player is made below
            self._release()
            if not self._visible:
                return
        if now is not self.c or (now is None and self._visible):
            self._follow()
        self._schedule()

    def _player_changed(self) -> None:
        self._schedule()

    def _schedule(self) -> None:
        if self._disposed:
            return
        if not self._visible:
            # nothing to see: built again when the page is shown
            self._stale = True
            return
        if self._pending:
            return
        self._pending = True

        def run():
            self._pending = False
            if not self._disposed:
                self.rebuild()
            return False
        GLib.idle_add(run)

    def _moved(self) -> None:
        """A new position: the seek bar, the times and the stage follow; a new chord pops in."""
        p = self.c
        if p is None or self._disposed:
            return
        t = self._position()
        self._update_seek(t)
        i = index_at(p, t)
        if i != self._shown:
            first = self._shown == -2
            self._shown = i
            if self.stage is not None:
                self._update_stage_chords(animate=not first and not reduced_motion())
        if self.stage is not None:
            self.stage_lane.queue_draw()
            self.stage_beats.queue_draw()
            self.ring.area.queue_draw()
            self._update_beats_left()

    # --- speed, loop, count-in ------------------------------------------------------------------

    def change_speed(self, by: int) -> None:
        """[ / ]: 5 % slower / faster (50–100 %, or 40–120 % with the wide range)."""
        p = self.c
        if p is None:
            return
        v = step_speed(float(getattr(p, "speed", 1.0) or 1.0), by, speed_limits(p))
        if abs(v - (p.speed or 1.0)) > 1e-6:
            call(p.set_speed, v)

    def loop_key(self) -> None:
        """L: set A, then B (at the chord being played), then clear the loop."""
        p = self.c
        if p is None:
            return
        if p.loop_a is not None and p.loop_b is not None:
            call(p.clear_loop)
        else:
            call(p.mark_loop)

    def toggle_play(self) -> None:
        """Play / pause; with the count-in on, one bar is counted before playing starts (and
        pressing again during the count stops it)."""
        p = self.c
        if p is None:
            return
        if self._count is not None:
            self._cancel_count_in()
            return
        if not p.playing and not getattr(p, "loading", False) and self.count_in_on and p.duration > 0:
            self._start_count_in()
            return
        call(p.toggle)

    def count_in_interval(self) -> float:
        p = self.c
        beat = max(.05, float(getattr(p, "beat_length", .5) or .5))
        sp = max(.1, float(getattr(p, "speed", 1.0) or 1.0))
        return max(.2, min(2.0, beat / sp))

    def _play_count_in_click(self, beat: int) -> None:
        """Plays a woodblock click on each count-in beat (accent on 1, regular click on 2..N)."""
        import inspect
        fn = getattr(self.model, "preview_count_in_click", None)
        if callable(fn):
            try:
                res = fn(beat)
                if inspect.iscoroutine(res):
                    try:
                        from ui.model import spawn
                        spawn(res)
                    except Exception:  # noqa: BLE001
                        res.close()
            except Exception:  # noqa: BLE001
                pass
            return
        eng = getattr(self.model, "engine", None)
        hit = getattr(eng, "rhythm_preview_hit", None) if eng is not None else None
        if callable(hit):
            kind = "click_accent" if beat == 1 else "click"
            vel = 0.9 if beat == 1 else 0.72
            try:
                res = hit(kind=kind, velocity=vel, kit="woodblock")
                if inspect.iscoroutine(res):
                    try:
                        from ui.model import spawn
                        spawn(res)
                    except Exception:  # noqa: BLE001
                        res.close()
            except Exception:  # noqa: BLE001
                pass

    def _start_count_in(self) -> None:
        p = self.c
        self._cancel_count_in()
        n = beats_per_bar(p)
        self._count = {"beat": 1, "of": n, "source": None}
        self._show_count()
        self._play_count_in_click(1)
        self._count["source"] = GLib.timeout_add(int(self.count_in_interval() * 1000), self._count_beat)
        self._replace_transport()

    def _count_beat(self) -> bool:
        c = self._count
        if c is None or self._disposed or self.c is None:
            return False
        c["beat"] += 1
        if c["beat"] > c["of"]:
            self._count = None
            self._show_count()
            call(self.c.play)
            self._replace_transport()   # never left on the count-in's Stop symbol
            return False
        self._show_count()
        self._play_count_in_click(c["beat"])
        return True

    def _cancel_count_in(self, refresh: bool = True) -> None:
        """Stops a running count-in; ``refresh``: the transport leaves the Stop symbol (also when
        the window hides, so it shows Play when it comes back)."""
        c = self._count
        self._count = None
        if c is not None and c.get("source"):
            try:
                GLib.source_remove(c["source"])
            except Exception:  # noqa: BLE001
                pass
        self._show_count()
        if c is not None and refresh and not self._disposed:
            self._replace_transport()

    def _show_count(self) -> None:
        lab = self.count_label
        if lab is None:
            return
        c = self._count
        if c is None:
            lab.set_visible(False)
            return
        lab.set_text(f"{c['beat']}")
        lab.set_visible(True)

    def counting(self) -> int | None:
        """The beat of the count-in shown (1 …), None when it does not run."""
        return None if self._count is None else self._count["beat"]

    # --- building -------------------------------------------------------------------------------

    def _resized(self, width, height) -> bool:
        if self._disposed:
            return False
        old = self.width
        old_big = self.big_size() if self.stage is not None else None
        old_lane = self._lane_height()
        self.width, self.height = width, height
        if any((old >= b) != (width >= b) for b in (520, 680, 900, 1120)):
            self.rebuild(force=True)
        elif self.stage is not None and (abs(self.big_size() - old_big) >= 8 or self._lane_height() != old_lane):
            # the Big chord view follows the height too (the transport never leaves the window)
            self.rebuild(force=True)
        return False

    def _lane_height(self) -> int:
        return int(min(96, max(60, self.height * .2)))

    def _body_signature(self):
        m, p = self.model, self.c
        return (id(p), bool(getattr(m, "has_song", False)), _view_name(getattr(m, "practice_view", "timeline")),
                bool(p and p.timeline), getattr(m, "chord_diagram_mode", "guitar"), self.settings.get("note_names"),
                self.left_handed, self.show_timeline_tooltips)

    def _lanes_signature(self):
        m, p = self.model, self.c
        if p is None:
            return None
        return (id(p.timeline), len(p.timeline), id(p.tab), id(p.bass_tab), id(p.drums), tuple(p.audio_channels),
                tuple(p.solo_instruments), getattr(m, "timeline_seconds", 8), getattr(m, "timeline_split", False),
                getattr(m, "timeline_sidebar", True),
                m.show_chords_lane, m.show_solo_lane, m.show_notation_lane,
                getattr(m, "show_griffe_lane", True), getattr(m, "griffe_prefer_open", True),
                m.show_bass_lane, m.show_drums_lane,
                getattr(m, "show_beat_lane", False),
                tuple(getattr(m, "lane_order", ()) or ()), getattr(m, "solo_instrument", "all"),
                tuple(sorted(getattr(m, "selected_instruments", ()) or ())), getattr(m, "notation_instrument", None),
                tuple(sorted(getattr(m, "muted_channels", ()) or ())), getattr(m, "mix_busy", False),
                getattr(m, "finding_melody", False), getattr(m, "can_find_melody", False), getattr(m, "busy", False),
                p.sounding_key, getattr(m, "chord_diagram_mode", "guitar"), id(getattr(p, "beats", None)))

    def rebuild(self, force: bool = False) -> None:
        if self._disposed:
            return
        m, p = self.model, self.c
        clear = force
        sig = self._body_signature()
        if sig != self._body_sig:
            clear = True
        if clear or not self.widget.get_first_child():
            self._body_sig = sig
            self._build_all()
            return
        # the same view: the header and transport follow; the lanes rebuild only when they changed
        self._replace_header()
        self._replace_transport()
        if self.timeline is not None:
            lsig = self._lanes_signature()
            if lsig != self._lanes_sig:
                self._lanes_sig = lsig
                self.timeline.rebuild()
        if self.stage is not None:
            self._update_stage_chords(animate=False)
            self.stage_lane.queue_draw()
            self.stage_beats.queue_draw()

    def _build_all(self) -> None:
        self._stop_pop()
        self._stop_pulse()
        self._clear_stage_drag()
        clear_box(self.widget)
        if self.timeline is not None:
            self.timeline.dispose()
        if getattr(self, "current_frame", None) is not None:
            self.current_frame.stop()
        self.timeline = None
        self.stage = None
        self.transport = None
        self.count_label = None
        # new (empty) Big chord cards: their diagrams are filled again
        self._stage_key = None
        m, p = self.model, self.c
        if p is None or getattr(m, "sheet", None) is None or getattr(m, "base", None) is None:
            return
        self.header_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget.append(self.header_slot)
        self._replace_header()
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.set_vexpand(True)
        self.body = body
        if not p.timeline:
            lab = _label(tr("This song has no chords to practise yet."), xalign=.5)
            lab.set_name("practice-empty")
            lab.set_vexpand(True)
            body.append(lab)
        elif _view_name(getattr(m, "practice_view", "timeline")) == "timeline":
            self.timeline = TimelineView(p, m, naming=self.naming, left_handed=self.left_handed,
                                         show_tooltips=self.show_timeline_tooltips,
                                         on_hide_tooltips=self.hide_timeline_tooltips)
            self._lanes_sig = self._lanes_signature()
            body.append(self.timeline)
        else:
            body.append(self._stage())
        # the count-in's big beat number over the lanes / the stage
        over = Gtk.Overlay()
        over.set_vexpand(True)
        over.set_child(body)
        count = _label("", "title-1", xalign=.5)
        count.set_name("practice-count-in")
        count.add_css_class("osd")
        count.add_css_class("chords-card")
        count.set_halign(Gtk.Align.CENTER)
        count.set_valign(Gtk.Align.CENTER)
        count.set_size_request(96, 96)
        count.set_can_target(False)
        over.add_overlay(count)
        self.count_label = count
        self._show_count()
        self.widget.append(over)
        self.transport_slot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget.append(self.transport_slot)
        self._replace_transport()

    def _replace_header(self) -> None:
        m, p = self.model, self.c
        slot = getattr(self, "header_slot", None)
        if slot is None or p is None or m.sheet is None:
            return
        clear_box(slot)
        sheet = m.sheet
        sub = []
        if p.loading:
            sub.append(tr("Starting…"))
        if sheet.capo > 0:
            sub.append(trf("Capo {0}", [sheet.capo]))
        if not p.has_audio:
            sub.append(trf("No audio: a clock plays the chords at {0} BPM", [round(getattr(m, "shown_tempo", None) or 90)]))
        if p.has_audio and m.options.transpose != 0:
            sub.append(tr("Transposed: the recording still sounds in its own key"))
        title = m.base.title or (m.current.title if getattr(m, "current", None) is not None else "")
        slot.append(header(trf("Practice: {0}", [title]), " · ".join(sub) or None, [], self.on_back, "practice-back",
                           width=self.width))

    # --- Big chord ------------------------------------------------------------------------------

    def _stage(self) -> Gtk.Widget:
        m, p = self.model, self.c
        stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_LG)
        stage.set_name("practice-stage")
        for side in ("top", "bottom", "start", "end"):
            getattr(stage, f"set_margin_{side}")(SPACE_LG)
        stage.set_vexpand(True)
        lane = Gtk.DrawingArea()
        lane.set_name("chord-lane")
        lane.set_content_height(self._lane_height())
        lane.set_draw_func(self._draw_lane)
        lane.set_tooltip_text(tr("Drag across the chords to loop them; click to jump there"))
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._lane_drag_begin)
        drag.connect("drag-update", self._lane_drag_update)
        drag.connect("drag-end", self._lane_drag_end)
        # a drag the desktop takes away (focus loss, a popup) leaves no ghost loop behind
        drag.connect("cancel", lambda *_a: self._clear_stage_drag(redraw=True))
        lane.add_controller(drag)
        self.stage_lane = lane
        stage.append(lane)
        row = Gtk.Box(spacing=SPACE_XL)
        row.set_halign(Gtk.Align.CENTER)
        row.set_valign(Gtk.Align.CENTER)
        row.set_vexpand(True)
        self.current_frame = GlowFrame(duration=.45, padding=SPACE_LG, base="surface_container_low", base_alpha=1.0,
                                       glow_alpha=.25, border_lit=.35)
        self.current_frame.set_name("current-chord")
        self.current_frame.set_valign(Gtk.Align.CENTER)
        row.append(self.current_frame)
        nxt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        nxt.set_valign(Gtk.Align.CENTER)
        nxt.append(_label(tr("Next"), "chords-dim", xalign=.5))
        big = self.big_size()
        self.ring = CountdownRing(big * .62, self._ring_state, stroke=5)
        self.ring.set_name("next-chord")
        nxt.append(self.ring)
        self.beats_left = _label("", xalign=.5)
        self.beats_left.set_name("beats-left")
        nxt.append(self.beats_left)
        row.append(nxt)
        stage.append(row)
        beats = Gtk.DrawingArea()
        beats.set_name("beat-dots")
        beats.set_content_height(84)
        beats.set_draw_func(self._draw_beats)
        self.stage_beats = beats
        stage.append(beats)
        self.stage = stage
        self._shown = -2
        self._stage_key = None
        self._update_stage_chords(animate=False)
        self._shown = index_at(p, self._position())
        return stage

    def big_size(self) -> float:
        return max(130.0, min(260.0, min(self.width * .32, self.height - 330)))

    def _lane_painter(self, width: float) -> ChordLanePainter:
        p = self.c
        names = ["" if x.chord is None else chord_name(x.chord, self.naming) for x in p.timeline]
        return ChordLanePainter(p.timeline, p.beats, self._position(), names, color_scheme(), radius=corner_radius(),
                                loop_a=p.loop_a, loop_b=p.loop_b, beats_per_bar_=beats_per_bar(p),
                                preview=self._stage_preview, beat_phase=int(getattr(p, "beat_phase", 0) or 0))

    def _draw_lane(self, _a, cr, w, h) -> None:
        p = self.c
        if p is None or w <= 0 or h <= 0:
            return
        self._lane_painter(w).paint(cr, w, h)

    # dragging across the Big chord lane: an A–B loop over the chords dragged over; a click jumps
    def _lane_drag_begin(self, _g, x, _y) -> None:
        if self.c is None:
            return
        w = max(1, self.stage_lane.get_width())
        self._stage_drag = (x, self._lane_painter(w).time_at(x, w))

    def _lane_drag_update(self, _g, dx, _dy) -> None:
        if self._stage_drag is None or abs(dx) < 3:
            return
        x0, a = self._stage_drag
        w = max(1, self.stage_lane.get_width())
        self._stage_preview = (a, self._lane_painter(w).time_at(x0 + dx, w))
        self.stage_lane.queue_draw()

    def _clear_stage_drag(self, redraw: bool = False) -> None:
        had = self._stage_preview is not None
        self._stage_drag = None
        self._stage_preview = None
        if redraw and had and self.stage is not None:
            self.stage_lane.queue_draw()

    def _lane_drag_end(self, _g, dx, _dy) -> None:
        drag, self._stage_drag = self._stage_drag, None
        self._stage_preview = None
        p = self.c
        if drag is None or p is None:
            return
        x0, a = drag
        w = max(1, self.stage_lane.get_width())
        if abs(dx) < 3:
            call(p.seek, max(0.0, min(self._lane_painter(w).time_at(x0, w), p.duration)))
        else:
            loop = snap_loop(p.timeline, a, self._lane_painter(w).time_at(x0 + dx, w))
            if loop is not None:
                set_player_loop(p, *loop)
        self.stage_lane.queue_draw()

    def _ring_state(self):
        p = self.c
        if p is None:
            return 0.0, False
        t = self._position()
        i = index_at(p, t)
        tl = p.timeline
        cur = tl[i] if 0 <= i < len(tl) else None
        nxt = tl[i + 1] if i + 1 < len(tl) else None
        if nxt is None:
            return 0.0, False
        progress = 0.0 if cur is None else max(0.0, min(1.0, (t - cur.start) / max(.001, cur.end - cur.start)))
        left = math.ceil(max(0.0, nxt.start - t) / max(.05, p.beat_length))
        return progress, left <= 1

    def _update_beats_left(self) -> None:
        p = self.c
        if p is None or getattr(self, "beats_left", None) is None:
            return
        t = self._position()
        i = index_at(p, t)
        nxt = p.timeline[i + 1] if i + 1 < len(p.timeline) else None
        if nxt is None:
            text = tr("Last chord")
        else:
            left = math.ceil(max(0.0, nxt.start - t) / max(.05, p.beat_length))
            text = tr("in 1 beat") if left == 1 else trf("in {0} beats", [left])
        if self.beats_left.get_text() != text:
            self.beats_left.set_text(text)

    def _update_stage_chords(self, animate: bool) -> None:
        p, m = self.c, self.model
        if p is None or self.stage is None:
            return
        t = self._position()
        i = index_at(p, t)
        tl = p.timeline
        cur = tl[i] if 0 <= i < len(tl) else None
        nxt = tl[i + 1] if i + 1 < len(tl) else None
        big = self.big_size()
        mode = getattr(m, "chord_diagram_mode", "guitar")
        # a new timeline (capo, transpose, easy, an edit) or other names change what is shown
        key = (id(p), id(tl), i, None if cur is None else f"{cur.chord}", None if nxt is None else f"{nxt.chord}",
               mode, big, f"{self.naming}", self.left_handed)
        if self._stage_key != key:
            self._stage_key = key
            if cur is None or cur.chord is None:
                lab = _label(tr("Get ready…") if i < 0 else tr("No chord"), "title-4", xalign=.5)
                lab.set_size_request(int(big), int(big * 1.35))
                self.current_frame.set_content(lab)
                self.current_diagram = None
            else:
                width = big * 1.15 if mode == "piano" else (big * .95 if mode == "bass" else big)
                d = diagram_for(m, cur.chord, width=width, naming=self.naming, left_handed=self.left_handed,
                                highlight=True, pop=0.0 if animate else 1.0)
                self.current_frame.set_content(d)
                self.current_diagram = d
            self.current_frame.lit = cur is not None and cur.chord is not None
            self.current_frame.area.queue_draw()
            if nxt is None or nxt.chord is None:
                self.ring.set_content(_label("—", "title-3"))
            else:
                ring = big * .62
                if mode == "piano":
                    d = fit_in_ring(lambda w: diagram_for(m, nxt.chord, width=w, naming=self.naming,
                                                          left_handed=self.left_handed, show_notes=False),
                                    big * .48, ring, 5)
                else:
                    d = fit_in_ring(lambda w: diagram_for(m, nxt.chord, width=w, naming=self.naming,
                                                          left_handed=self.left_handed, show_fingers=False),
                                    big * .34, ring, 5)
                self.ring.set_content(d)
            if animate:
                self._pop()
                if getattr(p, "playing", False):
                    self.current_frame.flash()
        self._update_beats_left()

    def _pop(self) -> None:
        """The finger dots pop in again (650 ms, on the diagram's frame clock)."""
        d = getattr(self, "current_diagram", None)
        if d is None or not hasattr(d, "set_pop"):
            return
        self._stop_pop()
        self._pop_start = time.monotonic()
        d.set_pop(0.0)
        try:
            ident = d.add_tick_callback(self._pop_frame)
        except Exception:  # noqa: BLE001
            d.set_pop(1.0)
            return
        # the end state for sure, even when no frame is drawn (window covered, a slow display)
        self._pop_timer = (d, ident, GLib.timeout_add(700, self._pop_end))

    def _pop_end(self) -> bool:
        if self._pop_timer is not None:
            self._pop_timer = (self._pop_timer[0], self._pop_timer[1], None)
        self._stop_pop()
        return False

    def _pop_frame(self, d, _clock) -> bool:
        if self._pop_start is None or d is not getattr(self, "current_diagram", None):
            t, self._pop_timer = self._pop_timer, None
            if t is not None and t[2] is not None:
                try:
                    GLib.source_remove(t[2])   # its end timer goes with it
                except Exception:  # noqa: BLE001
                    pass
            return GLib.SOURCE_REMOVE
        k = (time.monotonic() - self._pop_start) / .65
        d.set_pop(min(1.0, k))
        if k >= 1:
            t, self._pop_timer = self._pop_timer, None
            if t is not None and t[2] is not None:
                GLib.source_remove(t[2])
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _stop_pop(self) -> None:
        t = self._pop_timer
        self._pop_timer = None
        self._pop_start = None
        if t is not None:
            d, ident, end = t
            try:
                d.remove_tick_callback(ident)
            except Exception:  # noqa: BLE001
                pass
            if end is not None:
                try:
                    GLib.source_remove(end)
                except Exception:  # noqa: BLE001
                    pass
            if hasattr(d, "set_pop"):
                d.set_pop(1.0)

    def _draw_beats(self, _a, cr, w, h) -> None:
        """The bar's beat dots (the first beat big) and the strum arrows of the pattern."""
        p = self.c
        if p is None:
            return
        s = color_scheme()
        reduced = reduced_motion()
        in_bar, slot = beats_and_strum_state(p, self._position())
        bpb = beats_per_bar(p)
        compound = _is_compound(p)
        second = getattr(p, "secondary_accent_beat", None)
        second = second - 1 if isinstance(second, int) and not isinstance(second, bool) else -1
        cy = 14
        # the meter decides the dots (5/4: five, 12/8: twelve, squeezed to the width)
        gap = min(32.0, max(14.0, (w - 24) / max(1, bpb)))
        x0 = w / 2 - gap * (bpb - 1) / 2
        for b in range(bpb):
            r = (10.0 if b == 0 else (8.0 if b == second else 7.0)) * (1.25 if b == in_bar and not reduced else 1)
            r = min(r, gap * .45)
            x = x0 + b * gap
            fill = s["primary"] if b == in_bar else (rgba(s["primary"], .35) if b < in_bar else s["surface_container_highest"])
            circle(cr, x, cy, r, fill)
            ring = s["primary"] if b == 0 else (rgba(s["primary"], .7) if b == second else s["outline_variant"])
            circle(cr, x, cy, r, ring, stroke=2 if b == 0 else (1.5 if b == second else 1))
        slots = strum_slot_count(p)
        pattern = (self.c.strum or "").ljust(slots)[:slots]
        step = 34.0 if slots <= 10 else min(26.0, max(16.0, (w - 16) / slots))
        sx0 = w / 2 - step * slots / 2 + step / 2
        for k in range(slots):
            x = sx0 + k * step
            ch = pattern[k]
            on = k == slot
            size = 28 if on and not reduced else 22
            col = s["outline_variant"] if ch == " " else (s["primary"] if on else s["on_surface_variant"])
            ay = 44
            if ch in ("D", "U"):
                down = ch == "D"
                half = size * .38
                y1, y2 = (ay - half, ay + half) if down else (ay + half, ay - half)
                line(cr, x, y1, x, y2, col, 2.2, cairo.LINE_CAP_ROUND)
                tip = y2
                d = 1 if down else -1
                line(cr, x - size * .25, tip - d * size * .25, x, tip, col, 2.2, cairo.LINE_CAP_ROUND)
                line(cr, x + size * .25, tip - d * size * .25, x, tip, col, 2.2, cairo.LINE_CAP_ROUND)
            else:
                line(cr, x - size * .25, ay, x + size * .25, ay, col, 2.2, cairo.LINE_CAP_ROUND)
            label = f"{k + 1}" if compound else (f"{k // 2 + 1}" if k % 2 == 0 else "&")
            draw_text(cr, label, x, ay + 26, 11, text_accent(s) if on else s["on_surface_variant"], center=True)

    # --- transport ------------------------------------------------------------------------------

    def _update_seek(self, t: float) -> None:
        sc = getattr(self, "seek_scale", None)
        if sc is None or self.c is None:
            return
        self._quiet_seek = True
        try:
            sc.set_value(max(0.0, min(t, max(self.c.duration, .001))))
        finally:
            self._quiet_seek = False
        if getattr(self, "time_label", None) is not None:
            self.time_label.set_text(self._time_text(t))

    def _time_text(self, t: float) -> str:
        if getattr(self, "_compact_time", False) and self.c is not None:
            return f"{duration_label(t)} / {duration_label(self.c.duration)}"
        return duration_label(t)

    def _stop_pulse(self) -> None:
        if self._pulse_id is not None:
            try:
                GLib.source_remove(self._pulse_id)
            except Exception:  # noqa: BLE001
                pass
            self._pulse_id = None

    def _replace_transport(self) -> None:
        slot = getattr(self, "transport_slot", None)
        if slot is None or self.c is None or self._disposed:
            return
        self._stop_pulse()
        clear_box(slot)
        self.transport = self._transport()
        slot.append(self.transport)

    def _play_button(self, p) -> Gtk.Button:
        """Play / Pause as a filled symbol button (the original since 1.2.2), its key in the tooltip;
        during the count-in it shows the beat and stops the count."""
        play = Gtk.Button()
        play.set_name("practice-play")
        play.add_css_class("suggested-action")
        play.add_css_class("circular")
        if p.loading:
            sp = Gtk.Spinner()
            sp.start()
            play.set_child(sp)
            play.set_tooltip_text(tr("Starting…"))
        elif self._count is not None:
            play.set_icon_name("media-playback-stop-symbolic")
            play.set_tooltip_text(tr("Stop the count-in (Space)"))
        else:
            play.set_icon_name("media-playback-pause-symbolic" if p.playing else "media-playback-start-symbolic")
            play.set_tooltip_text(tr("Pause (Space)") if p.playing else tr("Play (Space)"))
        play.connect("clicked", lambda *_: self.toggle_play())
        return play

    def _speed_controls(self, p) -> list:
        """Slower · "75 % · 72 BPM" · faster, then the presets 50 / 75 / 100 % (wide range:
        40 / 50 / 75 / 100 / 120 %)."""
        m = self.model
        lo, hi = speed_limits(p)
        sp = float(getattr(p, "speed", 1.0) or 1.0)
        box = Gtk.Box(spacing=2)
        box.set_name("practice-speed-fine")
        down = _icon_button("list-remove-symbolic", tr("Slower ([)"))
        down.set_name("practice-slower")
        down.set_sensitive(sp > lo + 1e-6)
        down.connect("clicked", lambda *_: self.change_speed(-1))
        up = _icon_button("list-add-symbolic", tr("Faster (])"))
        up.set_name("practice-faster")
        up.set_sensitive(sp < hi - 1e-6)
        up.connect("clicked", lambda *_: self.change_speed(1))
        tempo = getattr(m, "shown_tempo", None)
        lab = _label(speed_label(sp, tempo), "numeric", xalign=.5)
        lab.set_name("practice-speed-label")
        lab.set_tooltip_text(tr("Speed (the pitch stays)"))
        lab.set_width_chars(len(speed_label(1.2, tempo)) if tempo else 5)
        box.append(down)
        box.append(lab)
        box.append(up)
        speeds = speed_presets(p)
        presets = segmented([(f, f"{round(f * 100)} %", None, None) for f in speeds],
                            next((f for f in speeds if abs(f - sp) < 1e-6), None),
                            lambda v: call(p.set_speed, v), name="practice-speed")
        return [box, presets]

    def _transport(self) -> Gtk.Widget:
        m, p = self.model, self.c
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.set_name("practice-transport")
        if p.loading:
            bar = Gtk.ProgressBar()
            bar.set_name("practice-loading")
            bar.set_pulse_step(.08)
            bar.pulse()
            outer.append(bar)
            if not reduced_motion():
                def pulse(bar=bar):
                    # ends with the bar (a new transport, the page gone) or when loading is over
                    if self._disposed or bar.get_root() is None or not getattr(self.c, "loading", False):
                        self._pulse_id = None
                        return False
                    bar.pulse()
                    return True
                self._pulse_id = GLib.timeout_add(80, pulse)
        else:
            outer.append(Gtk.Separator())
        w = self.width
        times = w >= 520
        single = w >= 1120
        play_on_seek = w >= 680
        self._compact_time = not times

        restart = _icon_button("view-refresh-symbolic", tr("Restart (Home)"))
        restart.set_name("practice-restart")
        restart.connect("clicked", lambda *_: call(p.restart))
        prev = _icon_button("media-skip-backward-symbolic", tr("Chord back (←)"))
        prev.set_name("practice-prev")
        prev.connect("clicked", lambda *_: call(p.step, -1))
        play = self._play_button(p)
        nxt = _icon_button("media-skip-forward-symbolic", tr("Chord on (→)"))
        nxt.set_name("practice-next")
        nxt.connect("clicked", lambda *_: call(p.step, 1))
        play_buttons = [restart, prev, play, nxt]

        speed_loop = []
        if getattr(getattr(m, "base", None), "tempo", None) is not None:
            speed_loop.append(tempo_choice(m))
        speed_loop.extend(self._speed_controls(p))
        loop_label = tr("Loop A–B") if p.loop_a is None else (tr("Set B") if p.loop_b is None else tr("New loop"))
        loop = Gtk.Button()
        loop.set_name("practice-loop")
        loop.set_tooltip_text(tr("Loop A–B (L)"))
        li = Gtk.Box(spacing=6)
        li.append(Gtk.Image.new_from_icon_name("media-playlist-repeat-symbolic"))
        li.append(Gtk.Label(label=loop_label))
        loop.set_child(li)
        loop.connect("clicked", lambda *_: call(p.mark_loop))
        speed_loop.append(loop)
        if p.loop_a is not None:
            clr = _icon_button("window-close-symbolic", tr("Clear the loop (Shift+L)"))
            clr.set_name("practice-loop-clear")
            clr.connect("clicked", lambda *_: call(p.clear_loop))
            speed_loop.append(clr)
        count = Gtk.ToggleButton(label=tr("Count-in"))
        count.set_name("practice-count-in-toggle")
        count.add_css_class("flat")
        count.set_tooltip_text(tr("Count one bar in before playing"))
        count.set_active(self.count_in_on)
        count.connect("toggled", lambda b: self._set_setting("practice_count_in", bool(b.get_active())))
        speed_loop.append(count)
        for x in speed_loop:
            x.set_valign(Gtk.Align.CENTER)

        seek = Gtk.Box(spacing=SPACE_SM)
        seek.set_hexpand(True)
        t = self._position()
        self.time_label = _label(self._time_text(t), "numeric", "caption")
        self.time_label.set_name("practice-time")
        seek.append(self.time_label)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        col.set_hexpand(True)
        col.set_valign(Gtk.Align.CENTER)
        adj = Gtk.Adjustment(value=max(0.0, min(t, max(p.duration, .001))), lower=0, upper=max(p.duration, .001),
                             step_increment=1, page_increment=5)
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        scale.set_draw_value(False)
        scale.set_name("practice-seek")
        scale.set_hexpand(True)
        scale.set_size_request(80, -1)

        def change(_s, _scroll, value):
            if not self._quiet_seek:
                call(p.seek, max(0.0, min(value, p.duration)))
            return False
        scale.connect("change-value", change)
        self.seek_scale = scale
        col.append(scale)
        inst = getattr(m, "solo_instrument", "all")
        if p.duration > 0 and p.activity_spans_for(inst):
            strip = Gtk.DrawingArea()
            strip.set_name("practice-activity-strip")
            strip.set_content_height(4)
            strip.set_margin_start(14)
            strip.set_margin_end(14)
            s = color_scheme()
            painter = ActivityStripPainter(p.duration, p.activity_spans_for("all"), p.activity_spans_for(inst),
                                           s["primary"] if inst == "all" else s["tertiary"], s["outline_variant"])
            strip.set_draw_func(lambda _a, cr, ww, hh: painter.paint(cr, ww, hh))
            col.append(strip)
        seek.append(col)
        if times:
            seek.append(_label(duration_label(p.duration), "numeric", "caption"))

        # icons with their names; the names written out too when the bar has room
        labelled = w >= 900
        view = segmented([("timeline", tr("Timeline") if labelled else None, "view-continuous-symbolic", tr("Timeline")),
                          ("big", tr("Big chord") if labelled else None, "view-grid-symbolic", tr("Big chord"))],
                         _view_name(getattr(m, "practice_view", "timeline")), self._set_view, name="practice-view")
        view.set_valign(Gtk.Align.CENTER)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
        body.set_margin_start(SPACE_MD)
        body.set_margin_end(SPACE_MD)
        body.set_margin_top(SPACE_XS)
        body.set_margin_bottom(SPACE_SM)
        buttons = Gtk.Box(spacing=2)
        for b in play_buttons:
            b.set_valign(Gtk.Align.CENTER)
            buttons.append(b)
        if single:
            row = Gtk.Box(spacing=SPACE_SM)
            row.append(buttons)
            row.append(seek)
            row.append(view)
            body.append(row)
            wrap = WrapBox(SPACE_SM, SPACE_XS, align="center")
            for x in speed_loop:
                wrap.append(x)
            body.append(wrap)
        elif play_on_seek:
            row = Gtk.Box(spacing=SPACE_XS)
            row.append(buttons)
            row.append(seek)
            row.append(view)
            body.append(row)
            wrap = WrapBox(SPACE_SM, SPACE_XS, align="center")
            for x in speed_loop:
                wrap.append(x)
            body.append(wrap)
        else:
            row = Gtk.Box(spacing=SPACE_XS)
            row.append(seek)
            row.append(view)
            body.append(row)
            wrap = WrapBox(SPACE_SM, SPACE_XS, align="center")
            wrap.append(buttons)
            for x in speed_loop:
                wrap.append(x)
            body.append(wrap)
        outer.append(body)
        return outer

    def _set_view(self, value: str) -> None:
        m = self.model
        try:
            from chords.library import PracticeView
            v = PracticeView(value)
        except Exception:
            v = value
        call(getattr(m, "set_practice_view", None), v)
        # the keys (Space, ← / →) stay with the page
        self.widget.grab_focus()
