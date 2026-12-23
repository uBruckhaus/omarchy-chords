"""Practice's Timeline view (port of timeline_view.dart).

The song scrolls right → left under a fixed play line (30 % from the left), in collapsible lane
cards:

- Chords: blocks as long as the chords with the name and a small diagram (guitar, piano or
  bass), the current one in the accent, the next one pulsing gently in the last beat;
- Solo: per instrument (Guitar, Guitar 1/2, Violin, Saxophone, Trumpet, Flute, Keys …): six
  string lines with fret chips (guitars), four strings with spelled notes (violin) or a pitch
  ribbon (keys / winds); solo sections shaded and talking marked;
- Notation (adaptive clef), Bass (4-string tab), Drums (hat / snare / kick).

Bar lines and beat ticks run across every lane; section labels sit over the chords. Zoom shows
Live (1 s), 2, 4, 8 or 16 seconds; dragging scrubs (seeks), a click jumps there; the A–B loop is
shaded. A dock shows the current chord big, the next one in a countdown ring, and the filters
(Instrument with Prev/Next phrase, Notation, Timelines, Audio channels). Lanes reorder by drag
and drop and split side by side.

Smooth: one painter per lane, repainted by :class:`TimelineClock` (the widget's frame clock runs
it on between the player's position reports, at most ~60 times a second, and stops by itself
while the window is hidden); no widgets are rebuilt per frame. What a lane draws the same in
every frame (strings, staff, gutter, chord diagrams, fret chips, text) is kept as cached images
and Pango layouts, so a frame is mostly blits. Reduced motion: no pulsing, the lanes move in
steps of one beat. Shift+drag on a lane sets an A–B loop (snapped to the chords).
"""

from __future__ import annotations

import math
import time
from bisect import bisect_left, bisect_right

import cairo
from gi.repository import Gdk, GLib, GObject, Gtk

from ui.chord_diagram import (ChordDiagram, ChordDiagramColors, ChordDiagramPainter, chord_name, circle,
                              color_scheme, corner_radius, draw_text, duration_label, fill_rrect, fret_readout,
                              key_name, lerp_color, line, measure_text, paint_sprite, reduced_motion, rgba,
                              rounded_rect, set_color, shape_for, sprite, stroke_rrect, text_accent, text_layout,
                              layout_size, tr, trf)

#: Where the play line sits, as a share of the width.
PLAY_LINE_AT = .3

SPACE_XS, SPACE_SM, SPACE_MD, SPACE_LG, SPACE_XL = 4, 8, 12, 16, 24


def beats_per_bar(p) -> int:
    for name in ("BEATS_PER_BAR", "beats_per_bar"):
        v = getattr(p, name, None)
        if isinstance(v, int) and v > 0:
            return v
    return 4


def instrument_display_name(inst: str) -> str:
    try:
        from ui.model import instrument_display_name as shell_name
        return shell_name(inst)
    except Exception:
        pass
    return {
        "all": tr("All"), "guitar": tr("Guitar"), "guitar1": tr("Guitar 1"), "guitar2": tr("Guitar 2"),
        "guitar3": tr("Guitar 3"), "violin": tr("Violin"), "saxophone": tr("Saxophone"), "trumpet": tr("Trumpet"),
        "flute": tr("Flute"), "keys": tr("Keys"), "bass": tr("Bass"), "drums": tr("Drums"),
    }.get(inst, tr("Lead"))


# --- fast look-ups in a sorted timeline (bisect instead of a scan per frame) -----------------------

_BOUNDS: dict = {}


def _bounds(items):
    """(starts, ends) of ``items`` (sorted by time), cached per list; None when the ends are not
    in order (then the caller scans)."""
    key = id(items)
    hit = _BOUNDS.get(key)
    if hit is not None and hit[0] is items and hit[1] == len(items):
        return hit[2]
    starts = [x.start for x in items]
    ends = [x.end for x in items]
    ok = all(starts[i] <= starts[i + 1] for i in range(len(starts) - 1)) and \
        all(ends[i] <= ends[i + 1] for i in range(len(ends) - 1))
    val = (starts, ends) if ok else None
    if len(_BOUNDS) > 24:
        _BOUNDS.clear()
    _BOUNDS[key] = (items, len(items), val)
    return val


def timeline_index(tl, t: float) -> int:
    """The item of a sorted timeline at ``t`` (the first one not over yet, -1 before the first;
    the last one after the end) by binary search."""
    if not tl:
        return -1
    b = _bounds(tl)
    if b is None:
        for i, c in enumerate(tl):
            if t < c.end:
                return i if t >= c.start else i - 1
        return len(tl) - 1
    i = bisect_right(b[1], t)
    if i >= len(tl):
        return len(tl) - 1
    return i if t >= tl[i].start else i - 1


def index_at(p, t: float) -> int:
    """The chord at ``t`` (index into ``p.timeline``), -1 before the first: the player's
    ``index_at`` as a binary search (it scans the whole song, several times a frame)."""
    tl = getattr(p, "timeline", None)
    if tl is None:
        return p.index_at(t)
    return timeline_index(tl, t)


def visible_range(items, frm: float, to: float) -> tuple[int, int]:
    """[lo, hi) of the items of a sorted list that overlap ``frm`` … ``to``."""
    b = _bounds(items)
    if b is None:
        return 0, len(items)
    return bisect_left(b[1], frm), bisect_right(b[0], to)


def listen(obj, fn) -> bool:
    """ChangeNotifier ``add_listener`` (False when ``obj`` has none)."""
    add = getattr(obj, "add_listener", None)
    if callable(add):
        add(fn)
        return True
    return False


def unlisten(obj, fn) -> None:
    rm = getattr(obj, "remove_listener", None)
    if callable(rm):
        try:
            rm(fn)
        except Exception:
            pass


def call(fn, *args, **kw):
    """Calls a model / player method; its Task (if any) runs on its own."""
    if fn is None:
        return None
    try:
        return fn(*args, **kw)
    except Exception as e:  # a failing button must not take the page down
        import sys
        print(f"chords: {getattr(fn, '__name__', fn)} failed: {e}", file=sys.stderr)
        return None


class TimelineGeometry:
    """Time ↔ x for a lane ``width`` wide showing ``seconds`` with ``t`` under the play line."""

    def __init__(self, width: float, seconds: float, t: float):
        # a lane that is not laid out yet (0 px) still maps time without dividing by zero
        self.width = max(1.0, float(width)) if math.isfinite(width) else 1.0
        self.seconds = float(seconds) if seconds > 0 else 1.0
        self.t = float(t) if math.isfinite(t) else 0.0

    @property
    def play_x(self) -> float:
        return self.width * PLAY_LINE_AT

    @property
    def pixels_per_second(self) -> float:
        return self.width / self.seconds

    def x_of(self, time_: float) -> float:
        return self.play_x + (time_ - self.t) * self.pixels_per_second

    def time_at(self, x: float) -> float:
        return self.t + (x - self.play_x) / self.pixels_per_second

    @property
    def from_(self) -> float:
        """The time span drawn (a little beyond both edges)."""
        return self.time_at(-40)

    @property
    def to(self) -> float:
        return self.time_at(self.width + 40)


class TimelineClock:
    """The time the lanes show: the player's position, run on smoothly by a ticker between its
    reports while playing; in reduced motion snapped to the beat (one step per beat)."""

    FRAME_MS = 16
    #: At most one frame in this many microseconds (a 144 Hz screen still draws ~60 frames).
    MIN_FRAME_US = 14000

    def __init__(self, p, widget: Gtk.Widget | None = None):
        self.p = p
        self.widget = widget
        self._listeners: list = []
        self._reduced = False
        self._ticker = None
        self._started_us = 0
        self._last_frame_us = 0
        #: an A–B loop being dragged (Shift+drag on a lane), drawn by every lane
        self.loop_preview = None
        self._started = 0.0
        self._elapsed = 0.0
        self._anchor = self.now
        self._anchor_at = 0.0
        self._speed = 1.0
        self._lit = (-2, -2, False, -2, -2, -2, -2)
        self.t = self._shown(self._anchor)
        pos = getattr(p, "position", None)
        listen(pos, self._reported)
        listen(p, self._state)
        self._state()

    # ChangeNotifier
    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def notify_listeners(self) -> None:
        for fn in list(self._listeners):
            fn()

    @property
    def now(self) -> float:
        """The player's own position."""
        pos = getattr(self.p, "position", None)
        v = getattr(pos, "value", pos)
        return float(v or 0.0)

    @property
    def highlight(self) -> float:
        """What is lit: under the play line (t); in reduced motion the player's own position."""
        return self.now if self._reduced else self.t

    @property
    def reduced(self) -> bool:
        return self._reduced

    @reduced.setter
    def reduced(self, v: bool) -> None:
        if v == self._reduced:
            return
        self._reduced = v
        self._state()
        self._set(self._shown(self.now))

    def _reported(self) -> None:
        self._anchor = self.now
        self._anchor_at = self._elapsed
        before = self.t
        self._set(self._shown(self._anchor))
        # reduced motion: the lanes stand still inside a beat, what is lit follows the player
        if self._reduced and self._lit_changed() and self.t == before:
            self.notify_listeners()

    def _lit_changed(self) -> bool:
        p, x = self.p, self.now
        i = index_at(p, x)
        n = i + 1
        tl = p.timeline
        soon = n < len(tl) and 0 < tl[n].start - x <= p.beat_length
        lit = (i, p.note_at(x), soon, p.bass_note_at(x), p.drum_hit_at(x), p.violin_note_at(x), p.beat_at(x))
        if lit == self._lit:
            return False
        self._lit = lit
        return True

    def _state(self) -> None:
        # a player that was disposed (its song closed) never runs the lanes on
        run = (bool(getattr(self.p, "playing", False)) and not self._reduced
               and not getattr(self.p, "_disposed", False))
        if run and self._ticker is None:
            self._elapsed = 0.0
            self._anchor_at = 0.0
            self._anchor = self.now
            self._speed = float(getattr(self.p, "speed", 1.0) or 1.0)
            self._start_ticker()
        elif run:
            # another speed: run on from where the lanes are now, not from the last report
            sp = float(getattr(self.p, "speed", 1.0) or 1.0)
            if sp != self._speed:
                self._anchor = self.t
                self._anchor_at = self._elapsed
                self._speed = sp
        else:
            self._stop_ticker()
            # stopped, or the beat grid changed (½× / 2×): shown from the position again
            self._set(self._shown(self.now))

    def _start_ticker(self) -> None:
        """The widget's frame clock drives the frames (synced to the screen, paused while the
        window is hidden); without a widget (tests) a 16 ms timer."""
        self._started = time.monotonic()
        self._started_us = GLib.get_monotonic_time()
        self._last_frame_us = 0
        w = self.widget
        if w is not None:
            try:
                self._ticker = ("tick", w.add_tick_callback(self._on_tick))
                return
            except Exception:  # noqa: BLE001 - fall back to a timer
                pass
        self._ticker = ("timeout", GLib.timeout_add(self.FRAME_MS, self._on_frame))

    def _stop_ticker(self) -> None:
        if self._ticker is None:
            return
        kind, ident = self._ticker
        self._ticker = None
        try:
            if kind == "tick":
                if self.widget is not None:
                    self.widget.remove_tick_callback(ident)
            else:
                GLib.source_remove(ident)
        except Exception:  # noqa: BLE001 - already gone
            pass

    def _on_tick(self, _widget, frame_clock) -> bool:
        if getattr(self.p, "_disposed", False):
            self._ticker = None
            return GLib.SOURCE_REMOVE
        now = frame_clock.get_frame_time()
        if self._last_frame_us and now - self._last_frame_us < self.MIN_FRAME_US:
            return GLib.SOURCE_CONTINUE
        self._last_frame_us = now
        self.tick(max(0.0, (now - self._started_us) / 1e6))
        return GLib.SOURCE_CONTINUE

    def _on_frame(self) -> bool:
        if getattr(self.p, "_disposed", False):
            self._ticker = None
            return False
        self.tick(time.monotonic() - self._started)
        return True

    def tick(self, elapsed: float) -> None:
        """One frame ``elapsed`` seconds after the ticker started."""
        self._elapsed = elapsed
        # run on from the last report at the playing speed; never more than a quarter second ahead
        ahead = min(.25, (elapsed - self._anchor_at) * self._speed)
        x = self._anchor + ahead
        b = getattr(self.p, "loop_b", None)
        # never past B (also while the lanes wait at B for the wrap to A)
        if b is not None and self._anchor <= b and x > b:
            x = b
        self._set(max(0.0, min(x, max(float(self.p.duration or 0), 0.0))))

    def _shown(self, x: float) -> float:
        if not self._reduced:
            return x
        i = self.p.beat_at(x)
        return x if i < 0 else self.p.beats[i]

    def _set(self, x: float) -> None:
        if x == self.t:
            return
        self.t = x
        self.notify_listeners()

    @property
    def running(self) -> bool:
        return self._ticker is not None

    def dispose(self) -> None:
        self._stop_ticker()
        unlisten(getattr(self.p, "position", None), self._reported)
        unlisten(self.p, self._state)
        self._listeners.clear()


