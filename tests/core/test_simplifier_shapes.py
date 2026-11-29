"""Port of simplifier_shapes_test.dart (GuitarShapes table + Simplifier)."""

import unittest

from chords.formats import ChordPro
from chords.shapes import Barre, GuitarShape, GuitarShapes
from chords.simplifier import Simplifier
from chords.song import TimedChord
from chords.theory import Chord, MusicalKey, Note


def span(frets):
    pos = [f for f in frets if f > 0]
    return max(pos) - min(pos)


class GuitarShapesTest(unittest.TestCase):
    def test_open_voicings_sound_only_chord_tones(self):
        entries = list(GuitarShapes.all_open_chords())
        self.assertGreaterEqual(len(entries), 50)
        for chord, shape in entries:
            self.assertEqual(len(shape.frets), 6, f"{chord} frets length")
            self.assertEqual(len(shape.fingers), 6, f"{chord} fingers length")
            self.assertGreaterEqual(shape.base_fret, 1, f"{chord} base_fret")
            sounding = set(shape.sounding_pitch_classes)
            expected = set(chord.pitch_classes)
            self.assertEqual(sounding - expected, set(), f"{chord} {shape.frets} wrong pitch classes")
            expected_bass = (chord.bass or chord.root).pitch_class
            self.assertEqual(shape.bass_pitch_class, expected_bass, f"{chord} {shape.frets} bass mismatch")
            if chord == Chord.parse("C7"):
                self.assertEqual(sounding, set(chord.essential_pitch_classes))
            else:
                self.assertEqual(sounding, expected, f"{chord} {shape.frets} missing tones")

    def test_common_open_chords_have_open_voicings(self):
        names = ["C", "G", "D", "A", "E", "Am", "Em", "Dm", "C7", "G7", "D7", "A7", "E7", "B7", "Cmaj7", "Gmaj7",
                 "Dmaj7", "Amaj7", "Emaj7", "Fmaj7", "Am7", "Em7", "Dm7", "Dsus2", "Dsus4", "Asus2", "Asus4", "Esus4",
                 "Gsus4", "Cadd9", "D/F#", "G/B", "C/G"]
        for name in names:
            shape = GuitarShapes.shape_for(Chord.parse(name), prefer_open=True)
            self.assertIsNotNone(shape, f"{name} should have an open shape")
            self.assertTrue(shape.is_open, f"{name} should be open")

    def test_all_roots_barre_qualities_exact(self):
        roots = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
        suffixes = ["", "m", "7", "m7", "maj7", "sus4", "sus2", "7sus4", "dim", "dim7", "aug", "5", "6", "m6", "9",
                    "m7b5", "7b5", "7#5", "add9"]
        for root in roots:
            for suffix in suffixes:
                symbol = root + suffix
                chord = Chord.parse(symbol)
                shape = GuitarShapes.shape_for(chord, prefer_open=False)
                self.assertIsNotNone(shape, f"missing barre shape for {symbol}")
                self.assertEqual(set(shape.sounding_pitch_classes), set(chord.pitch_classes), symbol)
                self.assertEqual(shape.bass_pitch_class, chord.root.pitch_class, symbol)

    def test_f_and_bm_barres(self):
        f = GuitarShapes.shape_for(Chord.parse("F"))
        self.assertEqual(list(f.frets), [1, 3, 3, 2, 1, 1])
        self.assertEqual(f.barre, Barre(fret=1, from_string=0, to_string_index=5))
        bm = GuitarShapes.shape_for(Chord.parse("Bm"))
        self.assertEqual(list(bm.frets), [-1, 2, 4, 4, 3, 2])
        self.assertEqual(bm.barre, Barre(fret=2, from_string=1, to_string_index=5))

    def test_shape_json_round_trip(self):
        shape = GuitarShapes.shape_for(Chord.parse("F"))
        self.assertEqual(GuitarShape.from_json(shape.to_json()), shape)

    def test_slash_fallback(self):
        chord = Chord.parse("F#m7/C#")
        shape = GuitarShapes.shape_for(chord)
        self.assertEqual(set(shape.sounding_pitch_classes), set(chord.pitch_classes))
        self.assertEqual(shape.bass_pitch_class, Note.parse("C#").pitch_class)
        self.assertEqual(shape.frets[0], -1)
        self.assertEqual(shape.fingers[0], 0)
        self.assertFalse(shape.bass_omitted)

    def test_altered_sevenths_distinct(self):
        c7 = GuitarShapes.shape_for(Chord.parse("C7"), prefer_open=False)
        c7b5 = GuitarShapes.shape_for(Chord.parse("C7b5"))
        c7s5 = GuitarShapes.shape_for(Chord.parse("C7#5"))
        self.assertNotEqual(c7b5, c7)
        self.assertNotEqual(c7s5, c7)
        self.assertEqual(set(c7b5.sounding_pitch_classes), set(Chord.parse("C7b5").pitch_classes))
        self.assertEqual(set(c7s5.sounding_pitch_classes), set(Chord.parse("C7#5").pitch_classes))

    def test_slash_fallback_fingers_span_and_bass_omitted(self):
        c_over_f = GuitarShapes.shape_for(Chord.parse("C/F"))
        self.assertFalse(c_over_f.bass_omitted)
        self.assertEqual(c_over_f.bass_pitch_class, Note.parse("F").pitch_class)
        for s in range(6):
            if c_over_f.frets[s] > 0:
                self.assertIn(c_over_f.fingers[s], range(1, 5), f"string {s}")
            else:
                self.assertEqual(c_over_f.fingers[s], 0)
        self.assertLessEqual(span(c_over_f.frets), 3)
        dm_over_a = GuitarShapes.shape_for(Chord.parse("Dm/A"))
        self.assertFalse(dm_over_a.bass_omitted)
        self.assertEqual(dm_over_a.bass_pitch_class, Note.parse("A").pitch_class)
        self.assertLessEqual(span(dm_over_a.frets), 3)
        self.assertLessEqual(span(GuitarShapes.shape_for(Chord.parse("Eb/D")).frets), 3)
        for sym in ("C#7/D", "D7/Eb"):
            shape = GuitarShapes.shape_for(Chord.parse(sym))
            self.assertTrue(shape.bass_omitted, sym)
            self.assertEqual(GuitarShape.from_json(shape.to_json()), shape)


