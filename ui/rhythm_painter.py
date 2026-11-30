"""Bespoke animated PyCairo widgets and painters for the Chords Rhythm Practice page
and Library / Ask AI rhythm cards (1:1 GTK4 + PyCairo port of
``maprisma-chords/flutter_app/lib/rhythm_painter.dart``):

- ``rhythm_absolute_step`` / ``rhythm_bar_index``: step and bar index normalization helpers.
- ``RhythmStageAnimState``: mutable high-frequency animation state updated without allocating widgets.
- ``draw_rhythm_stage`` / ``RhythmStageWidget``: studio-lit responsive 2-zone practice stage
  featuring a circular Groove Wheel / Beat Radar (outer step ring colored by dominant voice,
  kick/snare density pips, concentric radar tracks, trailing playhead sweep arc, Beat 1 diamond
  at 12 o'clock, secondary-accent highlight, glowing rotating playhead needle, expanding hit
  bloom ring, crisp center time-signature / BPM / bar / count-in readout) and an animated
  Strumming Hand Pendulum (oscillating pick/emblem over stylized guitar strings, glowing
  D / U / X emblem, active chord pill, compact bar strum strip; collapses to a compact top-right
  badge below 360 px width).
- ``draw_rhythm_mini_strip`` / ``RhythmMiniStripWidget``: compact 1-bar visual groove fingerprint
  for Library rhythm rows and Ask AI preset cards.
"""
from __future__ import annotations

import math
from typing import Mapping

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from chords.engine import RhythmTickEvent  # noqa: E402
from chords.rhythm import RhythmPreset, RhythmStep, StrumStroke  # noqa: E402
from chords.song import TimeSignature  # noqa: E402
from ui.chord_diagram import (  # noqa: E402
    color_scheme,
    draw_text,
    fill_rrect,
    is_dark,
    lerp_color,
    reduced_motion as desktop_reduced_motion,
    rgba,
    set_color,
    stroke_rrect,
    text_accent,
)

__all__ = [
    "rhythm_absolute_step",
    "rhythm_bar_index",
    "RhythmStageAnimState",
    "draw_rhythm_stage",
    "draw_rhythm_mini_strip",
    "RhythmStageWidget",
    "RhythmMiniStripWidget",
]

RUNNING_FALLBACK = "#3a944a"
UP_STRUM_FALLBACK = "#2ea868"
WARM_ACCENT_FALLBACK = "#ed5b00"

_UNSET = object()


def _safe_clamp(value: float, lo: float, hi: float) -> float:
    """Clamps ``value`` into ``[lo, hi]``, safely returning ``hi`` if ``hi <= lo``."""
    return hi if hi <= lo else max(lo, min(hi, value))


def _rel_luminance(c: tuple[float, float, float, float]) -> float:
    def lin(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2])


def _on_fill_color(bg) -> str:
    """Black or white, whichever yields higher WCAG contrast on ``bg``."""
    lum = _rel_luminance(rgba(bg))
    c_white = 1.05 / (lum + 0.05)
    c_black = (lum + 0.05) / 0.05
    return "#ffffff" if c_white >= c_black else "#000000"


def _surface_lowest(sc: dict, dark: bool):
    return (
        sc.get("surface_container_lowest")
        or sc.get("surface")
        or ("#13181a" if dark else "#fbfaf8")
    )


def _stroke_circle(cr: cairo.Context, cx: float, cy: float, r: float, color, width: float,
                   alpha: float | None = None) -> None:
    if r <= 0.0:
        return
    cr.new_sub_path()
    cr.arc(cx, cy, r, 0.0, math.tau)
    set_color(cr, color, alpha)
    cr.set_line_width(width)
    cr.stroke()


def _fill_circle(cr: cairo.Context, cx: float, cy: float, r: float, color,
                 alpha: float | None = None) -> None:
    if r <= 0.0:
        return
    cr.new_sub_path()
    cr.arc(cx, cy, r, 0.0, math.tau)
    set_color(cr, color, alpha)
    cr.fill()


def _diamond_path(cr: cairo.Context, cx: float, cy: float, r: float) -> None:
    cr.new_path()
    cr.move_to(cx, cy - r)
    cr.line_to(cx + r, cy)
    cr.line_to(cx, cy + r)
    cr.line_to(cx - r, cy)
    cr.close_path()


# ---------------------------------------------------------------------------
# Public index helpers
# ---------------------------------------------------------------------------

def rhythm_absolute_step(preset: RhythmPreset, tick: RhythmTickEvent) -> int:
    """Computes the 0-based absolute step index across multi-bar ``preset`` for ``tick``,
    normalizing both full-pattern ``step`` (``0..total_steps-1``) and per-bar ``step``
    (``0..steps_per_bar-1``) together with the unbounded 1-based ``bar`` counter.
    """
    per_bar = max(1, preset.steps_per_bar)
    bars = max(1, preset.bars)
    bar_idx = (tick.bar - 1) % bars
    step_in_bar = tick.step % per_bar
    max_idx = max(0, len(preset.steps) - 1)
    return max(0, min(max_idx, bar_idx * per_bar + step_in_bar))


def rhythm_bar_index(preset: RhythmPreset, tick: RhythmTickEvent) -> int:
    """Computes the 0-based bar index inside ``preset`` (``0..preset.bars-1``) for ``tick``."""
    bars = max(1, preset.bars)
    return (tick.bar - 1) % bars


# ---------------------------------------------------------------------------
# High-frequency mutable animation state
# ---------------------------------------------------------------------------