# --- painting helpers shared by every lane -------------------------------------------------------

def paint_loop_preview(cr, height: float, g: TimelineGeometry, preview, scheme: dict, top: float = 0) -> None:
    """The A–B loop being dragged (Shift+drag): shaded with dashed edges."""
    if not preview:
        return
    a, b = min(preview), max(preview)
    x1, x2 = g.x_of(a), g.x_of(b)
    cr.rectangle(x1, top, x2 - x1, height - top)
    set_color(cr, scheme["tertiary"], .22)
    cr.fill()
    cr.save()
    cr.set_dash([4.0, 3.0])
    for x in (x1, x2):
        line(cr, x, top, x, height, scheme["tertiary"], 2)
    cr.restore()


def paint_timeline_grid(cr, width: float, height: float, g: TimelineGeometry, p, scheme: dict, top: float = 0,
                        preview=None) -> None:
    """Bar lines, beat ticks and the A–B loop: the same in every lane (``preview``: a loop being
    dragged)."""
    paint_loop_preview(cr, height, g, preview, scheme, top)
    a, b = getattr(p, "loop_a", None), getattr(p, "loop_b", None)
    if a is not None:
        x1 = g.x_of(a)
        x2 = x1 + 3 if b is None else g.x_of(b)
        cr.rectangle(x1, top, x2 - x1, height - top)
        set_color(cr, scheme["tertiary"], .14)
        cr.fill()
        line(cr, x1, top, x1, height, scheme["tertiary"], 2)
        if b is not None:
            line(cr, x2, top, x2, height, scheme["tertiary"], 2)
    beats = p.beats
    if not beats:
        return
    bpb = beats_per_bar(p)
    is_downbeat = getattr(p, "is_downbeat", None)
    first = max(0, p.beat_at(g.from_))
    bar_col = scheme["outline_variant"]
    tick_col = rgba(scheme["outline_variant"], .55)
    i = first
    while i < len(beats) and beats[i] <= g.to:
        x = g.x_of(beats[i])
        down = bool(is_downbeat(i)) if callable(is_downbeat) else (i % bpb == 0)
        if down:
            line(cr, x, top, x, height, bar_col, 1.5)
        else:
            # beat ticks at the top and bottom edge
            line(cr, x, top, x, top + 6, tick_col, 1)
            line(cr, x, height - 6, x, height, tick_col, 1)
        i += 1


def paint_play_line(cr, width: float, height: float, g: TimelineGeometry, scheme: dict, head: bool = False) -> None:
    x = g.play_x
    line(cr, x, 0, x, height, scheme["on_surface"], 2.5, cairo.LINE_CAP_ROUND)
    if head:
        cr.new_path()
        cr.move_to(x - 7, 0)
        cr.line_to(x + 7, 0)
        cr.line_to(x, 9)
        cr.close_path()
        set_color(cr, scheme["on_surface"])
        cr.fill()


class LanePainter:
    """What every lane painter shares: the clock, the zoom, the colours."""

    def __init__(self, clock: TimelineClock, seconds: float, scheme: dict, *, radius: float = 0, scale: float = 1.0):
        self.clock = clock
        self.seconds = seconds
        self.scheme = scheme
        self.radius = radius
        self.scale = scale
        #: the screen's device scale (set by the lane widget), so cached images stay sharp
        self.device_scale = 1.0
        self._scheme_key = None

    @property
    def p(self):
        return self.clock.p

    @property
    def preview(self):
        """A loop being dragged on any lane (Shift+drag), or None."""
        return getattr(self.clock, "loop_preview", None)

    @property
    def scheme_key(self) -> tuple:
        if self._scheme_key is None:
            self._scheme_key = tuple(sorted((k, f"{v}") for k, v in self.scheme.items()))
        return self._scheme_key

    def layer(self, cr, name: str, width: float, height: float, draw, *extra) -> None:
        """A part of the lane that only changes with its size, the colours or ``extra`` (strings,
        staff, gutter): drawn once into an image, then painted from it every frame."""
        img = sprite((type(self).__name__, name, self.scheme_key, self.scale, extra), width, height, draw,
                     self.device_scale)
        if img is not None:
            cr.set_source_surface(img, 0, 0)
            cr.rectangle(0, 0, width, height)
            cr.fill()

    def background(self, cr, width: float, height: float) -> None:
        fill_rrect(cr, 0, 0, width, height, self.radius, self.scheme["surface_container_low"])

    def clip(self, cr, width: float, height: float) -> None:
        rounded_rect(cr, 0, 0, width, height, self.radius)
        cr.clip()

    def talk_label(self, cr, text: str, x1: float, x2: float, gutter: float, size: float = 11) -> None:
        """"Talking" readable right of the gutter while its section runs."""
        maxw = max(0.0, x2 - x1 - 8)
        if maxw <= 0:
            return
        lay = text_layout(cr, text, size * self.scale, italic=True, max_width=maxw)
        tw, _th = layout_size(lay)
        set_color(cr, self.scheme["on_surface_variant"])
        cr.move_to(max(x1 + 4, min(gutter + 4, x2 - tw - 4)), 2)
        from gi.repository import PangoCairo
        PangoCairo.show_layout(cr, lay)
        cr.new_path()


def chip_text(scale: float = 1.0, size: float = 12) -> float:
    """A fret chip's height at the text size (labelMedium, about 12 px)."""
    return size * scale * 1.45


def first_note_from(tab, t: float) -> int:
    """First index in sorted ``tab`` with ``start >= t``."""
    lo, hi = 0, len(tab)
    while lo < hi:
        mid = (lo + hi) >> 1
        if tab[mid].start < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _draw_chip_now(cr, x: float, y: float, chip_h: float, lay, tw: float, th: float, *, fill, stroke, text_color,
                   radius: float, stroke_width: float) -> None:
    w = max(chip_h, tw + 8)
    r = min(radius, chip_h / 2)
    fill_rrect(cr, x - w / 2, y - chip_h / 2, w, chip_h, r, fill)
    stroke_rrect(cr, x - w / 2, y - chip_h / 2, w, chip_h, r, stroke, stroke_width)
    set_color(cr, text_color)
    cr.move_to(x - tw / 2, y - th / 2)
    from gi.repository import PangoCairo
    PangoCairo.update_layout(cr, lay)
    PangoCairo.show_layout(cr, lay)
    cr.new_path()


def draw_chip(cr, x: float, y: float, chip_h: float, text: str, text_size: float, *, fill, stroke, text_color,
              radius: float, stroke_width: float = 1.0, weight: int = 700, device_scale: float | None = None) -> None:
    """A note chip centred at (x, y): ``text`` on a rounded box at least ``chip_h`` wide. With
    ``device_scale`` the chip is drawn once into a cached image and blitted after that."""
    lay = text_layout(cr, text, text_size, weight=weight)
    tw, th = layout_size(lay)
    if device_scale is None or chip_h <= 0:
        _draw_chip_now(cr, x, y, chip_h, lay, tw, th, fill=fill, stroke=stroke, text_color=text_color, radius=radius,
                       stroke_width=stroke_width)
        return
    w = max(chip_h, tw + 8)
    pad = stroke_width + 1
    sw, sh = w + 2 * pad, chip_h + 2 * pad

    def draw(c, _w, _h):
        _draw_chip_now(c, sw / 2, sh / 2, chip_h, lay, tw, th, fill=fill, stroke=stroke, text_color=text_color,
                       radius=radius, stroke_width=stroke_width)
    key = ("chip", text, round(text_size, 2), round(chip_h, 2), fill, stroke, text_color, round(radius, 2),
           stroke_width, weight)
    img = sprite(key, sw, sh, draw, device_scale)
    if img is None:
        return
    from ui.chord_diagram import snap
    ox, oy = snap(x - sw / 2, device_scale), snap(y - sh / 2, device_scale)
    cr.set_source_surface(img, ox, oy)
    cr.rectangle(ox, oy, img.get_width() / max(1.0, device_scale), img.get_height() / max(1.0, device_scale))
    cr.fill()