class SimplifierTest(unittest.TestCase):
    def test_bb_ballad_to_capo3_open(self):
        song = ChordPro.parse("{title: Bb Ballad}\n{key: Bb}\n[Bb]One [Eb]two [F]three [Gm]four\n")
        res = Simplifier.simplify(song)
        self.assertEqual(res.capo, 3)
        self.assertEqual(res.shift, -3)
        self.assertLess(res.after_score, res.before_score)
        self.assertEqual(res.song.capo, 3)
        self.assertEqual(res.song.key, MusicalKey.parse("Bb"))
        self.assertEqual(res.song.played_key, MusicalKey.parse("G"))
        self.assertEqual([str(c) for c in res.song.all_chords], ["G", "C", "D", "Em"])
        for a, b in zip(song.all_chords, res.song.all_chords):
            self.assertEqual((b.root.pitch_class + res.capo) % 12, (a.root.pitch_class + song.capo) % 12)
        data = res.to_json()
        self.assertEqual(set(data), {"capo", "shift", "before_score", "after_score", "song"})

    def test_easy_song_stays(self):
        res = Simplifier.simplify(ChordPro.parse("[G]Easy [C]open [D]chords [Em]here"))
        self.assertEqual((res.capo, res.shift), (0, 0))
        self.assertEqual(res.after_score, res.before_score)

    def test_existing_capo_keeps_sounding_key(self):
        song = ChordPro.parse("{key: G}\n{capo: 2}\n[F]One [Bb]two [C]three\n")
        self.assertEqual(song.played_key, MusicalKey.parse("F"))
        res = Simplifier.simplify(song)
        self.assertEqual((res.capo, res.shift), (0, 2))
        self.assertEqual(res.song.key, MusicalKey.parse("G"))
        self.assertEqual(res.song.played_key, MusicalKey.parse("G"))
        self.assertEqual([str(c) for c in res.song.all_chords], ["G", "C", "D"])

    def test_never_harder_than_unchanged(self):
        high = ChordPro.parse("{key: E}\n{capo: 9}\n[G]One [C]two [D]three [Em]four\n")
        res = Simplifier.simplify(high)
        self.assertEqual((res.capo, res.shift), (9, 0))
        self.assertLessEqual(res.after_score, res.before_score)
        self.assertEqual(res.song.key, MusicalKey.parse("E"))
        self.assertEqual(res.song.played_key, MusicalKey.parse("G"))

        gd = " ".join(["[G] [D]"] * 19)
        slash = ChordPro.parse("{capo: 2}\n" + gd + " [G/B] [G/B]")
        res2 = Simplifier.simplify(slash)
        self.assertAlmostEqual(res2.before_score, 1.525, delta=1e-6)
        self.assertLessEqual(res2.after_score, res2.before_score)
        self.assertEqual(res2.capo, 2)

    def test_reduce(self):
        song = ChordPro.parse("[Cmaj7]One [Gsus4]two [Em7]three [D/F#]four [A9]five")
        res = Simplifier.simplify(song, reduce=True)
        self.assertEqual([str(c) for c in res.song.all_chords], ["C", "G", "Em", "D", "A7"])
        self.assertLess(res.after_score, res.before_score)

    def test_free_transposition(self):
        res = Simplifier.simplify(ChordPro.parse("[Bb]One [Eb]two [F]three [Gm]four"), keep_sounding_key=False)
        self.assertEqual(res.capo, 0)
        self.assertLess(res.after_score, res.before_score)
        self.assertTrue(all(Simplifier.chord_difficulty(c) <= 1.0 for c in res.song.all_chords))

    def test_max_capo_range(self):
        with self.assertRaises(ValueError):
            Simplifier.simplify(ChordPro.parse("[G]x"), max_capo=13)

    def test_from_timeline_bars_and_no_chord(self):
        beats = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]
        timeline = [
            TimedChord(start=0.0, end=1.0, label="G"), TimedChord(start=1.0, end=2.0, label="D"),
            TimedChord(start=2.0, end=4.0, label="Em"), TimedChord(start=4.0, end=4.5, label="N"),
            TimedChord(start=4.5, end=6.0, label="C"),
        ]
        song = Simplifier.from_timeline(timeline, beats, title="Detected Track", key=MusicalKey.parse("G"), tempo=120.0)
        self.assertEqual(song.title, "Detected Track")
        self.assertEqual(list(song.timeline), timeline)
        self.assertEqual(len(song.sections), 1)
        lines = song.sections[0].lines
        self.assertEqual(len(lines), 3)
        self.assertEqual([str(c.chord) for c in lines[0].chords], ["G", "D"])
        self.assertEqual([c.offset for c in lines[0].chords], [0, 5])
        self.assertEqual([str(c.chord) for c in lines[1].chords], ["Em"])
        self.assertEqual([str(c.chord) for c in lines[2].chords], ["C"])

    def test_from_timeline_pickup_bar(self):
        timeline = [TimedChord(start=0.0, end=1.0, label="G"), TimedChord(start=1.0, end=3.0, label="C"),
                    TimedChord(start=3.0, end=5.0, label="D")]
        song = Simplifier.from_timeline(timeline, [1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5], downbeats=[1.0, 3.0])
        lines = song.sections[0].lines
        self.assertEqual(len(lines), 3)
        self.assertEqual([[str(c.chord) for c in l.chords] for l in lines], [["G"], ["C"], ["D"]])

    def test_from_timeline_empty(self):
        song = Simplifier.from_timeline([], [])
        self.assertEqual(song.sections, ())
        self.assertEqual(song.timeline, ())


if __name__ == "__main__":
    unittest.main()
