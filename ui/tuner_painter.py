"""Studio-rendered PyCairo animated instrument stages and cents arc gauge for Chords' Tuner page
(1:1 port of maprisma-chords/flutter_app/lib/tuner_painter.dart).

- InstrumentStageGeometry: shared geometry + hit-testing for Guitar (3+3), Violin (carved scroll +
  ebony pegbox + bow shimmer), and Bass (4-in-line / 4+1 cloverleaf keys + coiled heavy strings).
- TunerAnimState: continuous physics state driven by GTK's frame tick callback.
- draw_instrument_stage: studio spotlight, concentric acoustic rings, 3D-shaded headstock & neck,
  standing-wave vibrating strings, animated tuning pegs with directional Tighten/Loosen arcs, and
  luminous emerald harmonic lock-in orbs.
- draw_tuner_gauge: smooth spring-damped semicircular cents meter (-50¢ .. 0¢ .. +50¢).
"""
from __future__ import annotations

import math

import cairo

from chords.theory import NoteNaming
from chords.tuner import IN_TUNE_TOLERANCE_CENTS, TunerDirection, TunerInstrument, TuningPreset
from ui import theme
from ui.chord_diagram import (
    color_scheme,
    draw_text,
    fill_rrect,
    is_dark,
    lerp_color,
    measure_text,
    rgba,
    set_color,
    stroke_rrect,
)

FLAT_COLOR = "#3b82f6"
SHARP_COLOR = "#ef6c2e"
TUNED_FALLBACK = "#3a944a"


def _safe_clamp(value: float, lo: float, hi: float) -> float:
    return hi if hi <= lo else max(lo, min(hi, value))


class InstrumentStageGeometry:
    """Shared geometry & hit-testing for strings and tuning pegs on the Tuner stage."""

    def __init__(self, width: float, height: float, instrument: TunerInstrument, string_count: int):
        w = max(20.0, float(width))
        h = max(20.0, float(height))
        self.width = w
        self.height = h
        self.instrument = instrument
        self.string_count = max(1, string_count)

        self.cx = w * 0.5
        if instrument == TunerInstrument.violin:
            self.nut_y = h * 0.56
            self.head_top_y = h * 0.10
            self.neck_half_w = _safe_clamp(min(w * 0.095, h * 0.088), 16.0, min(58.0, w * 0.18))
        elif instrument == TunerInstrument.ukulele:
            self.nut_y = h * 0.52
            self.head_top_y = h * 0.10
            self.neck_half_w = _safe_clamp(min(w * 0.120, h * 0.105), 18.0, min(68.0, w * 0.20))
        elif instrument == TunerInstrument.bass:
            self.nut_y = h * 0.54
            self.head_top_y = h * 0.09
            self.neck_half_w = _safe_clamp(min(w * 0.140, h * 0.120), 22.0, min(80.0, w * 0.22))
        else:
            self.nut_y = h * 0.52
            self.head_top_y = h * 0.10
            self.neck_half_w = _safe_clamp(min(w * 0.145, h * 0.125), 22.0, min(82.0, w * 0.22))

        self.bottom_y = max(self.nut_y + 24.0, h - 18.0)

        # Nut X positions (lowest-pitched string index 0 on left -> highest on right).
        nut_pad = self.neck_half_w * 0.22
        nut_span = (self.neck_half_w - nut_pad) * 2.0
        self.nut_xs = [
            self.cx if self.string_count <= 1 else (self.cx - self.neck_half_w + nut_pad) + nut_span * (i / (self.string_count - 1))
            for i in range(self.string_count)
        ]

        bot_half_w = self.neck_half_w * 1.18
        bot_pad = bot_half_w * 0.20
        bot_span = (bot_half_w - bot_pad) * 2.0
        self.bottom_xs = [
            self.cx if self.string_count <= 1 else (self.cx - bot_half_w + bot_pad) + bot_span * (i / (self.string_count - 1))
            for i in range(self.string_count)
        ]

        self.posts: list[tuple[float, float]] = []
        self.pegs: list[tuple[float, float]] = []
        self.peg_is_left: list[bool] = []

        head_h = self.nut_y - self.head_top_y
        if instrument in (TunerInstrument.guitar, TunerInstrument.ukulele):
            head_hw = _safe_clamp(
                self.neck_half_w * (1.36 if instrument == TunerInstrument.ukulele else 1.48),
                26.0,
                min(110.0 if instrument == TunerInstrument.ukulele else 126.0, w * 0.30),
            )
            peg_out = _safe_clamp(head_hw + 32.0, head_hw + 14.0, w * 0.40)
            if instrument == TunerInstrument.ukulele:
                rows = (
                    self.nut_y - head_h * 0.30,
                    self.nut_y - head_h * 0.72,
                )
            else:
                rows = (
                    self.nut_y - head_h * 0.24,
                    self.nut_y - head_h * 0.54,
                    self.nut_y - head_h * 0.82,
                )
            half = (self.string_count + 1) // 2
            for i in range(self.string_count):
                left = i < half
                row_idx = min(len(rows) - 1, max(0, i if left else (self.string_count - 1 - i)))
                y = rows[row_idx]
                post_x = self.cx - head_hw * 0.56 if left else self.cx + head_hw * 0.56
                peg_x = self.cx - peg_out if left else self.cx + peg_out
                self.posts.append((post_x, y))
                self.pegs.append((peg_x, y))
                self.peg_is_left.append(left)
        elif instrument == TunerInstrument.violin:
            box_hw = _safe_clamp(self.neck_half_w * 0.92, 16.0, min(56.0, w * 0.22))
            peg_out = _safe_clamp(box_hw + 52.0, box_hw + 18.0, w * 0.38)
            box_top = self.head_top_y + head_h * 0.34
            box_h = self.nut_y - box_top
            ys = (
                box_top + box_h * 0.72,  # G3 left lower
                box_top + box_h * 0.28,  # D4 left upper
                box_top + box_h * 0.20,  # A4 right upper
                box_top + box_h * 0.62,  # E5 right lower
            )
            left_flags = (True, True, False, False)
            for i in range(self.string_count):
                left = left_flags[i] if i < len(left_flags) else (i % 2 == 0)
                y = ys[i] if i < len(ys) else box_top + box_h * (0.25 + 0.5 * i / max(1, self.string_count - 1))
                self.posts.append((self.nut_xs[i], y))
                self.pegs.append((self.cx - peg_out if left else self.cx + peg_out, y))
                self.peg_is_left.append(left)
        else:  # bass (4-in-line or 4+1 for 5-string)
            five_str = self.string_count >= 5
            left_count = self.string_count - 1 if five_str else self.string_count
            post_base_x = self.cx - self.neck_half_w * 0.52
            peg_out_left = _safe_clamp(self.neck_half_w * 1.95 + 26.0, self.neck_half_w + 16.0, w * 0.40)
            peg_out_right = _safe_clamp(self.neck_half_w * 1.65 + 24.0, self.neck_half_w + 14.0, w * 0.38)
            for i in range(self.string_count):
                if five_str and i == self.string_count - 1:
                    y = self.nut_y - head_h * 0.30
                    self.posts.append((self.cx + self.neck_half_w * 0.55, y))
                    self.pegs.append((self.cx + peg_out_right, y))
                    self.peg_is_left.append(False)
                else:
                    frac = 0.5 if left_count <= 1 else (0.18 + 0.70 * (i / (left_count - 1)))
                    y = self.nut_y - head_h * frac
                    x_drift = (frac - 0.18) * self.neck_half_w * 0.36
                    self.posts.append((post_base_x + x_drift, y))
                    self.pegs.append((self.cx - peg_out_left + x_drift * 0.4, y))
                    self.peg_is_left.append(True)

    def hit_test(self, x: float, y: float) -> int | None:
        best_idx = -1
        best_dist = 30.0
        band_idx = -1
        band_dy = 18.001
        for i, (px, py) in enumerate(self.pegs):
            d = math.hypot(x - px, y - py)
            if d < best_dist:
                best_dist = d
                best_idx = i
            dy = abs(y - py)
            if self.peg_is_left[i]:
                if 4.0 <= x <= px - 8.0 and dy < band_dy:
                    band_dy = dy
                    band_idx = i
            else:
                if px + 8.0 <= x <= self.width - 4.0 and dy < band_dy:
                    band_dy = dy
                    band_idx = i
        if best_idx >= 0:
            return best_idx
        if band_idx >= 0:
            return band_idx

        if self.nut_y - 8.0 <= y <= self.bottom_y + 12.0:
            t = max(0.0, min(1.0, (y - self.nut_y) / max(1.0, self.bottom_y - self.nut_y)))
            str_dist = 18.0
            for i in range(self.string_count):
                sx = self.nut_xs[i] + (self.bottom_xs[i] - self.nut_xs[i]) * t
                d = abs(x - sx)
                if d < str_dist:
                    str_dist = d
                    best_idx = i
        return best_idx if best_idx >= 0 else None