class RhythmStageAnimState:
    """Mutable high-frequency animation state painted directly by Cairo with zero
    widget allocations per frame."""

    __slots__ = (
        "bloom",
        "beat1_pulse",
        "strum_glow",
        "pendulum_pos",
        "active_stroke",
        "last_step",
        "last_bar",
        "last_beat",
    )

    def __init__(self) -> None:
        self.bloom: float = 0.0
        self.beat1_pulse: float = 0.0
        self.strum_glow: float = 0.0
        self.pendulum_pos: float = -0.35
        self.active_stroke: StrumStroke = StrumStroke.REST
        self.last_step: int = -1
        self.last_bar: int = -1
        self.last_beat: int = -1

    def reset(self) -> None:
        self.bloom = 0.0
        self.beat1_pulse = 0.0
        self.strum_glow = 0.0
        self.pendulum_pos = -0.35
        self.active_stroke = StrumStroke.REST
        self.last_step = -1
        self.last_bar = -1
        self.last_beat = -1


# ---------------------------------------------------------------------------
# Pure PyCairo painters
# ---------------------------------------------------------------------------

def _stroke_color_for(stroke: StrumStroke, sc: dict, running_col, warm_col):
    if stroke is StrumStroke.DOWN:
        return sc["primary"]
    if stroke is StrumStroke.UP:
        return running_col
    if stroke is StrumStroke.MUTE:
        return warm_col
    return sc["outline_variant"]


def _stroke_glyph(stroke: StrumStroke, *, strum_muted: bool = False, compact: bool = False) -> str:
    if stroke is StrumStroke.DOWN:
        return "↓ D"
    if stroke is StrumStroke.UP:
        return "↑ U"
    if stroke is StrumStroke.MUTE:
        return "✕ X"
    if not compact and strum_muted:
        return "×"
    return "—"


def _paint_sweep_arc(
    cr: cairo.Context,
    cx: float,
    cy: float,
    radius: float,
    start_angle: float,
    sweep_rad: float,
    stroke_width: float,
    color,
    max_alpha: float = 0.24,
    segments: int = 20,
) -> None:
    """Emulates Flutter's SweepGradient trailing arc cleanly in PyCairo."""
    if radius <= 1.0 or stroke_width <= 0.5 or segments <= 0:
        return
    r, g, b, _ = rgba(color)
    step = sweep_rad / segments
    overlap = 0.004
    cr.save()
    cr.set_line_width(stroke_width)
    cr.set_line_cap(cairo.LINE_CAP_BUTT)
    for i in range(segments):
        t = (i + 0.5) / segments
        a0 = start_angle + i * step
        a1 = start_angle + (i + 1) * step + (overlap if i < segments - 1 else 0.0)
        cr.set_source_rgba(r, g, b, max_alpha * t)
        cr.new_path()
        cr.arc(cx, cy, radius, a0, a1)
        cr.stroke()
    cr.restore()


