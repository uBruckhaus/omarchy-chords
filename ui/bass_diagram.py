"""Compact 4-string Bass chord / arpeggio fretboard diagram (port of bass_diagram.dart).

E A D G, standard tuning E1 A1 D2 G2, mirroring the footprint and theming of ChordDiagram and
PianoChordDiagram.
"""

from __future__ import annotations

import math

import cairo
from gi.repository import Gtk

from ui.chord_diagram import chord_name, circle, color_scheme, draw_text, line, measure_text, rgba

#: Standard 4-string bass open string pitch classes (E=4, A=9, D=2, G=7).
BASS_OPEN_PCS = [4, 9, 2, 7]

#: Standard 4-string bass string names (low E to high G).
BASS_STRING_NAMES = ["E", "A", "D", "G"]


class BassChordShape:
    """A playable 4-string bass shape (``frets[0..3]`` for E A D G; -1 muted, 0 open)."""

    def __init__(self, frets, fingers, base_fret: int):
        self.frets = list(frets)
        self.fingers = list(fingers)
        self.base_fret = base_fret

    def readout(self, left_handed: bool = False) -> str:
        """Compact 4-string fret readout (e.g. ``0 2 2 0`` or ``× 3 2 0``)."""
        order = [3, 2, 1, 0] if left_handed else [0, 1, 2, 3]
        return " ".join("×" if self.frets[s] < 0 else f"{self.frets[s]}" for s in order)

    def __eq__(self, other):
        return isinstance(other, BassChordShape) and (self.frets, self.fingers, self.base_fret) == (
            other.frets, other.fingers, other.base_fret)

    def __hash__(self):
        return hash((tuple(self.frets), tuple(self.fingers), self.base_fret))

    def __repr__(self):
        return f"BassChordShape(frets={self.frets}, fingers={self.fingers}, base_fret={self.base_fret})"


def bass_shape_for_chord(chord) -> BassChordShape:
    """An idiomatic, playable 4-string bass grip (max 4-fret span) for ``chord``: the bass note
    (slash bass, else the root) on the lowest active string (E or A, frets 0..7 preferred), the
    upper strings filled with chord tones (5th, 3rd, 7th, octave) in the same hand box, fingers
    1..4 one per fret."""
    root_pc = chord.root.pitch_class
    anchor_pc = chord.bass.pitch_class if chord.bass is not None else root_pc
    pcs = set(chord.pitch_classes)

    # anchor string (0 = E or 1 = A) and fret, low open/first-position grips preferred
    anchor_string = 0
    anchor_fret = (anchor_pc - BASS_OPEN_PCS[0] + 12) % 12
    a_fret = (anchor_pc - BASS_OPEN_PCS[1] + 12) % 12
    if a_fret <= 5 and anchor_fret > 5:
        anchor_string = 1
        anchor_fret = a_fret
    elif a_fret == 0 and anchor_fret > 0:
        anchor_string = 1
        anchor_fret = 0

    # hand box [win_lo, win_hi] (4 frets; open strings allowed when win_lo <= 2)
    win_lo = 1 if anchor_fret == 0 else max(1, anchor_fret - 1)
    win_hi = win_lo + 3
    allow_open = win_lo <= 2

    frets = [-1] * 4
    frets[anchor_string] = anchor_fret
    used = {anchor_pc}

    def priority(pc: int) -> int:
        iv = (pc - root_pc + 12) % 12
        if iv == 7:
            return 0  # 5th
        if iv in (3, 4):
            return 1  # 3rd
        if iv in (10, 11):
            return 2  # 7th
        if iv == 0:
            return 3  # octave root
        if iv in (5, 2):
            return 4  # sus4 / sus2
        return 5

    for s in range(anchor_string + 1, 4):
        chosen = None
        best = 1 << 30
        for pc in pcs:
            f = (pc - BASS_OPEN_PCS[s] + 12) % 12
            if f == 0 and not allow_open:
                f = 12
            if f != 0 and (f < win_lo or f > win_hi):
                if win_lo <= f + 12 <= win_hi:
                    f += 12
                else:
                    continue
            already = 100 if pc in used else 0
            score = already + priority(pc) * 10 + abs(f - anchor_fret)
            if score < best:
                best = score
                chosen = f
        if chosen is not None:
            frets[s] = chosen
            used.add((BASS_OPEN_PCS[s] + chosen) % 12)

    fretted = [f for f in frets if f > 0]
    min_fret = min(fretted) if fretted else 1
    max_fret = max(fretted) if fretted else 1
    base_fret = 1 if max_fret <= 4 else min_fret
    fingers = [0 if f <= 0 else max(1, min(4, f - min_fret + 1)) for f in frets]
    return BassChordShape(frets, fingers, base_fret)


