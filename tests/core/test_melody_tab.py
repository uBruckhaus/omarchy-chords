"""Port of packages/maprisma_chords_core/test/melody_tab_test.dart.

Not ported: the EngineClient subprocess test (the process client lives in ui/core_bridge.py) and the
FakeEngine capture pass-through check (engine client area)."""

import json
import math
import os
import shutil
import tempfile
import time
import unittest

from chords.melody import Melody, MelodyNote, MelodySection, MelodySectionKind, max_melody_notes, max_melody_sections
from chords.tab import TabMapper, TabNote, standard_guitar_tuning
from chords.theory import Chord, MusicalKey


def _n(start, end, midi, cents=0.0, velocity=0.8, confidence=0.9):
    return MelodyNote(start=start, end=end, midi=midi, cents=cents, velocity=velocity, confidence=confidence)


def _phrase(midis, start=0.0, dur=0.25, gap=0.0):
    out = []
    t = start
    for m in midis:
        out.append(_n(t, t + dur, m))
        t += dur + gap
    return out


class MelodyModelTest(unittest.TestCase):
    def test_analysis_result_round_trip(self):
        from chords.song import AnalysisResult, DetectedKey, TimedChord
        melody = Melody(
            notes=[MelodyNote(start=1.0, end=1.5, midi=64, cents=-12.5, velocity=0.75, confidence=0.92),
                   MelodyNote(start=1.5, end=2.0, midi=67, cents=8.0, velocity=0.85, confidence=0.88),
                   MelodyNote(start=6.0, end=6.4, midi=71, cents=0.0, velocity=0.65, confidence=0.81)],
            sections=[MelodySection(start=0.0, end=4.0, kind=MelodySectionKind.solo),
                      MelodySection(start=4.0, end=8.0, kind=MelodySectionKind.rhythm)],
        )
        analysis = AnalysisResult(
            key=DetectedKey(key=MusicalKey.parse("Em"), confidence=0.86), tempo_bpm=112.0,
            beats=[0.0, 0.5, 1.0, 1.5, 2.0], downbeats=[0.0, 2.0],
            chords=[TimedChord(start=0.0, end=2.0, label="Em", confidence=0.94),
                    TimedChord(start=2.0, end=4.0, label="C", confidence=0.91)],
            melody=melody,
        )
        decoded = AnalysisResult.from_json(json.loads(json.dumps(analysis.to_json())))
        self.assertEqual(decoded, analysis)
        self.assertEqual(decoded.melody, melody)
        self.assertTrue(decoded.melody.has_solo)
        self.assertEqual(len(decoded.melody.solo_sections), 1)
        self.assertEqual(len(decoded.melody.notes_in(decoded.melody.solo_sections[0])), 2)
        self.assertAlmostEqual(decoded.melody.notes[0].exact_midi, 63.875, delta=1e-9)
        self.assertEqual(decoded.melody.notes[0].pitch_class, 4)

    def test_analysis_without_melody(self):
        from chords.song import AnalysisResult
        without = AnalysisResult.from_json({"tempo_bpm": 120.0, "beats": [0.0, 0.5], "downbeats": [0.0],
                                            "chords": [{"start": 0.0, "end": 1.0, "label": "G", "confidence": 0.9}]})
        self.assertIsNone(without.melody)
        self.assertNotIn("melody", without.to_json())
        self.assertIsNone(AnalysisResult.from_json({"tempo_bpm": 120.0, "melody": None}).melody)

    def test_capture_level_round_trip(self):
        m = Melody(notes=[_n(0.5, 1.0, 64)], sections=[MelodySection(start=0.0, end=2.0, kind=MelodySectionKind.solo)],
                   version=11, capture="high")
        encoded = m.to_json()
        self.assertEqual(encoded["capture"], "high")
        decoded = Melody.from_json(encoded)
        self.assertEqual(decoded.capture, "high")
        self.assertEqual(decoded, m)
        self.assertIsNone(Melody.from_json({"notes": [], "sections": [], "capture": "invalid"}).capture)
        self.assertEqual(Melody(capture="MAX").capture, "max")

    def test_library_persists_analysis_with_melody(self):
        from chords.song import AnalysisResult, DetectedKey, TimedChord
        from chords.library import SongLibrary, SongSource, SourceKind
        tmp = tempfile.mkdtemp(prefix="chords-melody-lib-")
        self.addCleanup(shutil.rmtree, tmp, True)
        lib = SongLibrary(os.path.join(tmp, "library"))
        analysis = AnalysisResult(
            key=DetectedKey(key=MusicalKey.parse("Em"), confidence=0.88), tempo_bpm=96.0,
            chords=[TimedChord(start=0.0, end=4.0, label="Em")],
            melody=Melody(notes=[_n(0.5, 1.0, 64), _n(1.0, 1.5, 67)],
                          sections=[MelodySection(start=0.0, end=4.0, kind=MelodySectionKind.solo)]),
        )
        entry = lib.add(title="Lotus Study", source=SongSource(kind=SourceKind.paste), analysis=analysis)
        self.assertEqual(lib.read_analysis(entry.id), analysis)
        path = os.path.join(lib.entry_dir(entry.id), "analysis.json")
        os.unlink(path)
        with open(path, "w") as fh:
            json.dump({"tempo_bpm": 96.0, "melody": {"notes": [{"start": 0.0, "end": 1.0, "midi": 999}],
                                                     "sections": []}}, fh)
        self.assertIsNone(lib.read_analysis(entry.id))

    def test_strict_melody_json(self):
        bad = [
            {"notes": "bad", "sections": []}, {"notes": [], "sections": "bad"}, {"notes": []}, {"sections": []},
            {"notes": ["x"], "sections": []},
            {"notes": [{"start": -0.1, "end": 1.0, "midi": 60}], "sections": []},
            {"notes": [{"start": 2.0, "end": 1.0, "midi": 60}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60.5}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": -1}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 128}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": "60"}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": True}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "cents": 150.0}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "cents": math.nan}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "velocity": 1.5}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "velocity": -0.1}], "sections": []},
            {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "confidence": 2.0}], "sections": []},
            {"notes": [{"start": math.inf, "end": 1.0, "midi": 60}], "sections": []},
            {"notes": [], "sections": [42]},
            {"notes": [], "sections": [{"start": 0.0, "end": 1.0, "kind": "chorus"}]},
            {"notes": [], "sections": [{"start": 0.0, "end": 1.0, "kind": "SOLO"}]},
            {"notes": [], "sections": [{"start": 3.0, "end": 1.0, "kind": "solo"}]},
            {"notes": [], "sections": [{"start": -1.0, "end": 1.0, "kind": "rhythm"}]},
            {"notes": [{"start": i * 0.01, "end": (i + 1) * 0.01, "midi": 64} for i in range(max_melody_notes + 1)],
             "sections": []},
            {"notes": [], "sections": [{"start": float(i), "end": i + 1.0, "kind": "rhythm"}
                                       for i in range(max_melody_sections + 1)]},
        ]
        for payload in bad:
            with self.assertRaises(ValueError):
                Melody.from_json(payload)
        try:
            from chords.song import AnalysisResult
        except ImportError:
            return
        for wrapped in ["not-a-map", [], {"notes": "bad", "sections": []}]:
            with self.assertRaises(ValueError):
                AnalysisResult.from_json({"tempo_bpm": 120.0, "melody": wrapped})

    def test_speech_sections_are_not_solo(self):
        m = Melody.from_json({"notes": [], "sections": [{"start": 0.0, "end": 4.0, "kind": "speech"},
                                                        {"start": 4.0, "end": 9.0, "kind": "solo"}]})
        self.assertEqual(m.sections[0].kind, MelodySectionKind.speech)
        self.assertFalse(m.sections[0].is_solo)
        self.assertEqual(len(m.solo_sections), 1)
        self.assertEqual(Melody.from_json(m.to_json()).sections[0].kind, MelodySectionKind.speech)

    def test_json_keeps_float_types(self):
        n = MelodyNote(start=1, end=2, midi=60)
        self.assertEqual(json.dumps(n.to_json()),
                         '{"start": 1.0, "end": 2.0, "midi": 60, "cents": 0.0, "velocity": 1.0, "confidence": 1.0}')