def _paint_groove_wheel(
    cr: cairo.Context,
    rx: float,
    ry: float,
    rw: float,
    rh: float,
    *,
    anim: RhythmStageAnimState,
    preset: RhythmPreset,
    tick: RhythmTickEvent | None,
    playing: bool,
    mutes: Mapping[str, bool],
    sc: dict,
    dark: bool,
    running_col,
    warm_col,
    count_in_label: str,
    reduced_motion: bool,
) -> None:
    cx = rx + rw * 0.5
    cy = ry + rh * 0.5
    min_dim = min(rw, rh)
    if min_dim < 60.0:
        return

    outer_r = _safe_clamp(min_dim * 0.44, 28.0, 178.0)
    beat_ring_r = outer_r * 0.74
    inner_r = outer_r * 0.48

    steps_per_bar = max(1, preset.steps_per_bar)
    beats_per_bar = max(1, preset.beats_per_bar)
    subdivision = max(1, preset.subdivision)
    ts = TimeSignature(preset.beats_per_bar, preset.beat_unit)
    secondary_beat = ts.secondary_accent_beat

    is_playing = playing and tick is not None
    counting_in = is_playing and bool(tick.counting_in)
    current_bar_idx = rhythm_bar_index(preset, tick) if (is_playing and not counting_in) else 0
    bar_start_step = current_bar_idx * steps_per_bar
    active_step_in_bar = (tick.step % steps_per_bar) if (is_playing and not counting_in) else -1
    active_beat_1based = max(1, min(beats_per_bar, int(tick.beat))) if is_playing else -1

    # Continuous playhead fraction around the 0..1 circle.
    playhead_frac = 0.0
    if is_playing:
        prog = max(0.0, min(1.0, float(tick.step_progress)))
        if counting_in:
            beat_idx = max(0, min(beats_per_bar - 1, int(tick.beat) - 1))
            playhead_frac = ((beat_idx + prog) / beats_per_bar) % 1.0
        else:
            playhead_frac = ((active_step_in_bar + prog) / steps_per_bar) % 1.0

    # Subtle concentric radar tracks.
    _stroke_circle(cr, cx, cy, outer_r, sc["outline_variant"], 1.1, alpha=0.35 if dark else 0.45)
    _stroke_circle(cr, cx, cy, beat_ring_r, sc["outline_variant"], 1.1, alpha=0.28)
    inner_fill = sc["surface_container"] if dark else _surface_lowest(sc, dark)
    _fill_circle(cr, cx, cy, inner_r, inner_fill, alpha=0.90 if dark else 0.94)
    _stroke_circle(
        cr,
        cx,
        cy,
        inner_r,
        sc["primary"] if is_playing else sc["outline_variant"],
        1.4,
        alpha=0.55 if is_playing else 0.45,
    )

    # Expanding bloom ring on every active hit.
    if is_playing and anim.bloom > 0.02:
        bloom_t = 1.0 - anim.bloom
        bloom_r = (outer_r + 4.0) if reduced_motion else (inner_r + (outer_r + 12.0 - inner_r) * bloom_t)
        bloom_col = warm_col if (active_beat_1based == 1 or counting_in) else running_col
        _stroke_circle(
            cr,
            cx,
            cy,
            bloom_r,
            bloom_col,
            2.0 + anim.bloom * 3.0,
            alpha=max(0.0, min(0.6, anim.bloom * 0.52)),
        )

    # Trailing sweep arc behind the playhead when playing.
    if is_playing and not reduced_motion:
        head_angle = -math.pi * 0.5 + playhead_frac * math.tau
        sweep_rad = math.pi * 0.28
        sweep_col = warm_col if counting_in else running_col
        _paint_sweep_arc(
            cr,
            cx,
            cy,
            (outer_r + beat_ring_r) * 0.5,
            head_angle - sweep_rad,
            sweep_rad,
            (outer_r - beat_ring_r) * 0.85,
            sweep_col,
            max_alpha=0.24,
        )

    # Outer step ring nodes (every step in the active bar).
    strum_muted = bool(mutes.get("strum", False))
    kick_muted = bool(mutes.get("kick", False))
    snare_muted = bool(mutes.get("snare", False))
    hat_muted = bool(mutes.get("hat", False))

    for s in range(steps_per_bar):
        step_index = bar_start_step + s
        step = preset.steps[step_index] if step_index < len(preset.steps) else RhythmStep.EMPTY
        angle = -math.pi * 0.5 + (s / steps_per_bar) * math.tau
        cos_a = math.cos(angle)
        sin_a = math.sin(angle)
        px = cx + cos_a * outer_r
        py = cy + sin_a * outer_r
        is_beat_step = (s % subdivision) == 0
        is_current = is_playing and not counting_in and s == active_step_in_bar

        has_strum = not strum_muted and step.strum.is_audible
        has_kick = not kick_muted and step.kick > 0.05
        has_snare = not snare_muted and step.snare > 0.05
        has_hat = not hat_muted and step.hat > 0.05
        has_any = has_strum or has_kick or has_snare or has_hat or step.click > 0.05

        # Subtle radial spoke on beats.
        if is_beat_step:
            r0 = beat_ring_r + 8.0
            r1 = outer_r - 6.0
            if r1 > r0:
                set_color(cr, sc["outline_variant"], 0.35)
                cr.set_line_width(1.0)
                cr.move_to(cx + cos_a * r0, cy + sin_a * r0)
                cr.line_to(cx + cos_a * r1, cy + sin_a * r1)
                cr.stroke()

        # Color by dominant active voice on this step.
        if is_current:
            dot_col = rgba(warm_col if s == 0 else running_col)
        elif has_strum:
            dot_col = rgba(_stroke_color_for(step.strum, sc, running_col, warm_col))
        elif has_snare:
            dot_col = rgba(warm_col, 0.85)
        elif has_kick:
            dot_col = rgba(sc["primary"], 0.75)
        elif has_hat:
            dot_col = rgba(sc["on_surface_variant"], 0.65)
        else:
            dot_col = rgba(sc["outline_variant"], 0.45)

        base_r = 5.2 if is_beat_step else 3.6
        dot_r = (base_r + 2.4) if is_current else (base_r if has_any else base_r * 0.72)

        if is_current:
            _fill_circle(cr, px, py, dot_r + 5.5, dot_col, alpha=0.30)
        _fill_circle(cr, px, py, dot_r, dot_col)

        # Tiny outer pip if kick or snare hits here, giving rhythmic density at a glance.
        if has_kick or has_snare:
            pip_r = outer_r + 8.5
            pip_x = cx + cos_a * pip_r
            pip_y = cy + sin_a * pip_r
            pip_col = sc["primary"] if has_kick else warm_col
            _fill_circle(cr, pip_x, pip_y, 2.4 if has_kick else 2.0, pip_col, alpha=1.0 if is_current else 0.65)

    # Inner Beat Nodes (1..beats_per_bar): Beat 1 diamond at 12 o'clock, Beats 2..N circles.
    node_radius = _safe_clamp(min_dim * 0.052, 8.5, 14.5)
    primary_txt = text_accent(sc)
    for b in range(1, beats_per_bar + 1):
        angle = -math.pi * 0.5 + ((b - 1) / beats_per_bar) * math.tau
        bx = cx + math.cos(angle) * beat_ring_r
        by = cy + math.sin(angle) * beat_ring_r
        is_beat1 = b == 1
        is_secondary = secondary_beat == b
        is_active_beat = is_playing and active_beat_1based == b

        if is_beat1:
            pulse = (1.0 + 0.18 * (0.5 if reduced_motion else anim.beat1_pulse)) if is_active_beat else 1.0
            d_r = node_radius * 1.18 * pulse

            if is_active_beat:
                _diamond_path(cr, bx, by, d_r + 6.0)
                set_color(cr, warm_col, 0.30)
                cr.fill()

            fill_col = rgba(warm_col) if is_active_beat else lerp_color(sc["surface_container_highest"], warm_col, 0.32)
            _diamond_path(cr, bx, by, d_r)
            set_color(cr, fill_col)
            cr.fill_preserve()
            set_color(cr, warm_col)
            cr.set_line_width(2.0 if is_active_beat else 1.4)
            cr.stroke()

            draw_text(
                cr,
                "1",
                bx,
                by,
                _safe_clamp(node_radius * 0.95, 9.0, 13.0),
                _on_fill_color(fill_col) if is_active_beat else sc["on_surface"],
                center=True,
                weight=800,
            )
        else:
            r = node_radius * 1.04 if is_secondary else node_radius * 0.92
            if is_active_beat:
                fill_col = rgba(warm_col if counting_in else running_col)
                stroke_col = fill_col
            elif is_secondary:
                fill_col = lerp_color(sc["surface_container_highest"], sc["primary"], 0.25)
                stroke_col = rgba(sc["primary"])
            else:
                fill_col = rgba(sc["surface_container_high"])
                stroke_col = rgba(sc["outline_variant"])

            if is_active_beat:
                _fill_circle(cr, bx, by, r + 5.0, fill_col, alpha=0.28)
            _fill_circle(cr, bx, by, r, fill_col)
            _stroke_circle(cr, bx, by, r, stroke_col, 1.8 if (is_secondary or is_active_beat) else 1.1)

            txt_col = (
                _on_fill_color(fill_col)
                if is_active_beat
                else (primary_txt if is_secondary else sc["on_surface_variant"])
            )
            draw_text(
                cr,
                str(b),
                bx,
                by,
                _safe_clamp(node_radius * 0.88, 8.5, 12.0),
                txt_col,
                center=True,
                weight=800 if (is_secondary or is_active_beat) else 600,
            )

    # Glowing rotating playhead needle.
    if is_playing:
        needle_angle = -math.pi * 0.5 + playhead_frac * math.tau
        needle_col = warm_col if counting_in else running_col
        cos_n = math.cos(needle_angle)
        sin_n = math.sin(needle_angle)
        sx = cx + cos_n * (inner_r + 2.0)
        sy = cy + sin_n * (inner_r + 2.0)
        ex = cx + cos_n * (outer_r + 4.0)
        ey = cy + sin_n * (outer_r + 4.0)

        cr.save()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        # Soft outer glow stroke.
        set_color(cr, needle_col, 0.32)
        cr.set_line_width(7.0)
        cr.move_to(sx, sy)
        cr.line_to(ex, ey)
        cr.stroke()
        # Crisp needle core.
        set_color(cr, needle_col)
        cr.set_line_width(2.6)
        cr.move_to(sx, sy)
        cr.line_to(ex, ey)
        cr.stroke()
        cr.restore()

        _fill_circle(cr, ex, ey, 4.0, "#ffffff")
        _stroke_circle(cr, ex, ey, 4.0, needle_col, 1.6)

    # Center readout: Count-in 1..N OR Time Signature + BPM (+ bar counter).
    live_bpm = round(tick.bpm if tick is not None else preset.bpm)
    if counting_in:
        draw_text(
            cr,
            count_in_label.upper(),
            cx,
            cy - inner_r * 0.34,
            _safe_clamp(inner_r * 0.21, 8.5, 11.5),
            warm_col,
            center=True,
            weight=700,
            max_width=inner_r * 1.8,
        )
        draw_text(
            cr,
            str(tick.beat),
            cx,
            cy + inner_r * 0.10,
            _safe_clamp(inner_r * 0.72, 20.0, 44.0),
            warm_col,
            center=True,
            weight=900,
        )
    else:
        draw_text(
            cr,
            preset.time_signature_label,
            cx,
            cy - inner_r * 0.16,
            _safe_clamp(inner_r * 0.56, 16.0, 34.0),
            sc["on_surface"],
            center=True,
            weight=900,
        )
        draw_text(
            cr,
            f"{live_bpm} BPM",
            cx,
            cy + inner_r * 0.34,
            _safe_clamp(inner_r * 0.24, 10.0, 14.5),
            running_col if is_playing else sc["on_surface_variant"],
            center=True,
            weight=700,
            max_width=inner_r * 1.8,
        )
        if preset.bars > 1 and is_playing:
            draw_text(
                cr,
                f"{current_bar_idx + 1}/{preset.bars}",
                cx,
                cy + inner_r * 0.64,
                _safe_clamp(inner_r * 0.18, 8.5, 11.0),
                sc["on_surface_variant"],
                center=True,
                weight=600,
            )


