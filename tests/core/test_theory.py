"""Port of packages/maprisma_chords_core/test/theory_test.dart."""

import unittest

from chords.theory import Chord, ChordQuality, KeyMode, MusicalKey, Note, NoteNaming


class NoteTest(unittest.TestCase):
    def test_parses_sharps_flats_unicode_and_enharmonics(self):
        self.assertEqual(Note.parse("C").pitch_class, 0)
        self.assertEqual(Note.parse("C#").pitch_class, 1)
        self.assertEqual(Note.parse("Db").pitch_class, 1)
        self.assertEqual(Note.parse("F♯").name, "F#")
        self.assertEqual(Note.parse("B♭").name, "Bb")
        self.assertEqual(Note.parse("Cb").pitch_class, 11)
        self.assertEqual(Note.parse("E#").pitch_class, 5)
        self.assertEqual(Note.parse("B#").pitch_class, 0)
        self.assertEqual(Note.parse("Fb").pitch_class, 4)
        self.assertEqual(Note.parse("H"), Note.parse("B"))
        self.assertIsNone(Note.try_parse("X"))
        self.assertIsNone(Note.try_parse(""))
        self.assertIsNone(Note.try_parse("C#b"))
        with self.assertRaises(ValueError):
            Note.parse("X")

    def test_arithmetic_enharmonic_and_natural_equality(self):
        c_sharp, d_flat = Note.parse("C#"), Note.parse("Db")
        self.assertTrue(c_sharp.is_enharmonic(d_flat))
        self.assertNotEqual(c_sharp, d_flat)
        self.assertEqual(Note(0, prefer_flat=True), Note(0, prefer_flat=False))
        self.assertEqual(Note.parse("G").transpose(5), Note.parse("C"))
        self.assertEqual(Note.parse("C").transpose(-1), Note.parse("B"))
        self.assertEqual(Note.parse("C").interval_to(Note.parse("G")), 7)
        self.assertEqual(Note.parse("G").interval_to(Note.parse("C")), 5)

    def test_spells_standard_german_solfege(self):
        self.assertEqual(Note.parse("B").spell(naming=NoteNaming.german), "H")
        self.assertEqual(Note.parse("Bb").spell(naming=NoteNaming.german), "B")
        self.assertEqual(Note.parse("F#").spell(naming=NoteNaming.solfege), "Fa#")
        self.assertEqual(Note.parse("Bb").spell(naming=NoteNaming.solfege), "Sib")


class MusicalKeyTest(unittest.TestCase):
    def test_parses_and_flat_preference(self):
        self.assertEqual(MusicalKey.parse("G"), MusicalKey(Note.parse("G"), KeyMode.major))
        self.assertEqual(MusicalKey.parse("Em"), MusicalKey(Note.parse("E"), KeyMode.minor))
        self.assertEqual(MusicalKey.parse("F# minor"), MusicalKey(Note.parse("F#"), KeyMode.minor))
        self.assertEqual(MusicalKey.parse("Bb major"), MusicalKey(Note.parse("Bb"), KeyMode.major))
        for text, flats in [("G", False), ("D", False), ("F", True), ("Bb", True), ("Dm", True), ("Em", False),
                            ("F#m", False), ("Gb", True), ("F#", False)]:
            self.assertEqual(MusicalKey.parse(text).prefers_flats, flats, text)

    def test_transposes_canonically(self):
        self.assertEqual(str(MusicalKey.parse("C").transpose(5)), "F")
        self.assertEqual(str(MusicalKey.parse("C").transpose(10)), "Bb")
        self.assertEqual(str(MusicalKey.parse("G").transpose(1)), "Ab")
        self.assertEqual(str(MusicalKey.parse("Am").transpose(4)), "C#m")
        self.assertEqual(str(MusicalKey.parse("Em").transpose(3)), "Gm")

    def test_json_round_trip(self):
        k = MusicalKey.parse("F#m")
        self.assertEqual(k.to_json(), {"root": "F#", "mode": "minor"})
        self.assertEqual(MusicalKey.from_json(k.to_json()), k)
        self.assertEqual(MusicalKey.from_json("Bb"), MusicalKey.parse("Bb"))
        with self.assertRaises(ValueError):
            MusicalKey.from_json({"root": "C", "mode": "lydian"})


