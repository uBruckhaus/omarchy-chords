"""Port of the notation math in notation_and_help_test.dart, plus the lane painting."""
import unittest

from tests.ui_sheet.helpers import SCHEME, FakeClock, FakePlayer, count_color, surface, timeline_of

from chords.melody import MelodyNote
from chords.tab import TabMapper
from chords.theory import MusicalKey
from ui.notation_lane import (KeySignature, NotationClef, NotationLanePainter, NoteDurationKind, clef_for_instrument,
                              note_duration_kind, resolve_bar_accidentals, staff_note_for_bass_midi,
                              staff_note_for_concert_midi, staff_note_for_guitar_midi)


class NotationMathTest(unittest.TestCase):
    def test_key_signatures(self):
        self.assertEqual(KeySignature.for_key(None).fifths, 0)
        for key, fifths in [("C", 0), ("Am", 0), ("G", 1), ("Em", 1), ("D", 2), ("F", -1), ("Dm", -1), ("Bb", -2),
                            ("Gm", -2)]:
            self.assertEqual(KeySignature.for_key(MusicalKey.parse(key)).fifths, fifths, key)

    def test_guitar_staff_steps_and_key_signature_accidentals(self):
        em = KeySignature.for_key(MusicalKey.parse("Em"))
        self.assertEqual(staff_note_for_guitar_midi(40, em).step, -7)
        self.assertIsNone(staff_note_for_guitar_midi(40, em).accidental)
        self.assertEqual(staff_note_for_guitar_midi(55, em).step, 2)
        self.assertEqual(staff_note_for_guitar_midi(59, em).step, 4)
        self.assertEqual(staff_note_for_guitar_midi(64, em).step, 7)
        f_sharp = staff_note_for_guitar_midi(66, em)
        self.assertEqual((f_sharp.step, f_sharp.accidental), (8, None))
        f_nat = staff_note_for_guitar_midi(65, em)
        self.assertEqual((f_nat.step, f_nat.accidental), (8, 0))
        c_sharp = staff_note_for_guitar_midi(61, em)
        self.assertEqual((c_sharp.step, c_sharp.accidental), (5, 1))
        dm = KeySignature.for_key(MusicalKey.parse("Dm"))
        bb = staff_note_for_guitar_midi(58, dm)
        self.assertEqual((bb.step, bb.accidental), (4, None))

    def test_duration_kinds(self):
        beat = 0.5
        self.assertEqual(note_duration_kind(2.0, beat), NoteDurationKind.whole)
        self.assertEqual(note_duration_kind(1.0, beat), NoteDurationKind.half)
        self.assertEqual(note_duration_kind(0.5, beat), NoteDurationKind.quarter)
        self.assertEqual(note_duration_kind(0.25, beat), NoteDurationKind.eighth)
        self.assertEqual(note_duration_kind(0.10, beat), NoteDurationKind.sixteenth)

    def test_harmonic_minor_leading_tone(self):
        dm = MusicalKey.parse("Dm")
        c_sharp = staff_note_for_guitar_midi(61, KeySignature.for_key(dm), key=dm)
        self.assertEqual((c_sharp.step, c_sharp.accidental), (5, 1))
        gm = MusicalKey.parse("Gm")
        f_sharp = staff_note_for_guitar_midi(66, KeySignature.for_key(gm), key=gm)
        self.assertEqual((f_sharp.step, f_sharp.accidental), (8, 1))

    def test_bar_scoped_accidentals(self):
        c = KeySignature(0)
        cs, cn = staff_note_for_guitar_midi(61, c), staff_note_for_guitar_midi(60, c)
        self.assertEqual(resolve_bar_accidentals([cs, cs, cn, cs, cn], [0, 0, 0, 1, 2], c), [1, None, 0, 1, None])

    def test_concert_treble_and_bass_clef_steps(self):
        c = KeySignature(0)
        for midi, step in [(55, -5), (62, -1), (69, 3), (76, 7)]:
            self.assertEqual(staff_note_for_concert_midi(midi, c).step, step)
        self.assertEqual(clef_for_instrument("violin"), NotationClef.treble)
        self.assertEqual(clef_for_instrument("saxophone"), NotationClef.treble)
        self.assertEqual(clef_for_instrument("trumpet"), NotationClef.treble)
        self.assertEqual(clef_for_instrument("guitar2"), NotationClef.treble8vb)
        self.assertEqual(clef_for_instrument("bass"), NotationClef.bass8vb)
        for midi, step in [(28, -2), (33, 1), (38, 4), (43, 7)]:
            self.assertEqual(staff_note_for_bass_midi(midi, c).step, step)


class NotationLaneTest(unittest.TestCase):
    def player(self):
        p = FakePlayer(timeline_of(["G", "Em", "C", "D"]), beats=[i * .5 for i in range(16)], t=2.6)
        notes = [MelodyNote(start=2.0, end=2.5, midi=64), MelodyNote(start=2.5, end=3.0, midi=66),
                 MelodyNote(start=3.0, end=4.5, midi=67), MelodyNote(start=4.5, end=4.7, midi=65),
                 MelodyNote(start=5.0, end=5.5, midi=88)]
        p.tab = list(TabMapper.map(notes, drop_out_of_range=True))
        p.in_talk = [False] * len(p.tab)
        p.sounding_key = MusicalKey.parse("Em")
        return p

    def test_paints_the_staff_and_lights_the_sounding_note(self):
        p = self.player()
        painter = NotationLanePainter(FakeClock(p, 2.6), 8.0, SCHEME)
        self.assertEqual(painter.current, 1)
        s, cr = surface(600, 140)
        painter.paint(cr, 600, 140)
        self.assertGreater(count_color(s, SCHEME["primary"], 40), 5, "the lit note in the accent")
        self.assertGreaterEqual(NotationLanePainter.min_height(), 112)

    def test_every_clef_paints(self):
        p = self.player()
        p.melody["keys"] = [MelodyNote(start=1.0, end=2.0, midi=72), MelodyNote(start=2.2, end=2.4, midi=40)]
        for inst in ("all", "keys", "bass", "violin"):
            s, cr = surface(500, 120)
            NotationLanePainter(FakeClock(p, 2.0), 4.0, SCHEME, instrument=inst).paint(cr, 500, 120)

    def test_step_positions(self):
        p = self.player()
        painter = NotationLanePainter(FakeClock(p, 0), 8.0, SCHEME)
        self.assertLess(painter.step_y(8, 140), painter.step_y(0, 140), "higher steps further up")
        self.assertAlmostEqual(painter.step_y(2, 140) - painter.step_y(4, 140), painter._line_gap(140))
        self.assertGreater(painter.gutter_width(140, KeySignature(3)), painter.gutter_width(140, KeySignature(0)))


if __name__ == "__main__":
    unittest.main()