def _shown_strum_stroke(
    anim: RhythmStageAnimState,
    preset: RhythmPreset,
    tick: RhythmTickEvent | None,
    playing: bool,
    strum_muted: bool,
) -> StrumStroke:
    if strum_muted:
        return StrumStroke.REST
    is_playing = playing and tick is not None and not tick.counting_in
    if not is_playing:
        return StrumStroke.REST
    active_idx = rhythm_absolute_step(preset, tick)
    current_step = preset.steps[active_idx] if 0 <= active_idx < len(preset.steps) else None
    if current_step is not None and current_step.strum.is_audible:
        return current_step.strum
    return anim.active_stroke


def _paint_strum_pendulum_zone(
    cr: cairo.Context,
    rx: float,
    ry: float,
    rw: float,
    rh: float,
    *,
    anim: RhythmStageAnimState,
    preset: RhythmPreset,
    tick: RhythmTickEvent | None,
    playing: bool,
    chord_name: str,
    mutes: Mapping[str, bool],
    sc: dict,
    dark: bool,
    running_col,
    warm_col,
    reduced_motion: bool,
) -> None:
    if rw < 30.0 or rh < 60.0:
        return

    cx = rx + rw * 0.5
    top = ry + 6.0
    bot = ry + rh - 6.0
    avail_h = max(80.0, bot - top)

    strum_muted = bool(mutes.get("strum", False))
    is_playing = playing and tick is not None and not tick.counting_in
    shown_stroke = _shown_strum_stroke(anim, preset, tick, playing, strum_muted)

    # 1. Active Chord Pill at the top.
    pill_h = _safe_clamp(avail_h * 0.14, 22.0, 30.0)
    pill_w = _safe_clamp(rw * 0.56, 54.0, 112.0)
    pill_x = cx - pill_w * 0.5
    pill_y = top
    pill_r = pill_h * 0.5

    pill_fill = (
        rgba(sc["surface_container_high"])
        if strum_muted
        else rgba(sc["primary"], 0.22 if dark else 0.14)
    )
    pill_border = (
        rgba(sc["outline_variant"])
        if strum_muted
        else rgba(sc["primary"], 0.72)
    )
    fill_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_r, pill_fill)
    stroke_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_r, pill_border, width=1.3)
    draw_text(
        cr,
        chord_name or "—",
        cx,
        pill_y + pill_h * 0.5,
        _safe_clamp(pill_h * 0.54, 11.0, 15.0),
        sc["on_surface_variant"] if strum_muted else text_accent(sc),
        center=True,
        weight=800,
        max_width=pill_w - 10.0,
    )

    # 2. Strumming Hand Pendulum Track + Stylized Guitar Strings.
    track_top = top + pill_h + 16.0
    ribbon_h = 22.0
    track_bot = max(track_top + 44.0, bot - ribbon_h - 12.0)
    track_mid_y = (track_top + track_bot) * 0.5
    half_span = max(18.0, (track_bot - track_top) * 0.42)

    # Subtle 6 horizontal guitar string lines across the pendulum middle.
    str_w = _safe_clamp(rw * 0.62, 48.0, 124.0)
    for s in range(6):
        sy = track_mid_y - half_span * 0.48 + (half_span * 0.96) * (s / 5.0)
        set_color(cr, sc["outline_variant"], 0.18 if strum_muted else (0.34 + s * 0.04))
        cr.set_line_width(1.6 - s * 0.14)
        cr.move_to(cx - str_w * 0.5, sy)
        cr.line_to(cx + str_w * 0.5, sy)
        cr.stroke()

    # Vertical pendulum rail.
    cr.save()
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    set_color(cr, sc["outline_variant"], 0.35)
    cr.set_line_width(2.0)
    cr.move_to(cx, track_top)
    cr.line_to(cx, track_bot)
    cr.stroke()
    cr.restore()

    # Pick / emblem position along the pendulum (-1 top .. +1 bottom).
    pos_norm = max(-1.0, min(1.0, anim.pendulum_pos)) if is_playing else 0.0
    pick_y = track_mid_y + pos_norm * half_span
    emblem_r = _safe_clamp(min(rw * 0.21, half_span * 0.65), 18.0, 32.0)

    stroke_col = (
        sc["on_surface_variant"]
        if shown_stroke is StrumStroke.REST
        else _stroke_color_for(shown_stroke, sc, running_col, warm_col)
    )

    # Ripple glow behind the emblem on every strum hit.
    if is_playing and not strum_muted and anim.strum_glow > 0.02 and shown_stroke.is_audible:
        g = anim.strum_glow
        ripple_r = (emblem_r + 6.0) if reduced_motion else (emblem_r + 4.0 + (1.0 - g) * 18.0)
        _stroke_circle(cr, cx, pick_y, ripple_r, stroke_col, 2.5, alpha=max(0.0, min(0.65, g * 0.58)))
        _fill_circle(cr, cx, pick_y, emblem_r + 5.0, stroke_col, alpha=max(0.0, min(0.30, g * 0.24)))

    # Stylized guitar pick / directional emblem circle.
    filled_active = shown_stroke.is_audible and is_playing and not strum_muted
    active_fill = stroke_col if filled_active else sc["surface_container_high"]
    _fill_circle(cr, cx, pick_y, emblem_r, active_fill)
    _stroke_circle(
        cr,
        cx,
        pick_y,
        emblem_r,
        stroke_col if (shown_stroke.is_audible and not strum_muted) else sc["outline_variant"],
        1.8,
    )

    glyph = _stroke_glyph(shown_stroke, strum_muted=strum_muted)
    glyph_color = (
        _on_fill_color(active_fill)
        if filled_active
        else (
            (text_accent(sc) if shown_stroke is StrumStroke.DOWN else stroke_col)
            if (shown_stroke.is_audible and not strum_muted)
            else sc["on_surface_variant"]
        )
    )
    draw_text(
        cr,
        glyph,
        cx,
        pick_y,
        _safe_clamp(emblem_r * 0.62, 11.0, 18.0),
        glyph_color,
        center=True,
        weight=900,
    )

    # 3. Compact strum sequence ribbon along the bottom of the strum zone.
    per_bar = max(1, preset.steps_per_bar)
    bar_idx = rhythm_bar_index(preset, tick) if is_playing else 0
    bar_start = bar_idx * per_bar
    active_in_bar = (tick.step % per_bar) if is_playing else -1
    ribbon_w = max(40.0, rw - 12.0)
    cell_w = ribbon_w / per_bar
    ribbon_y = bot - ribbon_h * 0.5
    start_x = rx + 6.0
    primary_txt = text_accent(sc)

    for i in range(per_bar):
        idx = bar_start + i
        st = preset.steps[idx].strum if idx < len(preset.steps) else StrumStroke.REST
        x = start_x + (i + 0.5) * cell_w
        is_cur = i == active_in_bar
        text = "·" if st is StrumStroke.REST else st.wire
        if is_cur:
            hw = max(12.0, cell_w - 2.0)
            fill_rrect(cr, x - hw * 0.5, ribbon_y - 9.0, hw, 18.0, 4.0, rgba(running_col, 0.22))

        if strum_muted:
            txt_col = rgba(sc["on_surface_variant"], 0.40)
        elif is_cur:
            txt_col = rgba(running_col)
        elif st is StrumStroke.DOWN:
            txt_col = rgba(primary_txt)
        elif st is StrumStroke.UP:
            txt_col = rgba(running_col)
        elif st is StrumStroke.MUTE:
            txt_col = rgba(warm_col)
        else:
            txt_col = rgba(sc["on_surface_variant"], 0.55)

        draw_text(
            cr,
            text,
            x,
            ribbon_y,
            8.5 if cell_w < 14.0 else 10.5,
            txt_col,
            center=True,
            weight=800 if (is_cur or st.is_audible) else 500,
        )