class TunerAnimState:
    """Mutable animation snapshot shared between the page tick callback and Cairo painters."""

    def __init__(self):
        self.phase: float = 0.0
        self.amplitude: float = 0.0
        self.bow_progress: float = 0.0
        self.peg_angle: float = 0.0
        self.lock_glow: float = 0.0
        self.ripple: float = 0.0
        self.needle_cents: float = 0.0
        self.active_string: int | None = None
        self.direction: TunerDirection | None = None
        self.voiced: bool = False


def _state_hex(direction: TunerDirection | None, scheme: dict, tuned_color: str) -> str:
    if direction == TunerDirection.in_tune:
        return tuned_color
    if direction == TunerDirection.flat:
        return FLAT_COLOR
    if direction == TunerDirection.sharp:
        return SHARP_COLOR
    return scheme["primary"]


def _state_color(direction: TunerDirection | None, scheme: dict, tuned_color) -> tuple[float, float, float, float]:
    return rgba(_state_hex(direction, scheme, tuned_color))


def _headstock_path(cr: cairo.Context, g: InstrumentStageGeometry) -> None:
    nw = g.neck_half_w
    top = g.head_top_y
    nut = g.nut_y
    h = nut - top
    cx = g.cx

    cr.new_path()
    if g.instrument in (TunerInstrument.guitar, TunerInstrument.ukulele):
        hw = _safe_clamp(
            nw * (1.36 if g.instrument == TunerInstrument.ukulele else 1.48),
            26.0,
            min(110.0 if g.instrument == TunerInstrument.ukulele else 126.0, g.width * 0.30),
        )
        cr.move_to(cx - nw, nut)
        cr.curve_to(cx - nw * 1.15, nut - h * 0.14, cx - hw, nut - h * 0.22, cx - hw * 0.96, nut - h * 0.52)
        cr.curve_to(cx - hw * 0.94, top + h * 0.14, cx - hw * 0.88, top + h * 0.04, cx - hw * 0.64, top + 4.0)
        # Quadratic crown dip emulated with cubic curves.
        cr.curve_to(cx - hw * 0.38, top - 1.0, cx - hw * 0.16, top + 1.0, cx, top + 6.0)
        cr.curve_to(cx + hw * 0.16, top + 1.0, cx + hw * 0.38, top - 1.0, cx + hw * 0.64, top + 4.0)
        cr.curve_to(cx + hw * 0.88, top + h * 0.04, cx + hw * 0.94, top + h * 0.14, cx + hw * 0.96, nut - h * 0.52)
        cr.curve_to(cx + hw, nut - h * 0.22, cx + nw * 1.15, nut - h * 0.14, cx + nw, nut)
        cr.close_path()
    elif g.instrument == TunerInstrument.violin:
        bw = _safe_clamp(nw * 1.06, 20.0, min(64.0, g.width * 0.24))
        box_top = top + h * 0.34
        cr.move_to(cx - nw, nut)
        cr.curve_to(cx - bw * 1.12, nut - h * 0.22, cx - bw, box_top + h * 0.12, cx - bw * 0.72, box_top)
        cr.curve_to(cx - bw * 0.92, top + h * 0.18, cx - bw * 0.45, top + 2.0, cx, top)
        cr.curve_to(cx + bw * 0.45, top + 2.0, cx + bw * 0.92, top + h * 0.18, cx + bw * 0.72, box_top)
        cr.curve_to(cx + bw, box_top + h * 0.12, cx + bw * 1.12, nut - h * 0.22, cx + nw, nut)
        cr.close_path()
    else:  # bass
        lw = _safe_clamp(nw * 1.62, 34.0, min(126.0, g.width * 0.32))
        rw = _safe_clamp(nw * 1.24, 28.0, min(96.0, g.width * 0.26))
        cr.move_to(cx - nw, nut)
        cr.curve_to(cx - lw * 0.98, nut - h * 0.10, cx - lw * 1.04, nut - h * 0.55, cx - lw * 0.72, top + h * 0.14)
        cr.curve_to(cx - lw * 0.45, top - 4.0, cx + rw * 0.52, top - 2.0, cx + rw * 0.85, top + h * 0.18)
        cr.curve_to(cx + rw * 1.10, top + h * 0.36, cx + rw * 0.60, nut - h * 0.32, cx + nw * 1.06, nut - h * 0.14)
        cr.curve_to(cx + nw * 1.03, nut - h * 0.06, cx + nw * 1.01, nut - h * 0.02, cx + nw, nut)
        cr.close_path()


