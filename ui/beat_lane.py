"""Optional Beat Timeline Lane for Practice (port of beat_lane.dart).

- :class:`BeatLanePainter`: Cairo painter driven by :class:`TimelineClock` (no per-frame widget
  rebuilds), showing bar numbers, glowing Beat 1 downbeat diamonds/pillars aligned to real detected
  downbeats, Beats 2/3/4 circular pulse nodes, ``&`` off-beat midpoint markers, play-line beat
  bloom rings (disabled under reduced motion), and a compact built-in beginner legend strip.
- :class:`BeatLaneHeaderTrailing`: clickable time signature dropdown (``Auto (4/4)``, ``4/4``,
  ``3/4``, ``5/4``, ``6/8``, …: the song's meter override), compact live BPM pill, live mini beat
  meter (``1 .. N`` for the meter, the secondary accent beat marked) that only redraws on beat
  transitions, an optional "Practice this rhythm" button (the song's groove into Rhythm Practice)
  and a ``?`` info button explaining what a beat is in plain, friendly language.

The meter is dynamic: beat numbers run ``1..beats_per_bar``, the secondary accent beat
(``TimeSignature.secondary_accent_beat``: 3 in 4/4, 4 in 5/4 and 6/8, 5 in 7/8) is emphasised and
the legend reads e.g. ``2 3 4 5 Beat`` in 5/4.
"""

from __future__ import annotations

import math
import sys

import cairo
from gi.repository import GLib, Gtk, PangoCairo

from ui import core_bridge as core
from ui.chord_diagram import (circle, color_scheme, fill_rrect, layout_size, line, rgba,
                              set_color, stroke_rrect, text_layout, tr, trf)
from ui.timeline_view import (SPACE_SM, SPACE_XS, LanePainter, TimelineGeometry, WrapBox, _label, beats_per_bar, listen,
                              paint_play_line, paint_timeline_grid, unlisten)


def _beat_unit(p) -> int:
    v = getattr(p, "beat_unit", 4)
    return v if isinstance(v, int) and not isinstance(v, bool) and v in (4, 8) else 4


def player_time_signature(p):
    """The meter `p` (a PracticeController) plays: its `effective_time_signature`, else built from
    `beats_per_bar` / `beat_unit` (4/4 for plain fakes)."""
    ts = getattr(p, "effective_time_signature", None)
    if ts is not None and hasattr(ts, "beats_per_bar"):
        return ts
    try:
        return core.TimeSignature(beats_per_bar(p), _beat_unit(p))
    except Exception:  # noqa: BLE001 - an odd count still draws (without a secondary accent)
        return None


def secondary_accent_beat(p) -> int | None:
    """The 1-based secondary accent beat of `p`'s meter (3 in 4/4, 4 in 5/4 or 6/8), or None."""
    v = getattr(p, "secondary_accent_beat", None)
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    ts = player_time_signature(p)
    return getattr(ts, "secondary_accent_beat", None) if ts is not None else None


def beat_legend_label(bpb: int) -> str:
    """The legend for beats 2..N: ``2 3 4 Beat`` (4/4), ``2 3 Beat`` (3/4), ``2 3 4 5 Beat`` (5/4),
    ``2–7 Beat`` (7/8 and longer bars)."""
    if bpb == 4:
        return tr("2 3 4 Beat")
    if bpb <= 2:
        return trf("{0} Beat", ["2"])
    if bpb <= 5:
        return trf("{0} Beat", [" ".join(str(b) for b in range(2, bpb + 1))])
    return trf("{0} Beat", [f"2–{bpb}"])


def _beat_in_bar(p, index: int) -> int:
    fn = getattr(p, "beat_in_bar", None)
    if callable(fn):
        return int(fn(index))
    bpb = beats_per_bar(p)
    phase = int(getattr(p, "beat_phase", 0) or 0)
    return ((index - phase) % bpb + bpb) % bpb + 1