def _paint_compact_strum_badge(
    cr: cairo.Context,
    width: float,
    *,
    anim: RhythmStageAnimState,
    preset: RhythmPreset,
    tick: RhythmTickEvent | None,
    playing: bool,
    chord_name: str,
    mutes: Mapping[str, bool],
    sc: dict,
    dark: bool,
    running_col,
    warm_col,
) -> None:
    strum_muted = bool(mutes.get("strum", False))
    is_playing = playing and tick is not None and not tick.counting_in
    shown_stroke = _shown_strum_stroke(anim, preset, tick, playing, strum_muted)

    bx = max(4.0, width - 78.0)
    by = 8.0
    bw = 70.0
    bh = 44.0
    stroke_col = _stroke_color_for(shown_stroke, sc, running_col, warm_col)

    fill_rrect(cr, bx, by, bw, bh, 10.0, rgba(sc["surface_container_high"], 0.90 if dark else 0.95))
    stroke_rrect(
        cr,
        bx,
        by,
        bw,
        bh,
        10.0,
        stroke_col if (shown_stroke.is_audible and is_playing) else sc["outline_variant"],
        width=1.4,
    )
    draw_text(
        cr,
        chord_name or "—",
        bx + bw * 0.5,
        by + 13.0,
        10.5,
        text_accent(sc),
        center=True,
        weight=800,
        max_width=bw - 8.0,
    )
    glyph = _stroke_glyph(shown_stroke, strum_muted=strum_muted, compact=True)
    glyph_col = (
        (text_accent(sc) if shown_stroke is StrumStroke.DOWN else stroke_col)
        if (shown_stroke.is_audible and not strum_muted)
        else sc["on_surface_variant"]
    )
    draw_text(
        cr,
        glyph,
        bx + bw * 0.5,
        by + 31.0,
        12.0,
        glyph_col,
        center=True,
        weight=900,
    )


