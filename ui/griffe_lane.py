"""Synchronized "Guitar Griffe" (guitar chord fingering diagram) timeline lane.

Port of Maprisma Chords ``flutter_app/lib/griffe_lane.dart`` for GTK4 / Cairo.
Shares ``TimelineClock``, ``TimelineGeometry``, bar/beat grid, and play line with
``NotationLanePainter`` so guitarists see beat-locked fingering diagrams directly
alongside the notes line at 60 fps.
"""

from __future__ import annotations

import bisect
import math

import cairo

from chords.shapes import GuitarShapes
from ui.chord_diagram import (
    ChordDiagramColors,
    ChordDiagramPainter,
    draw_text,
    fill_rrect,
    rgba,
    set_color,
    stroke_rrect,
)
from ui.labels import chord_name
from ui.timeline_view import (
    LanePainter,
    TimelineGeometry,
    paint_play_line,
    paint_timeline_grid,
)


class GriffeLanePainter(LanePainter):
    """Beat-synchronized Guitar Griffe fingering card lane."""

    def __init__(
        self,
        clock,
        seconds: float,
        scheme: dict,
        *,
        scale: float = 1.0,
        note_names=None,
        left_handed: bool = False,
        prefer_open: bool = True,
        capo: int = 0,
        radius: float = 6.0,
    ):
        self.clock = clock
        self.seconds = seconds
        self.scheme = scheme
        self.scale = scale
        self.note_names = note_names
        self.left_handed = left_handed
        self.prefer_open = prefer_open
        self.capo = capo
        self.radius = radius

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        return max(124.0, 11.0 * scale * 9.6)

    @staticmethod
    def _first_visible(tl: list, t: float) -> int:
        ends = [c.end for c in tl]
        return bisect.bisect_left(ends, t)

    def paint(self, cr: cairo.Context, width: float, height: float) -> None:
        p = self.clock.p
        tl = list(getattr(p, "timeline", None) or [])
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        bar_strip_h = max(16.0, 10.0 * self.scale + 5.0)
        scheme = self.scheme

        paint_timeline_grid(cr, width, height, g, p, scheme, top=bar_strip_h)

        # Subtle top bar/section ruler strip.
        set_color(cr, rgba(scheme["surface_container_highest"], 0.42))
        cr.rectangle(0, 0, width, bar_strip_h)
        cr.fill()
        set_color(cr, rgba(scheme["outline_variant"], 0.55))
        cr.set_line_width(1.0)
        cr.move_to(0, bar_strip_h)
        cr.line_to(width, bar_strip_h)
        cr.stroke()

        if not tl:
            paint_play_line(cr, width, height, g, scheme)
            return

        current = p.index_at(self.clock.highlight)
        card_top = bar_strip_h + 5.0
        rail_h = 5.0
        card_h = max(72.0, height - card_top - rail_h - 8.0)
        base_card_w = max(64.0, min(92.0, card_h * 0.72))
        first = self._first_visible(tl, g.from_ - 2.0)

        # Next-chord anticipation progress (0..1 during final beat before transition).
        next_prep = 0.0
        beats = list(getattr(p, "beats", None) or [])
        if not self.clock.reduced and 0 <= current < len(tl) - 1:
            next_start = tl[current + 1].start
            beat_dur = max(0.25, abs(beats[1] - beats[0])) if len(beats) >= 2 else 0.6
            rem = next_start - self.clock.t
            if 0.0 < rem <= beat_dur:
                next_prep = max(0.0, min(1.0, 1.0 - rem / beat_dur))

        for i in range(first, len(tl)):
            c = tl[i]
            if c.start > g.to + 1.0:
                break
            x1 = g.x_of(c.start)
            x2 = g.x_of(c.end)
            is_current = i == current
            is_next = i == current + 1
            is_past = c.end <= self.clock.highlight

            # Anti-collision width when the next chord follows quickly.
            card_w = base_card_w
            if i + 1 < len(tl):
                gap_px = g.x_of(tl[i + 1].start) - x1
                if 0.0 < gap_px < card_w + 6.0:
                    card_w = max(50.0, gap_px - 4.0)

            # Sticky active grip stays framed near the play line until pushed left by the next chord.
            card_x = x1
            if is_current:
                sticky_x = g.play_x - card_w * 0.25
                card_x = max(x1, sticky_x)
                if i + 1 < len(tl):
                    max_before_next = g.x_of(tl[i + 1].start) - card_w - 5.0
                    card_x = min(card_x, max_before_next)

            if card_x + card_w < -8.0 or card_x > width + 8.0:
                continue

            r = min(self.radius, 8.0)

            # Sustain rail underneath showing exact start..end hold duration.
            rail_y = card_top + card_h + 3.0
            rail_left = max(0.0, x1)
            rail_right = min(width, max(x1 + 4.0, x2))
            if rail_right > rail_left:
                rail_col = (
                    rgba(scheme["primary"], 0.72)
                    if is_current
                    else rgba(scheme["on_surface"], 0.16)
                    if is_past
                    else rgba(scheme["outline_variant"], 0.55)
                )
                fill_rrect(cr, rail_left, rail_y, rail_right - rail_left, rail_h - 1.0, 2.0, rail_col)

            # Card surface & border.
            alpha = 0.45 if is_past else 1.0
            bg_col = (
                rgba(scheme["primary"], 0.14)
                if is_current
                else rgba(scheme["surface_container_low"], 0.55 if is_past else 0.92)
            )
            fill_rrect(cr, card_x, card_top, card_w, card_h, r, bg_col)

            border_w = 2.0 if is_current else (1.5 if (is_next and next_prep > 0) else 1.0)
            border_col = (
                scheme["primary"]
                if is_current
                else rgba(scheme["primary"], 0.35 + next_prep * 0.45)
                if (is_next and next_prep > 0)
                else rgba(scheme["outline_variant"], 0.35 if is_past else 0.75)
            )
            stroke_rrect(cr, card_x, card_top, card_w, card_h, r, border_col, border_w)

            # Next-chord anticipation countdown bar along the top edge.
            if is_next and next_prep > 0:
                fill_rrect(
                    cr,
                    card_x + 2.0,
                    card_top + 1.5,
                    max(0.0, (card_w - 4.0) * next_prep),
                    2.5,
                    1.5,
                    rgba(scheme["primary"], 0.85),
                )

            # Chord name label at top of card.
            chord = c.chord
            title = "—" if chord is None else (
                chord_name(chord, self.note_names) if self.note_names is not None else str(chord)
            )
            title_h = max(14.0, 11.0 * self.scale + 2.0)
            title_col = rgba(scheme["primary"] if is_current else scheme["on_surface"], alpha)
            draw_text(
                cr,
                title,
                card_x + card_w / 2.0,
                card_top + title_h * 0.55,
                min(13.0, 11.5 * self.scale),
                title_col,
                center=True,
                weight=800 if is_current else 600,
            )

            # Guitar diagram inside card body.
            diag_top = card_top + title_h + 2.0
            diag_h = max(24.0, (card_top + card_h) - diag_top - 4.0)
            diag_w = min(card_w - 8.0, diag_h * 0.92)
            diag_left = card_x + (card_w - diag_w) / 2.0

            shape = None if chord is None else GuitarShapes.shape_for(chord, prefer_open=self.prefer_open)
            if shape is not None:
                pop = (
                    max(0.0, min(1.0, (self.clock.t - c.start) / 0.28))
                    if (is_current and not self.clock.reduced)
                    else 1.0
                )
                d_colors = ChordDiagramColors(
                    grid=rgba(scheme["on_surface"], 0.52 * alpha),
                    dot=rgba(scheme["primary"] if is_current else scheme["on_surface"], alpha),
                    on_dot=rgba(scheme["on_primary"] if is_current else scheme["surface"], alpha),
                    muted=rgba(scheme["on_surface_variant"], alpha),
                    label=rgba(scheme["on_surface_variant"], alpha),
                    root=rgba(scheme["primary"], alpha),
                )
                cr.save()
                cr.translate(diag_left, diag_top)
                ChordDiagramPainter(
                    shape,
                    d_colors,
                    root=chord.root.pitch_class,
                    left_handed=self.left_handed,
                    pop=pop,
                    show_fingers=diag_w >= 42.0,
                    capo=self.capo,
                ).paint(cr, diag_w, diag_h)
                cr.restore()
            else:
                draw_text(
                    cr,
                    "?",
                    card_x + card_w / 2.0,
                    diag_top + diag_h / 2.0,
                    16.0,
                    rgba(scheme["on_surface_variant"], alpha),
                    center=True,
                    weight=700,
                )

        paint_play_line(cr, width, height, g, scheme)