def _standing_wave_path(
    cr: cairo.Context,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    amp: float,
    phase: float,
    *,
    harmonic2: float = 0.22,
) -> None:
    steps = 32
    dx = bx - ax
    dy = by - ay
    length = max(1.0, math.hypot(dx, dy))
    nx = -dy / length
    ny = dx / length
    cos1 = math.cos(phase)
    cos2 = math.cos(phase * 2.05 + 0.7)
    cr.new_path()
    for s in range(steps + 1):
        u = s / steps
        env = math.sin(math.pi * u)
        disp = amp * (env * cos1 + harmonic2 * math.sin(2.0 * math.pi * u) * cos2)
        px = ax + dx * u + nx * disp
        py = ay + dy * u + ny * disp
        if s == 0:
            cr.move_to(px, py)
        else:
            cr.line_to(px, py)


def draw_instrument_stage(
    cr: cairo.Context,
    width: float,
    height: float,
    *,
    anim: TunerAnimState,
    instrument: TunerInstrument,
    preset: TuningPreset,
    naming: NoteNaming,
    scheme: dict | None = None,
    tuned_strings: set[int] | frozenset[int] = (),
    locked_string: int | None = None,
    playing_string: int | None = None,
    tighten_label: str = "Tighten",
    loosen_label: str = "Loosen",
    reduced: bool = False,
) -> None:
    """Paint the full animated Guitar / Violin / Bass headstock & vibrating string stage."""
    if width < 20 or height < 20:
        return
    sc = color_scheme(scheme)
    dark = is_dark(sc)
    tuned_col = sc.get("running") or sc.get("tertiary") or TUNED_FALLBACK
    g = InstrumentStageGeometry(width, height, instrument, len(preset.strings))
    active_idx = anim.active_string if anim.active_string is not None else (
        playing_string if playing_string is not None else locked_string
    )
    active_hex = _state_hex(anim.direction if anim.voiced else None, sc, tuned_col)
    active_rgba = rgba(active_hex)

    cr.save()
    cr.rectangle(0, 0, width, height)
    cr.clip()

    # 1. Studio radial spotlight backdrop + acoustic waves.
    spot_r = max(width, height) * 0.72
    glow_a = min(0.35, (0.16 if dark else 0.10) + anim.lock_glow * 0.12 + anim.amplitude * 0.05)
    pat = cairo.RadialGradient(g.cx, g.nut_y * 0.72, 4.0, g.cx, g.nut_y * 0.72, spot_r)
    pat.add_color_stop_rgba(0.0, active_rgba[0], active_rgba[1], active_rgba[2], glow_a)
    pat.add_color_stop_rgba(1.0, active_rgba[0], active_rgba[1], active_rgba[2], 0.0)
    cr.set_source(pat)
    cr.rectangle(0, 0, width, height)
    cr.fill()

    if anim.amplitude > 0.06 and not reduced:
        wy = (g.nut_y + g.bottom_y) * 0.52
        cr.set_line_width(1.4)
        for k in range(3):
            t = (anim.phase * 0.14 + k / 3.0) % 1.0
            r = spot_r * (0.14 + t * 0.44)
            a = min(0.28, (1.0 - t) * anim.amplitude * (0.22 if dark else 0.14))
            cr.set_source_rgba(active_rgba[0], active_rgba[1], active_rgba[2], a)
            cr.new_sub_path()
            cr.arc(g.cx, wy, r, 0, math.tau)
            cr.stroke()

    # 2. Neck & Headstock shadow + 3D wood finish.
    bot_hw = g.neck_half_w * 1.18

    def _neck_path():
        cr.new_path()
        cr.move_to(g.cx - g.neck_half_w, g.nut_y)
        cr.line_to(g.cx + g.neck_half_w, g.nut_y)
        cr.line_to(g.cx + bot_hw, g.bottom_y + 18.0)
        cr.line_to(g.cx - bot_hw, g.bottom_y + 18.0)
        cr.close_path()

    # Soft layered cast shadow.
    for blur_step, alpha_mul in ((8.0, 0.10), (4.0, 0.16)):
        cr.save()
        cr.translate(0.0, blur_step * 0.65)
        cr.set_source_rgba(0.0, 0.0, 0.0, (0.45 if dark else 0.18) * alpha_mul * 2.5)
        _neck_path()
        cr.fill()
        _headstock_path(cr, g)
        cr.fill()
        cr.restore()

    if instrument == TunerInstrument.guitar:
        wood = ("#6b422b", "#47291a", "#28150c", "#231915") if dark else ("#8a583b", "#613a24", "#3e2213", "#32241e")
    elif instrument == TunerInstrument.ukulele:
        wood = ("#9f6334", "#72411d", "#45240e", "#2b1d15") if dark else ("#c5844c", "#955b2c", "#623716", "#3d2a1f")
    elif instrument == TunerInstrument.violin:
        wood = ("#b56a28", "#844112", "#4a1f06", "#1a191c") if dark else ("#cc7d32", "#9c5118", "#5d2a09", "#222024")
    else:
        wood = ("#3f4654", "#282d38", "#171a21", "#271f1b") if dark else ("#d7b585", "#b48c56", "#8a6534", "#3a2b22")
    w_light, w_mid, w_dark, board_hex = wood

    # Neck fingerboard cylindrical shading.
    npat = cairo.LinearGradient(g.cx - bot_hw, 0, g.cx + bot_hw, 0)
    b0 = lerp_color(board_hex, "#000000", 0.35)
    b1 = lerp_color(board_hex, "#ffffff", 0.08 if dark else 0.14)
    b2 = rgba(board_hex)
    b3 = lerp_color(board_hex, "#000000", 0.42)
    npat.add_color_stop_rgba(0.0, *b0)
    npat.add_color_stop_rgba(0.32, *b1)
    npat.add_color_stop_rgba(0.70, *b2)
    npat.add_color_stop_rgba(1.0, *b3)
    _neck_path()
    cr.set_source(npat)
    cr.fill_preserve()
    cr.set_source_rgba(1.0, 1.0, 1.0, 0.12 if dark else 0.25)
    cr.set_line_width(1.2)
    cr.stroke()

    # Headstock gradient fill + specular bevel.
    hpat = cairo.LinearGradient(g.cx - g.neck_half_w * 1.5, g.head_top_y, g.cx + g.neck_half_w * 1.5, g.nut_y)
    hpat.add_color_stop_rgba(0.0, *rgba(w_light))
    hpat.add_color_stop_rgba(0.52, *rgba(w_mid))
    hpat.add_color_stop_rgba(1.0, *rgba(w_dark))
    _headstock_path(cr, g)
    cr.set_source(hpat)
    cr.fill_preserve()
    rim = cairo.LinearGradient(g.cx - g.neck_half_w * 1.5, g.head_top_y, g.cx + g.neck_half_w * 1.5, g.nut_y)
    rim.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.26 if dark else 0.42)
    rim.add_color_stop_rgba(0.5, 1.0, 1.0, 1.0, 0.04)
    rim.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.35)
    cr.set_source(rim)
    cr.set_line_width(1.6)
    cr.stroke()

    # Instrument-specific carved headstock details.
    if instrument in (TunerInstrument.guitar, TunerInstrument.ukulele):
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.10)
        cr.set_line_width(1.0)
        for k in range(-2, 3):
            gx = g.cx + k * g.neck_half_w * 0.38
            cr.move_to(gx, g.head_top_y + 14.0)
            cr.line_to(gx * 0.96 + g.cx * 0.04, g.nut_y - 4.0)
            cr.stroke()
        if instrument == TunerInstrument.guitar:
            # Truss-rod bell cover.
            cr.new_path()
            cr.move_to(g.cx, g.nut_y - 28.0)
            cr.curve_to(g.cx + 9.0, g.nut_y - 18.0, g.cx + 11.0, g.nut_y - 10.0, g.cx + 10.0, g.nut_y - 3.0)
            cr.line_to(g.cx - 10.0, g.nut_y - 3.0)
            cr.curve_to(g.cx - 11.0, g.nut_y - 10.0, g.cx - 9.0, g.nut_y - 18.0, g.cx, g.nut_y - 28.0)
            cr.close_path()
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.36)
            cr.fill_preserve()
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.16)
            cr.set_line_width(0.8)
            cr.stroke()
    elif instrument == TunerInstrument.violin:
        box_top = g.head_top_y + (g.nut_y - g.head_top_y) * 0.34
        box_w = g.neck_half_w * 0.62
        fill_rrect(cr, g.cx - box_w, box_top, box_w * 2.0, max(4.0, g.nut_y - 2.0 - box_top), 6.0, "#19100a")
        # Carved spiral scroll at the crown.
        scy = g.head_top_y + (box_top - g.head_top_y) * 0.48
        sr = _safe_clamp((box_top - g.head_top_y) * 0.44, 12.0, 26.0)
        spat = cairo.RadialGradient(g.cx - sr * 0.3, scy - sr * 0.3, 1.0, g.cx, scy, sr)
        spat.add_color_stop_rgba(0.0, *rgba(w_light))
        spat.add_color_stop_rgba(0.55, *rgba(w_mid))
        spat.add_color_stop_rgba(1.0, *rgba(w_dark))
        cr.set_source(spat)
        cr.new_sub_path()
        cr.arc(g.cx, scy, sr, 0, math.tau)
        cr.fill()
        cr.new_path()
        for s in range(41):
            frac = s / 40.0
            ang = frac * math.pi * 3.1 - math.pi * 0.5
            r = sr * (0.86 - frac * 0.68)
            px = g.cx + math.cos(ang) * r
            py = scy + math.sin(ang) * r
            if s == 0:
                cr.move_to(px, py)
            else:
                cr.line_to(px, py)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.45)
        cr.set_line_width(2.0)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.stroke()
        set_color(cr, "#e7ba7a", 0.72)
        cr.new_sub_path()
        cr.arc(g.cx, scy, sr * 0.22, 0, math.tau)
        cr.fill()
    else:  # bass string retainer tree
        tx = g.cx + g.neck_half_w * 0.24
        ty = g.nut_y - (g.nut_y - g.head_top_y) * 0.56
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.35)
        cr.new_sub_path()
        cr.arc(tx, ty + 1.5, 6.0, 0, math.tau)
        cr.fill()
        tpat = cairo.RadialGradient(tx - 2.0, ty - 2.0, 0.5, tx, ty, 5.5)
        tpat.add_color_stop_rgba(0.0, *rgba("#f3f5f8"))
        tpat.add_color_stop_rgba(0.55, *rgba("#9aa3b0"))
        tpat.add_color_stop_rgba(1.0, *rgba("#4a5260"))
        cr.set_source(tpat)
        cr.new_sub_path()
        cr.arc(tx, ty, 5.5, 0, math.tau)
        cr.fill()

    # 3. Nut & Frets (or Violin bridge hint).
    nut_hex = "#1f1d20" if instrument == TunerInstrument.violin else "#f0e7d5"
    fill_rrect(cr, g.cx - g.neck_half_w - 1.0, g.nut_y - 4.0, (g.neck_half_w + 1.0) * 2.0, 8.0, 2.5, nut_hex)
    if instrument != TunerInstrument.violin:
        span = g.bottom_y - g.nut_y
        fret_fracs = (0.34, 0.66, 0.94)
        cr.set_line_width(2.0)
        for fi, ff in enumerate(fret_fracs):
            fy = g.nut_y + span * ff
            hw = g.neck_half_w * (1.0 + 0.18 * ff)
            set_color(cr, "#d0d5dd", 0.50 if dark else 0.72)
            cr.move_to(g.cx - hw + 2.0, fy)
            cr.line_to(g.cx + hw - 2.0, fy)
            cr.stroke()
            if fi == 1:
                dot_y = g.nut_y + span * ((fret_fracs[0] + fret_fracs[1]) * 0.5)
                set_color(cr, "#eae3d2", 0.42)
                cr.new_sub_path()
                cr.arc(g.cx, dot_y, 4.8 if instrument == TunerInstrument.bass else 3.8, 0, math.tau)
                cr.fill()
    else:
        bridge_y = g.bottom_y - 8.0
        hw = g.neck_half_w * 1.12
        set_color(cr, "#d9b37c", 0.45)
        cr.set_line_width(2.6)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.move_to(g.cx - hw, bridge_y)
        cr.line_to(g.cx + hw, bridge_y)
        cr.stroke()

    # 4. Strings (progressive gauges + standing-wave vibration + Bass coil glint).
    n = len(preset.strings)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    for i in range(n):
        is_active = active_idx == i
        is_tuned = i in tuned_strings
        nx, ny = g.nut_xs[i], g.nut_y
        bx, by = g.bottom_xs[i], g.bottom_y + 12.0
        px, py = g.posts[i]

        frac = i / max(1, n - 1)
        if instrument == TunerInstrument.bass:
            base_w = 3.5 - frac * 1.5
            idle_hex = "#c6cfd9"
        elif instrument == TunerInstrument.violin:
            base_w = 1.8 - frac * 0.75
            idle_hex = "#c8cdd6" if i == 0 else ("#e6c875" if i == 3 else "#d9dfe8")
        elif instrument == TunerInstrument.ukulele:
            base_w = 2.0 - abs(frac - 0.33) * 0.5
            idle_hex = "#efe9dd"
        else:
            base_w = 2.5 - frac * 1.35
            idle_hex = "#d8a86c" if i < 3 else "#dce3ec"

        if is_active:
            line_col = lerp_color(idle_hex, active_rgba, 0.85 if (anim.voiced or playing_string == i) else 0.45)
        elif is_tuned:
            line_col = lerp_color(idle_hex, tuned_col, 0.45)
        else:
            line_col = rgba(idle_hex, 0.72 if dark else 0.82)

        # Headstock segment post -> nut.
        cr.set_source_rgba(line_col[0], line_col[1], line_col[2], 0.95 if is_active else 0.75)
        cr.set_line_width(max(1.0, base_w * 0.85))
        cr.move_to(px, py)
        cr.line_to(nx, ny)
        cr.stroke()

        amp = 0.0
        if is_active and not reduced:
            scale_amp = 11.5 if instrument == TunerInstrument.bass else (6.0 if instrument == TunerInstrument.violin else 8.5)
            amp = anim.amplitude * scale_amp

        if amp > 0.25:
            # Soft multi-pass glow aura + opposite-phase ghost + bright core standing wave.
            for glow_w, glow_alpha in ((base_w + 9.0, 0.14), (base_w + 4.5, 0.28 + anim.lock_glow * 0.22)):
                _standing_wave_path(cr, nx, ny, bx, by, amp, anim.phase)
                cr.set_source_rgba(active_rgba[0], active_rgba[1], active_rgba[2], min(0.55, glow_alpha))
                cr.set_line_width(glow_w)
                cr.stroke()
            _standing_wave_path(cr, nx, ny, bx, by, amp * 0.65, anim.phase + math.pi, harmonic2=0.15)
            cr.set_source_rgba(active_rgba[0], active_rgba[1], active_rgba[2], 0.34)
            cr.set_line_width(max(1.0, base_w * 0.9))
            cr.stroke()
            _standing_wave_path(cr, nx, ny, bx, by, amp, anim.phase)
            core_col = lerp_color(line_col, "#ffffff", 0.32)
            cr.set_source_rgba(*core_col)
            cr.set_line_width(base_w + 0.5)
            cr.stroke()
        else:
            if is_active:
                cr.set_source_rgba(active_rgba[0], active_rgba[1], active_rgba[2], 0.24)
                cr.set_line_width(base_w + 6.0)
                cr.move_to(nx, ny)
                cr.line_to(bx, by)
                cr.stroke()
            cr.set_source_rgba(*line_col)
            cr.set_line_width(base_w)
            cr.move_to(nx, ny)
            cr.line_to(bx, by)
            cr.stroke()

        if instrument == TunerInstrument.bass and amp < 2.0:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.22 if dark else 0.32)
            cr.set_line_width(0.8)
            steps = int((by - ny) / 5.5)
            for s in range(1, steps):
                f = s / steps
                cx_s = nx + (bx - nx) * f
                cy_s = ny + (by - ny) * f
                cr.move_to(cx_s - base_w * 0.45, cy_s - 1.2)
                cr.line_to(cx_s + base_w * 0.45, cy_s + 1.2)
                cr.stroke()

    # 5. Violin-exclusive rosined bow-stroke shimmer across active string.
    if instrument == TunerInstrument.violin and active_idx is not None and anim.amplitude > 0.08 and not reduced:
        if 0 <= active_idx < len(g.nut_xs):
            bow_y = g.nut_y + (g.bottom_y - g.nut_y) * 0.62
            sx = g.nut_xs[active_idx] + (g.bottom_xs[active_idx] - g.nut_xs[active_idx]) * 0.62
            sweep = math.sin(anim.bow_progress * math.tau)
            bow_len = g.neck_half_w * 2.6
            x1 = sx - bow_len * 0.5 + sweep * 26.0
            x2 = sx + bow_len * 0.5 + sweep * 26.0
            bpat = cairo.LinearGradient(x1, bow_y, x2, bow_y)
            bpat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.0)
            bpat.add_color_stop_rgba(0.5, 1.0, 0.96, 0.88, 0.55 * anim.amplitude)
            bpat.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(bpat)
            cr.set_line_width(3.2)
            cr.move_to(x1, bow_y - 2.0)
            cr.line_to(x2, bow_y + 2.0)
            cr.stroke()

            halo_r = 16.0 + anim.amplitude * 10.0
            cpat = cairo.RadialGradient(sx, bow_y, 1.0, sx, bow_y, halo_r)
            cpat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.65 * anim.amplitude)
            cpat.add_color_stop_rgba(0.45, active_rgba[0], active_rgba[1], active_rgba[2], 0.38 * anim.amplitude)
            cpat.add_color_stop_rgba(1.0, active_rgba[0], active_rgba[1], active_rgba[2], 0.0)
            cr.set_source(cpat)
            cr.new_sub_path()
            cr.arc(sx, bow_y, halo_r, 0, math.tau)
            cr.fill()

    # 6. Pegs, capstan posts, directional Tighten/Loosen arcs, and floating note badges.
    for i, s in enumerate(preset.strings):
        post_x, post_y = g.posts[i]
        peg_x, peg_y = g.pegs[i]
        left = g.peg_is_left[i]
        is_active = active_idx == i
        is_tuned = i in tuned_strings
        peg_accent = active_rgba if is_active else (rgba(tuned_col) if is_tuned else rgba(sc["outline_variant"]))

        # Shaft connecting post and key.
        shaft_hex = "#2b2320" if instrument == TunerInstrument.violin else ("#a7b0bc" if dark else "#7d8694")
        set_color(cr, shaft_hex)
        cr.set_line_width(4.8 if instrument == TunerInstrument.bass else 3.2)
        cr.move_to(post_x, post_y)
        cr.line_to(peg_x, peg_y)
        cr.stroke()

        # Capstan post inside headstock.
        post_r = 7.2 if instrument == TunerInstrument.bass else (5.6 if instrument == TunerInstrument.guitar else 3.4)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.35)
        cr.new_sub_path()
        cr.arc(post_x, post_y + 1.2, post_r + 1.0, 0, math.tau)
        cr.fill()
        ppat = cairo.RadialGradient(post_x - post_r * 0.3, post_y - post_r * 0.3, 0.5, post_x, post_y, post_r)
        if instrument == TunerInstrument.violin:
            ppat.add_color_stop_rgba(0.0, *rgba("#4a3d37"))
            ppat.add_color_stop_rgba(1.0, *rgba("#1f1a18"))
        else:
            ppat.add_color_stop_rgba(0.0, *rgba("#f3f6fa"))
            ppat.add_color_stop_rgba(0.55, *rgba("#9ea7b4"))
            ppat.add_color_stop_rgba(1.0, *rgba("#535b66"))
        cr.set_source(ppat)
        cr.new_sub_path()
        cr.arc(post_x, post_y, post_r, 0, math.tau)
        cr.fill()

        if is_active:
            halo_r = 24.0 if instrument == TunerInstrument.bass else 20.0
            h_pat = cairo.RadialGradient(peg_x, peg_y, 2.0, peg_x, peg_y, halo_r)
            h_pat.add_color_stop_rgba(0.0, active_rgba[0], active_rgba[1], active_rgba[2],
                                      0.38 if (anim.voiced or playing_string == i) else 0.22)
            h_pat.add_color_stop_rgba(1.0, active_rgba[0], active_rgba[1], active_rgba[2], 0.0)
            cr.set_source(h_pat)
            cr.new_sub_path()
            cr.arc(peg_x, peg_y, halo_r, 0, math.tau)
            cr.fill()

            if anim.voiced and anim.direction in (TunerDirection.flat, TunerDirection.sharp):
                tighten = anim.direction == TunerDirection.flat
                cw = (not tighten) if left else tighten
                arc_r = 20.0 if instrument == TunerInstrument.bass else 17.5
                start_a = math.pi * 0.65 if left else -math.pi * 0.35
                sweep_a = (1.0 if cw else -1.0) * math.pi * 0.72
                end_a = start_a + sweep_a
                cr.set_source_rgba(*active_rgba)
                cr.set_line_width(2.4)
                cr.new_path()
                if cw:
                    cr.arc(peg_x, peg_y, arc_r, start_a, end_a)
                else:
                    cr.arc_negative(peg_x, peg_y, arc_r, start_a, end_a)
                cr.stroke()
                tip_x = peg_x + math.cos(end_a) * arc_r
                tip_y = peg_y + math.sin(end_a) * arc_r
                tangent = end_a + (math.pi * 0.5 if cw else -math.pi * 0.5)
                for off in (-0.5, 0.5):
                    cr.move_to(tip_x, tip_y)
                    cr.line_to(tip_x - math.cos(tangent + off) * 6.5, tip_y - math.sin(tangent + off) * 6.5)
                    cr.stroke()

                # Compact Tighten/Loosen cue badge above the active peg.
                cue = f"↑ {tighten_label}" if tighten else f"↓ {loosen_label}"
                cw_txt, ch_txt = measure_text(cue, 10.0, weight=700)
                cue_w = cw_txt + 10.0
                cue_h = ch_txt + 4.0
                cue_x = _safe_clamp(peg_x - cue_w * 0.5, 4.0, max(4.0, width - cue_w - 4.0))
                cue_y = max(4.0, peg_y - arc_r - cue_h - 4.0)
                fill_rrect(cr, cue_x, cue_y, cue_w, cue_h, cue_h * 0.5, active_rgba)
                draw_text(cr, cue, cue_x + 5.0, cue_y + 2.0, 10.0, theme.on_color(active_hex), bold=True)

        # Animated peg handle.
        tilt = (anim.peg_angle * 0.42) if (is_active and not reduced) else 0.0
        cr.save()
        cr.translate(peg_x, peg_y)
        cr.rotate(tilt)
        _draw_peg_handle(cr, instrument, dark, is_active, is_tuned, peg_accent)
        cr.restore()

        # Floating note badge beside peg.
        label_txt = s.label(naming=naming)
        shown = f"{label_txt} ✓" if (is_tuned and not is_active) else label_txt
        tw, th = measure_text(shown, 11.0, weight=700 if (is_active or is_tuned) else 500)
        pill_w = tw + 12.0
        pill_h = th + 6.0
        gap = 18.0 if instrument == TunerInstrument.bass else 15.0
        pill_x = (peg_x - gap - pill_w) if left else (peg_x + gap)
        pill_x = _safe_clamp(pill_x, 4.0, max(4.0, width - pill_w - 4.0))
        pill_y = peg_y - pill_h * 0.5
        badge_col = active_rgba if is_active else (rgba(tuned_col) if is_tuned else rgba(sc["surface_container_highest"]))
        txt_col = theme.on_color(active_hex) if is_active else (theme.on_color(tuned_col) if is_tuned else sc["on_surface"])
        fill_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_h * 0.5, badge_col)
        if not is_active and not is_tuned:
            stroke_rrect(cr, pill_x, pill_y, pill_w, pill_h, pill_h * 0.5, sc["outline_variant"], 1.0)
        draw_text(cr, shown, pill_x + 6.0, pill_y + 3.0, 11.0, txt_col, bold=(is_active or is_tuned))

    # 7. Luminous emerald harmonic orb & celebration ring when in tune.
    if active_idx is not None and anim.lock_glow > 0.04 and 0 <= active_idx < len(g.nut_xs):
        mx = (g.nut_xs[active_idx] + g.bottom_xs[active_idx]) * 0.5
        my = (g.nut_y + g.bottom_y) * 0.5
        tc = rgba(tuned_col)
        orb_r = 14.0 + anim.lock_glow * 10.0
        opat = cairo.RadialGradient(mx, my, 1.0, mx, my, orb_r)
        opat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.90 * anim.lock_glow)
        opat.add_color_stop_rgba(0.42, tc[0], tc[1], tc[2], 0.65 * anim.lock_glow)
        opat.add_color_stop_rgba(1.0, tc[0], tc[1], tc[2], 0.0)
        cr.set_source(opat)
        cr.new_sub_path()
        cr.arc(mx, my, orb_r, 0, math.tau)
        cr.fill()
        if anim.ripple > 0.01 and not reduced:
            rr = 10.0 + anim.ripple * 44.0
            ra = max(0.0, min(0.7, (1.0 - anim.ripple) * 0.65))
            cr.set_source_rgba(tc[0], tc[1], tc[2], ra)
            cr.set_line_width(2.2)
            cr.new_sub_path()
            cr.arc(mx, my, rr, 0, math.tau)
            cr.stroke()

    cr.restore()