class ChordsLanePainter(LanePainter):
    """The chords lane: a ruler with the section labels on top, the chord blocks below."""

    def __init__(self, clock, seconds, scheme, names, *, radius: float = 0, scale: float = 1.0,
                 name_size: float = 14, label_size: float = 11, left_handed: bool = False, chord_mode: str = "guitar"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.names = names
        self.name_size = name_size
        self.label_size = label_size
        self.left_handed = left_handed
        self.chord_mode = chord_mode
        self._shapes: dict = {}

    @property
    def current(self) -> int:
        """The chord highlighted (under the play line), -1 before the first."""
        return index_at(self.p, self.clock.highlight)

    @property
    def pulse(self):
        """(index, amount) of the next chord pulsing in the last beat before the change, or None."""
        p = self.p
        i = self.current
        n = i + 1
        if n >= len(p.timeline) or p.timeline[n].chord is None:
            return None
        until = p.timeline[n].start - self.clock.highlight
        beat = p.beat_length
        if until <= 0 or until > beat:
            return None
        # a steady mark in reduced motion; else two soft pulses in the beat
        if self.clock.reduced:
            return (n, 1.0)
        return (n, .5 - .5 * math.cos(2 * math.pi * 2 * (1 - until / beat)))

    def ruler_height(self) -> float:
        return self.label_size * self.scale * 1.5 + 6

    def _shape(self, chord):
        if chord not in self._shapes:
            self._shapes[chord] = shape_for(chord)
        return self._shapes[chord]

    def _paint_diagram(self, cr, chord, lit: bool, x: float, y: float, dw: float, dh: float) -> bool:
        """The block's diagram from a cached image (drawn once per chord, look and size)."""
        if self.chord_mode not in ("piano", "bass") and self._shape(chord) is None:
            return False
        key = ("lane-diagram", self.chord_mode, f"{chord}", lit, self.left_handed, self.scheme_key)
        ok = [True]

        def draw(c, _w, _h):
            ok[0] = self._draw_diagram(c, chord, lit, 0, 0, dw, dh)
        img = sprite(key, dw, dh, draw, self.device_scale)
        if img is None:
            return self._draw_diagram(cr, chord, lit, x, y, dw, dh)
        paint_sprite(cr, img, x, y, self.device_scale)
        return ok[0]

    def _draw_diagram(self, cr, chord, lit: bool, x: float, y: float, dw: float, dh: float) -> bool:
        s = self.scheme
        if self.chord_mode == "piano":
            from ui.piano_diagram import PianoChordPainter, piano_keys_for_chord
            # over the lit (accent) block the active keys swap to the inverse colours
            sch = dict(s, primary=s["on_primary"], on_primary=s["primary"]) if lit else s
            cr.save()
            cr.translate(x, y)
            PianoChordPainter(piano_keys_for_chord(chord), chord.root.pitch_class, sch, highlight=lit).paint(cr, dw, dh)
            cr.restore()
            return True
        if self.chord_mode == "bass":
            from ui.bass_diagram import BassChordPainter, bass_shape_for_chord
            cr.save()
            cr.translate(x, y)
            BassChordPainter(bass_shape_for_chord(chord), chord.root.pitch_class, s, left_handed=self.left_handed,
                             show_fingers=dw >= 38, highlight=lit, inverse=lit).paint(cr, dw, dh)
            cr.restore()
            return True
        shape = self._shape(chord)
        if shape is None:
            return False
        colors = ChordDiagramColors.inverse(s) if lit else ChordDiagramColors.lane(s)
        cr.save()
        cr.translate(x, y)
        ChordDiagramPainter(shape, colors, root=chord.root.pitch_class, left_handed=self.left_handed,
                            show_fingers=dw >= 40).paint(cr, dw, dh)
        cr.restore()
        return True

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        ruler = self.ruler_height()
        # section labels (sheet sections, detected solos) on the ruler
        for sp in getattr(p, "spans", []) or []:
            x1, x2 = g.x_of(sp.start), g.x_of(sp.end)
            if x2 < 0 or x1 > width:
                continue
            solo = bool(getattr(sp, "solo", False))
            fill_rrect(cr, x1 + 1, 3, x2 - x1 - 2, ruler - 6, min(self.radius, 4) if self.radius else 4,
                       rgba(s["primary"] if solo else s["secondary"], .22 if solo else .14))
            label = getattr(sp, "label", "") or getattr(sp, "name", "")
            maxw = max(0.0, x2 - x1 - 8)
            if label and maxw > 0:
                lay = text_layout(cr, label, self.label_size * self.scale, weight=600, max_width=maxw)
                tw, th = layout_size(lay)
                # the label stays readable at the left edge while its section runs
                lx = max(x1 + 4, min(4.0, x2 - tw - 4))
                set_color(cr, text_accent(s) if solo else s["on_surface_variant"])
                cr.move_to(lx, ruler / 2 - th / 2)
                from gi.repository import PangoCairo
                PangoCairo.show_layout(cr, lay)
                cr.new_path()
        paint_timeline_grid(cr, width, height, g, p, s, top=ruler, preview=self.preview)
        cur = self.current
        pul = self.pulse
        block_top, block_bottom = ruler + 4, height - 6
        r = min(self.radius, 8) if self.radius else 6
        tl = p.timeline
        lo, hi = visible_range(tl, g.time_at(-10), g.time_at(width + 10))
        for i in range(lo, min(hi, len(tl))):
            c = tl[i]
            x1, x2 = g.x_of(c.start), g.x_of(c.end)
            if x2 < -10 or x1 > width + 10:
                continue
            bx, bw = x1 + 2, (x2 - 2) - (x1 + 2)
            bh = block_bottom - block_top
            if bw <= 0 or c.chord is None:
                continue
            now = i == cur
            past = c.end <= self.clock.highlight
            fill_rrect(cr, bx, block_top, bw, bh, r, s["primary"] if now else
                       (rgba(s["surface_container_high"], .6) if past else s["surface_container_highest"]))
            if not now:
                pulsing = pul is not None and pul[0] == i
                if pulsing:
                    stroke_rrect(cr, bx, block_top, bw, bh, r,
                                 lerp_color(s["outline_variant"], s["primary"], .45 + .55 * pul[1]), 1.5 + 1.5 * pul[1])
                else:
                    stroke_rrect(cr, bx, block_top, bw, bh, r, s["outline_variant"], 1)
            if bw < 20:
                continue
            name = self.names[i] if i < len(self.names) else ""
            color = s["on_primary"] if now else (s["on_surface_variant"] if past else s["on_surface"])
            lay = text_layout(cr, name, self.name_size * self.scale, weight=700, max_width=max(0.0, bw - 12))
            tw, th = layout_size(lay)
            lx = max(bx + 6, min(6.0, bx + bw - tw - 6))
            avail_below = bh - th - 10
            mode = self.chord_mode

            def show_name(y):
                set_color(cr, color)
                cr.move_to(lx, y)
                from gi.repository import PangoCairo
                PangoCairo.show_layout(cr, lay)
                cr.new_path()

            if avail_below >= 34:
                # name above a clear guitar, piano or bass diagram
                show_name(block_top + 4)
                if mode == "piano":
                    dw = min(bw - 10, min(avail_below * 2.25, 118.0))
                    dh = min(avail_below, dw * 0.48)
                    ok = dw >= 44 and dh >= 22
                elif mode == "bass":
                    dw = min(min(avail_below / 1.08, 136.0), bw - 10)
                    dh = min(avail_below, dw * 1.08)
                    ok = dw >= 22 and dh >= 26
                else:
                    dw = min(min(avail_below / 1.15, 148.0), bw - 10)
                    dh = min(avail_below, dw * 1.15)
                    ok = dw >= 24 and dh >= 28
                if ok:
                    dx = max(bx + 5, min(6.0, bx + bw - dw - 5))
                    self._paint_diagram(cr, c.chord, now, dx, block_top + th + 6 + (avail_below - dh) / 2, dw, dh)
            else:
                # compact block: the name at the left, a mini diagram beside it
                show_name(block_top + bh / 2 - th / 2)
                dh = bh - 6
                right_room = (bx + bw) - (lx + tw + 6) - 4
                if mode == "piano":
                    dw = min(right_room, dh * 2.2)
                    ok = dh >= 20 and dw >= 42
                elif mode == "bass":
                    dw = dh / 1.08
                    ok = dh >= 22 and right_room >= dw and dw >= 18
                else:
                    dw = dh / 1.15
                    ok = dh >= 24 and right_room >= dw and dw >= 20
                if ok:
                    self._paint_diagram(cr, c.chord, now, lx + tw + 6, block_top + 3, dw, dh)
        cr.restore()
        paint_play_line(cr, width, height, g, s, head=True)


class SoloLanePainter(LanePainter):
    """The solo lane: six strings (high e on top), the melody as fret chips with sustain bars."""

    LABELS = ["E", "A", "D", "G", "B", "e"]

    def __init__(self, clock, seconds, scheme, *, radius: float = 0, scale: float = 1.0, fret_size: float = 12,
                 label_size: float = 11, talking: str = "Talking", instrument: str = "all"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.fret_size = fret_size
        self.label_size = label_size
        self.talking = talking
        self.instrument = instrument

    @property
    def current(self) -> int:
        """The note lit (sounding under the play line), -1 when none."""
        p, t = self.p, self.clock.highlight
        if self.instrument == "all":
            return p.note_at(t)
        return p.tab_note_at(p.tab_for(self.instrument), p.in_talk_for(self.instrument), t)

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        """Six strings whose chips have room at the text size."""
        chip = chip_text(scale)
        return 5 * chip * 1.1 + 2 * (chip / 2 + 4)

    def _pad(self, height: float) -> float:
        return max(max(SPACE_SM, height * .06), chip_text(self.scale, self.fret_size) / 2 + 3)

    def string_y(self, string: int, height: float) -> float:
        pad = self._pad(height)
        gap = (height - 2 * pad) / 5
        return pad + (5 - string) * gap

    def chip_height(self, height: float) -> float:
        pad = self._pad(height)
        return min((height - 2 * pad) / 5 * .92, chip_text(self.scale, self.fret_size))

    @staticmethod
    def talk_chip(scheme):
        """A chip's fill while someone talks."""
        return rgba(scheme["surface_container_highest"], .4)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        # solo sections shaded, talking marked
        for sec in p.solos:
            inst = getattr(sec, "instrument", None)
            if self.instrument != "all" and inst is not None and inst != self.instrument:
                continue
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["primary"], .09)
            cr.fill()
        label_size = self.label_size * self.scale
        names = [measure_text(n, label_size) for n in self.LABELS]
        gutter = max(w for w, _ in names) + 10
        for sec in p.talks:
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["on_surface_variant"], .08)
            cr.fill()
            self.talk_label(cr, self.talking, x1, x2, gutter, self.label_size)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)

        def strings(c, w, h):
            for st in range(6):
                y = self.string_y(st, h)
                line(c, 0, y, w, y, rgba(s["on_surface_variant"], .45), 1 + (5 - st) * .15)
        self.layer(cr, "strings", width, height, strings)
        chip_h = self.chip_height(height)
        lit = self.current
        tab = p.tab_for(self.instrument)
        flags = p.in_talk_for(self.instrument)
        fsize = self.fret_size * self.scale
        i = first_note_from(tab, g.from_ - 30)
        while i < len(tab) and tab[i].start <= g.to:
            n = tab[i]
            i += 1
            if not n.is_playable:
                continue
            x1, x2 = g.x_of(n.start), g.x_of(n.end)
            if x2 < -40:
                continue
            y = self.string_y(n.string, height)
            on = (i - 1) == lit
            past = n.end <= self.clock.highlight
            talk = (i - 1) < len(flags) and flags[i - 1]
            if x2 - x1 > chip_h:
                fill_rrect(cr, x1, y - chip_h * .18, x2 - x1, chip_h * .36, chip_h * .18,
                           rgba(s["primary"], .7 if on else (.12 if talk else (.18 if past else .35))))
            text_col = (s["on_primary"] if on else rgba(s["on_surface_variant"], .55) if talk
                        else s["on_surface_variant"] if past else s["on_surface"])
            fill = s["primary"] if on else (self.talk_chip(s) if talk else
                                             (s["surface_container_high"] if past else s["surface_container_highest"]))
            stroke = s["primary"] if on else rgba(s["outline"], .25 if talk else (.4 if past else .8))
            draw_chip(cr, x1, y, chip_h, f"{n.fret}", fsize, fill=fill, stroke=stroke, text_color=text_col,
                      radius=self.radius if self.radius else chip_h / 2, device_scale=self.device_scale)

        # the string names at the left edge, on the lane's colour
        def gutter_names(c, _w, h):
            c.rectangle(0, 0, gutter, h)
            set_color(c, s["surface_container_low"], .9)
            c.fill()
            for st in range(6):
                _nw, nh = names[st]
                draw_text(c, self.LABELS[st], 5, self.string_y(st, h) - nh / 2, label_size, s["on_surface_variant"])
        self.layer(cr, "gutter", gutter, height, gutter_names, gutter)
        cr.restore()
        paint_play_line(cr, width, height, g, s)


# --- widgets -------------------------------------------------------------------------------------

class WrapLayout(Gtk.LayoutManager):
    """Children left to right, wrapping into new lines (Flutter's Wrap)."""

    def __init__(self, spacing: int = 0, run_spacing: int = 0, align: str = "start"):
        super().__init__()
        self.spacing = spacing
        self.run_spacing = run_spacing
        self.align = align

    def do_get_request_mode(self, widget):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    @staticmethod
    def _children(widget):
        out = []
        c = widget.get_first_child()
        while c is not None:
            if c.should_layout():
                out.append(c)
            c = c.get_next_sibling()
        return out

    def _lines(self, widget, width):
        lines, cur, cur_w = [], [], 0
        for c in self._children(widget):
            mn, nat, _a, _b = Gtk.Widget.measure(c, Gtk.Orientation.HORIZONTAL, -1)
            # never below the child's minimum (GTK warns), never wider than the line when it fits
            w = max(mn, min(nat, width)) if width > 0 else nat
            add = w if not cur else self.spacing + w
            if cur and width > 0 and cur_w + add > width:
                lines.append((cur, cur_w))
                cur, cur_w = [], 0
                add = w
            cur.append((c, w))
            cur_w += add
        if cur:
            lines.append((cur, cur_w))
        return lines

    def do_measure(self, widget, orientation, for_size):
        children = self._children(widget)
        if orientation == Gtk.Orientation.HORIZONTAL:
            mn = nat = 0
            for i, c in enumerate(children):
                cmn, cnat, _a, _b = Gtk.Widget.measure(c, Gtk.Orientation.HORIZONTAL, -1)
                mn = max(mn, cmn)
                nat += cnat + (self.spacing if i else 0)
            return mn, max(mn, nat), -1, -1
        total = 0
        for i, (line_, _w) in enumerate(self._lines(widget, for_size)):
            h = 0
            for c, w in line_:
                _mn, nat, _a, _b = Gtk.Widget.measure(c, Gtk.Orientation.VERTICAL, w)
                h = max(h, nat)
            total += h + (self.run_spacing if i else 0)
        return total, total, -1, -1

    def do_allocate(self, widget, width, height, baseline):
        y = 0
        for line_, line_w in self._lines(widget, width):
            h = 0
            for c, w in line_:
                _mn, nat, _a, _b = Gtk.Widget.measure(c, Gtk.Orientation.VERTICAL, w)
                h = max(h, nat)
            x = (width - line_w) / 2 if self.align == "center" else (width - line_w if self.align == "end" else 0)
            for c, w in line_:
                rect = Gdk.Rectangle()
                rect.x, rect.y, rect.width, rect.height = int(x), int(y), int(w), int(h)
                c.size_allocate(rect, -1)
                x += w + self.spacing
            y += h + self.run_spacing


class SizeReportingLayout(Gtk.BoxLayout):
    """A vertical box layout that tells ``on_size(width, height)`` after every allocation (GTK 4
    never calls a Box subclass's size_allocate vfunc: its layout manager allocates)."""

    def __init__(self, on_size, spacing: int = 0):
        super().__init__()
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(spacing)
        self.on_size = on_size

    def do_allocate(self, widget, width, height, baseline):
        Gtk.BoxLayout.do_allocate(self, widget, width, height, baseline)
        self.on_size(width, height)


def WrapBox(spacing: int = 0, run_spacing: int = 0, align: str = "start") -> Gtk.Box:
    """A Gtk.Box whose children wrap into lines (append() as usual)."""
    box = Gtk.Box()
    box.set_layout_manager(WrapLayout(spacing, run_spacing, align))
    return box


def _icon_button(icon: str, tooltip: str | None = None, *, flat: bool = True) -> Gtk.Button:
    b = Gtk.Button.new_from_icon_name(icon)
    if flat:
        b.add_css_class("flat")
    if tooltip:
        b.set_tooltip_text(tooltip)
    return b


def _label(text: str, *classes, xalign: float = 0.0, ellipsize: bool = False, wrap: bool = False) -> Gtk.Label:
    lab = Gtk.Label(label=text)
    lab.set_xalign(xalign)
    for c in classes:
        lab.add_css_class(c)
    if ellipsize:
        from gi.repository import Pango
        lab.set_ellipsize(Pango.EllipsizeMode.END)
    if wrap:
        lab.set_wrap(True)
    return lab


def clear_box(box: Gtk.Widget) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def pill(label: str, selected: bool, on_click, *, count: int | None = None, tooltip: str | None = None,
         name: str | None = None) -> Gtk.Button:
    """A filter pill (Instrument, Notation, Timelines): accent when selected."""
    text = label if not count else f"{label}  {count}"
    b = Gtk.Button(label=text)
    b.add_css_class("chords-pill")
    if selected:
        b.add_css_class("chords-chip-on")
        b.add_css_class("suggested-action")
    else:
        b.add_css_class("flat")
    if tooltip:
        b.set_tooltip_text(tooltip)
    if name:
        b.set_name(name)
    b.connect("clicked", lambda *_: on_click())
    return b