def draw_rhythm_stage(
    cr: cairo.Context,
    width: float,
    height: float,
    *,
    anim: RhythmStageAnimState,
    preset: RhythmPreset | None,
    tick: RhythmTickEvent | None = None,
    playing: bool = False,
    chord_name: str = "C",
    mutes: Mapping[str, bool] | None = None,
    count_in_label: str = "Count-in",
    reduced_motion: bool = False,
    scheme: dict | None = None,
    running_color: str | None = None,
    warm_accent: str | None = None,
) -> None:
    """Paint the studio-lit 2-zone Rhythm Practice stage onto ``cr``."""
    if width <= 4.0 or height <= 4.0:
        return

    sc = color_scheme(scheme)
    dark = is_dark(sc)
    run_col = running_color or sc.get("running") or RUNNING_FALLBACK
    warm_col = warm_accent or sc.get("update") or WARM_ACCENT_FALLBACK
    wide_stage = width >= 360.0

    cr.save()
    cr.rectangle(0.0, 0.0, width, height)
    cr.clip()

    # 1. Studio-lit subtle radial backdrop.
    stage_cx = width * (0.34 if wide_stage else 0.50)
    stage_cy = height * (0.50 if wide_stage else 0.52)
    spot_r = max(width, height) * 0.78
    lowest = _surface_lowest(sc, dark)
    bg_inner = (
        lerp_color(sc["surface_container_high"], sc["primary"], 0.08)
        if dark
        else lerp_color(lowest, sc["primary"], 0.05)
    )
    bg_outer = rgba(lowest) if dark else rgba(sc["surface_container"])
    pat = cairo.RadialGradient(stage_cx, stage_cy, 0.0, stage_cx, stage_cy, max(1.0, spot_r * 1.05))
    pat.add_color_stop_rgba(0.0, *bg_inner)
    pat.add_color_stop_rgba(1.0, *bg_outer)
    cr.set_source(pat)
    cr.rectangle(0.0, 0.0, width, height)
    cr.fill()

    if preset is None:
        cr.restore()
        return

    mutes_map = mutes or {}
    if wide_stage:
        split_x = width * 0.62
        # Subtle vertical separator between the two zones.
        set_color(cr, sc["outline_variant"], 0.45)
        cr.set_line_width(1.0)
        cr.move_to(split_x, 18.0)
        cr.line_to(split_x, max(18.0, height - 18.0))
        cr.stroke()

        _paint_groove_wheel(
            cr,
            8.0,
            8.0,
            split_x - 14.0,
            height - 16.0,
            anim=anim,
            preset=preset,
            tick=tick,
            playing=playing,
            mutes=mutes_map,
            sc=sc,
            dark=dark,
            running_col=run_col,
            warm_col=warm_col,
            count_in_label=count_in_label,
            reduced_motion=reduced_motion,
        )
        _paint_strum_pendulum_zone(
            cr,
            split_x + 6.0,
            8.0,
            width - split_x - 14.0,
            height - 16.0,
            anim=anim,
            preset=preset,
            tick=tick,
            playing=playing,
            chord_name=chord_name,
            mutes=mutes_map,
            sc=sc,
            dark=dark,
            running_col=run_col,
            warm_col=warm_col,
            reduced_motion=reduced_motion,
        )
    else:
        _paint_groove_wheel(
            cr,
            6.0,
            6.0,
            width - 12.0,
            height - 12.0,
            anim=anim,
            preset=preset,
            tick=tick,
            playing=playing,
            mutes=mutes_map,
            sc=sc,
            dark=dark,
            running_col=run_col,
            warm_col=warm_col,
            count_in_label=count_in_label,
            reduced_motion=reduced_motion,
        )
        _paint_compact_strum_badge(
            cr,
            width,
            anim=anim,
            preset=preset,
            tick=tick,
            playing=playing,
            chord_name=chord_name,
            mutes=mutes_map,
            sc=sc,
            dark=dark,
            running_col=run_col,
            warm_col=warm_col,
        )

    cr.restore()


