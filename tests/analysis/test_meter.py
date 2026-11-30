"""Time signature detection (port of the `meter.rs` tests plus beat-level
grooves in 4/4, 3/4, 5/4 Take Five, 6/8 and 7/8)."""

from __future__ import annotations

import math
import unittest

from engine import analysis as A
from engine.analysis import beats as B
from engine.analysis import chords as C
from engine.analysis import melody as M
from engine.analysis import meter
from engine.analysis.band import BeatLevels

from tests.analysis.synth import strummed, voicing

NAN = math.nan
RATE = 22050


def pattern(n: int, p: int, on: tuple[int, ...]) -> list[float]:
    """Pulse train: 1 at positions ``on`` within a period of ``p``."""
    return [1.0 if i % p in on else 0.0 for i in range(n)]


def best_comb(x: list[float]) -> int:
    ac = meter.autocorr(x)
    return max(meter.CANDIDATES, key=lambda m: meter.comb(ac, m))


def seg(start: float, end: float, root: int, minor: bool = False, energy: float = 1.0) -> C.Segment:
    treble = [0.0] * 12
    for iv in (0, 3 if minor else 4, 7):
        treble[(root + iv) % 12] = 1.0
    bass = [0.0] * 12
    bass[root % 12] = 1.0
    return C.Segment(start=start, end=end, treble=treble, bass=bass, energy=energy)