def segmented(items, selected, on_change, *, name: str | None = None) -> Gtk.Box:
    """Flutter's SegmentedButton: linked toggle buttons, one selected. ``items``: (value, label,
    icon, tooltip) tuples."""
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
    box.add_css_class("linked")
    if name:
        box.set_name(name)
    first = None
    box.buttons = {}
    for value, label, icon, tip in items:
        b = Gtk.ToggleButton()
        if label and icon:
            inner = Gtk.Box(spacing=4)
            inner.append(Gtk.Image.new_from_icon_name(icon))
            inner.append(Gtk.Label(label=label))
            b.set_child(inner)
        elif icon:
            b.set_icon_name(icon)
        else:
            b.set_label(label)
        if tip:
            b.set_tooltip_text(tip)
        if first is None:
            first = b
        else:
            b.set_group(first)
        b.set_active(value == selected)
        b.value = value

        def toggled(btn, v=value):
            if btn.get_active() and not getattr(box, "_quiet", False):
                on_change(v)
        b.connect("toggled", toggled)
        box.buttons[value] = b
        box.append(b)

    def set_value(v):
        box._quiet = True
        try:
            for val, btn in box.buttons.items():
                btn.set_active(val == v)
        finally:
            box._quiet = False
    box.set_value = set_value
    return box


def shrinkable(widget: Gtk.Widget) -> Gtk.Widget:
    """``widget`` at its natural size when there is room, scrolled sideways when there isn't (so a
    row of toggles never forces the window wider)."""
    sw = Gtk.ScrolledWindow()
    sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
    sw.set_propagate_natural_width(True)
    sw.set_propagate_natural_height(True)
    sw.set_has_frame(False)
    sw.set_child(widget)
    sw.set_valign(Gtk.Align.CENTER)
    sw.inner = widget
    return sw


def chord_mode_toggle(model, name: str = "chord-mode") -> Gtk.Box:
    """The compact ``[Guitar | Piano | Bass]`` icon switch for the chord diagram mode."""
    return segmented(
        [("guitar", None, "view-grid-symbolic", tr("Guitar")),
         ("piano", None, "input-keyboard-symbolic", tr("Piano")),
         ("bass", None, "audio-x-generic-symbolic", tr("Bass"))],
        getattr(model, "chord_diagram_mode", "guitar"),
        lambda v: call(getattr(model, "set_chord_diagram_mode", None), v), name=name)


class GlowFrame(Gtk.Overlay):
    """A rounded box behind a child that flashes the accent on a chord change (Flutter's
    AnimatedBuilder over a decorated Container)."""

    def __init__(self, *, duration: float = .38, padding: int = SPACE_SM, base: str = "surface_container_high",
                 base_alpha: float = .45, glow_alpha: float = .22, border_lit: float = .45, colors=None):
        super().__init__()
        self.duration = duration
        self.base = base
        self.base_alpha = base_alpha
        self.glow_alpha = glow_alpha
        self.border_lit = border_lit
        self.colors = colors
        self.lit = False
        self._start = None
        self._timer = None
        self._end = None
        self.area = Gtk.DrawingArea()
        self.area.set_draw_func(self._draw)
        self.set_child(self.area)
        self.holder = Gtk.Box()
        self.holder.set_halign(Gtk.Align.CENTER)
        self.holder.set_valign(Gtk.Align.CENTER)
        for side in ("top", "bottom", "start", "end"):
            getattr(self.holder, f"set_margin_{side}")(padding)
        self.add_overlay(self.holder)
        self.set_measure_overlay(self.holder, True)

    def set_content(self, widget: Gtk.Widget | None) -> None:
        clear_box(self.holder)
        if widget is not None:
            self.holder.append(widget)

    @property
    def glow(self) -> float:
        if self._start is None:
            return 0.0
        k = (time.monotonic() - self._start) / self.duration
        if k >= 1:
            return 0.0
        from ui.chord_diagram import ease_out
        return 1 - ease_out(k)

    def flash(self) -> None:
        """The glow fades out over ``duration`` on the frame clock (it pauses while the frame is
        not shown and ends with the widget: no timer left behind)."""
        self._start = time.monotonic()
        if self._timer is None:
            try:
                self._timer = self.area.add_tick_callback(self._frame)
            except Exception:  # noqa: BLE001
                self._timer = None
        if self._end is not None:
            GLib.source_remove(self._end)
        # the glow is gone for sure after its time, even when no frame was drawn meanwhile
        self._end = GLib.timeout_add(int(self.duration * 1000) + 60, self._finish)
        self.area.queue_draw()

    def _frame(self, *_a) -> bool:
        self.area.queue_draw()
        if self.glow <= 0:
            self._start = None
            self._timer = None
            if self._end is not None:
                GLib.source_remove(self._end)   # done: its safety timer is not needed
                self._end = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _finish(self) -> bool:
        self._end = None
        self.stop()
        self.area.queue_draw()
        return False

    def stop(self) -> None:
        if self._timer is not None:
            try:
                self.area.remove_tick_callback(self._timer)
            except Exception:  # noqa: BLE001
                pass
        if self._end is not None:
            try:
                GLib.source_remove(self._end)
            except Exception:  # noqa: BLE001
                pass
        self._end = None
        self._timer = None
        self._start = None

    def _draw(self, _a, cr, w, h) -> None:
        s = color_scheme(self.colors)
        glow = self.glow
        r = max(6.0, corner_radius() - 2)
        fill = lerp_color(rgba(s[self.base], self.base_alpha), rgba(s["primary"], self.glow_alpha), glow)
        if glow > 0:
            for k in range(4, 0, -1):
                fill_rrect(cr, 2 - k, 2 - k, w - 4 + 2 * k, h - 4 + 2 * k, r + k, rgba(s["primary"], .08 * glow))
        fill_rrect(cr, 1, 1, w - 2, h - 2, r, fill)
        border = lerp_color(s["outline_variant"], s["primary"], max(glow, self.border_lit if self.lit else 0))
        stroke_rrect(cr, 1, 1, w - 2, h - 2, r, border, 1.25)


class CountdownRing(Gtk.Overlay):
    """The next chord inside a ring that fills as the current chord runs out (amber in the last
    beat); painted from a ``progress`` function so no widget rebuilds per frame."""

    def __init__(self, size: float, state, *, stroke: float = 4, colors=None):
        super().__init__()
        self.state = state  # () -> (progress, urgent)
        self.stroke = stroke
        self.colors = colors
        self.area = Gtk.DrawingArea()
        self.area.set_content_width(int(size))
        self.area.set_content_height(int(size))
        self.area.set_draw_func(self._draw)
        self.set_child(self.area)
        self.holder = Gtk.Box()
        self.holder.set_halign(Gtk.Align.CENTER)
        self.holder.set_valign(Gtk.Align.CENTER)
        self.add_overlay(self.holder)
        self.set_halign(Gtk.Align.CENTER)

    def set_content(self, widget: Gtk.Widget | None) -> None:
        clear_box(self.holder)
        if widget is not None:
            self.holder.append(widget)

    def _draw(self, _a, cr, w, h) -> None:
        s = color_scheme(self.colors)
        progress, urgent = self.state()
        paint_countdown_ring(cr, w, h, progress, s["primary"], s["outline_variant"],
                             s.get("fresh", "#c88800") if urgent else None, self.stroke)


def ring_room(size: float, stroke: float) -> float:
    """The diameter free inside a countdown ring of ``size`` (the ring and its stroke stay clear)."""
    return max(8.0, size - 8 - stroke - 4)


def fit_in_ring(make, width: float, size: float, stroke: float):
    """``make(width)`` (a diagram widget with ``measure()``), shrunk until its box fits inside the
    ring's free circle (the corners never cross the stroke)."""
    d = make(width)
    measure = getattr(d, "measure", None)
    if not callable(measure):
        return d
    try:
        w, h = measure()
    except Exception:  # noqa: BLE001
        return d
    diag = math.hypot(w, h)
    room = ring_room(size, stroke)
    if diag > room > 0:
        d = make(max(12.0, width * room / diag * .98))
    return d


def paint_countdown_ring(cr, width, height, progress, color, track, urgent=None, stroke: float = 5) -> None:
    """A ring that fills as the current chord runs out (practice_page.dart CountdownRingPainter)."""
    r = min(width, height) / 2 - 4
    cx, cy = width / 2, height / 2
    circle(cr, cx, cy, r, track, stroke=stroke)
    if progress <= 0:
        return
    cr.new_path()
    cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + 2 * math.pi * min(1.0, progress))
    set_color(cr, urgent if urgent is not None else color)
    cr.set_line_width(stroke)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.stroke()


def diagram_for(model, chord, *, width: float, naming, left_handed: bool, highlight: bool = False,
                show_notes: bool = True, show_fingers: bool = True, pop: float = 1.0, label: str | None = None):
    """A guitar, piano or bass diagram of ``chord`` as the chord diagram mode says."""
    mode = getattr(model, "chord_diagram_mode", "guitar")
    name = label if label is not None else chord_name(chord, naming)
    if mode == "piano":
        from ui.piano_diagram import PianoChordDiagram
        return PianoChordDiagram(chord, label=name, naming=naming, width=width, highlight=highlight, show_notes=show_notes)
    if mode == "bass":
        from ui.bass_diagram import BassChordDiagram
        return BassChordDiagram(chord, label=name, width=width, left_handed=left_handed, highlight=highlight,
                                show_fingers=show_fingers)
    return ChordDiagram(chord, label=name, width=width, left_handed=left_handed, highlight=highlight, pop=pop)