def _bar_number(p, index: int) -> int:
    fn = getattr(p, "bar_number", None)
    if callable(fn):
        return int(fn(index))
    bpb = beats_per_bar(p)
    phase = int(getattr(p, "beat_phase", 0) or 0)
    shifted = index - phase
    return (0 if shifted < 0 else shifted // bpb) + 1


def _is_downbeat(p, index: int) -> bool:
    fn = getattr(p, "is_downbeat", None)
    if callable(fn):
        return bool(fn(index))
    return _beat_in_bar(p, index) == 1


def _radial_halo(cr, cx: float, cy: float, radius: float, color, alpha: float) -> None:
    if radius <= 0 or alpha <= 0:
        return
    r, g, b, _a = rgba(color)
    pat = cairo.RadialGradient(cx, cy, 0.0, cx, cy, radius)
    pat.add_color_stop_rgba(0.0, r, g, b, max(0.0, min(1.0, alpha)))
    pat.add_color_stop_rgba(1.0, r, g, b, 0.0)
    cr.new_sub_path()
    cr.arc(cx, cy, radius, 0.0, 2.0 * math.pi)
    cr.set_source(pat)
    cr.fill()


def _diamond_path(cr, cx: float, cy: float, r: float) -> None:
    cr.new_path()
    cr.move_to(cx, cy - r)
    cr.line_to(cx + r, cy)
    cr.line_to(cx, cy + r)
    cr.line_to(cx - r, cy)
    cr.close_path()


def _draw_centered_text(cr, text: str, cx: float, cy: float, size: float, color, *, weight: int = 400) -> None:
    lay = text_layout(cr, text, size, weight=weight)
    tw, th = layout_size(lay)
    set_color(cr, color)
    cr.move_to(cx - tw / 2.0, cy - th / 2.0)
    PangoCairo.show_layout(cr, lay)
    cr.new_path()


class BeatLanePainter(LanePainter):
    """Optional Beat timeline lane synced to :class:`TimelineClock`."""

    def __init__(self, clock, seconds: float, scheme: dict, *, radius: float = 0, scale: float = 1.0,
                 label_size: float = 11.0, bar_label: str = "Bar", legend_downbeat: str = "1 Bar start",
                 legend_beat: str = "2 3 4 Beat", legend_offbeat: str = "& Off-beat",
                 no_beats_label: str = "No beats detected"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.label_size = float(label_size)
        self.bar_label = bar_label
        self.legend_downbeat = legend_downbeat
        self.legend_beat = legend_beat
        self.legend_offbeat = legend_offbeat
        self.no_beats_label = no_beats_label

    @property
    def beat_legend(self) -> str:
        """The legend's beat label for the song's meter (the given one in 4/4)."""
        bpb = beats_per_bar(self.p)
        return self.legend_beat if bpb == 4 else beat_legend_label(bpb)

    @property
    def current_beat(self) -> int:
        """Active beat index at ``clock.highlight``, or -1 before the first beat / when no beats exist."""
        return self.p.beat_at(self.clock.highlight)

    @property
    def current_beat_in_bar(self) -> int:
        """1-based beat in the bar (1..4) at ``clock.highlight``, or 0 when none."""
        cur = self.current_beat
        return 0 if cur < 0 else _beat_in_bar(self.p, cur)

    @property
    def current_bar(self) -> int:
        """1-based bar number at ``clock.highlight``, or 0 when none."""
        cur = self.current_beat
        return 0 if cur < 0 else _bar_number(self.p, cur)

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        """Minimum readable height for the beat lane (~92 px at 1× text scale)."""
        return max(92.0, 12.0 * scale * 7.6)

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)

        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)

        top_area_h = max(17.0, 10.0 * self.scale * 1.55)
        legend_h = max(17.0, 10.0 * self.scale * 1.55)
        lane_top = top_area_h + 2.0
        lane_bottom = max(lane_top + 20.0, height - legend_h - 4.0)
        runway_y = lane_top + (lane_bottom - lane_top) * 0.50

        # Centered horizontal rhythm runway rail with played-progress tint.
        line(cr, 0.0, runway_y, width, runway_y, rgba(s["outline_variant"], .26), 3.2)
        line(cr, 0.0, runway_y, width, runway_y, rgba(s["outline_variant"], .72), 1.15)
        line(cr, 0.0, runway_y, g.play_x, runway_y, rgba(s["primary"], .32), 2.0)

        beats = p.beats
        if not beats:
            _draw_centered_text(cr, self.no_beats_label, width / 2.0, runway_y,
                                self.label_size * self.scale, s["on_surface_variant"], weight=500)
            self._paint_legend(cr, width, height, legend_h)
            cr.restore()
            paint_play_line(cr, width, height, g, s)
            return

        t = self.clock.highlight
        cur = p.beat_at(t)
        is_reduced = bool(self.clock.reduced)

        # Live Play-Line Beat Bloom (within 180 ms of a beat crossing the play line; disabled in reduced motion).
        if not is_reduced:
            self._paint_play_line_bloom(cr, g, runway_y, beats, cur, t)

        first = max(0, p.beat_at(g.from_) - 1)
        beat_num_size = min(12.0, self.label_size + 0.5) * self.scale
        bar_size = max(9.5, self.label_size - 1.0) * self.scale
        off_size = max(9.0, self.label_size - 1.5) * self.scale

        # Pass 1: off-beat subdivisions (`&`) halfway between consecutive beats when spacing >= 36 px.
        i = first
        while i + 1 < len(beats) and beats[i] <= g.to:
            x = g.x_of(beats[i])
            next_x = g.x_of(beats[i + 1])
            if next_x - x >= 36.0:
                mid_x = (x + next_x) * 0.5
                if -20.0 <= mid_x <= width + 20.0:
                    mid_t = (beats[i] + beats[i + 1]) * 0.5
                    off_hit = (not is_reduced) and abs(mid_t - t) <= 0.085
                    off_past = mid_t < t - 0.085
                    off_color = s["tertiary"] if off_hit else rgba(s["on_surface_variant"], .34 if off_past else .64)
                    line(cr, mid_x, runway_y - 4.5, mid_x, runway_y + 4.5,
                         rgba(off_color, .75 if off_hit else .45), 1.0)
                    if off_hit:
                        circle(cr, mid_x, runway_y, 6.0, rgba(s["tertiary"], .20))
                    circle(cr, mid_x, runway_y, 3.2 if off_hit else 2.3, off_color)
                    amp_lay = text_layout(cr, "&", off_size, weight=600)
                    amp_w, amp_h = layout_size(amp_lay)
                    amp_y = min(lane_bottom - amp_h, runway_y + 5.5)
                    set_color(cr, off_color)
                    cr.move_to(mid_x - amp_w / 2.0, amp_y)
                    PangoCairo.show_layout(cr, amp_lay)
                    cr.new_path()
            i += 1

        # Pass 2: beat markers (Beat 1 downbeat pillar + diamond + bar pill; Beats 2..N circular pulse
        # nodes, the meter's secondary accent beat emphasised).
        beat_len = float(getattr(p, "beat_length", 0.5) or 0.5)
        second = secondary_accent_beat(p)
        i = first
        while i < len(beats) and beats[i] <= g.to + beat_len:
            bt = beats[i]
            x = g.x_of(bt)
            if -36.0 <= x <= width + 36.0:
                num_in_bar = _beat_in_bar(p, i)
                downbeat = _is_downbeat(p, i)
                bar_num = _bar_number(p, i)
                dt = abs(bt - t)
                proximity = (1.0 if i == cur else 0.0) if is_reduced else max(0.0, min(1.0, 1.0 - dt / 0.18))
                active = (i == cur) or ((not is_reduced) and dt <= 0.12)
                past = (bt < t - 0.12) and (i != cur)

                if downbeat:
                    # Tall accent pillar marking bar start.
                    line(cr, x, lane_top, x, lane_bottom,
                         rgba(s["primary"], .82 if active else (.24 if past else .52)),
                         3.4 if active else 2.2, cairo.LINE_CAP_ROUND)

                    # Compact bar number pill (`Bar 1`, `Bar 2`, …) above the downbeat.
                    bar_text = f"{self.bar_label} {bar_num}"
                    bar_lay = text_layout(cr, bar_text, bar_size, weight=700)
                    bar_w, bar_h = layout_size(bar_lay)
                    pill_w = bar_w + 10.0
                    pill_h = min(top_area_h - 2.0, bar_h + 3.0)
                    pill_x = x - pill_w / 2.0
                    pill_y = 2.0
                    fill_rrect(cr, pill_x, pill_y, pill_w, pill_h, 4.0,
                               s["primary"] if active else (s["surface_container_high"] if past else s["surface_container_highest"]))
                    stroke_rrect(cr, pill_x, pill_y, pill_w, pill_h, 4.0,
                                 rgba(s["primary"], 1.0 if active else (.28 if past else .58)), 1.0)
                    set_color(cr, s["on_primary"] if active else (s["on_surface_variant"] if past else s["on_surface"]))
                    cr.move_to(x - bar_w / 2.0, pill_y + (pill_h - bar_h) / 2.0)
                    PangoCairo.show_layout(cr, bar_lay)
                    cr.new_path()

                    # Glowing radial halo when near the play line.
                    if proximity > 0.0 or active:
                        halo_r = 16.0 + 10.0 * proximity
                        halo_alpha = max(0.0, min(0.45, 0.16 + 0.28 * proximity))
                        _radial_halo(cr, x, runway_y, halo_r, s["primary"], halo_alpha)

                    # Crisp diamond orb with bold "1".
                    r = 12.6 if active else 11.0
                    _diamond_path(cr, x, runway_y, r)
                    set_color(cr, s["primary"] if active else (s["surface_container_high"] if past else rgba(s["primary"], .90)))
                    cr.fill_preserve()
                    set_color(cr, rgba(s["on_primary"], .48) if active else (rgba(s["primary"], .42) if past else s["primary"]))
                    cr.set_line_width(1.6 if active else 1.15)
                    cr.stroke()

                    _draw_centered_text(cr, "1", x, runway_y, beat_num_size,
                                        s["on_surface_variant"] if past else s["on_primary"], weight=800)
                else:
                    # Beats 2..N: crisp circular pulse nodes (the secondary accent beat emphasised).
                    is_secondary = second is not None and num_in_bar == second
                    r = (9.6 if is_secondary else 8.4) + (1.4 if active else 0.0)

                    if proximity > 0.0:
                        glow_color = s["primary"] if is_secondary else s["tertiary"]
                        _radial_halo(cr, x, runway_y, r + 9.0 * proximity, glow_color, 0.25 * proximity)

                    fill_col = (s["primary"] if active else
                                (s["surface_container_high"] if past else
                                 (s["surface_container_highest"] if is_secondary else s["surface_container"])))
                    stroke_col = (s["primary"] if active else
                                  (rgba(s["outline_variant"], .65) if past else
                                   (rgba(s["primary"], .72) if is_secondary else rgba(s["outline"], .72))))
                    circle(cr, x, runway_y, r, fill_col)
                    circle(cr, x, runway_y, r, stroke_col, stroke=1.8 if active else (1.45 if is_secondary else 1.15))

                    num_col = (s["on_primary"] if active else
                               (rgba(s["on_surface_variant"], .70) if past else s["on_surface"]))
                    _draw_centered_text(cr, str(num_in_bar), x, runway_y, beat_num_size, num_col,
                                        weight=700 if (is_secondary or active) else 600)
            i += 1

        self._paint_legend(cr, width, height, legend_h)
        cr.restore()
        paint_play_line(cr, width, height, g, s)

    def _paint_play_line_bloom(self, cr, g: TimelineGeometry, runway_y: float, beats, cur: int, t: float) -> None:
        nearest_idx = -1
        nearest_dt = math.inf
        candidates = []
        if cur >= 0:
            candidates.append(cur)
        if cur + 1 < len(beats):
            candidates.append(cur + 1)
        if cur < 0 and beats:
            candidates.append(0)
        for idx in candidates:
            d = abs(beats[idx] - t)
            if d < nearest_dt:
                nearest_dt = d
                nearest_idx = idx
        window = 0.180
        if nearest_idx < 0 or nearest_dt > window:
            return

        raw = max(0.0, min(1.0, 1.0 - nearest_dt / window))
        bloom = raw * raw * (3.0 - 2.0 * raw)
        down = _is_downbeat(self.p, nearest_idx)
        s = self.scheme
        color = s["primary"] if down else s["tertiary"]
        cx, cy = g.play_x, runway_y

        halo_r = 34.0 if down else 24.0
        _radial_halo(cr, cx, cy, halo_r, color, (0.34 if down else 0.22) * bloom)

        ring_progress = 1.0 - raw
        ring_r = (11.5 if down else 9.0) + ring_progress * (22.0 if down else 14.5)
        circle(cr, cx, cy, ring_r, rgba(color, bloom * (0.72 if down else 0.48)), stroke=2.2 if down else 1.5)

    def _paint_legend(self, cr, width: float, height: float, legend_h: float) -> None:
        """Compact translucent legend strip at the bottom-left edge:
        ``◆ 1 Bar start · ● 2 3 4 Beat · · & Off-beat``."""
        max_pill_w = width - 12.0
        if max_pill_w < 60.0:
            return
        s = self.scheme
        size = max(9.0, self.label_size - 1.5) * self.scale
        sep_lay = text_layout(cr, "·", size, weight=600)
        down_lay = text_layout(cr, self.legend_downbeat, size, weight=600)
        beat_lay = text_layout(cr, self.beat_legend, size, weight=600)
        off_lay = text_layout(cr, self.legend_offbeat, size, weight=600)

        sep_w, sep_h = layout_size(sep_lay)
        down_w, down_h = layout_size(down_lay)
        beat_w, beat_h = layout_size(beat_lay)
        off_w, off_h = layout_size(off_lay)

        pad_x = 8.0
        icon_gap = 4.0
        sep_gap = 6.0
        diamond_w = 8.0
        circle_w = 7.0
        dot_w = 5.0

        seg1_w = diamond_w + icon_gap + down_w
        seg2_w = sep_gap + sep_w + sep_gap + circle_w + icon_gap + beat_w
        seg3_w = sep_gap + sep_w + sep_gap + dot_w + icon_gap + off_w

        content_w = seg1_w
        show_seg2 = False
        show_seg3 = False
        if pad_x * 2.0 + content_w + seg2_w <= max_pill_w:
            content_w += seg2_w
            show_seg2 = True
            if pad_x * 2.0 + content_w + seg3_w <= max_pill_w:
                content_w += seg3_w
                show_seg3 = True
        if pad_x * 2.0 + content_w > max_pill_w:
            return

        pill_w = pad_x * 2.0 + content_w
        pill_h = min(legend_h, max(15.0, down_h + 4.0))
        pill_x = 6.0
        pill_y = height - pill_h - 2.0
        fill_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_h / 2.0, rgba(s["surface_container"], .90))
        stroke_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_h / 2.0, rgba(s["outline_variant"], .75), 0.85)

        cy = pill_y + pill_h / 2.0
        cursor = pill_x + pad_x

        # ◆ 1 Bar start
        _diamond_path(cr, cursor + diamond_w / 2.0, cy, 3.5)
        set_color(cr, s["primary"])
        cr.fill()
        cursor += diamond_w + icon_gap
        set_color(cr, s["on_surface"])
        cr.move_to(cursor, cy - down_h / 2.0)
        PangoCairo.show_layout(cr, down_lay)
        cr.new_path()
        cursor += down_w

        # · ● 2 3 4 Beat
        if show_seg2:
            cursor += sep_gap
            set_color(cr, rgba(s["on_surface_variant"], .55))
            cr.move_to(cursor, cy - sep_h / 2.0)
            PangoCairo.show_layout(cr, sep_lay)
            cr.new_path()
            cursor += sep_w + sep_gap
            circle(cr, cursor + circle_w / 2.0, cy, 3.0, s["surface_container_highest"])
            circle(cr, cursor + circle_w / 2.0, cy, 3.0, rgba(s["primary"], .78), stroke=1.2)
            cursor += circle_w + icon_gap
            set_color(cr, s["on_surface_variant"])
            cr.move_to(cursor, cy - beat_h / 2.0)
            PangoCairo.show_layout(cr, beat_lay)
            cr.new_path()
            cursor += beat_w

        # · · & Off-beat
        if show_seg3:
            cursor += sep_gap
            set_color(cr, rgba(s["on_surface_variant"], .55))
            cr.move_to(cursor, cy - sep_h / 2.0)
            PangoCairo.show_layout(cr, sep_lay)
            cr.new_path()
            cursor += sep_w + sep_gap
            circle(cr, cursor + dot_w / 2.0, cy, 2.0, rgba(s["on_surface_variant"], .75))
            cursor += dot_w + icon_gap
            set_color(cr, s["on_surface_variant"])
            cr.move_to(cursor, cy - off_h / 2.0)
            PangoCairo.show_layout(cr, off_lay)
            cr.new_path()


