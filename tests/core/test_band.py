"""Port of packages/maprisma_chords_core/test/band_test.dart (model parts).

Not ported here: the ChordsAi helperOverride test (AI area, tests/core/test_ai.py) and the
FakeEngine / EngineClient band tests (engine client area)."""

import unittest

from chords.band import (BandAnalysis, BassNote, DrumHit, DrumKind, map_bass_tab, map_violin_notes,
                         standard_bass_tuning)
from chords.melody import Melody, MelodyNote, MelodySection, MelodySectionKind
from chords.theory import MusicalKey


def _band():
    return BandAnalysis(
        is_band=True,
        instruments=["chords", "solo", "bass", "drums"],
        bass=[BassNote(start=0.5, end=1.0, midi=40, velocity=0.82, confidence=0.76),
              BassNote(start=1.0, end=1.5, midi=33, velocity=0.74, confidence=0.81)],
        drums=[DrumHit(time=0.5, kind=DrumKind.kick, velocity=0.9),
               DrumHit(time=0.75, kind=DrumKind.hat, velocity=0.5),
               DrumHit(time=1.0, kind=DrumKind.snare, velocity=0.85)],
    )


class BandModelTest(unittest.TestCase):
    def test_round_trip(self):
        band = _band()
        parsed = BandAnalysis.from_json(band.to_json())
        self.assertEqual(parsed, band)
        self.assertEqual(hash(parsed), hash(band))
        self.assertTrue(parsed.has_bass)
        self.assertTrue(parsed.has_drums)
        self.assertEqual(band.to_json()["drums"][0], {"time": 0.5, "kind": "kick", "velocity": 0.9})
        self.assertFalse(BandAnalysis.empty.has_bass)

    def test_round_trip_inside_analysis_result(self):
        from chords.song import AnalysisResult, DetectedKey, TimedChord
        band = _band()
        analysis = AnalysisResult(key=DetectedKey(key=MusicalKey.parse("Em"), confidence=0.85), tempo_bpm=120,
                                  chords=[TimedChord(start=0, end=2, label="Em", confidence=0.9)],
                                  melody=Melody.empty, band=band)
        rt = AnalysisResult.from_json(analysis.to_json())
        self.assertEqual(rt, analysis)
        self.assertEqual(rt.band, band)

    def test_rejects_invalid(self):
        with self.assertRaises(ValueError):
            BassNote(start=2, end=1, midi=40)
        with self.assertRaises(ValueError):
            BassNote(start=0, end=1, midi=128)
        with self.assertRaises(ValueError):
            BassNote(start=0, end=1, midi=40, velocity=1.5)
        for fn, payload in [(BassNote.from_json, {"start": 0, "end": 1, "midi": "40"}),
                            (DrumHit.from_json, {"time": 0.5, "kind": "cowbell"}),
                            (BandAnalysis.from_json, {"is_band": "yes"}),
                            (BandAnalysis.from_json, {"instruments": [123]})]:
            with self.assertRaises(ValueError):
                fn(payload)

    def test_map_bass_tab(self):
        notes = [BassNote(start=0.0, end=0.5, midi=28), BassNote(start=0.5, end=1.0, midi=33),
                 BassNote(start=1.0, end=1.5, midi=35), BassNote(start=1.5, end=2.0, midi=40)]
        tab = map_bass_tab(notes)
        self.assertEqual([(t.string, t.fret) for t in tab], [(0, 0), (1, 0), (1, 2), (2, 2)])
        up2 = map_bass_tab([BassNote(start=0, end=0.5, midi=28)], transpose=2)
        self.assertEqual([(t.string, t.fret) for t in up2], [(0, 2)])
        self.assertEqual(standard_bass_tuning, (28, 33, 38, 43))

    def test_melody_per_instrument_and_violin(self):
        mel = Melody(
            instruments=["guitar1", "guitar2", "violin", "saxophone", "trumpet"],
            notes=[MelodyNote(start=0.0, end=0.5, midi=64, instrument="guitar1"),
                   MelodyNote(start=1.0, end=1.5, midi=67, instrument="guitar2"),
                   MelodyNote(start=2.0, end=2.5, midi=76, instrument="violin"),
                   MelodyNote(start=3.0, end=3.5, midi=62, instrument="saxophone"),
                   MelodyNote(start=4.0, end=4.5, midi=72, instrument="trumpet")],
            sections=[MelodySection(start=0.0, end=2.0, kind=MelodySectionKind.solo, instrument="guitar1"),
                      MelodySection(start=2.0, end=5.0, kind=MelodySectionKind.solo, instrument="violin")],
        )
        parsed = Melody.from_json(mel.to_json())
        self.assertEqual(parsed, mel)
        self.assertEqual(list(parsed.instruments), ["guitar1", "guitar2", "violin", "saxophone", "trumpet"])
        self.assertEqual([n.midi for n in parsed.notes_for_instrument("violin")], [76])
        self.assertEqual([n.midi for n in parsed.notes_for_instrument("saxophone")], [62])
        self.assertEqual(len(parsed.notes_for_instrument("all")), 5)
        vn = map_violin_notes([
            {"start": 0.0, "end": 0.5, "midi": 55, "velocity": 0.8},
            {"start": 0.5, "end": 1.0, "midi": 69, "velocity": 0.8},
            {"start": 1.0, "end": 1.5, "midi": 76, "velocity": 0.8},
            MelodyNote(start=1.5, end=2.0, midi=84, velocity=0.8),
        ])
        self.assertEqual([(v.string, v.semitones, v.position) for v in vn], [(0, 0, 0), (2, 0, 0), (3, 0, 0), (3, 8, 3)])


if __name__ == "__main__":
    unittest.main()
