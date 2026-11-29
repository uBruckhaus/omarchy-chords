"""Unit tests for `engine.analysis.band` and `engine.analysis.analyse_band`."""

from __future__ import annotations

import math
import threading
import unittest
from array import array
from unittest import mock

from engine.analysis import Cancelled, analyse, analyse_band, tagger
from tests.analysis import synth

RATE = 22050


def add_kick(x: list[float], t_s: float, amp: float) -> None:
    s0 = int(t_s * RATE)
    length = int(0.14 * RATE)
    phase = 0.0
    n = len(x)
    tau = math.tau
    sin = math.sin
    exp = math.exp
    inv_r = 1.0 / RATE
    for i in range(length):
        if s0 + i >= n:
            break
        t = i * inv_r
        f = 52.0 + 95.0 * exp(-t * 42.0)
        phase += tau * f * inv_r
        env = exp(-t * 28.0) * min(t * 250.0, 1.0)
        x[s0 + i] += amp * env * sin(phase)


def add_snare(x: list[float], t_s: float, amp: float, seed_box: list[int]) -> None:
    s0 = int(t_s * RATE)
    length = int(0.12 * RATE)
    n = len(x)
    seed = seed_box[0]
    inv_24 = 1.0 / float(1 << 24)
    inv_r = 1.0 / RATE
    tau = math.tau
    sin = math.sin
    exp = math.exp
    for i in range(length):
        if s0 + i >= n:
            break
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        noise = ((seed >> 8) * inv_24) * 2.0 - 1.0
        t = i * inv_r
        env = exp(-t * 32.0)
        body = sin(tau * 195.0 * t) * exp(-t * 45.0) * 0.35
        x[s0 + i] += amp * (env * noise * 0.85 + body)
    seed_box[0] = seed


def add_hat(x: list[float], t_s: float, amp: float, seed_box: list[int]) -> None:
    s0 = int(t_s * RATE)
    length = int(0.05 * RATE)
    prev = 0.0
    n = len(x)
    seed = seed_box[0]
    inv_24 = 1.0 / float(1 << 24)
    inv_r = 1.0 / RATE
    exp = math.exp
    for i in range(length):
        if s0 + i >= n:
            break
        seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
        nv = ((seed >> 8) * inv_24) * 2.0 - 1.0
        hp = nv - prev
        prev = nv
        t = i * inv_r
        x[s0 + i] += amp * exp(-t * 75.0) * hp * 0.6
    seed_box[0] = seed


def add_bass_note(x: list[float], t_s: float, dur: float, midi: int, amp: float) -> None:
    s0 = int(t_s * RATE)
    length = int(dur * RATE)
    f0 = 440.0 * (2.0 ** ((midi - 69.0) / 12.0))
    n = len(x)
    inv_r = 1.0 / RATE
    w0 = math.tau * f0 * inv_r
    sin = math.sin
    exp = math.exp
    for i in range(length):
        if s0 + i >= n:
            break
        t = i * inv_r
        env = min(t * 80.0, 1.0) * exp(-t * 1.4)
        ph = w0 * i
        y = sin(ph) + 0.55 * sin(2.0 * ph) + 0.25 * sin(3.0 * ph)
        x[s0 + i] += amp * env * y * 0.5


def make_full_band_clip(bars: int = 4) -> array:
    """Create a synthetic full-band clip (guitar + bass + rock drums @ 120 BPM)."""
    base_seq = [
        (synth.voicing(4, [0, 3, 7]), 4),
        (synth.voicing(0, [0, 4, 7]), 4),
        (synth.voicing(7, [0, 4, 7]), 4),
        (synth.voicing(2, [0, 4, 7]), 4),
    ]
    seq = [base_seq[i % 4] for i in range(bars)]
    x = [v * 0.45 for v in synth.strummed(seq, 120.0, RATE)]
    seed_box = [12345]
    total_beats = bars * 4
    for b in range(total_beats):
        t = b * 0.5
        if b % 2 == 0:
            add_kick(x, t, 0.75)
        else:
            add_snare(x, t, 0.55, seed_box)
        add_hat(x, t, 0.32, seed_box)
        add_hat(x, t + 0.25, 0.26, seed_box)
    base_bass = [28, 28, 36, 36, 31, 31, 38, 38]
    for i in range(bars * 2):
        add_bass_note(x, i * 1.0, 0.92, base_bass[i % 8], 0.70)
    return array("f", x)