class _LiveBeatMeter(Gtk.DrawingArea):
    """Lightweight live mini beat meter (``1 .. N`` dots for the meter) that only redraws on beat
    changes (or when the meter changes)."""

    def __init__(self, clock, *, scale: float = 1.0):
        super().__init__()
        self.clock = clock
        self.scale = scale
        self._has_beats = False
        self._beat_in_bar = 0
        self._bpb = beats_per_bar(clock.p)
        self._second = secondary_accent_beat(clock.p)
        self.set_name("beat-lane-meter")
        self.set_valign(Gtk.Align.CENTER)
        self._size_for(self._bpb)
        self.set_draw_func(self._draw)
        self.sync(redraw=False)

    def _size_for(self, bpb: int) -> None:
        dot = max(16.0, min(22.0, 10.0 * self.scale * 1.65))
        if bpb > 7:
            dot = max(13.0, dot * 0.8)           # 12/8 stays a compact pill
        pad_x, pad_y, gap = 4.0, 2.0, 2.0
        self.set_content_width(int(math.ceil(pad_x * 2.0 + bpb * dot + max(0, bpb - 1) * gap)))
        self.set_content_height(int(math.ceil(pad_y * 2.0 + max(16.0, min(22.0, 10.0 * self.scale * 1.65)))))

    @property
    def beat_in_bar(self) -> int:
        return self._beat_in_bar

    @property
    def has_beats(self) -> bool:
        return self._has_beats

    @property
    def beats_per_bar(self) -> int:
        """Dots shown: one per beat of the meter."""
        return self._bpb

    @property
    def secondary_beat(self) -> int | None:
        return self._second

    def sync(self, *, redraw: bool = True) -> bool:
        p = self.clock.p
        beats = getattr(p, "beats", ()) or ()
        has = bool(beats)
        idx = p.beat_at(self.clock.highlight) if has else -1
        bib = 0 if idx < 0 else _beat_in_bar(p, idx)
        bpb = beats_per_bar(p)
        second = secondary_accent_beat(p)
        if has == self._has_beats and bib == self._beat_in_bar and bpb == self._bpb and second == self._second:
            return False
        if bpb != self._bpb:
            self._size_for(bpb)
        self._has_beats = has
        self._beat_in_bar = bib
        self._bpb = bpb
        self._second = second
        if redraw:
            self.queue_draw()
        return True

    def _draw(self, _area, cr, width: float, height: float) -> None:
        if width <= 0 or height <= 0:
            return
        s = color_scheme()
        bpb = max(1, self._bpb)
        fill_rrect(cr, 0.5, 0.5, width - 1.0, height - 1.0, height / 2.0, s["surface_container_high"])
        stroke_rrect(cr, 0.5, 0.5, width - 1.0, height - 1.0, height / 2.0, s["outline_variant"], 1.0)
        pad_x = 4.0
        gap = 2.0
        dot = min(height - 4.0, (width - pad_x * 2.0 - gap * (bpb - 1)) / bpb)
        r = max(4.0, dot / 2.0)
        cy = height / 2.0
        text_size = max(8.5, min(10.5, dot * 0.58))
        for b in range(1, bpb + 1):
            cx = pad_x + (b - 1) * (dot + gap) + r
            on = self._has_beats and self._beat_in_bar == b
            is_down = b == 1
            is_second = self._second is not None and b == self._second
            if on:
                circle(cr, cx, cy, r, s["primary"] if is_down else rgba(s["primary"], .74))
            elif is_down:
                circle(cr, cx, cy, r, rgba(s["primary"], .16))
                circle(cr, cx, cy, r - 0.5, rgba(s["primary"], .45), stroke=1.0)
            elif is_second:
                circle(cr, cx, cy, r - 0.5, rgba(s["primary"], .32), stroke=1.0)
            fg = s["on_primary"] if on else (s["primary"] if is_down else (
                rgba(s["primary"], .82) if is_second else rgba(s["on_surface_variant"], .72)))
            _draw_centered_text(cr, str(b), cx, cy, text_size, fg,
                                weight=800 if (is_down or on) else (700 if is_second else 600))


