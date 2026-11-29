"""Unit tests for `engine.analysis.beats`."""

from __future__ import annotations

import unittest
from array import array

from engine.analysis.beats import BeatResult, beats, trim_to_strong
from tests.analysis import synth


class TestBeats(unittest.TestCase):
    def _tempo_of(self, bpm: float) -> BeatResult:
        x = synth.click_track(bpm, 20.0, 22050)
        return beats(x, 22050, None)

    def test_click_track_100_bpm(self) -> None:
        r = self._tempo_of(100.0)
        self.assertLessEqual(abs(r.tempo_bpm - 100.0), 2.0, f"tempo {r.tempo_bpm}")

    def test_click_track_128_bpm(self) -> None:
        r = self._tempo_of(128.0)
        self.assertLessEqual(abs(r.tempo_bpm - 128.0), 2.0, f"tempo {r.tempo_bpm}")

    def test_click_track_90_bpm_beats_on_clicks(self) -> None:
        r = self._tempo_of(90.0)
        self.assertLessEqual(abs(r.tempo_bpm - 90.0), 2.0, f"tempo {r.tempo_bpm}")
        period = 60.0 / 90.0
        for b in r.beats:
            k = round(b / period)
            self.assertLess(abs(b - k * period), 0.04, f"beat {b} off the grid")
        self.assertGreaterEqual(len(r.beats), 25, f"only {len(r.beats)} beats")

    def test_silence_has_no_beats(self) -> None:
        x = array("f", [0.0]) * (22050 * 5)
        r = beats(x, 22050, None)
        self.assertEqual(r.beats, [])

    def test_tempo_sweep_60_to_140(self) -> None:
        for bpm in (60.0, 75.0, 110.0, 140.0):
            x = synth.click_track(bpm, 20.0, 22050)
            r = beats(x, 22050, None)
            self.assertLessEqual(abs(r.tempo_bpm - bpm), 2.0, f"click {bpm} -> {r.tempo_bpm}")
        x = synth.click_track(180.0, 20.0, 22050)
        r = beats(x, 22050, None)
        t = r.tempo_bpm
        self.assertTrue(abs(t - 180.0) <= 2.0 or abs(t - 90.0) <= 1.0, f"click 180 -> {t}")

    def test_eighth_note_tracks_above_130_bpm(self) -> None:
        for bpm in (134.0, 138.0, 146.0, 150.0):
            x = synth.click_track_eighths(bpm, 20.0, 22050)
            r = beats(x, 22050, None)
            self.assertLessEqual(abs(r.tempo_bpm - bpm), 2.0, f"eighths {bpm} -> {r.tempo_bpm}")

    def test_trimming_handles_empty_and_silent_beats(self) -> None:
        self.assertEqual(trim_to_strong([], [0.0] * 10), [])
        self.assertEqual(trim_to_strong([2, 5, 8], [0.0] * 10), [])
        env = [0.0] * 20
        env[9] = 1.0
        self.assertEqual(trim_to_strong([1, 9, 18], env), [9])
        self.assertEqual(trim_to_strong([50], env), [])


if __name__ == "__main__":
    unittest.main()