def groove(bar: list[tuple[float, float, float]], chords_per_bar: list[tuple[int, bool]], bars: int,
           bpm: float, roots: list[tuple[int, bool]] | None = None):
    """Beat-level features of a groove: ``bar`` = (kick, snare, hat) per beat;
    ``chords_per_bar`` = the chord on each beat of the bar, or with ``roots``
    one chord per bar cycling through ``roots``. Returns beats, segments,
    pass-1 spans, onset and levels."""
    bpb = len(bar)
    p = 60.0 / bpm
    n = bpb * bars
    beats = [i * p for i in range(n)]
    segs = []
    for i, b in enumerate(beats):
        if roots is not None:
            r, mi = roots[(i // bpb) % len(roots)]
        else:
            r, mi = chords_per_bar[i % bpb]
        segs.append(seg(b, b + p, r, mi))
    spans, _ = C.decode(segs, None, None)
    kick = [bar[i % bpb][0] for i in range(n)]
    snare = [bar[i % bpb][1] for i in range(n)]
    hat = [bar[i % bpb][2] for i in range(n)]
    onset = [max(k, s, h) for k, s, h in zip(kick, snare, hat)]
    levels = BeatLevels(kick=kick, snare=snare, hat=hat, bass=[0.3 + 0.7 * k for k in kick],
                        rms=[0.5 + 0.1 * o for o in onset])
    return beats, segs, spans, onset, levels


class CombTest(unittest.TestCase):
    def test_comb_contrast_finds_the_period_of_asymmetric_bars(self):
        # 3+2 (Take Five), 2+2+3, waltz, 6/8 (strong 1, medium 4), 4/4.
        self.assertEqual(best_comb(pattern(80, 5, (0, 3))), 5)
        self.assertEqual(best_comb(pattern(84, 7, (0, 2, 4))), 7)
        self.assertEqual(best_comb(pattern(60, 3, (0,))), 3)
        # Per-instrument series keep 6/8; summed into one they would look like 3.
        self.assertEqual(best_comb(pattern(72, 6, (0,))), 6)
        self.assertEqual(best_comb(pattern(72, 6, (3,))), 6)
        summed = [(1.0, 0.0, 0.0, 0.8, 0.0, 0.0)[i % 6] for i in range(72)]
        self.assertEqual(best_comb(summed), 3)
        self.assertEqual(best_comb(pattern(64, 4, (0,))), 4)
        # Flat and short series have no autocorrelation.
        self.assertTrue(all(math.isnan(v) for v in meter.autocorr([1.0] * 40)))
        self.assertTrue(all(math.isnan(v) for v in meter.autocorr([1.0, 0.0, 1.0])[1:]))
        self.assertIsNone(meter.comb([NAN] * (meter.MAX_LAG + 1), 4))

    def test_choice_rules_prefer_four_over_two_and_three_over_six(self):
        t: list = [None] * 8
        for m in meter.CANDIDATES:
            t[m] = 0.0
        self.assertEqual(meter.choose(t), 4)
        t[2], t[4] = 0.3, 0.1  # 2 slightly ahead of 4: still 4
        self.assertEqual(meter.choose(t), 4)
        t[2] = 0.6
        self.assertEqual(meter.choose(t), 2)
        t = [0.0] * 8
        t[6], t[3] = 0.5, 0.4  # 6 slightly ahead of 3: 3
        self.assertEqual(meter.choose(t), 3)
        t[6] = 0.8
        self.assertEqual(meter.choose(t), 6)
        t = [0.0] * 8
        t[4], t[5] = 0.3, 0.35  # just above 4/4 is not enough
        self.assertEqual(meter.choose(t), 4)
        t[5] = 0.6
        self.assertEqual(meter.choose(t), 5)
        self.assertEqual(meter.choose([None] * 8), 4)  # no evidence at all

    def test_missing_lags_stay_missing_in_the_prominence(self):
        sim = [NAN] * (meter.MAX_LAG + 2)
        sim[0] = 1.0
        for lag, v in ((1, 0.2), (2, 0.2), (3, 0.9), (4, 0.2), (5, 0.2), (6, 0.9)):
            sim[lag] = v
        p = meter.prominence(sim)
        self.assertAlmostEqual(p[3], 0.7, places=12)
        self.assertEqual(p[4], 0.0)
        # Lag 6 has a missing neighbour (7), lags 7… are missing: NaN, not 0.
        self.assertTrue(all(math.isnan(v) for v in p[6:]), p)
        # So 4 has a single tooth → no score (zeros at 8, 12, 16 would have given one).
        self.assertIsNone(meter.comb(p, 4))

    def test_units_and_labels(self):
        self.assertEqual(meter.beat_unit(6, 90.0), 8)
        self.assertEqual(meter.beat_unit(7, 160.0), 8)
        self.assertEqual(meter.beat_unit(7, 120.0), 4)
        self.assertEqual(meter.beat_unit(5, 170.0), 4)
        self.assertEqual(meter.label(5, 4), "5/4")
        self.assertEqual(meter.detect_meter([0.0, 0.5], [], [], [], BeatLevels(), 120.0), (4, 4))


def solo_track(n: int, chord_roots: list[int]):
    """One segment per beat with one pitch class per chord, cycling."""
    beats = [i * 0.5 for i in range(n)]
    segs = []
    for i, b in enumerate(beats):
        treble = [0.0] * 12
        treble[chord_roots[i % len(chord_roots)]] = 1.0
        segs.append(C.Segment(start=b, end=b + 0.5, treble=treble, bass=[0.0] * 12, energy=1.0))
    return beats, segs


class RobustnessTest(unittest.TestCase):
    def test_near_silent_drum_channels_do_not_veto_the_metre(self):
        # Acoustic solos in 3/4 and 5/4: drum channels near-silent (uneven
        # but far too quiet for an autocorrelation).
        for roots, want in (([0, 4, 8], 3), ([0, 2, 4, 7, 9], 5)):
            n = 60
            beats, segs = solo_track(n, roots)
            tiny = [1e-7 if i % 2 == 0 else 3e-7 for i in range(n)]
            levels = BeatLevels(kick=list(tiny), snare=list(tiny), hat=list(tiny), bass=[], rms=[0.5] * n)
            scores = meter.meter_scores(beats, segs, [], [], levels)
            self.assertIsNotNone(scores[4], scores)
            self.assertEqual(meter.choose(scores), want, scores)
            # NaN / negative / infinite levels are harmless too.
            bad = BeatLevels(kick=list(tiny), snare=list(tiny), hat=list(tiny), bass=[], rms=[0.5] * n)
            bad.kick[3] = NAN
            bad.snare[5] = -1.0
            bad.hat[7] = math.inf
            self.assertEqual(meter.detect_meter(beats, segs, [], [], bad, 120.0)[0], want)

    def test_non_finite_segments_are_skipped(self):
        beats, segs = solo_track(60, [0, 4, 8])
        segs[4].energy = NAN
        segs[5].treble[0] = math.inf
        segs[6].bass[2] = NAN
        self.assertEqual(meter.detect_meter(beats, segs, [], [], BeatLevels(), 120.0)[0], 3)

    def test_missing_or_mismatched_inputs(self):
        beats, segs = solo_track(20, [0])
        # A dwell on one chord, no drums: 4/4 by the prior.
        self.assertEqual(meter.detect_meter(beats, segs, [], [], BeatLevels(), 120.0), (4, 4))
        # Levels of the wrong length are ignored.
        self.assertEqual(meter.detect_meter(beats, segs, [], [1.0], BeatLevels(kick=[1.0, 0.0]), 120.0), (4, 4))
        # No segments at all.
        self.assertEqual(meter.detect_meter(beats, [], [], [], BeatLevels(), 120.0), (4, 4))


class GrooveTest(unittest.TestCase):
    def assert_meter(self, feats, tempo: float, want: str) -> None:
        beats, segs, spans, onset, levels = feats
        scores = meter.meter_scores(beats, segs, spans, onset, levels)
        got = meter.label(*meter.detect_meter(beats, segs, spans, onset, levels, tempo))
        self.assertEqual(got, want, f"scores {scores}")

    def test_rock_groove_is_four_four(self):
        bar = [(1.0, 0.0, 0.5), (0.0, 0.9, 0.5), (0.8, 0.0, 0.5), (0.0, 0.9, 0.5)]
        roots = [(0, False), (7, False), (9, True), (5, False)]
        self.assert_meter(groove(bar, [], 16, 120.0, roots), 120.0, "4/4")

    def test_waltz_is_three_four(self):
        bar = [(1.0, 0.0, 0.4), (0.0, 0.5, 0.4), (0.0, 0.5, 0.4)]
        roots = [(0, False), (7, False), (7, False), (0, False), (5, False), (0, False), (7, False), (0, False)]
        self.assert_meter(groove(bar, [], 16, 132.0, roots), 132.0, "3/4")

    def test_take_five_is_five_four_with_beat_one_on_ebm(self):
        # Ebm 3 beats + Bbm 2 beats, kick on 1, snare on 4, ride on every beat.
        bar = [(1.0, 0.0, 0.6), (0.0, 0.0, 0.4), (0.0, 0.0, 0.4), (0.5, 0.8, 0.5), (0.0, 0.0, 0.4)]
        per_beat = [(3, True)] * 3 + [(10, True)] * 2
        beats, segs, spans, onset, levels = feats = groove(bar, per_beat, 16, 150.0)
        self.assert_meter(feats, 150.0, "5/4")
        acc = meter.downbeat_accents(levels, len(beats))
        self.assertIsNotNone(acc)
        self.assertEqual(C.downbeat_phase_with_accents(beats, spans, segs, 5, acc), 0)

    def test_compound_ballad_is_six_eight(self):
        bar = [(1.0, 0.0, 0.4), (0.0, 0.0, 0.3), (0.0, 0.0, 0.3), (0.3, 0.8, 0.4), (0.0, 0.0, 0.3), (0.0, 0.0, 0.3)]
        roots = [(9, True), (5, False), (0, False), (7, False)]
        self.assert_meter(groove(bar, [], 12, 132.0, roots), 132.0, "6/8")

    def test_two_two_three_groove_is_seven_eight(self):
        bar = [(1.0, 0.0, 0.5), (0.0, 0.0, 0.3), (0.0, 0.7, 0.5), (0.0, 0.0, 0.3), (0.6, 0.0, 0.5),
               (0.0, 0.6, 0.3), (0.0, 0.0, 0.3)]
        roots = [(2, True), (0, False), (10, False), (9, False)]
        self.assert_meter(groove(bar, [], 12, 144.0, roots), 144.0, "7/8")
        # The same groove at a slower tempo counts quarters.
        self.assert_meter(groove(bar, [], 12, 120.0, roots), 120.0, "7/4")


class DownbeatTest(unittest.TestCase):
    def vamp(self, per_beat: list[int], bars: int):
        n = len(per_beat) * bars
        beats = [i * 0.5 for i in range(n)]
        segs = [seg(beats[i], beats[i] + 0.5, per_beat[i % len(per_beat)], True) for i in range(n)]
        spans, _ = C.decode(segs, None, None)
        return beats, spans, segs

    def test_five_four_downbeat_is_the_long_tonic_chord_in_every_rotation(self):
        bar = [3, 3, 3, 10, 10]
        for rot in range(5):
            per_beat = [bar[(k + rot) % 5] for k in range(5)]
            beats, spans, segs = self.vamp(per_beat, 8)
            p = C.downbeat_phase(beats, spans, segs, 5)
            self.assertEqual(per_beat[p], 3, f"rotation {rot}: phase {p}")
            self.assertEqual(per_beat[(p + 4) % 5], 10)

    def test_accents_decide_a_bar_without_chord_changes(self):
        beats, spans, segs = self.vamp([0], 21)
        acc = [1.0 if i % 7 == 2 else 0.1 for i in range(21)]
        self.assertEqual(C.downbeat_phase_with_accents(beats, spans, segs, 7, acc), 2)
        # Too few beats for a bar; mismatched accents ignored; non-finite accents skipped.
        self.assertEqual(C.downbeat_phase(beats[:3], spans, segs, 4), 0)
        self.assertEqual(C.downbeat_phase_with_accents(beats, spans, segs, 7, [1.0]),
                         C.downbeat_phase(beats, spans, segs, 7))
        acc[5] = NAN
        acc[6] = math.inf
        self.assertEqual(C.downbeat_phase_with_accents(beats, spans, segs, 7, acc), 2)

    def test_four_four_default_is_unchanged(self):
        beats, spans, segs = self.vamp([0, 0, 5, 5, 7, 7, 0, 0], 4)
        self.assertEqual(C.downbeat_phase(beats, spans, segs), C.downbeat_phase(beats, spans, segs, 4))


class SampleAtTest(unittest.TestCase):
    def test_window_maximum_nearest_frame_and_non_finite_values(self):
        series = [0.0, 1.0, 5.0, NAN, 2.0, 0.5]
        # Frames at 0.1 s steps; window ±0.05 s.
        self.assertEqual(B.sample_at(series, 0.1, 0.0, [0.2], 0.05), [5.0])
        self.assertEqual(B.sample_at(series, 0.1, 0.0, [0.3], 0.05), [0.0])  # the only frame is NaN
        self.assertEqual(B.sample_at(series, 0.1, 0.0, [0.21], 0.001), [5.0])  # between frames: the nearest
        self.assertEqual(B.sample_at(series, 0.1, 0.0, [0.35], 0.06), [2.0])
        self.assertEqual(B.sample_at(series, 0.1, 0.0, [NAN, math.inf, -5.0, 99.0], 0.05), [0.0] * 4)
        self.assertEqual(B.sample_at([], 0.1, 0.0, [0.1], 0.05), [0.0])
        self.assertEqual(B.sample_at(series, 0.0, 0.0, [0.1], 0.05), [0.0])
        self.assertEqual(B.sample_at(series, NAN, 0.0, [0.1], 0.05), [0.0])


class PipelineTest(unittest.TestCase):
    def test_analyse_reports_the_time_signature(self):
        c, g, am, f = voicing(0, [0, 4, 7]), voicing(7, [0, 4, 7]), voicing(9, [0, 3, 7]), voicing(5, [0, 4, 7])
        x = strummed([(c, 4), (g, 4), (am, 4), (f, 4)] * 2, 120.0, RATE)
        a = A.analyse(x, RATE)
        self.assertEqual(a["time_signature"], "4/4")
        self.assertIn(a["time_signature"], ("2/4", "3/4", "4/4", "5/4", "6/8", "7/4", "7/8"))
        # Downbeats are every beats_per_bar-th beat.
        bpb = int(a["time_signature"].split("/")[0])
        bt = a["beats"]
        idx = [bt.index(d) for d in a["downbeats"]]
        self.assertTrue(all((j - idx[0]) % bpb == 0 for j in idx), (idx, bpb))
        self.assertEqual(len(B.beats(x, RATE, None).onset), len(B.beats(x, RATE, None).beats))

    def test_melody_sections_follow_the_bar_length(self):
        beats = [i * 0.5 for i in range(40)]
        for bpb in (3, 4, 5):
            secs = M.sections([], [], beats, 20.0, None, bpb)
            self.assertTrue(secs)
        # analyse_melody accepts beats_per_bar (and falls back to 4 on junk).
        x = strummed([(voicing(0, [0, 4, 7]), 4)], 120.0, RATE)
        for bpb in (5, 0, True):
            out = A.analyse_melody(x, RATE, beats=beats[:4], beats_per_bar=bpb)
            self.assertIn("sections", out)


if __name__ == "__main__":
    unittest.main()