def draw_rhythm_mini_strip(
    cr: cairo.Context,
    width: float,
    height: float,
    *,
    preset: RhythmPreset | None,
    scheme: dict | None = None,
    accent_color: str | None = None,
    warm_color: str | None = None,
) -> None:
    """Paint the compact 1-bar visual groove fingerprint for Library rows and Ask AI cards."""
    if width <= 4.0 or height <= 4.0 or preset is None:
        return
    per_bar = max(1, preset.steps_per_bar)
    steps = preset.steps[:per_bar]
    if not steps:
        return

    sc = color_scheme(scheme)
    primary = accent_color or sc["primary"]
    warm = warm_color or sc.get("update") or WARM_ACCENT_FALLBACK
    up_col = sc.get("running") or UP_STRUM_FALLBACK
    hat_base = sc["on_surface_variant"]

    cr.save()
    fill_rrect(cr, 0.0, 0.0, width, height, 5.0, rgba(sc["surface_container_highest"], 0.55))

    pad_x = 4.0
    pad_y = 3.0
    inner_w = max(4.0, width - pad_x * 2.0)
    inner_h = max(4.0, height - pad_y * 2.0)
    col_w = inner_w / per_bar
    bar_w = _safe_clamp(col_w * 0.56, 2.0, 9.0)
    subdivision = max(1, preset.subdivision)

    # 4 vertical bands: Hi-hat (top), Strum (upper-mid), Snare (lower-mid), Kick (bottom).
    hat_y = pad_y
    hat_h = inner_h * 0.18
    strum_y = pad_y + inner_h * 0.22
    strum_h = inner_h * 0.30
    snare_y = pad_y + inner_h * 0.56
    snare_h = inner_h * 0.20
    kick_y = pad_y + inner_h * 0.78
    kick_h = inner_h * 0.22

    # Beat 1 accent pip/diamond crowning step 0.
    b1_r = _safe_clamp(min(col_w * 0.22, inner_h * 0.11), 1.4, 2.4)
    _diamond_path(cr, pad_x + 0.5 * col_w, pad_y + b1_r * 0.5, b1_r)
    set_color(cr, warm, 0.90)
    cr.fill()

    for i, step in enumerate(steps):
        cx = pad_x + (i + 0.5) * col_w
        is_beat = (i % subdivision) == 0

        # Subtle beat grid hairline.
        if is_beat and i > 0:
            gx = pad_x + i * col_w
            set_color(cr, sc["outline_variant"], 0.35)
            cr.set_line_width(0.8)
            cr.move_to(gx, pad_y)
            cr.line_to(gx, height - pad_y)
            cr.stroke()

        # Hi-hat micro-dot / pip.
        if step.hat > 0.05:
            h = max(2.0, hat_h * step.hat)
            alpha = max(0.3, min(1.0, 0.4 + step.hat * 0.6)) * 0.65
            fill_rrect(
                cr,
                cx - bar_w * 0.35,
                hat_y + (hat_h - h),
                bar_w * 0.7,
                h,
                1.5,
                rgba(hat_base, alpha),
            )

        # Strum bar (D / U / X).
        if step.strum.is_audible:
            if step.strum is StrumStroke.DOWN:
                strum_col = primary
            elif step.strum is StrumStroke.UP:
                strum_col = up_col
            else:
                strum_col = warm
            frac = 0.55 if step.strum is StrumStroke.MUTE else 0.95
            h = max(2.5, strum_h * frac)
            y = strum_y if step.strum is StrumStroke.UP else (strum_y + strum_h - h)
            fill_rrect(cr, cx - bar_w * 0.5, y, bar_w, h, 2.0, strum_col)

        # Snare bar / micro-dot.
        if step.snare > 0.05:
            h = max(2.0, snare_h * step.snare)
            alpha = max(0.35, min(1.0, 0.45 + step.snare * 0.55))
            fill_rrect(
                cr,
                cx - bar_w * 0.45,
                snare_y + (snare_h - h) * 0.5,
                bar_w * 0.9,
                h,
                1.5,
                rgba(warm, alpha),
            )

        # Kick bar / micro-dot.
        if step.kick > 0.05:
            h = max(2.2, kick_h * step.kick)
            alpha = max(0.35, min(1.0, 0.45 + step.kick * 0.55))
            fill_rrect(
                cr,
                cx - bar_w * 0.5,
                kick_y + (kick_h - h),
                bar_w,
                h,
                1.5,
                rgba(primary, alpha),
            )

    cr.restore()


# ---------------------------------------------------------------------------
# Theme listener mixin helper
# ---------------------------------------------------------------------------

def _subscribe_theme(fn) -> bool:
    try:
        from ui import theme
        theme.on_change(fn)
        return True
    except Exception:  # noqa: BLE001
        return False


def _unsubscribe_theme(fn) -> None:
    try:
        from ui import theme
        theme.off_change(fn)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# GTK4 DrawingArea widgets
# ---------------------------------------------------------------------------

