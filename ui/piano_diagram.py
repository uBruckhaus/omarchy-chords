"""Compact 2-octave Piano / Keys chord diagram (port of piano_diagram.dart).

Vector white + black keys, chord tones lit, the root marked with a crisp dot, and the spelled
note names underneath.
"""

from __future__ import annotations

import math

from gi.repository import Gtk

from ui.chord_diagram import (chord_name, circle, color_scheme, draw_text, is_dark, measure_text,
                              rgba, rounded_rect, set_color)


def piano_keys_for_chord(chord) -> list[int]:
    """Ordered MIDI-offset keys (``0..23``, ``0 = C``, ``12 = C`` an octave up) for ``chord``: the
    bass/root first in the lower octave, the chord tones stacked above it."""
    root_pc = chord.root.pitch_class
    pcs = chord.pitch_classes
    keys: list[int] = []
    bass_pc = chord.bass.pitch_class if chord.bass is not None else None
    if bass_pc is not None and bass_pc != root_pc:
        keys.append(bass_pc)
    root_key = root_pc + 12 if (bass_pc is not None and bass_pc > root_pc) else root_pc
    keys.append(root_key)
    rest = [pc for pc in pcs if pc != root_pc and pc != bass_pc]
    for pc in rest:
        k = pc
        while k <= root_key:
            k += 12
        if k < 24 and k not in keys:
            keys.append(k)
    keys.sort()
    return keys


def piano_notes_readout(chord, naming=None) -> str:
    """Spelled chord tones (root first, e.g. ``E · G · B``) in the chosen ``naming``."""
    from chords.theory import Note
    prefer_flat = chord.root.prefer_flat
    root_pc = chord.root.pitch_class
    ordered = [root_pc]
    rest = sorted((pc - root_pc + 12) % 12 for pc in chord.pitch_classes if pc != root_pc)
    for interval in rest:
        ordered.append((root_pc + interval) % 12)
    out = []
    for pc in ordered:
        n = Note(pc, prefer_flat=prefer_flat)
        out.append(n.spell(naming=naming) if naming is not None else n.spell())
    return " · ".join(out)


class PianoChordPainter:
    """Paints a crisp 2-octave (14 white keys, 10 black keys) keyboard highlighting ``keys``."""

    WHITE_PCS = [0, 2, 4, 5, 7, 9, 11]
    # black key pitch classes and their left offset in white-key widths within one octave
    BLACK_SPECS = [(1, 0.65), (3, 1.65), (6, 3.65), (8, 4.65), (10, 5.65)]

    def __init__(self, keys, root_pitch_class: int, scheme: dict, highlight: bool = False):
        self.keys = list(keys)
        self.root_pitch_class = root_pitch_class
        self.scheme = scheme
        self.highlight = highlight

    def paint(self, cr, width: float, height: float) -> None:
        s = self.scheme
        active = set(self.keys)
        dark = is_dark(s)
        white_fill = "#eae5dc" if dark else "#fcfbf8"
        black_fill = "#1f1d1b" if dark else "#232120"
        border = rgba(s["outline"], .65)
        w_key = width / 14.0
        cr.save()
        rounded_rect(cr, 0, 0, width, height, 4)
        cr.clip()
        # 14 white keys across 2 octaves
        for octave in range(2):
            for i, pc in enumerate(self.WHITE_PCS):
                key = octave * 12 + pc
                x = (octave * 7 + i) * w_key
                on = key in active
                is_root = on and pc == self.root_pitch_class
                cr.rectangle(x, 0, w_key, height)
                set_color(cr, rgba(s["primary"], .95 if is_root else .72) if on else white_fill)
                cr.fill()
                cr.rectangle(x, 0, w_key, height)
                set_color(cr, border)
                cr.set_line_width(0.9)
                cr.stroke()
                if on:
                    dot_r = min(w_key * 0.24, 3.2)
                    cy = height - dot_r * 2.2
                    if is_root:
                        circle(cr, x + w_key / 2, cy, dot_r * 1.15, s["on_primary"])
                    else:
                        circle(cr, x + w_key / 2, cy, dot_r * 0.85, rgba(s["on_primary"], .78))
        # 10 black keys on top
        b_w = w_key * 0.68
        b_h = height * 0.60
        for octave in range(2):
            for pc, slot in self.BLACK_SPECS:
                key = octave * 12 + pc
                x = (octave * 7 + slot) * w_key
                on = key in active
                is_root = on and pc == self.root_pitch_class
                self._black(cr, x, b_w, b_h, s["primary"] if on else black_fill)
                cr.fill()
                self._black(cr, x, b_w, b_h, None)
                set_color(cr, rgba(s["on_primary"], .6) if on else (0, 0, 0, .54))
                cr.set_line_width(0.8)
                cr.stroke()
                if on:
                    dot_r = min(b_w * 0.28, 2.5)
                    circle(cr, x + b_w / 2, b_h - dot_r * 2.1, dot_r * 1.15 if is_root else dot_r * 0.8, s["on_primary"])
        cr.restore()
        rounded_rect(cr, 0.5, 0.5, width - 1, height - 1, 4)
        set_color(cr, s["primary"] if self.highlight else s["outline_variant"])
        cr.set_line_width(1.3 if self.highlight else 1.0)
        cr.stroke()

    @staticmethod
    def _black(cr, x, w, h, color):
        # the rounded bottom corners never larger than the key (narrow lanes and rings: < 82 px)
        r = max(0.0, min(2.0, w / 2, h))
        cr.new_path()
        cr.move_to(x, 0)
        cr.line_to(x + w, 0)
        cr.line_to(x + w, h - r)
        cr.arc(x + w - r, h - r, r, 0, math.pi / 2)
        cr.line_to(x + r, h)
        cr.arc(x + r, h - r, r, math.pi / 2, math.pi)
        cr.close_path()
        if color is not None:
            set_color(cr, color)


