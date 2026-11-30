"""End-to-end unit tests for `engine.analysis.analyse` (port of `mod.rs` tests)."""

from __future__ import annotations

import json
import math
import threading
import unittest
from array import array
from typing import Any

from engine.analysis import Cancelled, analyse
from tests.analysis import synth

RATE = 22050


def _r3(x: float) -> float:
    return math.floor(x * 1000.0 + 0.5) / 1000.0


def _run(chords: list[tuple[list[int], int]], bpm: float) -> dict[str, Any]:
    x = synth.strummed(chords, bpm, RATE)
    return analyse(x, RATE, stereo=None, cancel=threading.Event(), progress=lambda _s, _f: None)


def _labels(a: dict[str, Any]) -> list[str]:
    return [c["label"] for c in a["chords"] if c["label"] != "N"]


def _at(a: dict[str, Any], t: float) -> str:
    for c in a["chords"]:
        if c["start"] <= t < c["end"]:
            return c["label"]
    return ""


class TestAnalysis(unittest.TestCase):
    def test_detects_c_g_am_em_d7(self) -> None:
        seq = [
            (synth.voicing(0, [0, 4, 7]), 4),      # C
            (synth.voicing(7, [0, 4, 7]), 4),      # G
            (synth.voicing(9, [0, 3, 7]), 4),      # Am
            (synth.voicing(4, [0, 3, 7]), 4),      # Em
            (synth.voicing(2, [0, 4, 7, 10]), 4),  # D7
        ]
        a = _run(seq, 120.0)
        self.assertEqual(_labels(a), ["C", "G", "Am", "Em", "D7"], f"{a['chords']}")
        for i, lbl in enumerate(("C", "G", "Am", "Em", "D7")):
            self.assertEqual(_at(a, i * 2.0 + 1.0), lbl)
        for i, c in enumerate(a["chords"][1:], start=1):
            self.assertLessEqual(abs(c["start"] - i * 2.0), 0.5, f"chord {i} starts at {c['start']}")
        self.assertLessEqual(abs(a["tempo_bpm"] - 120.0), 2.0, f"tempo {a['tempo_bpm']}")

    def test_detects_sevenths_and_sus(self) -> None:
        seq = [
            (synth.voicing(9, [0, 3, 7, 10]), 4),  # Am7
            (synth.voicing(5, [0, 4, 7, 11]), 4),  # Fmaj7
            (synth.voicing(2, [0, 5, 7]), 4),      # Dsus4
            (synth.voicing(2, [0, 4, 7]), 4),      # D
            (synth.voicing(4, [0, 4, 7, 10]), 4),  # E7
        ]
        a = _run(seq, 100.0)
        self.assertEqual(_labels(a), ["Am7", "Fmaj7", "Dsus4", "D", "E7"], f"{a['key']} {a['chords']}")

    def test_key_of_g_major_progression(self) -> None:
        seq = [
            (synth.voicing(7, [0, 4, 7]), 4),
            (synth.voicing(0, [0, 4, 7]), 4),
            (synth.voicing(2, [0, 4, 7]), 4),
            (synth.voicing(7, [0, 4, 7]), 4),
            (synth.voicing(4, [0, 3, 7]), 4),
            (synth.voicing(2, [0, 4, 7]), 4),
            (synth.voicing(7, [0, 4, 7]), 4),
        ]
        a = _run(seq, 110.0)
        k = a["key"]
        self.assertIsNotNone(k)
        self.assertEqual((k["root"], k["mode"]), ("G", "major"))

    def test_key_of_a_minor_progression(self) -> None:
        seq = [
            (synth.voicing(9, [0, 3, 7]), 4),
            (synth.voicing(2, [0, 3, 7]), 4),
            (synth.voicing(4, [0, 4, 7]), 4),
            (synth.voicing(9, [0, 3, 7]), 4),
        ]
        a = _run(seq, 100.0)
        k = a["key"]
        self.assertIsNotNone(k)
        self.assertEqual((k["root"], k["mode"]), ("A", "minor"), f"{a['chords']}")

    def test_flat_key_spells_flats(self) -> None:
        seq = [
            (synth.voicing(5, [0, 4, 7]), 4),
            (synth.voicing(10, [0, 4, 7]), 4),
            (synth.voicing(0, [0, 4, 7]), 4),
            (synth.voicing(5, [0, 4, 7]), 4),
        ]
        a = _run(seq, 120.0)
        self.assertEqual(a["key"]["root"], "F")
        self.assertEqual(_labels(a), ["F", "Bb", "C", "F"])

    def test_detuned_song_still_detected(self) -> None:
        seq = (([48, 60, 64, 67], 2.0), ([43, 55, 59, 62], 2.0), ([45, 57, 60, 64], 2.0))
        x = array("f")
        for notes, secs in seq:
            x.extend(synth.chord_tone(notes, secs, RATE, -0.35))
        a = analyse(x, RATE)
        self.assertLessEqual(abs(a["tuning_cents"] + 35.0), 8.0, f"tuning {a['tuning_cents']}")
        self.assertEqual(_labels(a), ["C", "G", "Am"], f"{a['chords']}")

    def test_downbeats_follow_chord_changes(self) -> None:
        seq = [
            (synth.voicing(r, [0, 3, 7] if r == 9 else [0, 4, 7]), 4)
            for r in (0, 7, 9, 5, 0, 7)
        ]
        a = _run(seq, 120.0)
        for d in a["downbeats"]:
            bar = d / 2.0
            self.assertLess(abs(bar - round(bar)) * 2.0, 0.1, f"downbeat {d} not on bar line")
        self.assertGreaterEqual(len(a["downbeats"]), 4)

    def test_silence_is_no_chord(self) -> None:
        x = array("f", [0.0]) * (RATE * 4)
        a = analyse(x, RATE)
        self.assertTrue(all(c["label"] == "N" for c in a["chords"]), f"{a['chords']}")
        self.assertIsNone(a["key"])

    def test_cancel_is_honoured(self) -> None:
        x = array("f", [0.1]) * (RATE * 4)
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            analyse(x, RATE, cancel=ev)

    def test_tiny_track_still_has_one_chord_span(self) -> None:
        for n in (0, 1, 10, 3000):
            x = array("f", [0.1]) * n
            a = analyse(x, RATE)
            self.assertTrue(a["chords"], f"n={n}")
            self.assertEqual(a["chords"][0]["start"], 0.0)
            self.assertEqual(a["chords"][-1]["end"], _r3(n / RATE))

    def test_infinite_input_keeps_numeric_tuning(self) -> None:
        x = synth.chord_tone([48, 60, 64, 67], 2.0, RATE, 0.0)
        x[5000] = float("inf")
        a = analyse(x, RATE)
        self.assertTrue(math.isfinite(a["tuning_cents"]))

    def test_result_json_shape_and_progress(self) -> None:
        seq = [(synth.voicing(0, [0, 4, 7]), 4), (synth.voicing(7, [0, 4, 7]), 4)]
        x = synth.strummed(seq, 120.0, RATE)
        events: list[tuple[str, float]] = []
        a = analyse(x, RATE, stereo=None, cancel=threading.Event(), progress=lambda s, f: events.append((s, f)))
        # Exact top-level keys from Maprisma Chords engine/README.md
        self.assertEqual(
            set(a.keys()),
            {"key", "tempo_bpm", "tempo_alternatives", "time_signature", "beats", "downbeats", "chords",
             "tuning_cents", "melody", "band"},
        )
        self.assertRegex(a["time_signature"], r"^[2-7]/(4|8)$")
        # Must be cleanly JSON-serializable without NaN/Inf
        encoded = json.dumps(a, allow_nan=False)
        self.assertTrue(encoded)
        # Progress reported with stage "analyse", non-decreasing 0..1
        self.assertTrue(events)
        self.assertTrue(all(s == "analyse" for s, _ in events))
        self.assertEqual(events[0][1], 0.0)
        self.assertEqual(events[-1][1], 1.0)
        fracs = [f for _, f in events]
        self.assertEqual(fracs, sorted(fracs))


if __name__ == "__main__":
    unittest.main()
