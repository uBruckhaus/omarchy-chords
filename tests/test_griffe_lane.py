"""Unit tests for the synchronized Guitar Griffe timeline lane and voicing helpers."""

import unittest

import cairo

from chords.settings import SETTING_DEFAULTS, SettingsStore
from chords.shapes import GuitarShapes
from chords.theory import Chord
from ui.chord_diagram import DARK_SCHEME, ChordDiagramColors, ChordDiagramPainter
from ui.griffe_lane import GriffeLanePainter


class _FakeTimedChord:
    def __init__(self, start, end, chord):
        self.start = start
        self.end = end
        self.chord = chord


class _FakePractice:
    def __init__(self, timeline):
        self.timeline = timeline
        self.beats = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5]
        self.beats_per_bar = 4
        self.beat_phase = 0
        self.loop_a = None
        self.loop_b = None
        self.sections = []

    def index_at(self, t):
        for i, c in enumerate(self.timeline):
            if c.start <= t < c.end:
                return i
        return len(self.timeline) - 1 if self.timeline and t >= self.timeline[-1].end else -1

    def beat_at(self, t):
        best = -1
        for i, b in enumerate(self.beats):
            if b <= t + 1e-6:
                best = i
        return best


class _FakeClock:
    def __init__(self, p, t=1.2, reduced=False):
        self.p = p
        self.t = t
        self.highlight = t
        self.reduced = reduced
        self.loop_preview = None


class GriffeLaneTest(unittest.TestCase):
    def test_voicings_for_returns_open_and_barre(self):
        voicings = GuitarShapes.voicings_for(Chord.parse("G"))
        self.assertGreaterEqual(len(voicings), 2)
        labels = [lbl for lbl, _ in voicings]
        self.assertIn("Open", labels)
        self.assertIn("Barre", labels)

    def test_settings_validates_timeline_griffe(self):
        self.assertTrue(SETTING_DEFAULTS["timeline_griffe"])
        self.assertTrue(SettingsStore.valid("timeline_griffe", True))
        self.assertTrue(SettingsStore.valid("timeline_griffe", False))
        self.assertFalse(SettingsStore.valid("timeline_griffe", "yes"))

    def test_griffe_lane_paints_cleanly_on_cairo_surface(self):
        tl = [
            _FakeTimedChord(0.0, 2.0, Chord.parse("G")),
            _FakeTimedChord(2.0, 4.0, Chord.parse("D")),
            _FakeTimedChord(4.0, 6.0, Chord.parse("Em")),
            _FakeTimedChord(6.0, 8.0, Chord.parse("C")),
        ]
        clock = _FakeClock(_FakePractice(tl), t=1.8)
        painter = GriffeLanePainter(
            clock, 8.0, DARK_SCHEME, scale=1.0, left_handed=False, prefer_open=True, capo=2
        )
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 640, 160)
        cr = cairo.Context(surface)
        painter.paint(cr, 640.0, 160.0)

        # Also test left-handed + Barre mode + reduced motion
        painter_lh = GriffeLanePainter(
            _FakeClock(_FakePractice(tl), t=2.1, reduced=True),
            8.0, DARK_SCHEME, scale=1.0, left_handed=True, prefer_open=False, capo=0,
        )
        painter_lh.paint(cr, 640.0, 160.0)

    def test_chord_diagram_painter_accepts_capo(self):
        shape = GuitarShapes.shape_for(Chord.parse("G"))
        self.assertIsNotNone(shape)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 120, 140)
        cr = cairo.Context(surface)
        ChordDiagramPainter(
            shape, ChordDiagramColors.of(DARK_SCHEME), root=7, capo=3
        ).paint(cr, 120.0, 140.0)


if __name__ == "__main__":
    unittest.main()
