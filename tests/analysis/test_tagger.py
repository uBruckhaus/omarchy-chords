"""Unit tests for `engine.analysis.tagger` (gates, interpolation, the hand-made classifier).

The neural EfficientAT path is tested in `test_tagger_neural.py`."""

from __future__ import annotations

import math
import unittest
from array import array

from engine.analysis.tagger import (
    TAGGER_RATE,
    InstProbs,
    InstStat,
    TagTrack,
    TagWindow,
    tag_audio_approximate,
)


def _mk(mx: float, p95: float, p85: float) -> InstStat:
    return InstStat(max=mx, p95=p95, p85=p85, mean=p85 * 0.5)


class TestTagger(unittest.TestCase):
    def test_tags_synthetic_audio(self) -> None:
        x = array("f", [0.2 * math.sin(math.tau * 440.0 * i / TAGGER_RATE) for i in range(10 * TAGGER_RATE)])
        t = tag_audio_approximate(x, TAGGER_RATE, None)
        self.assertIsNotNone(t)
        assert t is not None
        self.assertFalse(t.neural)  # the hand-made result may only veto (agy H8)
        self.assertEqual(len(t.windows), 1)
        self.assertTrue(math.isfinite(t.guitar.max))
        # Pure 440 Hz sine wave has pure fundamental -> flute probability should be high, drums near 0
        self.assertGreater(t.flute.max, 0.4)
        self.assertLess(t.drums.max, 0.1)

    def test_presence_gates_and_window_interpolation_behave_accurately(self) -> None:
        track = TagTrack(
            windows=[
                TagWindow(start=0.0, end=10.0, probs=InstProbs(guitar=0.8, flute=0.05)),
                TagWindow(start=5.0, end=15.0, probs=InstProbs(guitar=0.1, flute=0.6)),
            ],
            guitar=_mk(0.85, 0.77, 0.53),
            violin=_mk(0.54, 0.10, 0.04),
            flute=_mk(0.62, 0.42, 0.06),
            keys=_mk(0.31, 0.21, 0.09),
            saxophone=_mk(0.09, 0.04, 0.02),
            trumpet=_mk(0.05, 0.02, 0.01),
            bass=_mk(0.62, 0.22, 0.09),
            drums=_mk(0.79, 0.68, 0.39),
            percussion=_mk(0.10, 0.05, 0.02),
        )
        self.assertTrue(track.allows_solo(0))
        self.assertFalse(track.allows_solo(1))
        self.assertFalse(track.allows_solo(2))
        self.assertFalse(track.allows_solo(3))
        self.assertTrue(track.allows_solo(4))
        self.assertTrue(track.allows_solo(5))
        self.assertTrue(track.allows_bass())
        self.assertTrue(track.allows_drums())

        p_mid = track.probs_at(7.5)
        self.assertGreater(p_mid.guitar, 0.35)
        self.assertLess(p_mid.guitar, 0.55)
        self.assertGreater(p_mid.flute, 0.25)
        self.assertLess(p_mid.flute, 0.40)

        p_late = track.probs_at(12.5)
        self.assertLess(abs(p_late.flute - 0.6), 1e-4)

    def test_non_guitar_jazz_quartet_allows_keys_sax_bass_drums_and_blocks_guitar_violin(self) -> None:
        take_five = TagTrack(
            windows=[],
            guitar=_mk(0.14, 0.07, 0.03),
            violin=_mk(0.03, 0.02, 0.01),
            flute=_mk(0.01, 0.00, 0.00),
            keys=_mk(0.054, 0.05, 0.03),
            saxophone=_mk(0.71, 0.61, 0.52),
            trumpet=_mk(0.12, 0.11, 0.07),
            bass=_mk(0.50, 0.28, 0.17),
            drums=_mk(0.50, 0.44, 0.36),
            percussion=_mk(0.50, 0.42, 0.30),
        )
        self.assertFalse(take_five.allows_solo(0))
        self.assertFalse(take_five.allows_solo(1))
        self.assertTrue(take_five.allows_solo(2))
        self.assertFalse(take_five.allows_solo(3))
        self.assertFalse(take_five.allows_solo(4))
        self.assertTrue(take_five.allows_solo(5))
        self.assertTrue(take_five.allows_bass())
        self.assertTrue(take_five.allows_drums())

        coltrane = TagTrack(
            windows=[],
            guitar=_mk(0.07, 0.04, 0.03),
            violin=_mk(0.11, 0.02, 0.01),
            flute=_mk(0.02, 0.01, 0.00),
            keys=_mk(0.36, 0.26, 0.19),
            saxophone=_mk(0.72, 0.63, 0.55),
            trumpet=_mk(0.05, 0.03, 0.02),
            bass=_mk(0.23, 0.06, 0.05),
            drums=_mk(0.37, 0.24, 0.17),
            percussion=_mk(0.19, 0.15, 0.10),
        )
        self.assertFalse(coltrane.allows_solo(0))
        self.assertFalse(coltrane.allows_solo(1))
        self.assertTrue(coltrane.allows_solo(2))
        self.assertTrue(coltrane.allows_solo(5))
        self.assertTrue(coltrane.allows_bass())
        self.assertTrue(coltrane.allows_drums())

        entre_dos_aguas = TagTrack(
            windows=[],
            guitar=_mk(0.52, 0.47, 0.40),
            violin=_mk(0.02, 0.01, 0.00),
            flute=_mk(0.01, 0.00, 0.00),
            keys=_mk(0.01, 0.01, 0.00),
            saxophone=_mk(0.00, 0.00, 0.00),
            trumpet=_mk(0.01, 0.00, 0.00),
            bass=_mk(0.36, 0.05, 0.03),
            drums=_mk(0.14, 0.09, 0.06),
            percussion=_mk(0.60, 0.37, 0.30),
        )
        self.assertTrue(entre_dos_aguas.allows_solo(0))
        self.assertTrue(entre_dos_aguas.allows_drums())
        self.assertFalse(entre_dos_aguas.allows_drum_kit())
        self.assertTrue(entre_dos_aguas.allows_bass_with_dsp(True))

        lotus_trio = TagTrack(
            windows=[],
            guitar=_mk(0.24, 0.16, 0.12),
            violin=_mk(0.50, 0.29, 0.20),
            flute=_mk(0.14, 0.07, 0.04),
            keys=_mk(0.22, 0.11, 0.06),
            saxophone=_mk(0.17, 0.05, 0.02),
            trumpet=_mk(0.03, 0.01, 0.00),
            bass=_mk(0.28, 0.11, 0.04),
            drums=_mk(0.01, 0.01, 0.00),
            percussion=_mk(0.72, 0.65, 0.52),
        )
        self.assertTrue(lotus_trio.allows_drums())
        self.assertFalse(lotus_trio.allows_drum_kit())
        self.assertFalse(lotus_trio.allows_bass_with_dsp(False))


if __name__ == "__main__":
    unittest.main()