class TestBand(unittest.TestCase):
    def test_full_band_detects_drums_bass_and_chords(self) -> None:
        x = make_full_band_clip(bars=4)
        a = analyse(x, RATE)
        band = a["band"]
        self.assertTrue(band["is_band"], f"expected full band: {band}")
        self.assertIn("drums", band["instruments"], f"{band['instruments']}")
        self.assertIn("bass", band["instruments"], f"{band['instruments']}")
        self.assertGreaterEqual(len(band["drums"]), 12, f"drums: {len(band['drums'])}")
        self.assertGreaterEqual(len(band["bass"]), 4, f"bass: {band['bass']}")
        self.assertTrue(
            any(abs(n["midi"] - 28) <= 1 or abs(n["midi"] - 31) <= 1 for n in band["bass"]),
            f"expected low bass notes E1/G1, got {band['bass']}",
        )
        c2 = next((n for n in band["bass"] if n["midi"] == 36), None)
        self.assertIsNotNone(c2, f"expected C2 bass note around 2.0s, got {band['bass']}")
        assert c2 is not None
        self.assertLessEqual(abs(c2["start"] - 2.0), 0.08, f"C2 start {c2['start']:.3f}")

        kicks = [h for h in band["drums"] if h["kind"] == "kick"]
        self.assertTrue(kicks, "expected kicks")
        kick2 = min(kicks, key=lambda h: abs(h["time"] - 2.0))
        self.assertLessEqual(abs(kick2["time"] - 2.0), 0.035, f"kick near 2.0s: {kick2['time']:.3f}")

    def test_long_band_track_with_tagger(self) -> None:
        # 14 seconds (>= 12 s) runs the tagger in analyse(). The hand-made one
        # only vetoes, so the DSP result stands (Rust without the model).
        x = make_full_band_clip(bars=7)
        with mock.patch.object(tagger, "_KIND", "approximate"):
            a = analyse(x, RATE)
        band = a["band"]
        self.assertTrue(band["is_band"], f"expected long full band: {band}")
        self.assertIn("drums", band["instruments"])
        self.assertIn("bass", band["instruments"])

    @unittest.skipUnless(tagger.tagger_kind() == "neural", "onnxruntime/numpy or the model missing")
    def test_long_band_track_with_the_neural_tagger(self) -> None:
        # Same clip with EfficientAT: the synthetic bass is vetoed (bass ~0.003),
        # drums follow the model's gate. The Rust engine 1.2.9 with the model
        # answers the same for this clip (["chords", "drums"], no bass); its
        # drum score sits right at the 0.16 gate, so only the rule is pinned.
        x = make_full_band_clip(bars=7)
        tag = tagger.tag_audio(x, RATE, None)
        assert tag is not None
        self.assertTrue(tag.neural)
        band = analyse(x, RATE)["band"]
        self.assertNotIn("bass", band["instruments"])
        self.assertEqual(band["bass"], [])
        self.assertEqual("drums" in band["instruments"], tag.allows_drums(), f"{band['instruments']}")

    def test_solo_guitar_strums_do_not_trigger_fake_drums_or_bass(self) -> None:
        seq = [
            (synth.voicing(7, [0, 4, 7]), 4),
            (synth.voicing(4, [0, 3, 7]), 4),
            (synth.voicing(0, [0, 4, 7]), 4),
            (synth.voicing(2, [0, 4, 7]), 4),
        ]
        x = synth.strummed(seq, 110.0, RATE)
        a = analyse(x, RATE)
        band = a["band"]
        self.assertFalse(band["is_band"], f"solo guitar must not be flagged as band: {band}")
        self.assertEqual(band["drums"], [], f"solo guitar must have no drums: {band['drums']}")
        self.assertEqual(band["bass"], [], f"solo guitar must have no bass: {band['bass']}")

    def test_silence_gives_empty_band(self) -> None:
        x = array("f", [0.0]) * (RATE * 3)
        a = analyse(x, RATE)
        band = a["band"]
        self.assertFalse(band["is_band"])
        self.assertEqual(band["drums"], [])
        self.assertEqual(band["bass"], [])

    def test_standalone_analyse_band_api_and_cancel(self) -> None:
        x = make_full_band_clip(bars=4)
        events: list[tuple[str, float]] = []
        beats_grid = [i * 0.5 for i in range(16)]
        res = analyse_band(
            x,
            RATE,
            beats=beats_grid,
            cancel=threading.Event(),
            progress=lambda stage, frac: events.append((stage, frac)),
        )
        self.assertIn("is_band", res)
        self.assertIn("instruments", res)
        self.assertIn("bass", res)
        self.assertIn("drums", res)
        self.assertTrue(events and all(s == "band" for s, _ in events))
        self.assertEqual(events[-1][1], 1.0)

        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            analyse_band(x, RATE, beats=beats_grid, cancel=ev)


if __name__ == "__main__":
    unittest.main()