class GuitarChordDock(Gtk.Box):
    """The live chord dock beside (or above) the lanes: the current chord's diagram with its fret
    readout, the next one in a countdown ring, and the filters (Instrument with Prev/Next
    phrase, Notation, Timelines, Audio channels) when ``vertical``."""

    def __init__(self, view: "TimelineView", vertical: bool, width: float = 0):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
        self.view = view
        self.vertical = vertical
        self.dock_width = float(width)
        self.add_css_class("chords-card")
        self.set_name("timeline-guitar-dock")
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(0)
        self._cur = -2
        self._next = -1
        self._beats_left = 0
        self._jump = (None, None)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                        spacing=SPACE_SM if vertical else SPACE_MD)
        for side in ("top", "bottom", "start", "end"):
            getattr(inner, f"set_margin_{side}")(SPACE_SM)
        if not vertical:
            inner.set_halign(Gtk.Align.CENTER)
            inner.set_valign(Gtk.Align.CENTER)
        if vertical:
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroller.set_vexpand(True)
            scroller.set_child(inner)
            self.append(scroller)
        else:
            self.append(inner)
        m = view.model
        if vertical:
            head = Gtk.Box(spacing=4)
            mode = getattr(m, "chord_diagram_mode", "guitar")
            head.append(Gtk.Image.new_from_icon_name(
                {"piano": "input-keyboard-symbolic", "bass": "audio-x-generic-symbolic"}.get(mode, "view-grid-symbolic")))
            t = _label(tr("Chords"), "heading", ellipsize=True)
            t.set_hexpand(True)
            head.append(t)
            head.append(chord_mode_toggle(m, "dock-chord-mode"))
            inner.append(head)
        self.current = GlowFrame()
        self.current.set_name("timeline-guitar-current")
        self.current.set_halign(Gtk.Align.CENTER)
        self.readout = _label("", "chords-dim", "chords-mono", "caption", xalign=.5)
        cur_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        cur_box.append(self.current)
        cur_box.append(self.readout)
        inner.append(cur_box)
        if not vertical:
            inner.append(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        nxt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        nxt.set_halign(Gtk.Align.CENTER)
        nxt.append(_label(tr("Next"), "chords-dim", "caption", xalign=.5))
        self.ring_size = 78 if not vertical else 82
        self.ring = CountdownRing(self.ring_size, self._ring_state)
        self.ring.set_name("timeline-guitar-next")
        nxt.append(self.ring)
        self.beats_label = _label("", "chords-dim", "caption", xalign=.5)
        nxt.append(self.beats_label)
        inner.append(nxt)
        self.filters = None
        if vertical:
            self.filters = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            inner.append(self.filters)
            self.build_filters()
        self.sync(animate=False)

    # the ring paints from the clock every frame
    def _ring_state(self):
        clock = self.view.clock
        p = clock.p
        t = clock.highlight
        i = index_at(p, t)
        tl = p.timeline
        cur = tl[i] if 0 <= i < len(tl) else None
        nxt = tl[i + 1] if i + 1 < len(tl) else None
        if cur is None or nxt is None:
            return 0.0, False
        progress = max(0.0, min(1.0, (t - cur.start) / max(.001, cur.end - cur.start)))
        return progress, max(0.0, nxt.start - t) <= max(.05, p.beat_length)

    def snapshot(self):
        clock = self.view.clock
        p = clock.p
        t = clock.highlight
        i = index_at(p, t)
        n = i + 1 if i + 1 < len(p.timeline) else -1
        left = 0 if n < 0 else math.ceil(max(0.0, p.timeline[n].start - t) / max(.05, p.beat_length))
        return i, n, left

    def sync(self, animate: bool = True) -> None:
        i, n, left = self.snapshot()
        self.ring.area.queue_draw()
        self._sync_jump()
        if (i, n, left) == (self._cur, self._next, self._beats_left):
            return
        changed = i != self._cur and self._cur != -2
        chord_changed = i != self._cur or n != self._next
        self._cur, self._next, self._beats_left = i, n, left
        p = self.view.p
        if animate and changed and not self.view.clock.reduced and getattr(p, "playing", False):
            self.current.flash()
        if chord_changed:
            self._rebuild_diagrams()
        tl = p.timeline
        nxt = tl[n] if 0 <= n < len(tl) else None
        self.beats_label.set_text(tr("Last chord") if nxt is None else
                                  (tr("in 1 beat") if left == 1 else trf("in {0} beats", [left])))

    def _rebuild_diagrams(self) -> None:
        v = self.view
        p = v.p
        tl = p.timeline
        cur = tl[self._cur] if 0 <= self._cur < len(tl) else None
        nxt = tl[self._next] if 0 <= self._next < len(tl) else None
        mode = getattr(v.model, "chord_diagram_mode", "guitar")
        width = self.diagram_width()
        self.current.lit = cur is not None and cur.chord is not None
        if cur is None or cur.chord is None:
            lab = _label(tr("Get ready…") if self._cur < 0 else tr("No chord"), "chords-dim", xalign=.5, wrap=True)
            lab.set_size_request(width, int(width * (0.72 if mode == "piano" else 1.08 if mode == "bass" else 1.15)))
            self.current.set_content(lab)
            self.readout.set_text("")
        else:
            d = diagram_for(v.model, cur.chord, width=self._piano_width(width)
                            if mode == "piano" else width, naming=v.naming, left_handed=v.left_handed, highlight=True)
            self.current.set_content(d)
            if mode == "bass":
                from ui.bass_diagram import bass_shape_for_chord
                self.readout.set_text(bass_shape_for_chord(cur.chord).readout(left_handed=v.left_handed))
            elif mode == "guitar":
                self.readout.set_text(fret_readout(shape_for(cur.chord), v.left_handed))
            else:
                self.readout.set_text("")
        self.current.area.queue_draw()
        ring = self.ring_size
        if nxt is None or nxt.chord is None:
            self.ring.set_content(_label("—", "chords-dim"))
        else:
            if mode == "piano":
                d = fit_in_ring(lambda w: diagram_for(v.model, nxt.chord, width=w, naming=v.naming,
                                                      left_handed=v.left_handed, show_notes=False),
                                ring * .62, ring, self.ring.stroke)
            else:
                d = fit_in_ring(lambda w: diagram_for(v.model, nxt.chord, width=w, naming=v.naming,
                                                      left_handed=v.left_handed, show_fingers=False),
                                ring * .42, ring, self.ring.stroke)
            self.ring.set_content(d)

    def _piano_width(self, width: float) -> float:
        room = self.dock_width - 32 if self.dock_width > 0 else width * 1.3
        return max(112.0, min(width * 1.3, room))

    def diagram_width(self) -> float:
        """The current chord's diagram: bigger in the side dock (it grows with the dock, so the
        chord you play is readable from the guitar), 72 px in the compact dock."""
        if not self.vertical:
            return 72.0
        return float(max(88.0, min(150.0, (self.dock_width or 184.0) - 52)))

    def _sync_jump(self) -> None:
        if self.filters is None or getattr(self, "jump_row", None) is None:
            return
        m = self.view.model
        inst = getattr(m, "solo_instrument", "all")
        adj = self.view.p.adjacent_spans(inst, self.view.clock.highlight) if inst != "all" else (None, None)
        if adj != self._jump:
            self._jump = adj
            self._fill_jump_row()

    def _fill_jump_row(self) -> None:
        row = self.jump_row
        clear_box(row)
        prev, nxt = self._jump
        if prev is not None:
            b = Gtk.Button(label=f"‹ {duration_label(prev)}")
            b.add_css_class("chords-pill")
            b.set_name("jump-inst-prev")
            b.connect("clicked", lambda *_: call(getattr(self.view.p, "seek", None), prev))
            row.append(b)
        if nxt is not None:
            b = Gtk.Button(label=f"{duration_label(nxt)} ›")
            b.add_css_class("chords-pill")
            b.set_name("jump-inst-next")
            b.connect("clicked", lambda *_: call(getattr(self.view.p, "seek", None), nxt))
            row.append(b)
        row.set_visible(prev is not None or nxt is not None)

    def build_filters(self) -> None:
        box = self.filters
        if box is None:
            return
        clear_box(box)
        v = self.view
        m, p = v.model, v.p
        insts = list(p.audio_channels)
        solo_insts = list(p.solo_instruments)
        multi = len(insts) > 1
        active = m.visible_instruments(insts) if hasattr(m, "visible_instruments") else insts
        selected = set(getattr(m, "selected_instruments", set()) or set())

        def section(icon, title):
            row = Gtk.Box(spacing=4)
            row.append(Gtk.Image.new_from_icon_name(icon))
            lab = _label(title, "heading", ellipsize=True)
            lab.set_hexpand(True)
            row.append(lab)
            return row

        def flow():
            return WrapBox(4, 4)

        self.jump_row = None
        if insts:
            box.append(Gtk.Separator())
            sec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            sec.set_name("timeline-instrument-filter")
            sec.append(section("preferences-system-symbolic", tr("Instrument")))
            f = flow()
            f.append(pill(tr("All"), not selected, lambda: call(m.set_solo_instrument, "all"), name="filter-inst-all"))
            for inst in insts:
                f.append(pill(instrument_display_name(inst), m.is_instrument_selected(inst),
                              lambda i=inst: call(m.toggle_selected_instrument, i, available=insts),
                              count=(p.instrument_counts.get(inst) if multi else None), name=f"filter-inst-{inst}"))
            sec.append(f)
            self.jump_row = Gtk.Box(spacing=4)
            self.jump_row.set_name("instrument-jump-row")
            self._jump = (None, None)
            self.jump_row.set_visible(False)
            sec.append(self.jump_row)
            box.append(sec)
            self._sync_jump()
        if len(solo_insts) > 1:
            sec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            sec.set_name("timeline-notation-filter")
            sec.append(section("emblem-music-symbolic", tr("Notation")))
            f = flow()
            ni = getattr(m, "notation_instrument", None)
            f.append(pill(tr("Auto"), ni is None, lambda: call(m.set_notation_instrument, None), tooltip=tr("Follow solo"),
                          name="filter-notation-auto"))
            f.append(pill(tr("All"), ni == "all", lambda: call(m.set_notation_instrument, "all"), name="filter-notation-all"))
            for inst in solo_insts:
                f.append(pill(instrument_display_name(inst), ni == inst, lambda i=inst: call(m.set_notation_instrument, i),
                              name=f"filter-notation-{inst}"))
            sec.append(f)
            box.append(sec)
        box.append(Gtk.Separator())
        sec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sec.set_name("timeline-lane-filters")
        sec.append(section("view-continuous-symbolic", tr("Timelines")))
        f = flow()
        f.append(pill(tr("Chords"), m.show_chords_lane, lambda: call(m.toggle_lane, "chords"), name="dock-lane-chords"))
        if not multi or any(i not in ("bass", "drums") for i in active):
            f.append(pill(tr("Solo"), m.show_solo_lane, lambda: call(m.toggle_lane, "solo"), name="dock-lane-solo"))
        f.append(pill(tr("Notation"), m.show_notation_lane, lambda: call(m.toggle_lane, "notation"), name="dock-lane-notation"))
        f.append(pill(tr("Guitar Griffe"), bool(getattr(m, "show_griffe_lane", True)), lambda: call(m.toggle_lane, "griffe"), name="dock-lane-griffe"))
        if p.bass_tab and (not multi or "bass" in active):
            f.append(pill(tr("Bass"), m.show_bass_lane, lambda: call(m.toggle_lane, "bass"), name="dock-lane-bass"))
        if p.drums and (not multi or "drums" in active):
            f.append(pill(tr("Drums"), m.show_drums_lane, lambda: call(m.toggle_lane, "drums"), name="dock-lane-drums"))
        f.append(pill(tr("Beat"), bool(getattr(m, "show_beat_lane", False)), lambda: call(m.toggle_lane, "beat"),
                      name="dock-lane-beat"))
        sec.append(f)
        box.append(sec)
        if p.has_audio and insts:
            box.append(Gtk.Separator())
            box.append(audio_channels_section(m, p))


def audio_channels_section(m, p, compact: bool = False) -> Gtk.Widget:
    """Audio channels: one pill per instrument that mutes / unmutes it, and Unmute all."""
    sec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    sec.set_name("timeline-audio-channels")
    head = Gtk.Box(spacing=4)
    head.append(Gtk.Image.new_from_icon_name("audio-volume-high-symbolic"))
    t = _label(tr("Audio channels"), "heading", ellipsize=True)
    t.set_hexpand(True)
    head.append(t)
    if getattr(m, "mix_busy", False):
        sp = Gtk.Spinner()
        sp.start()
        head.append(sp)
    if getattr(m, "muted_channels", None):
        b = Gtk.Button(label=tr("Unmute all"))
        b.add_css_class("flat")
        b.set_name("unmute-all-channels")
        b.connect("clicked", lambda *_: call(getattr(m, "unmute_all_channels", None)))
        head.append(b)
    sec.append(head)
    f = WrapBox(4, 4)
    for ch in p.audio_channels:
        muted = m.is_channel_muted(ch)
        name = instrument_display_name(ch)
        b = Gtk.Button()
        inner = Gtk.Box(spacing=4)
        inner.append(Gtk.Image.new_from_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic"))
        lab = Gtk.Label(label=name)
        if muted:
            lab.set_markup(f"<s>{GLib.markup_escape_text(name)}</s>")
        inner.append(lab)
        b.set_child(inner)
        b.add_css_class("chords-pill")
        b.add_css_class("error" if muted else "flat")
        b.set_tooltip_text(trf("Unmute {0}", [name]) if muted else trf("Mute {0}", [name]))
        b.set_name(f"mute-channel-{ch}")
        b.connect("clicked", lambda *_a, c=ch: call(getattr(m, "toggle_channel_mute", None), c))
        f.append(b)
    sec.append(f)
    return sec


def snap_loop(timeline, a: float, b: float):
    """An A–B loop dragged from ``a`` to ``b`` snapped to whole chords: A at the start of the
    chord under the earlier end, B at the end of the chord under the later one; None when it is
    too short (under a tenth of a second)."""
    lo, hi = (a, b) if a <= b else (b, a)
    if timeline:
        i = max(0, timeline_index(timeline, lo))
        j = max(i, timeline_index(timeline, hi - 1e-6))
        lo, hi = timeline[i].start, timeline[j].end
    if hi - lo < .1:
        return None
    return lo, hi


def set_player_loop(p, a: float, b: float):
    """Sets the A–B loop to ``a`` … ``b`` and saves it with the song (the player's ``set_loop``;
    until it has one: the loop fields set and saved the way ``mark_loop`` saves them)."""
    fn = getattr(p, "set_loop", None)
    if callable(fn):
        return call(fn, a, b)
    p.loop_a, p.loop_b = a, b
    save = getattr(p, "_save_loop", None)
    if callable(save):
        try:
            from ui.model import spawn
            return spawn(save())
        except Exception as e:  # noqa: BLE001
            import sys
            print(f"chords: set loop failed: {e}", file=sys.stderr)
    call(getattr(p, "notify_listeners", None))
    return None


def widget_device_scale(widget: Gtk.Widget) -> float:
    """The screen scale the widget is shown at (fractional on a scaled monitor)."""
    try:
        native = widget.get_native()
        surf = native.get_surface() if native is not None else None
        if surf is not None and hasattr(surf, "get_scale"):
            return max(1.0, float(surf.get_scale()))
    except Exception:  # noqa: BLE001
        pass
    try:
        return max(1.0, float(widget.get_scale_factor() or 1))
    except Exception:  # noqa: BLE001
        return 1.0


class LaneDrag(GObject.Object):
    """What a lane card's drag handle carries: its lane id, as a type only the lane cards take
    (a plain string would also be offered to the window's drop-to-import)."""

    __gtype_name__ = "ChordsLaneDrag"
    lane_id = GObject.Property(type=str, default="")

    def __init__(self, lane_id: str = ""):
        super().__init__()
        self.lane_id = lane_id


class LaneArea(Gtk.DrawingArea):
    """One lane: a painter on a DrawingArea that scrubs (drag) and jumps (click); Shift+drag
    marks an A–B loop (snapped to the chords)."""

    def __init__(self, view: "TimelineView", painter, name: str):
        super().__init__()
        self.view = view
        self.painter = painter
        self.set_name(name)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)
        try:
            self.set_cursor_from_name("grab")
        except Exception:
            pass
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._begin)
        drag.connect("drag-update", self._update)
        drag.connect("drag-end", self._end)
        # the desktop took the drag away (focus loss, a popup): no ghost loop left on the lanes
        drag.connect("cancel", self._cancel)
        self.add_controller(drag)
        self.drag = drag
        self._from = None
        self._start_x = 0.0
        self._moved = False
        self._loop_from = None

    def _draw(self, _a, cr, w, h) -> None:
        if w <= 0 or h <= 0:
            return
        self.painter.device_scale = widget_device_scale(self)
        self.painter.paint(cr, w, h)

    def _geometry(self) -> TimelineGeometry:
        return TimelineGeometry(max(1, self.get_width()), self.view.seconds, self.view.clock.t)

    def _begin(self, g, x, _y):
        self._from = self.view.clock.now
        self._start_x = x
        self._moved = False
        self._loop_from = None
        state = 0
        try:
            state = g.get_current_event_state()
        except Exception:  # noqa: BLE001
            pass
        if state & Gdk.ModifierType.SHIFT_MASK:
            self._loop_from = self._geometry().time_at(x)

    def begin_loop(self, x: float) -> None:
        """Start an A–B drag at ``x`` (what Shift+press does; tests call it directly)."""
        self._from = self.view.clock.now
        self._start_x = x
        self._moved = False
        self._loop_from = self._geometry().time_at(x)

    def _update(self, _g, dx, _dy):
        if self._from is None:
            return
        if not self._moved and abs(dx) < 3:
            return
        self._moved = True
        w = self.get_width()
        if w <= 0:
            return
        if self._loop_from is not None:
            self.view.preview_loop(self._loop_from, self._geometry().time_at(self._start_x + dx))
            return
        self.view.seek(self._from - dx / (w / self.view.seconds))

    def _cancel(self, *_a):
        had = self._loop_from is not None
        self._from = None
        self._loop_from = None
        self._moved = False
        if had:
            self.view.preview_loop(None, None)

    def _end(self, _g, dx, _dy):
        if self._loop_from is not None:
            a = self._loop_from
            self._loop_from = None
            self._from = None
            if self._moved:
                self.view.finish_loop(a, self._geometry().time_at(self._start_x + dx))
            else:
                self.view.preview_loop(None, None)
            return
        if self._from is not None and not self._moved:
            w = self.get_width()
            if w > 0:
                self.view.seek(TimelineGeometry(w, self.view.seconds, self.view.clock.t).time_at(self._start_x))
        self._from = None