class RhythmStageWidget(Gtk.DrawingArea):
    """Studio-lit 2-zone responsive Rhythm Practice stage widget.

    - Wide (``width >= 360``): left 62% Circular Groove Wheel / Beat Radar + right 38%
      Animated Strumming Hand Pendulum with chord pill and bar strum strip.
    - Narrow (``width < 360``): Groove Wheel centered + compact strum & chord badge at top-right.
    """

    def __init__(
        self,
        *,
        preset: RhythmPreset | None = None,
        anim: RhythmStageAnimState | None = None,
        min_height: int = 220,
    ) -> None:
        super().__init__(hexpand=True, vexpand=True)
        self.anim: RhythmStageAnimState = anim if anim is not None else RhythmStageAnimState()
        self._preset: RhythmPreset | None = preset
        self._tick: RhythmTickEvent | None = None
        self._playing: bool = False
        self._chord_name: str = "C"
        self._mutes: dict[str, bool] = {}
        self._count_in_label: str = "Count-in"
        self._reduced_motion: bool = False
        self._theme_listening: bool = False

        if min_height > 0:
            self.set_content_height(min_height)
        self.set_draw_func(self._on_draw)
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def _on_map(self, _widget) -> None:
        if not self._theme_listening:
            self._theme_listening = _subscribe_theme(self._on_theme_changed)

    def _on_unmap(self, _widget) -> None:
        if self._theme_listening:
            _unsubscribe_theme(self._on_theme_changed)
            self._theme_listening = False

    def _on_theme_changed(self) -> None:
        self.queue_draw()

    def _effective_reduced_motion(self) -> bool:
        return bool(self._reduced_motion or desktop_reduced_motion())

    def set_state(
        self,
        *,
        preset: RhythmPreset | None = _UNSET,  # type: ignore[assignment]
        tick: RhythmTickEvent | None = None,
        playing: bool = False,
        chord_name: str = _UNSET,  # type: ignore[assignment]
        mutes: Mapping[str, bool] | None = None,
        count_in_label: str = _UNSET,  # type: ignore[assignment]
        reduced_motion: bool = False,
    ) -> None:
        """Update stage playback/preset state and trigger hit blooms without allocating widgets."""
        if preset is not _UNSET:
            self._preset = preset
        if chord_name is not _UNSET:
            self._chord_name = chord_name or ""
        if count_in_label is not _UNSET:
            self._count_in_label = count_in_label or "Count-in"
        self._tick = tick
        self._playing = bool(playing)
        self._mutes = dict(mutes) if mutes is not None else {}
        self._reduced_motion = bool(reduced_motion)

        p = self._preset
        ev = self._tick
        if not self._playing or ev is None or p is None:
            self.anim.reset()
            self.queue_draw()
            return

        per_bar = max(1, p.steps_per_bar)
        sub = max(1, p.subdivision)
        reduced = self._effective_reduced_motion()

        transitioned = (
            ev.step != self.anim.last_step
            or ev.bar != self.anim.last_bar
            or ev.beat != self.anim.last_beat
        )
        if transitioned:
            self.anim.last_step = ev.step
            self.anim.last_bar = ev.bar
            self.anim.last_beat = ev.beat

            if ev.counting_in:
                self.anim.bloom = 0.85
                if ev.beat == 1:
                    self.anim.beat1_pulse = 1.0
            else:
                abs_idx = rhythm_absolute_step(p, ev)
                step = p.steps[abs_idx] if 0 <= abs_idx < len(p.steps) else RhythmStep.EMPTY
                strum_muted = bool(self._mutes.get("strum", False))
                kick_muted = bool(self._mutes.get("kick", False))
                snare_muted = bool(self._mutes.get("snare", False))
                hat_muted = bool(self._mutes.get("hat", False))
                click_muted = bool(self._mutes.get("click", False))

                hit = (
                    (not strum_muted and step.strum.is_audible)
                    or (not kick_muted and step.kick > 0.05)
                    or (not snare_muted and step.snare > 0.05)
                    or (not hat_muted and step.hat > 0.05)
                    or (not click_muted and step.click > 0.05)
                )
                if hit:
                    self.anim.bloom = 1.0
                if (ev.step % per_bar) == 0:
                    self.anim.beat1_pulse = 1.0
                if not strum_muted and step.strum.is_audible:
                    self.anim.active_stroke = step.strum
                    self.anim.strum_glow = 1.0

        # Smooth oscillating pendulum swinging down on beats and up on `&` off-beats.
        if ev.counting_in:
            self.anim.pendulum_pos = 0.0
        elif reduced:
            abs_idx = rhythm_absolute_step(p, ev)
            step = p.steps[abs_idx] if 0 <= abs_idx < len(p.steps) else RhythmStep.EMPTY
            if step.strum is StrumStroke.DOWN:
                self.anim.pendulum_pos = 0.65
            elif step.strum is StrumStroke.UP:
                self.anim.pendulum_pos = -0.65
            elif step.strum is StrumStroke.MUTE:
                self.anim.pendulum_pos = 0.15
            else:
                self.anim.pendulum_pos = 0.0
        else:
            prog = max(0.0, min(1.0, float(ev.step_progress)))
            beat_phase = max(0.0, min(1.0, ((ev.step % sub) + prog) / sub))
            self.anim.pendulum_pos = -math.cos(beat_phase * math.tau)

        self.queue_draw()

    def advance_frame(self, dt: float) -> bool:
        """Advance smooth hit-bloom, Beat-1 pulse, and strum-glow decay by ``dt`` seconds.

        Returns ``True`` while animations are still decaying so a frame ticker knows whether
        to stay active.
        """
        step_dt = max(0.001, min(0.05, float(dt))) if dt > 0.0 else 0.016
        a = self.anim
        changed = False

        if a.bloom > 0.0:
            a.bloom *= math.exp(-step_dt * 5.2)
            if a.bloom < 0.01:
                a.bloom = 0.0
            changed = True

        if a.beat1_pulse > 0.0:
            a.beat1_pulse *= math.exp(-step_dt * 4.2)
            if a.beat1_pulse < 0.01:
                a.beat1_pulse = 0.0
            changed = True

        if a.strum_glow > 0.0:
            a.strum_glow *= math.exp(-step_dt * 4.8)
            if a.strum_glow < 0.01:
                a.strum_glow = 0.0
            changed = True

        if changed:
            self.queue_draw()

        return a.bloom > 0.02 or a.beat1_pulse > 0.02 or a.strum_glow > 0.02

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        draw_rhythm_stage(
            cr,
            float(width),
            float(height),
            anim=self.anim,
            preset=self._preset,
            tick=self._tick,
            playing=self._playing,
            chord_name=self._chord_name,
            mutes=self._mutes,
            count_in_label=self._count_in_label,
            reduced_motion=self._effective_reduced_motion(),
        )


class RhythmMiniStripWidget(Gtk.DrawingArea):
    """Compact 1-bar visual groove fingerprint widget for Library rhythm rows and
    Ask AI rhythm preset cards."""

    def __init__(
        self,
        preset: RhythmPreset | None = None,
        *,
        width: int = 112,
        height: int = 28,
        accent_color: str | None = None,
        warm_color: str | None = None,
    ) -> None:
        super().__init__()
        self._preset: RhythmPreset | None = preset
        self._accent_color: str | None = accent_color
        self._warm_color: str | None = warm_color
        self._theme_listening: bool = False

        if width > 0:
            self.set_content_width(width)
        if height > 0:
            self.set_content_height(height)
        self.set_draw_func(self._on_draw)
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def _on_map(self, _widget) -> None:
        if not self._theme_listening:
            self._theme_listening = _subscribe_theme(self._on_theme_changed)

    def _on_unmap(self, _widget) -> None:
        if self._theme_listening:
            _unsubscribe_theme(self._on_theme_changed)
            self._theme_listening = False

    def _on_theme_changed(self) -> None:
        self.queue_draw()

    def set_preset(self, preset: RhythmPreset | None) -> None:
        """Replace the displayed ``RhythmPreset`` and schedule a redraw."""
        if preset != self._preset:
            self._preset = preset
            self.queue_draw()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        draw_rhythm_mini_strip(
            cr,
            float(width),
            float(height),
            preset=self._preset,
            accent_color=self._accent_color,
            warm_color=self._warm_color,
        )