class TabMapperTest(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual(TabMapper.map([]), [])
        self.assertEqual(TabMapper.map([], capo=3, beginner=False), [])

    def test_bounds_and_exact_sounding_midi(self):
        tunings = [standard_guitar_tuning, (38, 45, 50, 55, 59, 64), (38, 45, 50, 55, 57, 62)]
        for tuning in tunings:
            for capo in range(0, 13, 3):
                low = min(tuning) + capo
                high = max(tuning) + capo + 15
                notes = _phrase(list(range(low, high + 1)), dur=0.2)
                for beginner in (True, False):
                    mapped = TabMapper.map(notes, tuning=tuning, capo=capo, max_fret=15, beginner=beginner)
                    self.assertEqual(len(mapped), len(notes))
                    for tn, note in zip(mapped, notes):
                        self.assertTrue(tn.is_playable)
                        self.assertFalse(tn.out_of_range)
                        self.assertTrue(0 <= tn.string <= 5)
                        self.assertTrue(0 <= tn.fret <= 15)
                        self.assertEqual(tuning[tn.string] + capo + tn.fret, note.midi)
                        self.assertEqual(tn.sounding_midi(tuning=tuning, capo=capo), note.midi)
                        self.assertEqual(tn.midi, note.midi)
                        self.assertEqual((tn.start, tn.end), (note.start, note.end))

    def test_prefers_open_strings_in_beginner_mode(self):
        riff = _phrase([40, 43, 45, 47, 50, 52, 55, 57, 59, 62, 64], dur=0.3)
        mapped = TabMapper.map(riff, beginner=True)
        self.assertTrue(all(n.is_playable for n in mapped))
        for n in mapped:
            if n.midi in {40, 45, 50, 55, 59, 64}:
                self.assertEqual(n.fret, 0)
            else:
                self.assertTrue(1 <= n.fret <= 3)
        capo_open = _phrase([42, 47, 52, 57, 61, 66], dur=0.3)
        mapped_capo = TabMapper.map(capo_open, capo=2, beginner=True)
        for s in range(6):
            self.assertEqual(mapped_capo[s].string, s)
            self.assertEqual(mapped_capo[s].fret, 0)
            self.assertEqual(mapped_capo[s].sounding_midi(capo=2), capo_open[s].midi)

    def test_four_fret_span_within_phrase(self):
        high = _phrase([72, 74, 76, 79, 76, 74, 72], dur=0.2)
        for beginner in (True, False):
            fretted = [n.fret for n in TabMapper.map(high, max_fret=15, beginner=beginner) if n.fret > 0]
            self.assertLessEqual(max(fretted) - min(fretted), 4)
        mid = _phrase([69, 71, 72, 74, 76, 74, 72, 71, 69], dur=0.2)
        fretted = [n.fret for n in TabMapper.map(mid, max_fret=15, beginner=False) if n.fret > 0]
        self.assertLessEqual(max(fretted) - min(fretted), 4)

    def test_phrases_across_rests(self):
        p1 = _phrase([40, 43, 45, 47], start=0.0, dur=0.25)
        p2 = _phrase([72, 74, 76, 79], start=2.0, dur=0.25)
        mapped = TabMapper.map(p1 + p2, beginner=True, phrase_gap_seconds=0.5)
        self.assertTrue(all(n.fret <= 4 for n in mapped[:4]))
        frets = [n.fret for n in mapped[4:]]
        self.assertLessEqual(max(frets) - min(frets), 4)

    def test_string_jumps_and_repeats(self):
        repeats = TabMapper.map(_phrase([60, 60, 60, 60], dur=0.2), beginner=False)
        self.assertEqual(len({(n.string, n.fret) for n in repeats}), 1)
        scale = TabMapper.map(_phrase([57, 59, 60, 62, 64, 65, 67, 69], dur=0.2), beginner=False)
        for a, b in zip(scale, scale[1:]):
            self.assertLessEqual(abs(b.string - a.string), 1)

    def test_out_of_range_flags_and_drop(self):
        notes = [_n(0.0, 0.25, 35), _n(0.25, 0.50, 64), _n(0.50, 0.75, 90), _n(0.75, 1.00, 67)]
        flagged = TabMapper.map(notes, max_fret=15)
        self.assertEqual(len(flagged), 4)
        self.assertTrue(flagged[0].out_of_range)
        self.assertFalse(flagged[0].is_playable)
        self.assertEqual((flagged[0].string, flagged[0].fret, flagged[0].midi), (-1, -1, 35))
        self.assertIsNone(flagged[0].sounding_midi())
        self.assertEqual(flagged[1].sounding_midi(), 64)
        self.assertTrue(flagged[2].out_of_range)
        self.assertEqual(flagged[2].midi, 90)
        self.assertEqual(flagged[3].sounding_midi(), 67)
        low = TabMapper.map([_n(0.0, 0.3, 40), _n(0.3, 0.6, 42)], capo=2)
        self.assertTrue(low[0].out_of_range)
        self.assertEqual((low[1].string, low[1].fret), (0, 0))
        self.assertTrue(all(n.out_of_range for n in TabMapper.map([_n(0.0, 0.2, 20), _n(0.2, 0.4, 110)])))
        dropped = TabMapper.map(notes, max_fret=15, drop_out_of_range=True)
        self.assertEqual(len(dropped), 2)
        self.assertTrue(all(n.is_playable for n in dropped))

    def test_unsorted_input_not_mutated(self):
        unsorted = [_n(0.5, 0.75, 79), _n(0.0, 0.25, 40), _n(0.25, 0.5, 76)]
        snapshot = list(unsorted)
        mapped = TabMapper.map(unsorted, max_fret=15)
        self.assertEqual(unsorted, snapshot)
        self.assertEqual([n.start for n in mapped], [0.0, 0.25, 0.5])
        for n in mapped:
            self.assertTrue(n.is_playable)
            self.assertEqual(n.sounding_midi(), n.midi)

    def test_validation_and_tab_note_json(self):
        for kwargs in [dict(tuning=(40, 45, 50)), dict(capo=-1), dict(capo=13), dict(max_fret=25),
                       dict(phrase_gap_seconds=-0.1)]:
            with self.assertRaises(ValueError):
                TabMapper.map([], **kwargs)
        playable = TabNote(start=1.0, end=1.5, string=4, fret=3, midi=62, confidence=0.85)
        oor = TabNote.make_out_of_range(start=2.0, end=2.2, midi=95, confidence=0.5)
        self.assertEqual(TabNote.from_json(playable.to_json()), playable)
        self.assertEqual(TabNote.from_json(oor.to_json()), oor)
        for payload in [{"start": 0.0, "end": 1.0, "string": 9, "fret": 0, "midi": 64},
                        {"start": 0.0, "end": 1.0, "string": -5, "fret": 3, "midi": 64},
                        {"start": 0.0, "end": 1.0, "string": 2, "fret": 3, "midi": 64, "out_of_range": True}]:
            with self.assertRaises(ValueError):
                TabNote.from_json(payload)

    def test_large_melody(self):
        notes = [_n(i * 0.15, i * 0.15 + 0.12, 48 + (i * 7) % 24) for i in range(5000)]
        mapped = TabMapper.map(notes, max_fret=15, beginner=True)
        self.assertEqual(len(mapped), 5000)
        for tn, note in zip(mapped, notes):
            self.assertTrue(tn.is_playable)
            self.assertEqual(tn.sounding_midi(), note.midi)

    def test_dense_overlapping_input_stays_fast(self):
        notes = [MelodyNote(start=i * 1e-4, end=1000.0, midi=52 + (i % 12)) for i in range(20000)]
        t0 = time.monotonic()
        tab = TabMapper.map(notes)
        elapsed = time.monotonic() - t0
        self.assertEqual(len(tab), 20000)
        # Dart: < 2 s; pure Python is slower, the bound only guards against quadratic blow-up.
        self.assertLess(elapsed, 30.0)


class SimplifyTest(unittest.TestCase):
    def test_drops_fast_notes_including_ieee_boundary(self):
        notes = [_n(0.00, 0.10, 64), _n(0.10, 0.2875, 67), _n(0.30, 0.45, 69), _n(0.46, 0.96, 71)]
        self.assertEqual([n.midi for n in TabMapper.simplify(notes, tempo_bpm=120.0)], [67, 71])
        self.assertEqual([n.midi for n in TabMapper.simplify(notes, tempo_bpm=60.0)], [71])
        self.assertEqual([n.midi for n in TabMapper.simplify(notes, tempo_bpm=180.0)], [67, 69, 71])

    def test_merges_repeats_within_gap(self):
        notes = [_n(0.0, 0.45, 64, cents=-10, velocity=0.7, confidence=0.8),
                 _n(0.50, 0.95, 64, cents=10, velocity=0.9, confidence=1.0),
                 _n(1.00, 1.40, 67), _n(2.50, 3.00, 67)]
        s = TabMapper.simplify(notes, tempo_bpm=120.0)
        self.assertEqual(len(s), 3)
        self.assertEqual((s[0].start, s[0].end, s[0].midi, s[0].velocity), (0.0, 0.95, 64, 0.9))
        self.assertAlmostEqual(s[0].cents, 0.0, delta=1e-6)
        self.assertAlmostEqual(s[0].confidence, 0.9, delta=1e-6)
        self.assertEqual((s[1].midi, s[1].start), (67, 1.00))
        self.assertEqual((s[2].midi, s[2].start), (67, 2.50))

    def test_capo_and_transpose(self):
        notes = _phrase([65, 67, 69, 72], dur=0.4)
        for capo in (0, 3, 5):
            tab = TabMapper.map_simplified(notes, tempo_bpm=120.0, capo=capo)
            self.assertEqual(len(tab), 4)
            for tn, note in zip(tab, notes):
                self.assertTrue(tn.is_playable)
                self.assertEqual(tn.sounding_midi(capo=capo), note.midi)
        capo3 = TabMapper.map_simplified(notes, tempo_bpm=120.0, capo=3, beginner=True)
        self.assertEqual((capo3[1].string, capo3[1].fret), (5, 0))
        base = TabMapper.map_simplified(notes, tempo_bpm=120.0, capo=0, transpose=0)
        moved = TabMapper.map_simplified(notes, tempo_bpm=120.0, capo=2, transpose=2)
        for b, m, note in zip(base, moved, notes):
            self.assertEqual(m.sounding_midi(capo=2), note.midi + 2)
            self.assertEqual((m.string, m.fret), (b.string, b.fret))

    def test_inter_onset_interval_tolerance(self):
        merged = TabMapper.simplify([_n(0.00, 0.24, 60), _n(0.25, 0.49, 60), _n(0.50, 0.74, 60), _n(0.75, 0.99, 60)],
                                    tempo_bpm=120.0)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].midi, 60)
        self.assertAlmostEqual(merged[0].start, 0.0, delta=1e-9)
        self.assertAlmostEqual(merged[0].end, 0.99, delta=1e-9)
        kept = TabMapper.simplify([_n(0.00, 0.20, 60), _n(0.25, 0.45, 62), _n(0.50, 0.70, 64), _n(0.75, 0.95, 65)],
                                  tempo_bpm=120.0)
        self.assertEqual([n.midi for n in kept], [60, 62, 64, 65])
        short = TabMapper.simplify([_n(0.00, 0.10, 60), _n(0.25, 0.35, 62), _n(0.50, 0.60, 64), _n(0.75, 0.85, 65)],
                                   tempo_bpm=120.0)
        self.assertEqual([n.midi for n in short], [60, 62, 64])
        sixteenths = [_n(i * 0.125, i * 0.125 + 0.12, 60 + (i % 4)) for i in range(8)]
        self.assertEqual(TabMapper.simplify(sixteenths, tempo_bpm=120.0), [])
        overlap = TabMapper.simplify([_n(0.0, 1.0, 64), _n(0.05, 1.0, 69)], tempo_bpm=120.0)
        self.assertEqual([n.midi for n in overlap], [64, 69])

    def test_overlapping_notes_on_distinct_strings(self):
        pair = TabMapper.map([_n(0.0, 1.0, 64), _n(0.1, 1.0, 69)])
        self.assertTrue(pair[0].is_playable and pair[1].is_playable)
        self.assertNotEqual(pair[0].string, pair[1].string)
        self.assertEqual((pair[0].sounding_midi(), pair[1].sounding_midi()), (64, 69))
        double = TabMapper.map([_n(0.0, 1.0, 64), _n(0.0, 1.0, 69)])
        self.assertNotEqual(double[0].string, double[1].string)
        self.assertEqual((double[0].sounding_midi(), double[1].sounding_midi()), (64, 69))
        triad = TabMapper.map([_n(0.0, 1.0, 64), _n(0.1, 1.0, 59), _n(0.2, 1.0, 69)])
        self.assertTrue(all(n.is_playable for n in triad))
        self.assertEqual(len({n.string for n in triad}), 3)
        self.assertEqual([n.sounding_midi() for n in triad], [64, 59, 69])
        forced = TabMapper.map([_n(0.0, 1.0, 40), _n(0.1, 1.0, 41), _n(1.5, 2.0, 64), _n(2.0, 2.5, 67)])
        self.assertTrue(all(n.is_playable for n in forced))
        self.assertEqual([n.sounding_midi() for n in forced], [40, 41, 64, 67])
        self.assertEqual(forced[2].fret, 0)

    def test_out_of_range_midi_bounds(self):
        lo = TabNote.make_out_of_range(start=0.0, end=0.5, midi=-24)
        hi = TabNote.make_out_of_range(start=0.0, end=0.5, midi=151)
        self.assertEqual(TabNote.from_json(lo.to_json()), lo)
        self.assertEqual(TabNote.from_json(hi.to_json()), hi)
        for midi in (-25, 152):
            with self.assertRaises(ValueError):
                TabNote.make_out_of_range(start=0.0, end=0.5, midi=midi)
            with self.assertRaises(ValueError):
                TabNote.from_json({"start": 0.0, "end": 0.5, "string": -1, "fret": -1, "midi": midi,
                                   "out_of_range": True})
        with self.assertRaises(ValueError):
            TabNote(start=0.0, end=0.5, string=-1, fret=-1, midi=99999, out_of_range=True)

    def test_string_labels(self):
        self.assertEqual(TabMapper.string_labels(tuning=(39, 44, 49, 54, 58, 63)), ["Eb", "Ab", "Db", "Gb", "Bb", "eb"])
        self.assertEqual(TabMapper.string_labels(tuning=(37, 44, 49, 54, 58, 63)), ["Db", "Ab", "Db", "Gb", "Bb", "eb"])
        self.assertEqual(TabMapper.string_labels(tuning=(34, 39, 44, 49, 53, 58)), ["Bb", "Eb", "Ab", "Db", "F", "bb"])
        self.assertEqual(TabMapper.string_labels(tuning=(38, 45, 50, 54, 57, 62)), ["D", "A", "D", "F#", "A", "d"])
        self.assertEqual(TabMapper.string_labels(), ["E", "A", "D", "G", "B", "e"])
        self.assertEqual(TabMapper.string_labels(tuning=(38, 45, 50, 55, 59, 64)), ["D", "A", "D", "G", "B", "e"])
        self.assertEqual(TabMapper.string_labels(tuning=(39, 44, 49, 54, 58, 63), prefer_flat=False),
                         ["D#", "G#", "C#", "F#", "A#", "d#"])