class EmptyWindowJumpOverlay(Gtk.Box):
    """A pill inside a quiet instrument lane when the instrument is silent in the visible window:
    jump to its previous / next phrase, or hide these tooltips."""

    def __init__(self, view: "TimelineView", instrument: str, primary: bool = True):
        super().__init__(spacing=8)
        # wraps into lines in a narrow (split) column instead of asking for more width
        self.set_layout_manager(WrapLayout(8, 4, "center"))
        self.view = view
        self.instrument = instrument
        self.add_css_class("chords-card")
        self.add_css_class("osd")
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.set_name("solo-window-jump" if primary else f"solo-window-jump-{instrument}")
        self.primary = primary
        self._state = None
        self.set_visible(False)
        self.sync()

    def sync(self) -> None:
        v = self.view
        clock = v.clock
        frm = clock.t - v.seconds * PLAY_LINE_AT
        to = clock.t + v.seconds * (1 - PLAY_LINE_AT)
        visible = not v.p.has_notes_in_window(self.instrument, frm, to)
        prev = nxt = None
        rem = 0
        if visible:
            prev, nxt = v.p.adjacent_spans(self.instrument, clock.highlight)
            if nxt is not None:
                rem = max(0, math.ceil(nxt - clock.t))
        state = (visible, prev, nxt, rem)
        if state == self._state:
            return
        self._state = state
        self.set_visible(visible)
        if not visible:
            return
        clear_box(self)
        name = instrument_display_name(self.instrument)
        self.append(_label(trf("{0} not playing here", [name]), "chords-dim", ellipsize=True))
        suffix = "" if self.primary else f"-{self.instrument}"
        if prev is not None:
            b = Gtk.Button(label=f"◂ {duration_label(prev)}")
            b.add_css_class("chords-pill")
            b.set_name(f"solo-jump-prev{suffix}")
            b.connect("clicked", lambda *_: v.seek(prev))
            self.append(b)
        if nxt is not None:
            b = Gtk.Button(label=trf("Next {0} · {1} (in {2}) ▸", [name, duration_label(nxt), duration_label(float(rem))]))
            b.add_css_class("chords-pill")
            b.set_name(f"solo-jump-next{suffix}")
            b.connect("clicked", lambda *_: v.seek(nxt))
            self.append(b)
        if v.on_hide_tooltips is not None:
            b = _icon_button("view-conceal-symbolic", tr("Hide timeline tooltips"))
            b.set_name(f"solo-window-hide{suffix}")
            b.connect("clicked", lambda *_: v.on_hide_tooltips())
            self.append(b)


