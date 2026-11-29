"""Port of chord_diagram_test.dart and diagram_voicing_test.dart (+ pixel checks)."""
import unittest

from tests.ui_sheet.helpers import HAS_DISPLAY, SCHEME, close_to, count_color, pixel, surface

from chords.shapes import GuitarShape, GuitarShapes
from chords.theory import Chord
from ui.chord_diagram import (ChordDiagram, ChordDiagramColors, ChordDiagramPainter, DiagramLayout, fret_readout,
                              rgba)

COLORS = ChordDiagramColors(grid="#808080", dot="#000000", on_dot="#ffffff", muted="#808080", label="#808080",
                            root="#0000ff")


class Counting(ChordDiagramPainter):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.lines = self.circles = self.rrects = self.texts = 0

    def _line(self, *a, **k):
        self.lines += 1
        super()._line(*a, **k)

    def _circle(self, *a, **k):
        self.circles += 1
        super()._circle(*a, **k)

    def _rrect(self, *a, **k):
        self.rrects += 1
        super()._rrect(*a, **k)

    def _text(self, *a, **k):
        self.texts += 1
        super()._text(*a, **k)


class LayoutTest(unittest.TestCase):
    def test_low_e_left_mirrored_when_left_handed_dots_on_frets(self):
        shape = GuitarShapes.shape_for(Chord.parse("C"))
        right = DiagramLayout(100, 115, shape)
        left = DiagramLayout(100, 115, shape, left_handed=True)
        self.assertLess(right.string_x(0), right.string_x(5))
        self.assertGreater(left.string_x(0), left.string_x(5))
        for s in range(6):
            self.assertAlmostEqual(left.string_x(s), right.string_x(5 - s))
        # C: the A string's 3rd fret is lower than the B string's 1st fret
        self.assertGreater(right.dot(1)[1], right.dot(4)[1])
        self.assertEqual(len(right.fret_lines), 5)

    def test_barre_chord_high_up_starts_the_window_at_its_fret(self):
        shape = GuitarShapes.shape_for(Chord.parse("C#m"))
        self.assertIsNotNone(shape.barre)
        self.assertGreater(shape.base_fret, 1)
        lay = DiagramLayout(100, 115, shape)
        self.assertGreater(lay.fret_y(shape.base_fret), lay.top)
        self.assertLess(lay.fret_y(shape.base_fret), lay.top + lay.fret_gap)

    def test_dots_pop_in_one_after_another(self):
        self.assertEqual(ChordDiagramPainter.dot_scale(0, 3, 0), 0)
        self.assertEqual(ChordDiagramPainter.dot_scale(2, 3, .2), 0, "the last dot waits")
        self.assertGreater(ChordDiagramPainter.dot_scale(0, 3, .3), ChordDiagramPainter.dot_scale(2, 3, .3))
        for i in range(3):
            self.assertEqual(ChordDiagramPainter.dot_scale(i, 3, 1), 1)
        # a little overshoot on the way
        self.assertTrue(any(ChordDiagramPainter.dot_scale(0, 1, t / 20) > 1 for t in range(20)))

    def test_fret_readout(self):
        shape = GuitarShapes.shape_for(Chord.parse("C"))
        self.assertEqual(fret_readout(shape), "× 3 2 0 1 0")
        self.assertEqual(fret_readout(shape, left_handed=True), "0 1 0 2 3 ×")