def keyboard_size(width: float) -> tuple[float, float]:
    kb_w = max(68.0, width)
    return kb_w, max(32.0, min(74.0, kb_w * 0.44))


class PianoChordDiagram(Gtk.DrawingArea):
    """The chord's name, a 2-octave keyboard and the spelled notes (ChordDiagram's footprint)."""

    def __init__(self, chord, *, label: str | None = None, naming=None, width: float = 112,
                 highlight: bool = False, show_notes: bool = True, colors: dict | None = None):
        super().__init__()
        self.chord = chord
        self.label = label if label is not None else chord_name(chord, naming)
        self.naming = naming
        self.diagram_width = float(width)
        self.highlight = highlight
        self.show_notes = show_notes
        self.colors = colors
        self.keys = piano_keys_for_chord(chord)
        try:
            self.notes = piano_notes_readout(chord, naming)
        except Exception:
            self.notes = ""
        w, h = self.measure()
        self.set_content_width(int(math.ceil(w)))
        self.set_content_height(int(math.ceil(h)))
        self.set_draw_func(lambda _a, cr, w, h: self.paint(cr, w, h))

    def _label_size(self) -> float:
        return 14.0 if self.diagram_width >= 100 else 12.0

    def measure(self) -> tuple[float, float]:
        kb_w, kb_h = keyboard_size(self.diagram_width)
        h = kb_h
        if self.label:
            h += measure_text(self.label, self._label_size(), weight=700)[1] + 4
        if self.show_notes:
            h += 3 + measure_text(self.notes or " ", 11)[1]
        return kb_w, h

    def paint(self, cr, width: float, height: float) -> None:
        s = color_scheme(self.colors)
        kb_w, kb_h = keyboard_size(self.diagram_width)
        x0 = (width - kb_w) / 2
        y = 0.0
        if self.label:
            lh = measure_text(self.label, self._label_size(), weight=700)[1]
            draw_text(cr, self.label, width / 2, lh / 2, self._label_size(),
                      (s.get("primary_text") or s["primary"]) if self.highlight else s["on_surface"], center=True,
                      weight=700, max_width=width)
            y += lh + 4
        cr.save()
        cr.translate(x0, y)
        PianoChordPainter(self.keys, self.chord.root.pitch_class, s, highlight=self.highlight).paint(cr, kb_w, kb_h)
        cr.restore()
        if self.show_notes:
            nh = measure_text(self.notes or " ", 11)[1]
            draw_text(cr, self.notes, width / 2, y + kb_h + 3 + nh / 2, 11, s["on_surface_variant"], center=True,
                      max_width=width)
