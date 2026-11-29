"""Regression tests for the Group E review fixes in `engine.analysis`
(agy H6, H7, H8, M6, M7, M8, L6, L7; CR H2). Synthetic signals only."""

from __future__ import annotations

import bisect
import math
import random
import threading
import tracemalloc
import unittest
from array import array
from unittest import mock

import engine.analysis as A
from engine.analysis import Cancelled, band, beats, chords, fft, melody, spectrum, tagger
from engine.analysis.tagger import InstStat, TagTrack, TagWindow, InstProbs
from tests.analysis import synth
from tests.analysis.test_band import make_full_band_clip

RATE = 22050
NAN = float("nan")
INF = float("inf")


def _song(seconds: float) -> array:
    seq = [(synth.voicing(0, [0, 4, 7]), 4), (synth.voicing(7, [0, 4, 7]), 4),
           (synth.voicing(9, [0, 3, 7]), 4), (synth.voicing(5, [0, 4, 7]), 4)]
    bars = int(seconds / 8.0) + 1
    x = synth.strummed(seq * bars, 120.0, RATE)
    return x[: int(seconds * RATE)]


def _stat(v: float) -> InstStat:
    return InstStat(max=v, p95=v, p85=v, mean=v)


def _tag(v: float, *, neural: bool, drums: float | None = None, bass: float | None = None) -> TagTrack:
    """A flat tag track: every class at ``v`` (drums/bass overridable)."""
    d = v if drums is None else drums
    b = v if bass is None else bass
    p = InstProbs(guitar=v, violin=v, flute=v, keys=v, saxophone=v, trumpet=v, bass=b, drums=d, percussion=v)
    return TagTrack(windows=[TagWindow(0.0, 1e9, p)], guitar=_stat(v), violin=_stat(v), flute=_stat(v),
                    keys=_stat(v), saxophone=_stat(v), trumpet=_stat(v), bass=_stat(b), drums=_stat(d),
                    percussion=_stat(v), neural=neural)