def _legend_marker(kind: str) -> Gtk.DrawingArea:
    da = Gtk.DrawingArea()
    da.set_content_width(12)
    da.set_content_height(12)
    da.set_valign(Gtk.Align.CENTER)

    def draw(_a, cr, w, h):
        s = color_scheme()
        cx, cy = w / 2.0, h / 2.0
        if kind == "downbeat":
            _diamond_path(cr, cx, cy, 4.2)
            set_color(cr, s["primary"])
            cr.fill()
        elif kind == "beat":
            circle(cr, cx, cy, 3.8, s["surface_container_highest"])
            circle(cr, cx, cy, 3.8, rgba(s["primary"], .78), stroke=1.4)
        else:
            circle(cr, cx, cy, 2.5, s["on_surface_variant"])
    da.set_draw_func(draw)
    return da


def _legend_badge(kind: str, text: str, *, accent: bool = False) -> Gtk.Box:
    box = Gtk.Box(spacing=5)
    box.add_css_class("chords-count")
    if accent:
        box.add_css_class("chords-count-accent")
    box.append(_legend_marker(kind))
    box.append(_label(text, "chords-small", "chords-strong" if accent else "chords-dim"))
    return box


class BeatLaneHeaderTrailing(Gtk.Box):
    """Header trailing widget for the Beat timeline card:
    - Time signature dropdown (``beat-lane-meter-sig``: ``Auto (4/4)`` then
      ``TimeSignature.PRESETS``) setting the song's meter override through
      ``on_time_signature`` (default: ``clock.p.set_time_signature``); a plain label without one,
    - Live BPM pill (``{0} BPM`` when BPM > 0 and wide enough),
    - Live mini beat meter (``1 .. N``) updating only on beat changes,
    - "Practice this rhythm" button (``beat-lane-practice-rhythm``) when ``on_practice_rhythm``
      is given (the song's groove into Rhythm Practice),
    - Compact ``?`` info button (``beat-lane-info``) with tooltip and explanation popover."""

    def __init__(self, clock, *, bpm: float | None = None, bpm_fn=None, available_width: float = math.inf,
                 scale: float = 1.0, on_practice_rhythm=None, on_time_signature=None):
        super().__init__(spacing=SPACE_XS)
        self.set_valign(Gtk.Align.CENTER)
        self.clock = clock
        self._bpm = bpm
        self._bpm_fn = bpm_fn
        self._available_width = float(available_width) if available_width is not None else math.inf
        self._scale = float(scale)
        self._disposed = False
        self._last_bpm_text = None
        self._on_practice_rhythm = on_practice_rhythm
        if on_time_signature is None:
            setter = getattr(clock.p, "set_time_signature", None)
            on_time_signature = setter if callable(setter) else None
        self._on_time_signature = on_time_signature
        self._sig_syncing = False
        self._sig_idle = 0
        self._sig_shown = None

        self.bpm_label: Gtk.Label | None = None
        self.meter: _LiveBeatMeter | None = None
        self.info_button: Gtk.MenuButton | None = None
        self.info_popover: Gtk.Popover | None = None
        self.sig_dropdown: Gtk.DropDown | None = None
        self.sig_label: Gtk.Label | None = None
        self.practice_rhythm_button: Gtk.Button | None = None

        cur_bpm = self._current_bpm()
        show_bpm = (cur_bpm is not None and math.isfinite(cur_bpm) and cur_bpm > 0
                    and self._available_width >= 290.0 * self._scale)
        show_meter = self._available_width >= 210.0 * self._scale
        show_sig = self._available_width >= 170.0 * self._scale
        show_practice = callable(on_practice_rhythm) and self._available_width >= 330.0 * self._scale

        if show_sig:
            self._build_signature()

        if show_bpm:
            text = trf("{0} BPM", [round(cur_bpm)])
            self._last_bpm_text = text
            lab = Gtk.Label(label=text)
            lab.set_name("beat-lane-bpm")
            lab.add_css_class("chords-count")
            lab.add_css_class("chords-strong")
            lab.set_valign(Gtk.Align.CENTER)
            self.bpm_label = lab
            self.append(lab)

        if show_meter:
            self.meter = _LiveBeatMeter(clock, scale=self._scale)
            self.append(self.meter)

        if show_practice:
            pb = Gtk.Button.new_from_icon_name("media-playlist-repeat-symbolic")
            pb.set_name("beat-lane-practice-rhythm")
            pb.add_css_class("flat")
            pb.add_css_class("chords-icon")
            pb.set_valign(Gtk.Align.CENTER)
            pb.set_tooltip_text(tr("Practice this rhythm"))
            pb.update_property([Gtk.AccessibleProperty.LABEL], [tr("Practice this rhythm")])
            pb.connect("clicked", self._practice_rhythm_clicked)
            self.practice_rhythm_button = pb
            self.append(pb)

        explanation = tr("A beat is the steady pulse you tap your foot to. Beat 1 marks the start of each bar; "
                         "& sits halfway between beats.")
        btn = Gtk.MenuButton()
        btn.set_name("beat-lane-info")
        btn.add_css_class("flat")
        btn.add_css_class("chords-icon")
        btn.set_valign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name("dialog-question-symbolic")
        icon.set_pixel_size(14)
        btn.set_child(icon)
        btn.set_tooltip_text(explanation)
        self.info_button = btn

        pop = self._build_popover(explanation)
        btn.set_popover(pop)
        self.info_popover = pop
        self.append(btn)

        listen(self.clock, self._sync)
        listen(self.clock.p, self._sync)

    def _current_bpm(self) -> float | None:
        if callable(self._bpm_fn):
            try:
                v = self._bpm_fn()
                if isinstance(v, (int, float)) and math.isfinite(v) and v > 0:
                    return float(v)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(self._bpm, (int, float)) and math.isfinite(self._bpm) and self._bpm > 0:
            return float(self._bpm)
        return None

    def _build_popover(self, explanation: str) -> Gtk.Popover:
        pop = Gtk.Popover()
        pop.set_name("beat-info-popover")
        pop.set_autohide(True)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_SM)
        for side in ("top", "bottom", "start", "end"):
            getattr(col, f"set_margin_{side}")(12)

        head = Gtk.Box(spacing=SPACE_SM)
        ic = Gtk.Image.new_from_icon_name("alarm-symbolic")
        ic.set_pixel_size(18)
        ic.add_css_class("chords-accent")
        head.append(ic)
        title = _label(tr("What is a beat?"), "chords-heading")
        title.set_hexpand(True)
        head.append(title)
        col.append(head)

        body = _label(explanation, wrap=True)
        body.set_max_width_chars(44)
        col.append(body)

        badges = WrapBox(6, 4)
        badges.append(_legend_badge("downbeat", tr("1 Bar start"), accent=True))
        badges.append(_legend_badge("beat", beat_legend_label(beats_per_bar(self.clock.p))))
        badges.append(_legend_badge("offbeat", tr("& Off-beat")))
        col.append(badges)

        actions = Gtk.Box(halign=Gtk.Align.END)
        close_btn = Gtk.Button(label=tr("Close"))
        close_btn.add_css_class("flat")
        close_btn.set_name("beat-info-close")
        close_btn.connect("clicked", lambda b: (p := b.get_ancestor(Gtk.Popover)) and p.popdown())
        actions.append(close_btn)
        col.append(actions)

        pop.set_child(col)
        return pop

    # --- time signature -----------------------------------------------------------------------------
    @staticmethod
    def _presets() -> tuple:
        return tuple(getattr(core.TimeSignature, "PRESETS", ()) or ())

    def _signature_state(self):
        """(shown meter, detected meter, is an override) of the player."""
        p = self.clock.p
        ts = player_time_signature(p)
        override = getattr(p, "time_signature", None)
        override = override if (override is not None and hasattr(override, "beats_per_bar")) else None
        model = getattr(p, "model", None)
        det = getattr(model, "detected_time_signature", None) if model is not None else None
        if det is None or not hasattr(det, "beats_per_bar"):
            det = ts
        return ts, det, override

    def _signature_items(self, det) -> list[str]:
        auto = trf("Auto ({0})", [det.label if det is not None else "4/4"])
        return [auto] + [t.label for t in self._presets()]

    def _signature_index(self, override) -> int:
        if override is None:
            return 0
        for i, t in enumerate(self._presets()):
            if (t.beats_per_bar, t.beat_unit) == (override.beats_per_bar, override.beat_unit):
                return i + 1
        return 0

    def _build_signature(self) -> None:
        ts, det, override = self._signature_state()
        label = ts.label if ts is not None else f"{beats_per_bar(self.clock.p)}/4"
        if self._on_time_signature is None:
            lab = Gtk.Label(label=label)
            lab.set_name("beat-lane-meter-sig")
            lab.add_css_class("chords-count")
            lab.add_css_class("chords-strong")
            lab.set_valign(Gtk.Align.CENTER)
            lab.set_tooltip_text(tr("Time signature"))
            self.sig_label = lab
            self.append(lab)
            return
        items = self._signature_items(det)
        dd = Gtk.DropDown.new_from_strings(items)
        dd.set_name("beat-lane-meter-sig")
        dd.add_css_class("flat")
        dd.set_valign(Gtk.Align.CENTER)
        dd.set_tooltip_text(tr("Time signature"))
        dd.update_property([Gtk.AccessibleProperty.LABEL], [tr("Time signature")])
        self._sig_syncing = True
        dd.set_selected(self._signature_index(override))
        self._sig_syncing = False
        self._sig_shown = (tuple(items), self._signature_index(override))
        dd.connect("notify::selected", self._signature_selected)
        self.sig_dropdown = dd
        self.append(dd)

    @property
    def time_signature_label(self) -> str | None:
        """The meter shown in the header (e.g. ``"5/4"``)."""
        ts, _det, _o = self._signature_state()
        return ts.label if ts is not None else None

    def select_time_signature(self, ts) -> None:
        """Chooses `ts` (a `TimeSignature`, ``"6/8"``; None: Auto) as if picked in the dropdown."""
        if self.sig_dropdown is None:
            if self._on_time_signature is not None:
                self._on_time_signature(None if ts is None else core.TimeSignature.try_parse(ts))
            return
        parsed = None if ts is None else core.TimeSignature.try_parse(ts)
        self.sig_dropdown.set_selected(self._signature_index(parsed))

    def _signature_selected(self, dd, _pspec) -> None:
        if self._sig_syncing or self._disposed or self._on_time_signature is None:
            return
        i = dd.get_selected()
        presets = self._presets()
        chosen = None if i == 0 or i > len(presets) else presets[i - 1]
        _ts, _det, override = self._signature_state()
        if chosen == override:
            return
        cb = self._on_time_signature
        # applied after the signal: the change rebuilds the timeline (this header included)
        if self._sig_idle:
            GLib.source_remove(self._sig_idle)

        def apply():
            self._sig_idle = 0
            try:
                cb(chosen)
            except Exception as e:  # noqa: BLE001
                print(f"chords: time signature change failed: {e!r}", file=sys.stderr)
            return GLib.SOURCE_REMOVE
        self._sig_idle = GLib.idle_add(apply)

    def _sync_signature(self) -> None:
        ts, det, override = self._signature_state()
        if self.sig_label is not None and ts is not None and self.sig_label.get_label() != ts.label:
            self.sig_label.set_label(ts.label)
        dd = self.sig_dropdown
        if dd is None:
            return
        items = self._signature_items(det)
        idx = self._signature_index(override)
        if self._sig_shown == (tuple(items), idx):
            return
        self._sig_syncing = True
        try:
            if self._sig_shown is None or self._sig_shown[0] != tuple(items):
                dd.set_model(Gtk.StringList.new(items))
            dd.set_selected(idx)
        finally:
            self._sig_syncing = False
        self._sig_shown = (tuple(items), idx)

    def _practice_rhythm_clicked(self, _b) -> None:
        cb = self._on_practice_rhythm
        if callable(cb) and not self._disposed:
            cb()

    def _sync(self) -> None:
        if self._disposed:
            return
        self._sync_signature()
        if self.meter is not None:
            self.meter.sync()
        if self.bpm_label is not None:
            cur_bpm = self._current_bpm()
            if cur_bpm is not None and cur_bpm > 0:
                text = trf("{0} BPM", [round(cur_bpm)])
                if text != self._last_bpm_text:
                    self._last_bpm_text = text
                    self.bpm_label.set_label(text)

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        if self._sig_idle:
            GLib.source_remove(self._sig_idle)
            self._sig_idle = 0
        unlisten(self.clock, self._sync)
        unlisten(self.clock.p, self._sync)
        if self.info_popover is not None:
            try:
                self.info_popover.popdown()
            except Exception:  # noqa: BLE001
                pass
            self.info_popover = None


__all__ = ["BeatLanePainter", "BeatLaneHeaderTrailing", "beat_legend_label", "player_time_signature",
           "secondary_accent_beat"]