def _draw_peg_handle(
    cr: cairo.Context,
    instrument: TunerInstrument,
    dark: bool,
    is_active: bool,
    is_tuned: bool,
    accent: tuple[float, float, float, float],
) -> None:
    if instrument in (TunerInstrument.guitar, TunerInstrument.ukulele):
        gpat = cairo.LinearGradient(-7.0, -11.0, 7.0, 11.0)
        if is_active:
            gpat.add_color_stop_rgba(0.0, *lerp_color(accent, "#ffffff", 0.35))
            gpat.add_color_stop_rgba(0.55, *accent)
            gpat.add_color_stop_rgba(1.0, *lerp_color(accent, "#000000", 0.25))
        elif dark:
            gpat.add_color_stop_rgba(0.0, *rgba("#e2e7ee"))
            gpat.add_color_stop_rgba(0.55, *rgba("#9ea8b5"))
            gpat.add_color_stop_rgba(1.0, *rgba("#5d6572"))
        else:
            gpat.add_color_stop_rgba(0.0, *rgba("#fafbfc"))
            gpat.add_color_stop_rgba(0.55, *rgba("#c0c7d1"))
            gpat.add_color_stop_rgba(1.0, *rgba("#7a8390"))
        fill_rrect(cr, -7.0, -11.0, 14.0, 22.0, 6.0, "#ffffff")
        # Re-fill with metallic gradient.
        cr.new_path()
        cr.arc(-1.0, -5.0, 6.0, math.pi, 1.5 * math.pi)
        cr.arc(1.0, -5.0, 6.0, 1.5 * math.pi, 0.0)
        cr.arc(1.0, 5.0, 6.0, 0.0, 0.5 * math.pi)
        cr.arc(-1.0, 5.0, 6.0, 0.5 * math.pi, math.pi)
        cr.close_path()
        cr.set_source(gpat)
        cr.fill_preserve()
        cr.set_source_rgba(*(accent if (is_active or is_tuned) else (0.0, 0.0, 0.0, 0.28)))
        cr.set_line_width(1.8 if is_active else 1.0)
        cr.stroke()
    elif instrument == TunerInstrument.violin:
        vpat = cairo.LinearGradient(0.0, -7.5, 0.0, 7.5)
        if is_active:
            vpat.add_color_stop_rgba(0.0, *lerp_color(accent, "#ffffff", 0.22))
            vpat.add_color_stop_rgba(1.0, *lerp_color(accent, "#000000", 0.22))
        else:
            vpat.add_color_stop_rgba(0.0, *rgba("#473a34"))
            vpat.add_color_stop_rgba(0.55, *rgba("#241d1a"))
            vpat.add_color_stop_rgba(1.0, *rgba("#14100e"))
        cr.new_path()
        cr.arc(-4.0, 0.0, 7.0, 0.5 * math.pi, 1.5 * math.pi)
        cr.arc(4.0, 0.0, 7.0, 1.5 * math.pi, 0.5 * math.pi)
        cr.close_path()
        cr.set_source(vpat)
        cr.fill_preserve()
        cr.set_source_rgba(*(accent if (is_active or is_tuned) else (1.0, 1.0, 1.0, 0.16)))
        cr.set_line_width(1.8 if is_active else 1.0)
        cr.stroke()
        set_color(cr, "#f3e9d2", 0.85)
        cr.new_sub_path()
        cr.arc(0.0, 0.0, 2.2, 0, math.tau)
        cr.fill()
    else:  # bass cloverleaf
        bpat = cairo.LinearGradient(-12.0, -13.0, 12.0, 13.0)
        if is_active:
            bpat.add_color_stop_rgba(0.0, *lerp_color(accent, "#ffffff", 0.40))
            bpat.add_color_stop_rgba(0.55, *accent)
            bpat.add_color_stop_rgba(1.0, *lerp_color(accent, "#000000", 0.22))
        else:
            bpat.add_color_stop_rgba(0.0, *rgba("#f7f9fc"))
            bpat.add_color_stop_rgba(0.55, *rgba("#b5becb"))
            bpat.add_color_stop_rgba(1.0, *rgba("#66707e"))
        for rx, ry in ((9.0, 13.0), (12.0, 8.0)):
            cr.save()
            cr.scale(rx, ry)
            cr.new_sub_path()
            cr.arc(0.0, 0.0, 1.0, 0, math.tau)
            cr.restore()
            cr.set_source(bpat)
            cr.fill_preserve()
            cr.set_source_rgba(*(accent if (is_active or is_tuned) else (0.0, 0.0, 0.0, 0.30)))
            cr.set_line_width(1.6 if is_active else 1.0)
            cr.stroke()
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.22)
        cr.new_sub_path()
        cr.arc(0.0, 0.0, 3.2, 0, math.tau)
        cr.fill()