class BassChordPainter:
    """Paints a 4-string bass fretboard with root highlight, open/muted marks, the base fret and
    the string names (E A D G)."""

    FRETS_SHOWN = 4

    def __init__(self, shape: BassChordShape, root_pitch_class: int, scheme: dict, left_handed: bool = False,
                 show_fingers: bool = True, highlight: bool = False, inverse: bool = False,
                 font_family: str | None = None):
        self.shape = shape
        self.root_pitch_class = root_pitch_class
        self.scheme = scheme
        self.left_handed = left_handed
        self.show_fingers = show_fingers
        self.highlight = highlight
        self.inverse = inverse
        self.font_family = font_family

    def paint(self, cr, width: float, height: float) -> None:
        s, shape, inv = self.scheme, self.shape, self.inverse
        grid_col = rgba(s["on_primary"], .72) if inv else rgba(s["on_surface"], .58)
        dot_col = s["on_primary"] if inv else s["on_surface"]
        on_dot_col = s["primary"] if inv else s["surface"]
        root_col = s["on_primary"] if inv else s["primary"]
        label_col = s["on_primary"] if inv else s["on_surface_variant"]

        left_pad = width * 0.24 if shape.base_fret > 1 else width * 0.14
        right_pad = width * 0.12
        top_pad = height * 0.18
        bottom_pad = height * 0.16
        grid_w = max(8.0, width - left_pad - right_pad)
        grid_h = max(8.0, height - top_pad - bottom_pad)
        sx = grid_w / 3.0
        fy = grid_h / self.FRETS_SHOWN

        def string_x(i: int) -> float:
            return left_pad + ((3 - i) if self.left_handed else i) * sx

        # nut or top fret line
        line(cr, left_pad, top_pad, left_pad + grid_w, top_pad, grid_col,
             max(2.2, height * 0.036) if shape.base_fret == 1 else 1.0)
        fret_col = rgba(grid_col, rgba(grid_col)[3] * .75)
        for f in range(1, self.FRETS_SHOWN + 1):
            y = top_pad + f * fy
            line(cr, left_pad, y, left_pad + grid_w, y, fret_col, 1.0)
        # 4 strings, thicker towards low E
        for i in range(4):
            x = string_x(i)
            line(cr, x, top_pad, x, top_pad + grid_h, grid_col, 1.0 + (3 - i) * 0.32)
        if shape.base_fret > 1:
            fs = max(7.5, min(11.5, height * 0.12))
            text = f"{shape.base_fret}fr"
            tw, th = measure_text(text, fs, weight=700, family=self.font_family)
            draw_text(cr, text, max(0.0, left_pad - tw - 3), top_pad + fy * 0.5 - th / 2, fs, label_col, weight=700,
                      family=self.font_family)
        dot_r = max(3.0, min(10.5, min(sx * 0.34, fy * 0.36)))
        mark_r = max(2.2, min(5.2, dot_r * 0.52))
        mark_y = top_pad - mark_r - 3.5
        for i in range(4):
            x = string_x(i)
            fret = shape.frets[i]
            if fret < 0:
                line(cr, x - mark_r, mark_y - mark_r, x + mark_r, mark_y + mark_r, label_col, 1.3, cairo.LINE_CAP_ROUND)
                line(cr, x + mark_r, mark_y - mark_r, x - mark_r, mark_y + mark_r, label_col, 1.3, cairo.LINE_CAP_ROUND)
            elif fret == 0:
                is_root = BASS_OPEN_PCS[i] == self.root_pitch_class
                circle(cr, x, mark_y, mark_r, root_col if is_root else label_col, stroke=1.8 if is_root else 1.3)
            else:
                rel = fret - shape.base_fret + 1
                if 1 <= rel <= self.FRETS_SHOWN:
                    y = top_pad + (rel - 0.5) * fy
                    pc = (BASS_OPEN_PCS[i] + fret) % 12
                    is_root = pc == self.root_pitch_class
                    circle(cr, x, y, dot_r, root_col if is_root else dot_col)
                    if self.show_fingers and shape.fingers[i] > 0 and dot_r >= 5.2:
                        color = s["on_primary"] if (is_root and not inv) else on_dot_col
                        draw_text(cr, f"{shape.fingers[i]}", x, y, max(7.0, min(11.0, dot_r * 1.25)), color,
                                  center=True, weight=700, family=self.font_family)
        # string names underneath (E A D G) when tall enough
        if bottom_pad >= 10:
            fs = max(7.5, min(11.0, height * 0.115))
            for i in range(4):
                tw, _th = measure_text(BASS_STRING_NAMES[i], fs, weight=600, family=self.font_family)
                draw_text(cr, BASS_STRING_NAMES[i], string_x(i) - tw / 2, top_pad + grid_h + 2.5, fs, label_col,
                          weight=600, family=self.font_family)


class BassChordDiagram(Gtk.DrawingArea):
    """The chord's name over a 4-string bass diagram."""

    def __init__(self, chord, *, label: str | None = None, naming=None, width: float = 96, left_handed: bool = False,
                 highlight: bool = False, show_fingers: bool = True, colors: dict | None = None):
        super().__init__()
        self.chord = chord
        self.label = label if label is not None else chord_name(chord, naming)
        self.diagram_width = float(width)
        self.left_handed = left_handed
        self.highlight = highlight
        self.show_fingers = show_fingers
        self.colors = colors
        self.shape = bass_shape_for_chord(chord)
        w, h = self.measure()
        self.set_content_width(int(math.ceil(w)))
        self.set_content_height(int(math.ceil(h)))
        self.set_draw_func(lambda _a, cr, w, h: self.paint(cr, w, h))

    def _label_size(self) -> float:
        return 14.0 if self.diagram_width >= 90 else 12.0

    def measure(self) -> tuple[float, float]:
        grid_w = max(54.0, self.diagram_width)
        h = grid_w * 1.08
        if self.label:
            h += measure_text(self.label, self._label_size(), weight=700)[1] + 2
        return grid_w, h

    def paint(self, cr, width: float, height: float) -> None:
        s = color_scheme(self.colors)
        grid_w = max(54.0, self.diagram_width)
        y = 0.0
        if self.label:
            lh = measure_text(self.label, self._label_size(), weight=700)[1]
            draw_text(cr, self.label, width / 2, lh / 2, self._label_size(),
                      (s.get("primary_text") or s["primary"]) if self.highlight else s["on_surface"], center=True,
                      weight=700, max_width=width)
            y += lh + 2
        cr.save()
        cr.translate((width - grid_w) / 2, y)
        BassChordPainter(self.shape, self.chord.root.pitch_class, s, left_handed=self.left_handed,
                         show_fingers=self.show_fingers, highlight=self.highlight).paint(cr, grid_w, grid_w * 1.08)
        cr.restore()