class PainterTest(unittest.TestCase):
    def test_strings_frets_dots_and_root_ring(self):
        shape = GuitarShapes.shape_for(Chord.parse("G"))
        s, cr = surface(100, 115)
        p = Counting(shape, COLORS, root=7)
        p.paint(cr, 100, 115)
        # 6 strings + 5 fret lines; G (320003): 3 open strings, 3 dots and one ring on the low-E root
        self.assertEqual(p.lines, 11)
        self.assertEqual(p.circles, 7)
        self.assertEqual(p.texts, 3, "finger numbers in the dots")

    def test_barre_is_a_bar_and_pop_zero_draws_no_dots(self):
        shape = GuitarShapes.shape_for(Chord.parse("F#"))
        self.assertIsNotNone(shape.barre)
        s, cr = surface(100, 115)
        p = Counting(shape, COLORS, root=6)
        p.paint(cr, 100, 115)
        self.assertEqual(p.rrects, 1)
        s, cr = surface(100, 115)
        p = Counting(shape, COLORS, pop=0)
        p.paint(cr, 100, 115)
        self.assertEqual(p.circles, 0)
        self.assertEqual(p.rrects, 0)

    def test_muted_strings_are_crosses(self):
        shape = GuitarShapes.shape_for(Chord.parse("D"))  # xx0232
        s, cr = surface(100, 115)
        p = Counting(shape, COLORS)
        p.paint(cr, 100, 115)
        self.assertEqual(p.lines, 11 + 4, "two crosses of two strokes")

    def test_pixels_dot_where_the_layout_says(self):
        shape = GuitarShapes.shape_for(Chord.parse("C"))
        s, cr = surface(100, 115)
        ChordDiagramPainter(shape, ChordDiagramColors.of(SCHEME), root=0, show_fingers=False).paint(cr, 100, 115)
        x, y = DiagramLayout(100, 115, shape).dot(4)
        self.assertTrue(close_to(pixel(s, int(x), int(y)), SCHEME["on_surface"]))
        # left-handed: the same dot on the mirrored string
        s2, cr2 = surface(100, 115)
        ChordDiagramPainter(shape, ChordDiagramColors.of(SCHEME), left_handed=True, show_fingers=False).paint(cr2, 100, 115)
        x2, _y = DiagramLayout(100, 115, shape, left_handed=True).dot(4)
        self.assertTrue(close_to(pixel(s2, int(x2), int(y)), SCHEME["on_surface"]))
        self.assertNotAlmostEqual(x, x2)

    def test_highlight_uses_the_accent(self):
        shape = GuitarShapes.shape_for(Chord.parse("Am"))
        s, cr = surface(120, 138)
        ChordDiagramPainter(shape, ChordDiagramColors.of(SCHEME, highlight=True)).paint(cr, 120, 138)
        self.assertGreater(count_color(s, SCHEME["primary"]), 20)

    def test_rgba_parsing(self):
        self.assertEqual(rgba("#ff0000"), (1.0, 0.0, 0.0, 1.0))
        self.assertEqual(rgba("#00ff0080")[3], 128 / 255)
        self.assertEqual(rgba((255, 0, 0), .5), (1.0, 0.0, 0.0, .5))


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class WidgetTest(unittest.TestCase):
    def test_many_chords_left_handed_too_without_exceptions(self):
        for left in (False, True):
            for c in ["C", "Am", "F", "Bm", "G7", "Dsus4", "Cadd9", "Ebdim7", "Abaug", "C9"]:
                d = ChordDiagram(Chord.parse(c), left_handed=left, colors=SCHEME)
                w, h = d.measure()
                s, cr = surface(int(w) + 1, int(h) + 1)
                d.paint(cr, w, h)
                self.assertEqual(d.label, c)

    def test_no_shape_is_a_question_mark_with_a_tooltip(self):
        d = ChordDiagram(Chord.parse("C"), shape_of=lambda _c: None, colors=SCHEME)
        self.assertIsNone(d.shape)
        self.assertEqual(d.get_tooltip_text(), "No diagram for this chord")
        s, cr = surface(80, 120)
        d.paint(cr, 80, 120)

    def test_bass_left_out_gets_a_caption(self):
        plain = GuitarShapes.shape_for(Chord.parse("C"))
        omitted = GuitarShape(frets=plain.frets, fingers=plain.fingers, base_fret=plain.base_fret, bass_omitted=True)
        with_caption = ChordDiagram(Chord.parse("C/F#"), shape_of=lambda _c: omitted, colors=SCHEME)
        without = ChordDiagram(Chord.parse("C"), shape_of=lambda _c: plain, colors=SCHEME)
        self.assertTrue(with_caption.bass_omitted)
        self.assertFalse(without.bass_omitted)
        self.assertGreater(with_caption.measure()[1], without.measure()[1])

    def test_size_follows_the_width(self):
        small = ChordDiagram(Chord.parse("G"), width=72)
        big = ChordDiagram(Chord.parse("G"), width=140)
        self.assertGreater(big.get_content_height(), small.get_content_height())
        self.assertGreaterEqual(big.get_content_width(), 140)


if __name__ == "__main__":
    unittest.main()