def draw_tuner_gauge(
    cr: cairo.Context,
    width: float,
    height: float,
    *,
    anim: TunerAnimState,
    scheme: dict | None = None,
) -> None:
    """Paint the semicircular precision cents gauge (-50¢ .. 0¢ .. +50¢)."""
    if width <= 4 or height <= 4:
        return
    sc = color_scheme(scheme)
    tuned_col = sc.get("running") or sc.get("tertiary") or TUNED_FALLBACK
    tc = rgba(tuned_col)

    cx = width * 0.5
    cy = height * 0.88
    radius = _safe_clamp(min(width * 0.44, height * 0.80), 46.0, 220.0)
    sweep_total = math.pi * 0.84
    start_a = -math.pi * 0.5 - sweep_total * 0.5

    def angle_for(cents: float) -> float:
        clamped = max(-50.0, min(50.0, cents))
        return -math.pi * 0.5 + (clamped / 50.0) * (sweep_total * 0.5)

    cr.save()
    cr.set_line_cap(cairo.LINE_CAP_ROUND)

    # Track arc.
    ov = rgba(sc["outline_variant"], 0.45)
    cr.set_source_rgba(*ov)
    cr.set_line_width(8.0)
    cr.new_path()
    cr.arc(cx, cy, radius, start_a, start_a + sweep_total)
    cr.stroke()

    # Emerald sweet spot (±4¢).
    cr.set_source_rgba(tc[0], tc[1], tc[2], min(1.0, 0.55 + anim.lock_glow * 0.45))
    cr.set_line_width(10.0)
    cr.new_path()
    cr.arc(cx, cy, radius, angle_for(-IN_TUNE_TOLERANCE_CENTS), angle_for(IN_TUNE_TOLERANCE_CENTS))
    cr.stroke()

    # Tick marks every 5 cents.
    osv = rgba(sc["on_surface_variant"])
    for c in range(-50, 55, 5):
        a = angle_for(float(c))
        major = c % 25 == 0
        zero = c == 0
        r_in = radius - (12.0 if zero else (11.0 if major else 7.0))
        r_out = radius + (6.0 if zero else 2.0)
        if zero:
            cr.set_source_rgba(*tc)
        else:
            cr.set_source_rgba(osv[0], osv[1], osv[2], 0.85 if major else 0.45)
        cr.set_line_width(2.6 if zero else (1.8 if major else 1.0))
        cr.move_to(cx + math.cos(a) * r_in, cy + math.sin(a) * r_in)
        cr.line_to(cx + math.cos(a) * r_out, cy + math.sin(a) * r_out)
        cr.stroke()
        if major and radius >= 68.0:
            txt = "0" if zero else (f"+{c}" if c > 0 else f"{c}")
            tw, th = measure_text(txt, 10.0, weight=700 if zero else 400)
            r_lbl = radius - (25.0 if zero else 24.0)
            draw_text(
                cr,
                txt,
                cx + math.cos(a) * r_lbl - tw * 0.5,
                cy + math.sin(a) * r_lbl - th * 0.5,
                10.0,
                tc if zero else sc["on_surface_variant"],
                bold=zero,
            )

    # Active needle + trail + tip orb.
    needle_a = angle_for(anim.needle_cents)
    if not anim.voiced:
        n_col = rgba(sc["on_surface_variant"], 0.40)
    else:
        n_col = _state_color(anim.direction, sc, tuned_col)

    if anim.voiced:
        z_a = angle_for(0.0)
        cr.set_source_rgba(n_col[0], n_col[1], n_col[2], 0.35)
        cr.set_line_width(8.0)
        cr.new_path()
        cr.arc(cx, cy, radius, min(z_a, needle_a), max(z_a, needle_a))
        cr.stroke()

    tip_x = cx + math.cos(needle_a) * (radius - 2.0)
    tip_y = cy + math.sin(needle_a) * (radius - 2.0)
    cr.set_source_rgba(*n_col)
    cr.set_line_width(3.2 if anim.voiced else 2.0)
    cr.move_to(cx, cy)
    cr.line_to(tip_x, tip_y)
    cr.stroke()

    if anim.voiced:
        tpat = cairo.RadialGradient(tip_x, tip_y, 1.0, tip_x, tip_y, 10.0)
        tpat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.90)
        tpat.add_color_stop_rgba(0.45, n_col[0], n_col[1], n_col[2], 0.55)
        tpat.add_color_stop_rgba(1.0, n_col[0], n_col[1], n_col[2], 0.0)
        cr.set_source(tpat)
        cr.new_sub_path()
        cr.arc(tip_x, tip_y, 10.0, 0, math.tau)
        cr.fill()

    set_color(cr, sc["surface_container_highest"])
    cr.new_sub_path()
    cr.arc(cx, cy, 7.5, 0, math.tau)
    cr.fill()
    cr.set_source_rgba(*n_col)
    cr.new_sub_path()
    cr.arc(cx, cy, 5.0, 0, math.tau)
    cr.fill()
    cr.restore()
