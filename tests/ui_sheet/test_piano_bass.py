"""Piano and bass diagrams (notation_and_help_test.dart's piano part, bass shapes, painters)."""
import unittest

from tests.ui_sheet.helpers import HAS_DISPLAY, SCHEME, count_color, pixel, close_to, surface

from chords.theory import Chord, NoteNaming
from ui.bass_diagram import BASS_OPEN_PCS, BassChordDiagram, BassChordPainter, bass_shape_for_chord
from ui.piano_diagram import PianoChordDiagram, PianoChordPainter, keyboard_size, piano_keys_for_chord, piano_notes_readout


class PianoTest(unittest.TestCase):
    def test_keys_and_readout_spell_triads_and_sevenths(self):
        c = Chord.parse("C")
        self.assertEqual(piano_keys_for_chord(c), [0, 4, 7])
        self.assertEqual(piano_notes_readout(c, NoteNaming.standard), "C · E · G")
        am = Chord.parse("Am")
        self.assertEqual(piano_keys_for_chord(am), [9, 12, 16])
        self.assertEqual(piano_notes_readout(am, NoteNaming.standard), "A · C · E")
        self.assertEqual(piano_keys_for_chord(Chord.parse("G7")), [7, 11, 14, 17])

    def test_slash_bass_first_and_note_names(self):
        keys = piano_keys_for_chord(Chord.parse("C/G"))
        self.assertEqual(keys[0], 7, "the bass G below")
        self.assertIn(12, keys)
        self.assertEqual(piano_notes_readout(Chord.parse("Bb"), NoteNaming.german), "B · D · F")
        self.assertTrue(piano_notes_readout(Chord.parse("F#m"), NoteNaming.solfege).startswith("Fa#"))

    def test_lit_keys_in_the_accent(self):
        w, h = 140, 60
        s, cr = surface(w, h)
        PianoChordPainter([0, 4, 7], 0, SCHEME).paint(cr, w, h)
        wkey = w / 14
        # E (white key 2) lit, D (white key 1) not: sample low on the keys, below the black keys
        self.assertTrue(close_to(pixel(s, int(wkey * 2.5), int(h * .8 - 8)), SCHEME["primary"], 70))
        self.assertFalse(close_to(pixel(s, int(wkey * 1.5), int(h * .8)), SCHEME["primary"], 70))
        self.assertEqual(keyboard_size(10), (68.0, 32.0))
        self.assertEqual(keyboard_size(300)[1], 74.0)


class BassTest(unittest.TestCase):
    def test_e_major_on_the_open_e(self):
        shape = bass_shape_for_chord(Chord.parse("E"))
        self.assertEqual(shape.frets[0], 0)
        self.assertEqual(shape.base_fret, 1)
        for s, f in enumerate(shape.frets):
            if f >= 0:
                self.assertIn((BASS_OPEN_PCS[s] + f) % 12, Chord.parse("E").pitch_classes)

    def test_every_note_is_a_chord_tone_within_four_frets(self):
        for name in ["C", "G", "D", "A", "Em", "Am", "F", "Bb", "C#m", "G7", "Dsus4", "Cmaj7"]:
            c = Chord.parse(name)
            shape = bass_shape_for_chord(c)
            fretted = [f for f in shape.frets if f > 0]
            if fretted:
                self.assertLessEqual(max(fretted) - min(fretted), 3, name)
            for s, f in enumerate(shape.frets):
                if f >= 0:
                    self.assertIn((BASS_OPEN_PCS[s] + f) % 12, c.pitch_classes, name)
            for f, finger in zip(shape.frets, shape.fingers):
                self.assertEqual(finger == 0, f <= 0, name)

    def test_slash_bass_is_the_anchor(self):
        shape = bass_shape_for_chord(Chord.parse("C/G"))
        low = next(s for s, f in enumerate(shape.frets) if f >= 0)
        self.assertEqual((BASS_OPEN_PCS[low] + shape.frets[low]) % 12, 7)

    def test_readout_mirrors_left_handed(self):
        shape = bass_shape_for_chord(Chord.parse("A"))
        self.assertEqual(shape.readout(left_handed=True).split(), list(reversed(shape.readout().split())))

    def test_painter_root_dot_in_the_accent(self):
        c = Chord.parse("C")
        s, cr = surface(108, 117)
        BassChordPainter(bass_shape_for_chord(c), c.root.pitch_class, SCHEME).paint(cr, 108, 117)
        self.assertGreater(count_color(s, SCHEME["primary"]), 5)
        s2, cr2 = surface(108, 117)
        BassChordPainter(bass_shape_for_chord(c), c.root.pitch_class, SCHEME, inverse=True).paint(cr2, 108, 117)
        self.assertGreater(count_color(s2, SCHEME["on_primary"]), 5)


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class WidgetTest(unittest.TestCase):
    def test_widgets_measure_and_paint(self):
        for chord in ["C", "F#m", "Bb7", "D/F#"]:
            for d in (PianoChordDiagram(Chord.parse(chord), width=124, colors=SCHEME),
                      BassChordDiagram(Chord.parse(chord), width=96, colors=SCHEME, left_handed=True)):
                w, h = d.measure()
                self.assertGreater(h, 30)
                s, cr = surface(int(w) + 1, int(h) + 1)
                d.paint(cr, w, h)
        p = PianoChordDiagram(Chord.parse("C"), show_notes=False)
        q = PianoChordDiagram(Chord.parse("C"))
        self.assertLess(p.measure()[1], q.measure()[1])


if __name__ == "__main__":
    unittest.main()
