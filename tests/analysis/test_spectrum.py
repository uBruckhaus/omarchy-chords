"""Unit tests for `engine.analysis.fft` and `engine.analysis.spectrum`."""

from __future__ import annotations

import cmath
import math
import unittest
from array import array

from engine.analysis.fft import get_rfft_plan, hann
from engine.analysis.spectrum import chroma
from tests.analysis import synth


class TestSpectrum(unittest.TestCase):
    def test_rfft_matches_exact_dft(self) -> None:
        n = 64
        x = array("f", [math.sin(0.31 * i) + 0.4 * math.cos(1.17 * i) for i in range(n)])
        win = hann(n)
        xw = [x[i] * win[i] for i in range(n)]
        ref = [
            abs(sum(xw[m] * cmath.exp(-2j * math.pi * k * m / n) for m in range(n)))
            for k in range(n // 2 + 1)
        ]
        got = get_rfft_plan(n).mag_from_slice(x, 0, n)
        self.assertEqual(len(got), n // 2 + 1)
        max_err = max(abs(a - b) for a, b in zip(ref, got))
        self.assertLess(max_err, 1e-11)

    def test_tuning_estimate_finds_detune(self) -> None:
        rate = 22050
        x = synth.chord_tone([57, 61, 64, 69], 3.0, rate, 0.30)
        c = chroma(x, rate, None)
        self.assertLess(abs(c.tuning - 0.30), 0.08, f"tuning {c.tuning}")

    def test_chroma_of_c_major_triad(self) -> None:
        rate = 22050
        x = synth.chord_tone([48, 60, 64, 67], 2.0, rate, 0.0)
        c = chroma(x, rate, None)
        mid = c.frames[len(c.frames) // 2]
        order = sorted(range(12), key=lambda pc: mid.treble[pc], reverse=True)
        self.assertEqual(sorted(order[:3]), [0, 4, 7])
        bass_max = max(range(12), key=lambda pc: mid.bass[pc])
        self.assertEqual(bass_max, 0)


if __name__ == "__main__":
    unittest.main()