class TestNonFinite(unittest.TestCase):
    def test_sanitize_catches_nan_anywhere(self) -> None:  # agy H6
        x = array("f", [0.1, 0.2, 0.3, 0.4])
        for pos in range(4):
            y = array("f", x)
            y[pos] = NAN
            out = fft.sanitize_samples(y)
            self.assertTrue(all(math.isfinite(v) for v in out), f"NaN at {pos} kept")
            self.assertEqual(out[pos], 0.0)
        clean = array("f", x)
        self.assertIs(fft.sanitize_samples(clean), clean)  # no copy for clean input

    def test_nan_inside_a_band_song_does_not_crash(self) -> None:  # agy H6
        x = make_full_band_clip(bars=2)
        x[len(x) // 3] = NAN
        x[len(x) // 2] = INF
        a = A.analyse(x, RATE)
        self.assertTrue(a["chords"])
        b = A.analyse_band(x, RATE)
        self.assertIn("is_band", b)

    def test_one_inf_sample_keeps_the_beats(self) -> None:  # agy H7
        x = _song(8.0)
        clean = beats.beats(x, RATE, None)
        y = array("f", x)
        y[1234] = INF
        # beats() itself (not only analyse) must survive an unsanitised Inf
        hit = beats.beats(y, RATE, None)
        self.assertGreater(len(clean.beats), 8)
        self.assertEqual(len(hit.beats), len(clean.beats))
        self.assertAlmostEqual(hit.tempo_bpm, clean.tempo_bpm, delta=1.0)

    def test_round_half_away_and_clamps_take_non_finite(self) -> None:  # agy M8
        for f in (A._round_half_away, melody._round_half_away):
            self.assertEqual(f(NAN), 0.0)
            self.assertEqual(f(INF), 0.0)
            self.assertEqual(f(-INF), 0.0)
            self.assertEqual(f(2.5), 3.0)
            self.assertEqual(f(-2.5), -3.0)
        self.assertEqual(melody._clamp(NAN, 0.0, 1.0), 0.0)
        self.assertEqual(tagger._clamp01(NAN), 0.0)

    def test_pick_peaks_ignores_non_finite_neighbours(self) -> None:  # agy M8
        n = 1024
        mag = [0.0] * (n // 2 + 1)
        mag[100] = 1.0
        mag[99] = NAN
        mag[200] = 1.0
        mag[199] = 0.2
        mag[201] = 0.1
        peaks = spectrum.pick_peaks(mag, float(RATE), n, 50.0, 6000.0)
        self.assertTrue(all(math.isfinite(p.freq) and math.isfinite(p.amp) for p in peaks))
        self.assertEqual(len(peaks), 1)
        self.assertAlmostEqual(peaks[0].freq, 200 * RATE / n, delta=RATE / n)

    def test_find_key_with_nan_still_finds_the_key(self) -> None:  # agy M8
        c_major = [5.0, 0.1, 2.0, 0.1, 3.0, 2.0, 0.1, 4.0, 0.1, 2.0, 0.1, 1.0]
        ref = chords.find_key(c_major)
        poisoned = list(c_major)
        poisoned[1] = NAN
        k = chords.find_key(poisoned)
        self.assertIsNotNone(k)
        assert k is not None and ref is not None
        self.assertEqual((k.root, k.minor), (ref.root, ref.minor))
        self.assertTrue(math.isfinite(k.confidence))


class TestExtremeFinite(unittest.TestCase):  # agy L4 (rest of M8)
    """Finite but extreme float64 (~1e308) in direct calls never overflow."""

    def test_pick_peaks_with_huge_magnitudes(self) -> None:
        mag = [0.0, 1e300, 1.5e308, 1e308, 0.0, 0.0]
        peaks = spectrum.pick_peaks(mag, 6, 10, 0, 6)  # raised OverflowError (math.exp)
        self.assertEqual(len(peaks), 1)
        self.assertTrue(math.isfinite(peaks[0].amp) and math.isfinite(peaks[0].freq))

    def test_find_key_with_huge_bins(self) -> None:
        huge = chords.find_key([1e308] * 6 + [0.0] * 6)  # confidence was NaN
        plain = chords.find_key([1.0] * 6 + [0.0] * 6)
        assert huge is not None and plain is not None
        self.assertTrue(math.isfinite(huge.confidence))
        self.assertEqual((huge.root, huge.minor), (plain.root, plain.minor))
        self.assertAlmostEqual(huge.confidence, plain.confidence, places=12)

    def test_band_r3_with_extremes(self) -> None:
        self.assertEqual(band._r3(1e308), 1e308)  # raised OverflowError (floor of inf)
        self.assertEqual(band._r3(-1e308), -1e308)
        self.assertEqual(band._r3(NAN), 0.0)
        self.assertEqual(band._r3(INF), 0.0)
        self.assertEqual(band._r3(1.2345), 1.235)
        self.assertEqual(band._r3(-2.0005), -2.001)


class TestInputs(unittest.TestCase):  # agy L6
    def test_invalid_rate_is_a_value_error(self) -> None:
        x = array("f", [0.0]) * 1000
        for rate in (0, -22050, True, 22050.5):
            for fn in (A.analyse, A.analyse_melody, A.analyse_band):
                with self.assertRaises(ValueError, msg=f"{fn.__name__} rate={rate!r}"):
                    fn(x, rate)

    def test_bad_stereo_is_ignored(self) -> None:
        x = _song(2.0)
        ref = A.analyse_melody(x, RATE)
        for st in ((array("f", [0.1] * 8), 2, 0), (array("f", [0.1] * 8), 2, -5), (array("f", [0.1] * 8), 3, RATE),
                   (array("f"), 2, RATE), ("junk",), None):
            m = A.analyse_melody(x, RATE, stereo=st)
            self.assertEqual(len(m["notes"]), len(ref["notes"]), f"stereo={st!r}")

    def test_note_pans_clamp_negative_starts(self) -> None:
        n = melody.Note(start=-1.0, end=0.5, midi=60, cents=0.0, velocity=0.5, confidence=0.5)
        pcm = array("f", [0.5, -0.5] * 22050)
        pans = melody._compute_note_stereo_pans([n], (pcm, 2, RATE))
        self.assertEqual(len(pans), 1)
        self.assertTrue(math.isfinite(pans[0]))
        self.assertEqual(melody._compute_note_stereo_pans([n], (pcm, 2, 0)), [0.0])

    def test_tempo_period_on_a_flat_envelope(self) -> None:
        for env in ([0.0] * 50, [1.0] * 5, [1.0, 0.0] * 3, []):
            beats.tempo_period(beats.Onsets(env=list(env), fps=86.13, offset_s=0.0))  # never raises


class TestCancel(unittest.TestCase):  # agy M6
    def _cancel_at(self, fn, x, at: float, **kw) -> None:
        ev = threading.Event()

        def progress(_stage, f):
            if f >= at:
                ev.set()

        with self.assertRaises(Cancelled):
            fn(x, RATE, cancel=ev, progress=progress, **kw)

    def test_cancel_during_the_tagger_raises(self) -> None:
        x = _song(14.0)
        ev = threading.Event()

        def provider():
            ev.set()
            return tagger.tag_audio(x, RATE, ev)

        with self.assertRaises(Cancelled):
            A.analyse_melody(x, RATE, cancel=ev, tag_provider=provider)
        with self.assertRaises(Cancelled):
            tagger.tag_audio_approximate(x, RATE, ev)

    def test_cancel_in_the_melody_recovery_raises(self) -> None:
        # 0.88+ of the melody step = the recovery passes after the STFT.
        x = _song(6.0)
        ev = threading.Event()
        real = melody.recover_keys_accompaniment

        def cancel_then_run(*a, **k):
            ev.set()
            return real(*a, **k)

        with mock.patch.object(melody, "recover_keys_accompaniment", cancel_then_run):
            with self.assertRaises(Cancelled):
                melody.transcribe_with_capture(x, RATE, None, None, melody.CaptureLevel.MAX, ev)

    def test_cancel_late_in_band_and_melody_raises(self) -> None:
        x = make_full_band_clip(bars=2)
        self._cancel_at(A.analyse_band, x, 0.9)
        self._cancel_at(A.analyse_melody, x, 0.9)
        self._cancel_at(A.analyse, x, 0.95)


class TestLongTrackLoops(unittest.TestCase):  # agy M7
    def test_beat_sync_equals_the_full_scan(self) -> None:
        rnd = random.Random(7)
        hop, off = 512 / RATE, 0.0116
        frames = [spectrum.ChromaFrame(treble=[rnd.random() for _ in range(12)], energy=1.0,
                                     bass=[rnd.random() for _ in range(12)]) for _ in range(900)]
        bounds = sorted({0.0, *(rnd.uniform(0, 900 * hop) for _ in range(60)), 900 * hop + 0.3})
        segs = chords.beat_sync(frames, hop, off, bounds)

        # the old O(beats × frames) definition
        want = []
        for a, b in zip(bounds, bounds[1:]):
            if b - a < 1e-3:
                continue
            idx = [i for i in range(len(frames)) if a <= off + i * hop < b]
            want.append((a, b, len(idx)))
        self.assertEqual(len(segs), len(want))
        for s, (a, b, _n) in zip(segs, want):
            self.assertAlmostEqual(s.start, a)
            self.assertAlmostEqual(s.end, b)

    def test_downbeat_phase_matches_a_linear_scan(self) -> None:
        x = _song(16.0)
        a = A.analyse(x, RATE)
        self.assertTrue(a["downbeats"])
        # the chord changes of this progression are on bar lines
        bt = a["beats"]
        for d in a["downbeats"][1:]:
            j = bisect.bisect_left(bt, d - 1e-6)
            self.assertLess(abs(bt[j] - d), 1e-6)


class TestProgress(unittest.TestCase):  # agy L7
    def test_progress_is_monotonic_and_fine_grained(self) -> None:
        x = make_full_band_clip(bars=4)
        for fn, stage in ((A.analyse, "analyse"), (A.analyse_melody, "melody"), (A.analyse_band, "band")):
            ev: list[float] = []
            fn(x, RATE, progress=lambda s, f, st=stage: (self.assertEqual(s, st), ev.append(f)))
            self.assertEqual(ev[0], 0.0)
            self.assertEqual(ev[-1], 1.0)
            self.assertEqual(ev, sorted(ev), stage)
            self.assertGreater(len(ev), 20, stage)
            self.assertLess(max(b - a for a, b in zip(ev, ev[1:])), 0.2, f"{stage}: a jump over 20 %")

    def test_sub_span_maps_into_the_parent(self) -> None:
        got: list[float] = []
        pt = spectrum.ProgressTracker(lambda _s, f: got.append(round(f, 4)), "analyse")
        with pt.span(0.2, 0.6):
            with spectrum.sub_span(0.5, 1.0):
                spectrum.report_fraction(0.5)
            spectrum.report_fraction(0.9)
        self.assertEqual(got, [0.2, 0.4, 0.5, 0.6])
        spectrum.report_fraction(0.3)  # outside a span: a no-op
        with spectrum.sub_span(0.0, 1.0):  # outside a span: a no-op context
            pass


class TestApproximateTagVetoOnly(unittest.TestCase):  # agy H8
    def test_allow_all_approximate_tag_changes_nothing(self) -> None:
        x = make_full_band_clip(bars=7)
        base = A.analyse_band(x, RATE, tag_provider=lambda: None)
        allow = A.analyse_band(x, RATE, tag_provider=lambda: _tag(1.0, neural=False))
        self.assertEqual(allow, base)
        mel_base = A.analyse_melody(x, RATE, tag_provider=lambda: None)
        mel_allow = A.analyse_melody(x, RATE, tag_provider=lambda: _tag(1.0, neural=False))
        self.assertEqual(mel_allow, mel_base)

    def test_approximate_tag_can_veto(self) -> None:
        x = make_full_band_clip(bars=7)
        base = A.analyse_band(x, RATE, tag_provider=lambda: None)
        self.assertIn("drums", base["instruments"])
        no_drums = _tag(1.0, neural=False, drums=0.0)
        no_drums.percussion = _stat(0.0)  # hand drums would allow "drums" too
        veto = A.analyse_band(x, RATE, tag_provider=lambda: no_drums)
        self.assertNotIn("drums", veto["instruments"])
        self.assertEqual(veto["drums"], [])

    def test_solo_sine_never_gets_a_wind_instrument_from_the_approximate_tagger(self) -> None:
        # agy H8 repro: a 15 s 440 Hz sine passed allows_solo for Violin/Sax/Trumpet/Flute/Keys.
        x = array("f", [0.3 * math.sin(math.tau * 440.0 * i / RATE) for i in range(15 * RATE)])
        with mock.patch.object(tagger, "_KIND", "approximate"):
            m = A.analyse_melody(x, RATE)
            ref = A.analyse_melody(x, RATE, tag_provider=lambda: None)
        self.assertEqual([n.get("instrument") for n in m["notes"]], [n.get("instrument") for n in ref["notes"]])


class TestMemory(unittest.TestCase):  # CR H2
    def test_band_extract_memory_per_minute(self) -> None:
        # Before the fix the per-frame lists cost ~120 MB per minute of audio
        # (80 MB for 40 s here); float32 arrays need a few MB.
        x = _song(40.0)
        tracemalloc.start()
        try:
            raw = band.extract(x, RATE, None)
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        del raw
        self.assertLess(peak / 1e6, 25.0, f"band.extract peak {peak / 1e6:.1f} MB for 40 s")


if __name__ == "__main__":
    unittest.main()