class ChordProTabTest(unittest.TestCase):
    """The ChordPro solo-tab export / parse-back tests (formats.py, fork B)."""

    def setUp(self):
        from chords import formats, song  # noqa: F401  (skipped below when missing)

    def test_exports_one_block_per_solo_section(self):
        from chords.formats import ChordPro, SheetFormat, detect_format
        from chords.song import ChordPlacement, SectionKind, Song, SongLine, SongSection
        melody = Melody(
            notes=[_n(0.0, 0.5, 52), _n(4.0, 4.5, 64), _n(4.5, 5.0, 67), _n(5.0, 5.5, 76), _n(8.0, 8.5, 55),
                   _n(12.0, 12.5, 59), _n(12.5, 13.0, 62)],
            sections=[MelodySection(start=0.0, end=4.0, kind=MelodySectionKind.rhythm),
                      MelodySection(start=4.0, end=8.0, kind=MelodySectionKind.solo),
                      MelodySection(start=8.0, end=12.0, kind=MelodySectionKind.rhythm),
                      MelodySection(start=12.0, end=16.0, kind=MelodySectionKind.solo)],
        )
        song = Song(title="Lotus Feet", key=MusicalKey.parse("Em"), tempo=110, sections=[
            SongSection(name="Chords", kind=SectionKind.grid, lines=[SongLine(chords=[
                ChordPlacement(offset=0, chord=Chord.parse("Em")), ChordPlacement(offset=6, chord=Chord.parse("C"))])])])
        exported = ChordPro.write(song, melody=melody, melody_transpose=0, bar_starts=[0.0, 4.0, 5.0, 12.0])
        self.assertIn("{start_of_tab: Solo 1}", exported)
        self.assertIn("{start_of_tab: Solo 2}", exported)
        self.assertIn("{end_of_tab}", exported)
        self.assertEqual(detect_format(exported), SheetFormat.chord_pro)
        parsed = ChordPro.parse(exported)
        self.assertEqual(parsed.title, "Lotus Feet")
        self.assertEqual(len(parsed.sections), 3)
        self.assertEqual(parsed.sections[0].kind, SectionKind.grid)
        for i, name in ((1, "Solo 1"), (2, "Solo 2")):
            self.assertEqual(parsed.sections[i].kind, SectionKind.tab)
            self.assertEqual(parsed.sections[i].name, name)
            sec = parsed.sections[i]
            self.assertEqual(len(sec.lines), 6)
            self.assertEqual([l.lyrics[:2] for l in sec.lines], ["e|", "B|", "G|", "D|", "A|", "E|"])
            self.assertEqual(len({len(l.lyrics) for l in sec.lines}), 1)
            self.assertTrue(all(not l.chords for l in sec.lines))
        self.assertGreaterEqual(len(parsed.sections[1].lines[0].lyrics.split("|")), 4)
        self.assertEqual(ChordPro.write(parsed), exported)

    def test_omits_tab_blocks_without_solo(self):
        from chords.formats import ChordPro
        from chords.song import Song
        rhythm_only = Melody(notes=[_n(0.0, 0.5, 64)],
                             sections=[MelodySection(start=0.0, end=4.0, kind=MelodySectionKind.rhythm)])
        song = Song(title="Acoustic")
        self.assertFalse(ChordPro.write_solo_tabs(rhythm_only))
        self.assertEqual(ChordPro.write(song, melody=rhythm_only, melody_transpose=0), ChordPro.write(song))
        oor_solo = Melody(notes=[_n(0.0, 0.5, 20), _n(0.5, 1.0, 110)],
                          sections=[MelodySection(start=0.0, end=4.0, kind=MelodySectionKind.solo)])
        self.assertFalse(ChordPro.write_solo_tabs(oor_solo))

    def test_wraps_long_solos(self):
        from chords.formats import ChordPro
        from chords.song import SectionKind
        tab = TabMapper.map(_phrase([64 + (i % 12) for i in range(40)], dur=0.25), beginner=True)
        block = ChordPro.format_tab(tab, label="Long Solo", max_line_width=36)
        parsed = ChordPro.parse(block)
        sec = parsed.sections[0]
        self.assertEqual(len(parsed.sections), 1)
        self.assertEqual(sec.kind, SectionKind.tab)
        self.assertEqual(sec.name, "Long Solo")
        self.assertGreater(len(sec.lines), 6)
        for line in sec.lines:
            self.assertLessEqual(len(line.lyrics), 36)
        self.assertEqual(ChordPro.write(parsed), block)

    def test_custom_tuning_and_hostile_labels(self):
        from chords.formats import ChordPro
        drop_d = (38, 45, 50, 55, 59, 64)
        tab = TabMapper.map([_n(0.0, 0.5, 38)], tuning=drop_d)
        block = ChordPro.format_tab(tab, label="Solo}\n{capo: 9", tuning=drop_d)
        self.assertNotIn("{capo:", block)
        parsed = ChordPro.parse(block)
        self.assertEqual(parsed.capo, 0)
        lines = [l.lyrics for l in parsed.sections[0].lines]
        self.assertTrue(lines[0].startswith("e|"))
        self.assertTrue(lines[-1].startswith("D|-0-"))

    def test_parse_tolerates_shorthand_and_unclosed(self):
        from chords.formats import ChordPro, SheetFormat, detect_format
        from chords.song import SectionKind
        messy = ("{title: Tolerance}\r\n{sot}\r\ne|-0h2p0--[12]--[A]--(7)b9~--|\r\nB|---------------------------|\r\n"
                 "{eot}\r\n\r\n{start_of_tab label=\"Empty Solo\"}\r\n{end_of_tab}\r\n\r\n{start_of_tab: Unclosed}\r\n"
                 "e|-3-5-7-|\r\n")
        self.assertEqual(detect_format(messy), SheetFormat.chord_pro)
        song = ChordPro.parse(messy)
        self.assertEqual(song.title, "Tolerance")
        self.assertEqual(len(song.sections), 3)
        first = song.sections[0]
        self.assertEqual(first.kind, SectionKind.tab)
        self.assertEqual(first.lines[0].lyrics, "e|-0h2p0--[12]--[A]--(7)b9~--|")
        self.assertFalse(first.lines[0].chords)
        self.assertEqual(song.sections[1].kind, SectionKind.tab)
        self.assertEqual(song.sections[1].name, "Empty Solo")
        self.assertFalse(song.sections[1].lines)
        self.assertEqual(song.sections[2].name, "Unclosed")
        self.assertEqual([l.lyrics for l in song.sections[2].lines], ["e|-3-5-7-|"])

    def test_write_requires_melody_transpose(self):
        from chords.formats import ChordPro
        from chords.song import ChordPlacement, SectionKind, Song, SongLine, SongSection
        base = Song(title="Key Sync", key=MusicalKey.parse("C"), sections=[SongSection(
            name="Verse", kind=SectionKind.verse, lines=[SongLine(chords=[ChordPlacement(offset=0, chord=Chord.parse("C"))])])])
        played = base.transpose(2)
        melody = Melody(notes=[_n(0.0, 0.5, 64)], sections=[MelodySection(start=0.0, end=2.0, kind=MelodySectionKind.solo)])
        with self.assertRaises(ValueError):
            ChordPro.write(played, melody=melody)
        for bad in (25, -25):
            with self.assertRaises(ValueError):
                ChordPro.write(played, melody=melody, melody_transpose=bad)
        exported = ChordPro.write(played, melody=melody, melody_transpose=2)
        self.assertIn("{key: D}", exported)
        self.assertIn("[D]", exported)
        self.assertIn("e|-2-|", exported)
        capo2 = ChordPro.write(played.copy_with(capo=2), melody=melody, melody_transpose=2)
        self.assertIn("{capo: 2}", capo2)
        self.assertIn("e|-0-|", capo2)

    def test_eb_tab_formatting(self):
        from chords.formats import ChordPro
        eb = (39, 44, 49, 54, 58, 63)
        block = ChordPro.format_tab(TabMapper.map([_n(0.0, 0.5, 63), _n(0.5, 1.0, 39)], tuning=eb), tuning=eb)
        lines = [l.lyrics for l in ChordPro.parse(block).sections[0].lines]
        self.assertTrue(lines[0].startswith("eb|-0-"))
        self.assertTrue(lines[-1].startswith("Eb|---0-"))
        self.assertEqual(len({len(l) for l in lines}), 1)

    def test_bar_lookup(self):
        from chords.formats import ChordPro
        notes = [_n(0.5, 0.9, 64), _n(1.0, 1.4, 65), _n(1.5, 1.9, 67), _n(2.0, 2.4, 69), _n(5.0, 5.4, 71)]
        sec = ChordPro.tab_section(TabMapper.map(notes), bar_starts=[3.0, 1.0, 1.0, 2.0], max_line_width=72)
        self.assertEqual(sec.lines[0].lyrics.count("|"), 5)
        many_notes = [_n(i * 0.25, i * 0.25 + 0.2, 64 + (i % 7)) for i in range(2000)]
        many_bars = [i * 0.05 for i in range(50000)]
        t0 = time.monotonic()
        big = ChordPro.tab_section(TabMapper.map(many_notes), bar_starts=many_bars)
        self.assertTrue(big.lines)
        self.assertLess(time.monotonic() - t0, 10.0)


if __name__ == "__main__":
    unittest.main()