class ChordTest(unittest.TestCase):
    def test_parses_complex_symbols(self):
        c = Chord.parse("F#m7/C#")
        self.assertEqual(c.root, Note.parse("F#"))
        self.assertEqual(c.quality, ChordQuality.minor)
        self.assertEqual(list(c.extensions), ["7"])
        self.assertEqual(c.bass, Note.parse("C#"))
        self.assertEqual(str(c), "F#m7/C#")
        cases = {
            "C": {0, 4, 7}, "Cm": {0, 3, 7}, "Cdim": {0, 3, 6}, "C°7": {0, 3, 6, 9}, "Caug": {0, 4, 8},
            "Csus2": {0, 2, 7}, "Csus4": {0, 5, 7}, "C5": {0, 7}, "Cmaj7": {0, 4, 7, 11}, "C7": {0, 4, 7, 10},
            "Cm7b5": {0, 3, 6, 10}, "Cø7": {0, 3, 6, 10}, "Cadd9": {0, 4, 7, 2}, "C6/9": {0, 4, 7, 9, 2},
            "G7sus4": {7, 0, 2, 5}, "D/F#": {2, 6, 9}, "C/B": {0, 4, 7, 11},
        }
        for symbol, pcs in cases.items():
            self.assertEqual(Chord.parse(symbol).pitch_classes, pcs, symbol)
        self.assertEqual(Chord.parse("C6/9/G").bass, Note.parse("G"))

    def test_round_trips_str_through_parse(self):
        for s in ["C", "Am", "F#m7/C#", "Bbmaj7", "Gsus4", "Dsus2", "E7sus4", "Cadd9", "Cm7b5", "Ddim7", "Eaug",
                  "A5", "C6/9", "D/F#", "G9"]:
            parsed = Chord.parse(s)
            self.assertEqual(Chord.parse(str(parsed)), parsed, s)

    def test_rejects_non_chords(self):
        for bad in ["", "   ", "Hello", "the", "X", "G/", "Cmajor7x", "123", "Am()"]:
            self.assertIsNone(Chord.try_parse(bad), bad)

    def test_cm_maj7_c7_minus5_german_and_key_cm(self):
        cm_maj7 = Chord.parse("CmMaj7")
        self.assertEqual(cm_maj7.quality, ChordQuality.minor)
        self.assertEqual(list(cm_maj7.extensions), ["maj7"])
        self.assertEqual(cm_maj7.pitch_classes, {0, 3, 7, 11})
        c7b5 = Chord.parse("C7-5")
        self.assertEqual(c7b5, Chord.parse("C7b5"))
        self.assertEqual(c7b5.pitch_classes, {0, 4, 6, 10})
        cm7b5 = Chord.parse("Cm7-5")
        self.assertEqual(cm7b5, Chord.parse("Cm7b5"))
        self.assertEqual(cm7b5.pitch_classes, {0, 3, 6, 10})
        self.assertEqual(Note.parse("H"), Note.parse("B"))
        self.assertEqual(Chord.parse("Hm7"), Chord.parse("Bm7"))
        self.assertEqual(Chord.parse("D/H"), Chord.parse("D/B"))
        self.assertEqual(Note.parse("B"), Note(11))
        self.assertEqual(Note.parse("B", naming=NoteNaming.german), Note.parse("Bb"))
        self.assertEqual(Chord.parse("Bm", naming=NoteNaming.german), Chord.parse("Bbm"))
        self.assertEqual(Chord.parse("Hm", naming=NoteNaming.german), Chord.parse("Bm"))
        self.assertEqual(MusicalKey.parse("CM"), MusicalKey(Note.parse("C"), KeyMode.major))
        self.assertEqual(MusicalKey.parse("Cm"), MusicalKey(Note.parse("C"), KeyMode.minor))
        self.assertEqual(MusicalKey.parse("Hm"), MusicalKey(Note.parse("B"), KeyMode.minor))

    def test_spells_functionally_in_key_and_without(self):
        def t(sym, n, key=None):
            return str(Chord.parse(sym).transpose(n, key=MusicalKey.parse(key) if key else None))
        self.assertEqual(t("A/C#", 0, "Dm"), "A/C#")
        self.assertEqual(t("G#dim", 5, "Dm"), "C#dim")
        self.assertEqual(t("F#dim", 0, "Gm"), "F#dim")
        self.assertEqual(t("D/F#", 0, "F"), "D/F#")
        self.assertEqual(t("Bb", 0, "G"), "Bb")
        self.assertEqual(t("D/C", -2), "C/Bb")
        self.assertEqual(t("C/F", 5), "F/Bb")
        self.assertEqual(t("Dm/G", 3), "Fm/Bb")
        self.assertEqual(t("C7/F", 5), "F7/Bb")
        self.assertEqual(t("D/G", 3), "F/Bb")

    def test_song_transpose_uses_functional_spelling(self):
        from chords.formats import ChordPro  # fork B's module
        song = ChordPro.parse("{key: Am}\n[Am] [G#dim] [E/G#]")
        transposed = song.transpose(5)
        self.assertEqual(transposed.key, MusicalKey.parse("Dm"))
        self.assertEqual([str(c) for c in transposed.all_chords], ["Dm", "C#dim", "A/C#"])

    def test_half_diminished_reduces_to_dim(self):
        self.assertEqual(Chord.parse("Cm7b5").reduce(), Chord.parse("Cdim"))
        self.assertEqual(Chord.parse("Cø7").reduce(), Chord.parse("Cdim"))

    def test_transposes_with_key_spelling(self):
        sharp_key, flat_key = MusicalKey.parse("A"), MusicalKey.parse("Bb")
        self.assertEqual(str(Chord.parse("Em").transpose(2, key=sharp_key)), "F#m")
        self.assertEqual(str(Chord.parse("Em").transpose(2, key=flat_key)), "Gbm")
        self.assertEqual(str(Chord.parse("Bb").transpose(-3, key=MusicalKey.parse("G"))), "G")
        self.assertEqual(str(Chord.parse("D/F#").transpose(2, key=MusicalKey.parse("E"))), "E/G#")
        self.assertEqual(str(Chord.parse("G").transpose(3, key=flat_key)), "Bb")

    def test_reduces_for_beginners(self):
        for sym, want in [("Cmaj7", "C"), ("Gsus4", "G"), ("Dsus2", "D"), ("Em7", "Em"), ("D/F#", "D"),
                          ("F#m7/C#", "F#m"), ("G9", "G7"), ("A13", "A7"), ("Cmaj9", "C"), ("Dm11", "Dm"),
                          ("Cadd9", "C"), ("G7", "G7")]:
            self.assertEqual(str(Chord.parse(sym).reduce()), want, sym)


if __name__ == "__main__":
    unittest.main()