class TimelineView(Gtk.Box):
    """Practice's Timeline: controls (layout, zoom), the lane cards, the chord dock."""

    def __init__(self, controller, model, *, naming=None, left_handed: bool = False, show_tooltips: bool = True,
                 on_hide_tooltips=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        self.set_name("timeline-view")
        self.p = controller
        self.model = model
        self.naming = naming
        self.left_handed = left_handed
        self.show_tooltips = show_tooltips
        self.on_hide_tooltips = on_hide_tooltips
        self.scale = 1.0
        self.clock = TimelineClock(controller, self)
        self.clock.reduced = reduced_motion()
        self.clock.add_listener(self._tick)
        self.collapsed: set[str] = set()
        self._pending_seek = None
        self._seeking = False
        self._disposed = False
        self._mode = None
        self._size = (0, 0)
        self.lanes: dict[str, LaneArea] = {}
        self.overlays: list = []
        self._trailing_disposables: list = []
        self.dock = None
        for side in ("top", "bottom"):
            getattr(self, f"set_margin_{side}")(SPACE_MD)
        for side in ("start", "end"):
            getattr(self, f"set_margin_{side}")(SPACE_LG)
        self.set_vexpand(True)
        self.set_layout_manager(SizeReportingLayout(self._allocated, SPACE_SM))
        self.rebuild()

    # --- data ---------------------------------------------------------------------------------

    @property
    def seconds(self) -> float:
        m = self.model
        v = getattr(m, "effective_timeline_seconds", None)
        if v:
            return float(v)
        s = float(getattr(m, "timeline_seconds", 8.0) or 0)
        return s if s > 0 else 1.0

    def names(self) -> list[str]:
        return ["" if x.chord is None else chord_name(x.chord, self.naming) for x in self.p.timeline]

    def set_controller(self, controller) -> None:
        """Another song opened: a new player (a scrub of the old song ends with it)."""
        if controller is self.p:
            return
        self.clock.dispose()
        self.p = controller
        self.clock = TimelineClock(controller, self)
        self.clock.reduced = reduced_motion()
        self.clock.add_listener(self._tick)
        self.collapsed.clear()
        self._pending_seek = None
        self._seeking = False
        self.rebuild()

    def _dispose_trailing(self) -> None:
        for w in self._trailing_disposables:
            try:
                w.dispose()
            except Exception:  # noqa: BLE001
                pass
        self._trailing_disposables.clear()

    def dispose(self) -> None:
        self._disposed = True
        self._pending_seek = None
        self._dispose_trailing()
        self.clock.dispose()
        if self.dock is not None:
            self.dock.current.stop()

    # --- seeking: one at a time, the last wish wins -------------------------------------------

    def seek(self, to: float) -> None:
        """Seeks while scrubbing go to the player one at a time: the next one waits until the
        last one is done (the player's ``seek`` returns a Task), and only the newest wish is
        sent then."""
        if to is None or not math.isfinite(to) or self._disposed:
            return
        self._pending_seek = max(0.0, min(float(to), max(float(self.p.duration or 0), 0.0)))
        if self._seeking:
            return
        self._next_seek(self.p)

    def _next_seek(self, player) -> None:
        while True:
            if player is not self.p:
                # an old player's seek ended: set_controller reset the state for the new one,
                # which may be seeking itself now; leave it alone
                return
            t = self._pending_seek
            if t is None or self._disposed:
                self._seeking = False
                return
            self._pending_seek = None
            self._seeking = True
            res = call(getattr(player, "seek", None), t)
            done = getattr(res, "done", None)
            if callable(getattr(res, "add_done_callback", None)) and callable(done) and not done():
                res.add_done_callback(lambda _f, pl=player: self._next_seek(pl))
                return

    # --- A–B by dragging (Shift+drag on a lane) -----------------------------------------------

    def preview_loop(self, a, b) -> None:
        self.clock.loop_preview = None if a is None or b is None else (a, b)
        self._tick()

    def finish_loop(self, a: float, b: float):
        self.clock.loop_preview = None
        loop = snap_loop(self.p.timeline, a, b)
        self._tick()
        if loop is None:
            return None
        return set_player_loop(self.p, *loop)

    # --- per frame ----------------------------------------------------------------------------

    def _tick(self) -> None:
        for lane in self.lanes.values():
            lane.queue_draw()
        if self.dock is not None:
            self.dock.sync()
        for ov in self.overlays:
            ov.sync()

    # --- layout -------------------------------------------------------------------------------

    def _allocated(self, width, height):
        if (width, height) != self._size:
            self._size = (width, height)
            mode = self._layout_mode(width, height)
            if mode != self._mode:
                GLib.idle_add(self._relayout)
            else:
                GLib.idle_add(self._fit_heights)

    def _relayout(self) -> bool:
        if not self._disposed:
            self.rebuild()
        return False

    def _layout_mode(self, width: float, height: float):
        inner_w = max(200.0, width - SPACE_LG * 2)
        inner_h = max(0.0, height - SPACE_MD * 2)
        avail_h = max(0.0, inner_h - self.controls_height(self.scale) - SPACE_SM)
        wide = inner_w >= 620 * self.scale
        show_sidebar = bool(getattr(self.model, "timeline_sidebar", True))
        wide_dock = show_sidebar and inner_w >= 760 * self.scale and avail_h >= 240
        split = (getattr(self.model, "timeline_split", False) and inner_w - (224 if wide_dock else 0) >= 640 * self.scale)
        return (wide, wide_dock, split, show_sidebar)

    @staticmethod
    def controls_height(scale: float = 1.0) -> float:
        """The zoom row's height at the text size."""
        return max(40.0, 14 * scale * 2.6)

    @staticmethod
    def header_height(scale: float = 1.0) -> float:
        """Height of one collapsible lane card header."""
        return max(30.0, 14 * scale * 1.9)

    @staticmethod
    def lane_heights(height: float, scale: float = 1.0):
        """The heights of the two original lanes in ``height``: (chords, solo, fits)."""
        label_h = 14 * scale * 1.6
        room = height - label_h * 2 - SPACE_SM
        solo_min = SoloLanePainter.min_height(scale)
        chords_min = 14 * scale * 1.4 + 12 * scale * 1.6 + 52
        if room < solo_min + chords_min:
            return chords_min, solo_min, False
        # the chords lane up to 42 % (at most 200 px), never taking the solo lane's minimum
        chords_h = max(chords_min, min(max(chords_min, min(200.0, room - solo_min)), room * .42))
        return chords_h, room - chords_h, True

    @classmethod
    def uniform_lane_height(cls, avail_height: float, scale: float, *, max_cards_in_col: int, max_open_in_col: int,
                            max_min_h: float):
        """One body height shared by every open card so cards align across columns."""
        if max_cards_in_col <= 0:
            return 0.0, True
        header_h = cls.header_height(scale)
        fixed = (max_cards_in_col - 1) * SPACE_SM + max_cards_in_col * (header_h + 2) + max_open_in_col * 1
        room = avail_height - fixed
        if max_open_in_col == 0:
            return 0.0, room >= 0
        per_open = room / max_open_in_col
        if per_open < max_min_h:
            return float(math.floor(max(max_min_h, 155.0))), False
        h = min(per_open, 340.0) if max_open_in_col == 1 else per_open
        return float(math.floor(h)), True

    def rebuild(self) -> None:
        """Builds the controls, lanes and dock for the current state (play/pause, zoom, options,
        filters); per-frame changes only repaint."""
        if self.dock is not None:
            self.dock.current.stop()       # its glow timers go with the old dock
        self._dispose_trailing()
        # a loop being dragged on a lane that goes away is no loop any more
        self.clock.loop_preview = None
        clear_box(self)
        self.lanes = {}
        self.overlays = []
        self.dock = None
        w, h = self._size if self._size != (0, 0) else (1000, 640)
        wide, wide_dock, split, show_sidebar = self._layout_mode(w, h)
        self._mode = (wide, wide_dock, split, show_sidebar)
        m, p = self.model, self.p
        self.append(self._controls(wide, wide_dock, show_sidebar))
        lanes = self._lanes(split)
        scroller = Gtk.ScrolledWindow()
        scroller.set_name("timeline-scroll")
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)
        scroller.set_child(lanes)
        self.scroller = scroller
        if not show_sidebar:
            self.append(scroller)
        elif wide_dock:
            row = Gtk.Box(spacing=SPACE_SM)
            row.set_vexpand(True)
            row.append(scroller)
            dock_w = int(max(184.0, min(224.0, (w - SPACE_LG * 2) * .21)))
            self.dock = GuitarChordDock(self, vertical=True, width=dock_w)
            self.dock.set_hexpand(False)
            self.dock.set_size_request(dock_w, -1)
            row.append(self.dock)
            self.append(row)
        else:
            self.dock = GuitarChordDock(self, vertical=False)
            self.append(self.dock)
            if len(p.audio_channels) > 1:
                self.append(self._compact_instrument_bar())
            self.append(scroller)
        GLib.idle_add(self._fit_heights)

    def _controls(self, wide: bool, wide_dock: bool, show_sidebar: bool = True) -> Gtk.Widget:
        m, p = self.model, self.p
        row = Gtk.Box(spacing=SPACE_SM)
        row.set_size_request(-1, int(self.controls_height(self.scale)))
        if p.is_band and (wide or wide_dock):
            badge = Gtk.Box(spacing=4)
            badge.set_name("band-badge")
            badge.add_css_class("chords-pill")
            badge.add_css_class("chords-chip-on")
            badge.append(Gtk.Image.new_from_icon_name("system-users-symbolic"))
            badge.append(_label(tr("Band"), "caption-heading"))
            badge.set_valign(Gtk.Align.CENTER)
            row.append(badge)
        hint = _label(tr("Drag the lanes to move through the song. Shift+drag sets a loop.") if (wide or wide_dock)
                      else "", "chords-dim", "caption", ellipsize=True)
        hint.set_hexpand(True)
        row.append(hint)
        layout = segmented(
            [(False, None, "view-continuous-symbolic", tr("Stack cards")),
             (True, None, "view-dual-symbolic", tr("Split cards side by side"))],
            bool(getattr(m, "timeline_split", False)), lambda v: call(getattr(m, "set_timeline_split", None), v),
            name="timeline-layout")
        layout.set_valign(Gtk.Align.CENTER)
        row.append(layout)
        sidebar_btn = Gtk.ToggleButton()
        sidebar_btn.set_name("timeline-sidebar-toggle")
        sidebar_btn.set_active(show_sidebar)
        sidebar_btn.set_child(Gtk.Image.new_from_icon_name("sidebar-show-symbolic"))
        sidebar_btn.set_tooltip_text(tr("Hide sidebar") if show_sidebar else tr("Show sidebar"))
        sidebar_btn.add_css_class("chords-pill")
        if show_sidebar:
            sidebar_btn.add_css_class("chords-chip-on")
        else:
            sidebar_btn.add_css_class("flat")
        sidebar_btn.set_valign(Gtk.Align.CENTER)
        sidebar_btn.connect("toggled", lambda b: call(getattr(m, "set_timeline_sidebar", None), b.get_active()))
        row.append(sidebar_btn)
        zooms = getattr(m, "TIMELINE_ZOOMS", None) or getattr(m, "timeline_zooms", None) or [0.0, 2.0, 4.0, 8.0, 16.0]
        items = []
        for z in zooms:
            label = tr("Live") if z == 0 else trf("{0} s", [round(z)])
            items.append((float(z), label, None, tr("Live (0 s)") if z == 0 else tr("Seconds shown")))
        zoom = segmented(items, float(getattr(m, "timeline_seconds", 8.0)),
                         lambda v: call(getattr(m, "set_timeline_seconds", None), v), name="timeline-zoom")
        zoom.set_tooltip_text(tr("Seconds shown"))
        zoom.set_valign(Gtk.Align.CENTER)
        row.append(shrinkable(zoom))
        return row

    def _compact_instrument_bar(self) -> Gtk.Widget:
        m, p = self.model, self.p
        insts = list(p.audio_channels)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        sw.set_name("timeline-instrument-filter")
        row = Gtk.Box(spacing=6)
        row.append(pill(tr("All"), not getattr(m, "selected_instruments", None), lambda: call(m.set_solo_instrument, "all"),
                        name="filter-inst-all"))
        for inst in insts:
            row.append(pill(instrument_display_name(inst), m.is_instrument_selected(inst),
                            lambda i=inst: call(m.toggle_selected_instrument, i, available=insts), name=f"filter-inst-{inst}"))
        if p.has_audio and insts:
            row.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
            for ch in insts:
                muted = m.is_channel_muted(ch)
                name = instrument_display_name(ch)
                b = Gtk.Button()
                inner = Gtk.Box(spacing=4)
                icon = Gtk.Image.new_from_icon_name("audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")
                icon.set_pixel_size(12)
                inner.append(icon)
                lab = Gtk.Label()
                lab.set_markup(f"<s>{GLib.markup_escape_text(name)}</s>" if muted else GLib.markup_escape_text(name))
                inner.append(lab)
                b.set_child(inner)
                b.add_css_class("chords-pill")
                b.add_css_class("error" if muted else "flat")
                b.set_tooltip_text(trf("Unmute {0}", [name]) if muted else trf("Mute {0}", [name]))
                b.set_name(f"compact-mute-channel-{ch}")
                b.connect("clicked", lambda *_a, c=ch: call(getattr(m, "toggle_channel_mute", None), c))
                row.append(b)
        sw.set_child(row)
        return sw

    # --- lane cards ---------------------------------------------------------------------------

    def _is_empty_for(self, inst: str) -> bool:
        p = self.p
        if inst == "violin":
            return not p.violin_notes
        if inst == "bass":
            return not p.bass_tab
        if inst == "drums":
            return not p.drums
        if inst in ("all", "guitar", "guitar1", "guitar2", "guitar3"):
            return not p.tab_for(inst)
        return not p.melody_for(inst)

    def _min_height_for(self, inst: str) -> float:
        from ui.band_lanes import BassLanePainter, DrumsLanePainter, KeysLanePainter, ViolinLanePainter
        if inst == "violin":
            return ViolinLanePainter.min_height(self.scale)
        if inst == "bass":
            return BassLanePainter.min_height(self.scale)
        if inst == "drums":
            return DrumsLanePainter.min_height(self.scale)
        if inst in ("all", "guitar", "guitar1", "guitar2", "guitar3"):
            return SoloLanePainter.min_height(self.scale)
        return KeysLanePainter.min_height(self.scale)

    def _painter_for(self, inst: str, scheme: dict):
        from ui.band_lanes import BassLanePainter, DrumsLanePainter, KeysLanePainter, ViolinLanePainter
        c, sec = self.clock, self.seconds
        if inst == "violin":
            return ViolinLanePainter(c, sec, scheme, scale=self.scale, talking=tr("Talking"), naming=self.naming)
        if inst == "bass":
            return BassLanePainter(c, sec, scheme, scale=self.scale)
        if inst == "drums":
            return DrumsLanePainter(c, sec, scheme, scale=self.scale, hat_label=tr("Hat"), snare_label=tr("Snare"),
                                    kick_label=tr("Kick"))
        if inst in ("all", "guitar", "guitar1", "guitar2", "guitar3"):
            return SoloLanePainter(c, sec, scheme, scale=self.scale, talking=tr("Talking"), instrument=inst)
        return KeysLanePainter(c, sec, scheme, scale=self.scale, naming=self.naming, instrument=inst)

    def _melody_empty_overlay(self, primary: bool) -> Gtk.Widget:
        m = self.model
        if getattr(m, "finding_melody", False):
            box = Gtk.Box(spacing=SPACE_SM)
            box.set_name("finding-solo" if primary else "")
            sp = Gtk.Spinner()
            sp.start()
            box.append(sp)
            box.append(_label(tr("Finding the solo…"), "chords-dim", ellipsize=True))
        elif getattr(m, "can_find_melody", False):
            box = Gtk.Button()
            inner = Gtk.Box(spacing=6)
            inner.append(Gtk.Image.new_from_icon_name("system-search-symbolic"))
            inner.append(Gtk.Label(label=tr("Find the solo")))
            box.set_child(inner)
            box.set_name("find-solo" if primary else "")
            box.set_sensitive(not getattr(m, "busy", False))
            box.connect("clicked", lambda *_: call(getattr(m, "find_melody", None)))
        else:
            box = _label(tr("No solo detected"), "chords-dim")
            box.set_name("no-solo" if primary else "")
        box.set_halign(Gtk.Align.CENTER)
        box.set_valign(Gtk.Align.CENTER)
        return box

    def _lane_body(self, name: str, painter, overlay: Gtk.Widget | None) -> Gtk.Widget:
        area = LaneArea(self, painter, name)
        self.lanes[name] = area
        ov = Gtk.Overlay()
        ov.set_child(area)
        if overlay is not None:
            ov.add_overlay(overlay)
            if isinstance(overlay, EmptyWindowJumpOverlay):
                self.overlays.append(overlay)
        ov.lane = area
        return ov

    def specs(self, scheme: dict) -> list[dict]:
        """The lane cards in order (Flutter's spec records)."""
        m, p = self.model, self.p
        scale = self.scale
        solo_inst = getattr(m, "solo_instrument", "all")
        not_inst = getattr(m, "effective_notation_instrument", "all")
        channels = list(p.audio_channels)
        multi = len(channels) > 1
        active = m.visible_instruments(channels) if multi else []
        key_badge = None if p.sounding_key is None else trf("Key {0}", [key_name(p.sounding_key, self.naming)])
        not_label = instrument_display_name(not_inst) if not_inst != "all" else (tr("All") if multi else None)
        header_filter = len(p.solo_instruments) > 1
        notation_badge = (key_badge or "") if header_filter else " · ".join(x for x in (not_label, key_badge) if x)
        show_solo = m.show_solo_lane
        icons = {"violin": "emblem-music-symbolic", "saxophone": "weather-windy-symbolic",
                 "trumpet": "weather-windy-symbolic", "flute": "weather-windy-symbolic",
                 "bass": "audio-x-generic-symbolic", "drums": "media-optical-symbolic",
                 "keys": "input-keyboard-symbolic"}
        mode = getattr(m, "chord_diagram_mode", "guitar")
        out = []
        chords_min = 14 * scale * 1.4 + 12 * scale * 1.6 + 76
        out.append(dict(
            id="chords", icon={"piano": "input-keyboard-symbolic", "bass": "audio-x-generic-symbolic"}.get(
                mode, "emblem-music-symbolic"),
            title=tr("Chords"), badge=None, open=m.show_chords_lane, min_h=chords_min, max_h=220.0,
            toggle=lambda: call(m.toggle_lane, "chords"),
            body=lambda: self._lane_body("timeline-chords", ChordsLanePainter(
                self.clock, self.seconds, scheme, self.names(), scale=scale, left_handed=self.left_handed,
                chord_mode=mode), None),
            trailing=lambda _cw=None: chord_mode_toggle(m, "chords-lane-mode")))
        from ui import beat_lane

        def beat_bpm(m=m, p=p):
            speed = float(getattr(p, "speed", 1.0) or 1.0)
            shown = getattr(m, "shown_tempo", None)
            if isinstance(shown, (int, float)) and math.isfinite(shown) and shown > 0:
                return float(shown) * speed
            beats = getattr(p, "beats", ()) or ()
            bl = float(getattr(p, "beat_length", 0.0) or 0.0)
            if len(beats) >= 2 and bl > 0:
                return (60.0 / bl) * speed
            return 0.0

        # "Practice this rhythm": the song's groove (from its analysis) into Rhythm Practice
        extract = getattr(m, "extract_rhythm_from_current_song", None)
        practice_rhythm = (lambda: extract()) if (callable(extract) and getattr(p, "has_audio", False)) else None

        beat_min_h = beat_lane.BeatLanePainter.min_height(scale)
        out.append(dict(
            id="beat", icon="alarm-symbolic", title=tr("Beat"), badge=None,
            open=bool(getattr(m, "show_beat_lane", True)),
            min_h=beat_min_h, max_h=max(120.0, beat_min_h),
            toggle=lambda: call(m.toggle_lane, "beat"),
            body=lambda: self._lane_body("timeline-beat", beat_lane.BeatLanePainter(
                self.clock, self.seconds, scheme, scale=scale, bar_label=tr("Bar"),
                legend_downbeat=tr("1 Bar start"), legend_beat=tr("2 3 4 Beat"),
                legend_offbeat=tr("& Off-beat"), no_beats_label=tr("No beats detected")), None),
            trailing=lambda cw=None: beat_lane.BeatLaneHeaderTrailing(
                self.clock, bpm=beat_bpm(), bpm_fn=beat_bpm,
                available_width=(cw if cw is not None else math.inf), scale=scale,
                on_practice_rhythm=practice_rhythm)))
        if not multi:
            empty = self._is_empty_for(solo_inst)

            def solo_body(inst=solo_inst, empty=empty):
                if empty:
                    ov = self._melody_empty_overlay(True)
                elif inst != "all" and self.show_tooltips:
                    ov = EmptyWindowJumpOverlay(self, inst, True)
                else:
                    ov = None
                return self._lane_body("timeline-solo", self._painter_for(inst, scheme), ov)
            out.append(dict(id="solo", icon=icons.get(solo_inst, "media-eq-symbolic"), title=tr("Solo"),
                            badge=instrument_display_name(solo_inst) if solo_inst != "all" else None,
                            open=show_solo, min_h=self._min_height_for(solo_inst), max_h=None,
                            toggle=lambda: call(m.toggle_lane, "solo"), body=solo_body, trailing=None))
        else:
            melodic = [i for i in active if i not in ("bass", "drums")]
            for idx, inst in enumerate(melodic):
                count = p.instrument_counts.get(inst)
                is_open = show_solo and inst not in self.collapsed

                def toggle(inst=inst):
                    if not m.show_solo_lane:
                        self.collapsed.discard(inst)
                        call(m.toggle_lane, "solo")
                    else:
                        if inst in self.collapsed:
                            self.collapsed.discard(inst)
                        else:
                            self.collapsed.add(inst)
                        self.rebuild()

                def body(inst=inst, idx=idx):
                    if self._is_empty_for(inst):
                        ov = self._melody_empty_overlay(idx == 0)
                    elif self.show_tooltips:
                        ov = EmptyWindowJumpOverlay(self, inst, idx == 0)
                    else:
                        ov = None
                    return self._lane_body("timeline-solo" if idx == 0 else f"timeline-inst-{inst}",
                                           self._painter_for(inst, scheme), ov)
                out.append(dict(id=f"inst-{inst}", icon=icons.get(inst, "media-eq-symbolic"),
                                title=instrument_display_name(inst), badge=f"{count}" if count else None, open=is_open,
                                min_h=self._min_height_for(inst), max_h=210.0, toggle=toggle, body=body, trailing=None))

        def notation_body():
            from ui.notation_lane import NotationLanePainter
            ov = self._melody_empty_overlay(True) if (not show_solo and self._is_empty_for(not_inst)) else None
            return self._lane_body("timeline-notation", NotationLanePainter(
                self.clock, self.seconds, scheme, scale=scale, talking=tr("Talking"), instrument=not_inst), ov)
        from ui.notation_lane import NotationLanePainter
        out.append(dict(id="notation", icon="emblem-music-symbolic", title=tr("Notation"),
                        badge=notation_badge or None, open=m.show_notation_lane,
                        min_h=NotationLanePainter.min_height(scale), max_h=190.0 if multi else None,
                        toggle=lambda: call(m.toggle_lane, "notation"), body=notation_body,
                        trailing=(lambda cw=None: self._notation_filter(cw)) if header_filter else None))
        capo = getattr(getattr(m, "sheet", None), "capo", 0) or 0
        from ui.griffe_lane import GriffeLanePainter

        def griffe_body():
            return self._lane_body("timeline-griffe", GriffeLanePainter(
                self.clock, self.seconds, scheme, scale=scale, note_names=self.note_names,
                left_handed=bool(getattr(self, "_griffe_left_override", None)
                                 if getattr(self, "_griffe_left_override", None) is not None
                                 else self.left_handed),
                prefer_open=bool(getattr(m, "griffe_prefer_open", True)),
                capo=capo,
            ), None)

        def griffe_trailing(_cw=None):
            box = Gtk.Box(spacing=4)
            v_btn = pill(tr("Open") if getattr(m, "griffe_prefer_open", True) else tr("Barre"),
                         False, lambda: call(m.toggle_griffe_prefer_open), name="griffe-voicing-toggle")
            cur_left = bool(getattr(self, "_griffe_left_override", None)
                            if getattr(self, "_griffe_left_override", None) is not None
                            else self.left_handed)

            def toggle_left():
                self._griffe_left_override = not cur_left
                self.rebuild()

            l_btn = pill("L", cur_left, toggle_left, tooltip=tr("Left-handed"), name="griffe-lefty-toggle")
            box.append(v_btn)
            box.append(l_btn)
            return box

        out.append(dict(id="griffe", icon="view-grid-symbolic", title=tr("Guitar Griffe"),
                        badge=f"Capo {capo}" if capo > 0 else None,
                        open=bool(getattr(m, "show_griffe_lane", True)),
                        min_h=GriffeLanePainter.min_height(scale), max_h=195.0 if multi else None,
                        toggle=lambda: call(m.toggle_lane, "griffe"), body=griffe_body,
                        trailing=griffe_trailing))
        from ui.band_lanes import BassLanePainter, DrumsLanePainter
        if p.bass_tab and (not multi or "bass" in active):
            cnt = p.instrument_counts.get("bass", 0)

            def bass_body():
                ov = EmptyWindowJumpOverlay(self, "bass", not [i for i in active if i not in ("bass", "drums")]) \
                    if multi and self.show_tooltips else None
                return self._lane_body("timeline-bass", BassLanePainter(self.clock, self.seconds, scheme, scale=scale), ov)
            out.append(dict(id="bass", icon="audio-x-generic-symbolic", title=tr("Bass"),
                            badge=f"{cnt}" if multi and cnt else None, open=m.show_bass_lane,
                            min_h=BassLanePainter.min_height(scale), max_h=150.0,
                            toggle=lambda: call(m.toggle_lane, "bass"), body=bass_body, trailing=None))
        if p.drums and (not multi or "drums" in active):
            cnt = p.instrument_counts.get("drums", 0)
            out.append(dict(id="drums", icon="media-optical-symbolic", title=tr("Drums"),
                            badge=f"{cnt}" if multi and cnt else None, open=m.show_drums_lane,
                            min_h=DrumsLanePainter.min_height(scale), max_h=120.0,
                            toggle=lambda: call(m.toggle_lane, "drums"),
                            body=lambda: self._lane_body("timeline-drums", DrumsLanePainter(
                                self.clock, self.seconds, scheme, scale=scale, hat_label=tr("Hat"),
                                snare_label=tr("Snare"), kick_label=tr("Kick")), None), trailing=None))
        # the user's drag-and-drop order; new lanes keep their default place after the known ones
        order = list(getattr(m, "lane_order", []) or [])
        if order:
            idx = {k: i for i, k in enumerate(order)}
            orig = {s["id"]: i for i, s in enumerate(out)}
            out.sort(key=lambda s: (0, idx[s["id"]]) if s["id"] in idx else (1, orig[s["id"]]))
        return out

    def _notation_filter(self, col_width: float | None = None) -> Gtk.Widget:
        m, p = self.model, self.p
        insts = list(p.solo_instruments)
        sel = getattr(m, "notation_instrument", None)
        eff = getattr(m, "effective_notation_instrument", "all")
        # the card's own column (half the width when split side by side)
        w = col_width if col_width else (self._size[0] or 1000)
        if w >= 560 * self.scale and len(insts) <= 4:
            items = [("__auto__", tr("Auto"), None, tr("Follow solo")), ("all", tr("All"), None, None)]
            items += [(i, instrument_display_name(i), None, None) for i in insts]
            return segmented(items, "__auto__" if sel is None else sel,
                             lambda v: call(m.set_notation_instrument, None if v == "__auto__" else v),
                             name="notation-lane-filter")
        current = (tr("Auto") if eff == "all" else f"{tr('Auto')} · {instrument_display_name(eff)}") if sel is None \
            else (tr("All") if sel == "all" else instrument_display_name(sel))
        mb = Gtk.MenuButton(label=current)
        mb.set_name("notation-lane-filter-menu")
        mb.set_tooltip_text(tr("Notation"))
        pop = Gtk.Popover()
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for value, text in [(None, f"{tr('Auto')} ({tr('Follow solo')})"), ("all", tr("All"))] + \
                [(i, instrument_display_name(i)) for i in insts]:
            b = Gtk.Button(label=("✓ " if value == sel else "") + text)
            b.add_css_class("flat")

            def pick(_b, v=value):
                pop.popdown()
                call(m.set_notation_instrument, v)
            b.connect("clicked", pick)
            col.append(b)
        pop.set_child(col)
        mb.set_popover(pop)
        return mb

    def _card(self, spec: dict, visible_ids: list[str], col_width: float) -> Gtk.Widget:
        m = self.model
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("chords-card")
        card.set_name(f"card-{spec['id']}")
        card.spec = spec
        head = Gtk.Box(spacing=SPACE_XS)
        head.set_size_request(-1, int(self.header_height(self.scale)))
        for side in ("start", "end"):
            getattr(head, f"set_margin_{side}")(SPACE_XS)
        handle = Gtk.Image.new_from_icon_name("list-drag-handle-symbolic")
        handle.set_tooltip_text(tr("Drag to reorder"))
        handle.set_name(f"drag-lane-{spec['id']}")
        try:
            handle.set_cursor_from_name("grab")
        except Exception:
            pass
        src = Gtk.DragSource()
        src.set_actions(Gdk.DragAction.MOVE)
        # a private type, not a string: the window's drop-to-import never sees a lane being moved
        src.connect("prepare", lambda *_a, i=spec["id"]: Gdk.ContentProvider.new_for_value(LaneDrag(i)))
        handle.add_controller(src)
        head.append(handle)
        toggle = Gtk.Button()
        toggle.add_css_class("flat")
        toggle.set_hexpand(True)
        toggle.set_name(f"toggle-lane-{spec['id']}")
        inner = Gtk.Box(spacing=SPACE_XS)
        inner.append(Gtk.Image.new_from_icon_name("pan-down-symbolic" if spec["open"] else "pan-end-symbolic"))
        inner.append(Gtk.Image.new_from_icon_name(spec["icon"]))
        title = _label(spec["title"], "heading", ellipsize=True)
        title.set_hexpand(True)
        inner.append(title)
        if spec.get("badge") and col_width >= 240 * self.scale:
            inner.append(_label(spec["badge"], "chords-dim", "caption", ellipsize=True))
        toggle.set_child(inner)
        toggle.connect("clicked", lambda *_: spec["toggle"]())
        head.append(toggle)
        if spec.get("trailing"):
            tw = spec["trailing"](col_width)
            if callable(getattr(tw, "dispose", None)):
                self._trailing_disposables.append(tw)
            tw.set_valign(Gtk.Align.CENTER)
            head.append(shrinkable(tw))
        card.append(head)
        drop = Gtk.DropTarget.new(LaneDrag.__gtype__, Gdk.DragAction.MOVE)

        def dropped(_t, value, _x, _y, to=spec["id"]):
            lane = getattr(value, "lane_id", None) if value is not None else None
            if lane and lane != to:
                call(getattr(m, "reorder_lanes", None), lane, to, visible_ids)
                return True
            return False
        drop.connect("drop", dropped)
        card.add_controller(drop)
        if spec["open"]:
            card.append(Gtk.Separator())
            body = spec["body"]()
            body.set_size_request(-1, int(spec["min_h"]))
            card.body = body
            card.append(body)
        else:
            card.body = None
        return card

    def _lanes(self, split: bool) -> Gtk.Widget:
        scheme = color_scheme()
        specs = self.specs(scheme)
        self._specs = specs
        ids = [s["id"] for s in specs]
        split = split and len(specs) >= 2
        self._split = split
        w = self._size[0] or 1000
        if split:
            cut = math.ceil(len(specs) / 2)
            row = Gtk.Box(spacing=SPACE_SM, homogeneous=True)
            row.set_name("timeline-lanes")
            cols = []
            for part in (specs[:cut], specs[cut:]):
                col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
                for s in part:
                    col.append(self._card(s, ids, (w - SPACE_SM) / 2))
                row.append(col)
                cols.append(col)
            self._columns = cols
            return row
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        col.set_name("timeline-lanes")
        for s in specs:
            col.append(self._card(s, ids, w))
        self._columns = [col]
        return col

    def _fit_heights(self) -> bool:
        """Gives every open card the same body height so the lanes fill the room (Flutter's
        _uniformLaneHeight)."""
        sc = getattr(self, "scroller", None)
        if sc is None or self._disposed:
            return False
        avail = sc.get_height()
        if avail <= 0:
            return False
        cols = getattr(self, "_columns", [])
        cards_per_col = []
        open_per_col = []
        min_h = 0.0
        for col in cols:
            cards = []
            c = col.get_first_child()
            while c is not None:
                cards.append(c)
                c = c.get_next_sibling()
            cards_per_col.append(cards)
            open_per_col.append([x for x in cards if getattr(x, "body", None) is not None])
            for x in cards:
                if getattr(x, "body", None) is not None:
                    min_h = max(min_h, x.spec["min_h"])
        h, _fits = self.uniform_lane_height(avail, self.scale, max_cards_in_col=max((len(c) for c in cards_per_col), default=0),
                                            max_open_in_col=max((len(c) for c in open_per_col), default=0),
                                            max_min_h=min_h)
        for col in open_per_col:
            for card in col:
                card.body.set_size_request(-1, int(max(h, 1)))
        return False
