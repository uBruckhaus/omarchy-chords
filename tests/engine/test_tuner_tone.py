"""Tuner (YIN pitch detector, meter, session) and reference tones (synthesis,
mixing, tone thread), plus their engine commands (port of the ``tuner.rs`` /
``tone.rs`` tests). No audio hardware: the microphone is a scripted backend,
tone output goes to ``fakesink`` (set by ``helpers``) or a null device."""

from __future__ import annotations

import contextlib
import io
import json
import math
import queue
import threading
import time
import unittest
from array import array

from engine import engine as eng
from engine import tone, tuner
from engine.capture import Backend, Format
from engine.protocol import EngineError, Out, encode

from .helpers import FakeBackend, Harness, rmtree, stereo_tone, temp_dir

RATE = 48000


def sine(hz: float, secs: float, rate: int = RATE, amp: float = 0.5) -> array:
    w = 2.0 * math.pi * hz / rate
    return array("f", [amp * math.sin(w * i) for i in range(int(secs * rate))])


def plucked(hz: float, secs: float) -> array:
    """Plucked string with a harmonic-rich spectrum (guitar / bass voice)."""
    return tone.karplus_strong(hz, secs, RATE, 0.5, 4.0, False, 7)


def detect_at(x, rate: int, at: float, a4: float = 440.0) -> tuner.Reading:
    """Pitch of ``x`` read over the window ending at ``at`` seconds."""
    d = tuner.PitchDetector(rate, a4)
    end = min(int(at * rate), len(x))
    d.push(x[max(0, end - d.window):end])
    return d.analyze()


def cents_off(hz: float, target: float) -> float:
    return 1200.0 * math.log2(hz / target)


NOTES = (("bass B0", 30.87), ("bass E1", 41.20), ("guitar E2", 82.41), ("guitar A2", 110.0),
         ("guitar G3", 196.0), ("guitar B3", 246.94), ("guitar E4", 329.63), ("violin A4", 440.0),
         ("violin E5", 659.25))


class PitchDetectorTest(unittest.TestCase):
    def assert_pitch(self, x, target: float, what: str) -> None:
        for at in (0.3, 0.6, 1.0):
            r = detect_at(x, RATE, at)
            self.assertIsNotNone(r.hz, f"{what} at {at}s: no pitch ({r})")
            off = cents_off(r.hz, target)
            self.assertLessEqual(abs(off), 2.5, f"{what} at {at}s: {r.hz} Hz is {off:.2f} cents from {target}")
            self.assertGreaterEqual(r.clarity, tuner.MIN_CLARITY, what)

    def test_window_and_range_match_the_spec(self):
        d = tuner.PitchDetector(RATE)
        self.assertEqual(d.window, 4096)
        self.assertEqual(d.tau_max, math.ceil(48000 / 28.0))
        self.assertEqual(d.tau_min, math.floor(48000 / 1400.0))
        self.assertEqual(d.fft_len, 4096)

    def test_fft_correlation_matches_the_direct_sum(self):
        d = tuner.PitchDetector(RATE)
        seed = 99
        x = []
        for _ in range(d.window):
            seed = (seed * 1_664_525 + 1_013_904_223) & 0xFFFFFFFF
            x.append((seed >> 8) / float(1 << 24) - 0.5)
        r = d.correlation(x)
        self.assertEqual(len(r), d.tau_max + 1)
        for t in (0, 1, 2, 37, 500, 1000, d.tau_max):
            ref = math.fsum(x[j] * x[j + t] for j in range(d.w))
            self.assertAlmostEqual(r[t], ref, delta=1e-9 * max(1.0, abs(ref)), msg=f"tau {t}")

    def test_sines_across_bass_guitar_and_violin(self):
        for name, hz in NOTES:
            self.assert_pitch(sine(hz, 1.2), hz, f"sine {name}")

    def test_plucked_strings_across_bass_guitar_and_violin(self):
        for name, hz in NOTES:
            self.assert_pitch(plucked(hz, 1.2), hz, f"plucked {name}")

    def test_decaying_notes_stay_on_pitch(self):
        # A fast decay (−26 dB/s) does not pull the reading off the note.
        for name, hz in NOTES:
            w = 2.0 * math.pi * hz / RATE
            x = array("f", [math.exp(-3.0 * i / RATE) * 0.8 * math.sin(w * i) for i in range(int(1.1 * RATE))])
            self.assert_pitch(x, hz, f"decaying {name}")

    def test_reference_tones_are_detected_on_pitch(self):
        for inst in tone.INSTRUMENTS:
            for name, hz in NOTES:
                x = tone.synthesize(inst, hz, 1.0, RATE)
                # Violin: before the vibrato sets in.
                at = 0.24 if inst == "violin" else 0.6
                r = detect_at(x, RATE, at)
                self.assertIsNotNone(r.hz, f"{inst} {name}: {r}")
                self.assertLessEqual(abs(cents_off(r.hz, hz)), 2.5, f"{inst} {name}: {r}")

    def test_violin_vibrato_averages_to_the_note(self):
        x = tone.synthesize("violin", 440.0, 2.0, RATE)
        meter = tuner.TunerMeter(Format(RATE, 1))
        readings = meter.push(x[int(0.6 * RATE):int(1.8 * RATE)])
        cents = [r.cents for r in readings if r.cents is not None]
        self.assertGreaterEqual(len(cents), 15)
        self.assertLessEqual(abs(sum(cents) / len(cents)), 2.5)
        self.assertTrue(all(abs(c) <= 6.0 for c in cents), cents)  # ±4 cents, smoothed by the window

    def test_detuned_strings_report_cents(self):
        # E2 +18 cents, A2 −25 cents, E4 +18, A4 −25 (sine and plucked).
        for base, off in ((82.41, 18.0), (110.0, -25.0), (329.63, 18.0), (440.0, -25.0)):
            hz = base * 2.0 ** (off / 1200.0)
            want_midi, base_cents = tuner.midi_and_cents(base, 440.0)
            for x in (sine(hz, 1.0, amp=0.4), plucked(hz, 1.0)):
                r = detect_at(x, RATE, 0.6)
                self.assertEqual(r.midi, want_midi, f"{base} {off}")
                # `base` itself is a rounded frequency: compare to its own offset.
                self.assertLessEqual(abs(r.cents - (off + base_cents)), 2.5, f"{base} {off}: {r}")

    def test_alternate_a4_reference(self):
        # A4 = 442 Hz: a 442 Hz tone is A4 ±0, 440 Hz is about −7.9 cents.
        r = detect_at(sine(442.0, 1.0), RATE, 0.5, 442.0)
        self.assertEqual(r.midi, 69)
        self.assertLessEqual(abs(r.cents), 2.5)
        r = detect_at(sine(440.0, 1.0), RATE, 0.5, 442.0)
        self.assertEqual(r.midi, 69)
        self.assertLessEqual(abs(r.cents + 7.85), 2.5, r)
        e2 = 442.0 * 2.0 ** ((40 - 69) / 12.0)
        r = detect_at(plucked(e2, 1.0), RATE, 0.6, 442.0)
        self.assertEqual(r.midi, 40)
        self.assertLessEqual(abs(r.cents), 2.5, r)
        # a4_hz is clamped to 415…466.
        self.assertEqual(tuner.PitchDetector(RATE, 300.0).a4_hz, tuner.MIN_A4_HZ)
        self.assertEqual(tuner.PitchDetector(RATE, 500.0).a4_hz, tuner.MAX_A4_HZ)

    def test_silence_and_noise_are_rejected(self):
        r = detect_at(array("f", bytes(4 * 8192)), RATE, 0.15)
        self.assertEqual((r.hz, r.midi, r.cents), (None, None, None))
        self.assertEqual(r.rms, 0.0)
        # A very quiet tone is below the silence gate.
        r = detect_at(sine(110.0, 0.5, amp=0.0015), RATE, 0.4)
        self.assertIsNone(r.hz, r)
        # White noise (deterministic LCG).
        seed = 0x12345678
        noise = array("f")
        for _ in range(RATE):
            seed = (seed * 1_664_525 + 1_013_904_223) & 0xFFFFFFFF
            noise.append(((seed >> 8) / float(1 << 24) * 2.0 - 1.0) * 0.3)
        for at in (0.2, 0.5, 0.9):
            r = detect_at(noise, RATE, at)
            self.assertEqual((r.hz, r.midi, r.cents), (None, None, None), r)
            self.assertTrue(r.clarity < tuner.MIN_CLARITY and r.rms > 0.1, r)
        # Non-finite samples count as silence.
        d = tuner.PitchDetector(RATE)
        d.push(array("f", [float("nan")] * 4096))
        self.assertIsNone(d.analyze().hz)
        d.push([float("inf")] * 10)
        self.assertIsNone(d.analyze().hz)
        # A window that is not full yet reports no pitch.
        d = tuner.PitchDetector(RATE)
        d.push(sine(220.0, 0.05))
        r = d.analyze()
        self.assertIsNone(r.hz)
        self.assertGreater(r.rms, 0.1)

    def test_readings_are_rounded(self):
        r = detect_at(sine(196.0 * 1.003, 1.0), RATE, 0.5)
        self.assertEqual(r.hz, tuner.round_dec(r.hz, 2))
        self.assertEqual(r.cents, tuner.round_dec(r.cents, 1))
        self.assertEqual(r.clarity, tuner.round_dec(r.clarity, 3))
        self.assertEqual(r.rms, tuner.round_dec(r.rms, 3))
        self.assertLess(abs(r.rms - 0.354), 0.01, r)
        self.assertEqual(r.to_json()["midi"], 55)
        silent = tuner.Reading.unpitched(0.1234, 0.0)
        self.assertEqual(silent.to_json(), {"hz": None, "midi": None, "cents": None, "clarity": 0.123, "rms": 0.0})

    def test_midi_and_cents_math(self):
        self.assertEqual(tuner.midi_and_cents(440.0, 440.0), (69, 0.0))
        self.assertEqual(tuner.midi_and_cents(82.40689, 440.0), (40, 0.0))
        self.assertEqual(tuner.midi_and_cents(440.0 * 2.0 ** (0.49 / 12.0), 440.0), (69, 49.0))
        self.assertEqual(tuner.midi_and_cents(440.0 * 2.0 ** (-0.123 / 12.0), 440.0), (69, -12.3))
        self.assertEqual(tuner.midi_and_cents(415.0, 415.0), (69, 0.0))

    def test_no_negative_zero_in_readings(self):
        for x in (-0.0, -0.04, -0.0004, -1e-12):
            r = tuner.round_dec(x, 1)
            self.assertEqual(r, 0.0)
            self.assertEqual(math.copysign(1.0, r), 1.0, f"{x} -> {r!r}")
        self.assertEqual(tuner.round_dec(-0.06, 1), -0.1)
        m, c = tuner.midi_and_cents(440.0 * 2.0 ** (-0.0004 / 12.0), 440.0)
        self.assertEqual(m, 69)
        self.assertEqual(math.copysign(1.0, c), 1.0)
        r = tuner.Reading(440.0, m, c, 1.0, tuner.round_dec(-0.0, 3))
        s = encode(r.to_json())
        self.assertNotIn("-0", s)
        self.assertNotIn("-0", encode(tuner.Reading.unpitched(-0.0, -0.0).to_json()))

    def test_parabolic_refinement_only_at_a_true_minimum(self):
        po = tuner.parabolic_offset
        self.assertLess(abs(po(2.0, 1.0, 2.0)), 1e-12)
        self.assertAlmostEqual(po(3.0, 1.0, 2.0), 1.0 / 6.0, places=6)
        self.assertAlmostEqual(po(2.0, 1.0, 3.0), -1.0 / 6.0, places=6)
        self.assertLessEqual(abs(po(1.0, 1.0, 1e6)), 0.5)
        # Concave: the vertex would be a maximum.
        self.assertEqual(po(1.0, 2.0, 1.5), 0.0)
        # Convex but `b` is not the lowest of the three.
        self.assertEqual(po(1.0, 2.0, 4.0), 0.0)
        self.assertEqual(po(4.0, 2.0, 1.0), 0.0)
        # Flat.
        self.assertEqual(po(1.0, 1.0, 1.0), 0.0)

    def test_meter_reads_every_45_ms_and_downmixes(self):
        mono = sine(110.0, 1.0)
        st = array("f", bytes(8 * len(mono)))
        st[0::2] = mono
        st[1::2] = mono
        m = tuner.TunerMeter(Format(RATE, 2))
        readings = []
        for i in range(0, len(st), 2000):
            readings.extend(m.push(st[i:i + 2000]))
        self.assertEqual(len(readings), 22)  # 1 s / 45 ms
        self.assertIsNone(readings[0].hz)     # window not full yet
        last = readings[-1]
        self.assertLessEqual(abs(cents_off(last.hz, 110.0)), 2.5, last)
        self.assertEqual(last.midi, 45)

    def test_other_rates_work_too(self):
        for rate in (8000, 44100):
            r = detect_at(sine(110.0, 1.0, rate), rate, 0.8)
            self.assertLessEqual(abs(cents_off(r.hz, 110.0)), 2.5, f"{rate}: {r}")

    def test_analysis_is_fast_enough_for_live_readings(self):
        d = tuner.PitchDetector(RATE)
        d.push(plucked(82.41, 0.2))
        t0 = time.perf_counter()
        for _ in range(5):
            d.analyze()
        self.assertLess((time.perf_counter() - t0) / 5, 0.045, "a reading must take less than its 45 ms hop")

    def test_realistic_guitar_e2_e4_g3_disambiguation(self):
        def guitar_harmonics(f0, harmonics, inharmonicity_b, decay_rate, secs=1.0, rate=RATE):
            n = int(secs * rate)
            out = array("f", [0.0]) * n
            for i in range(n):
                t = i / rate
                v = 0.0
                for idx, amp in enumerate(harmonics):
                    k = idx + 1
                    fk = k * f0 * math.sqrt(1.0 + inharmonicity_b * k * k)
                    env = math.exp(-decay_rate * (1.0 + 0.12 * idx) * t)
                    v += amp * env * math.sin(2.0 * math.pi * fk * t + 0.37 * k)
                out[i] = v
            return out

        # 1. Weak-f1 E2 (laptop mic bass rolloff)
        e2_weak = guitar_harmonics(82.41, [0.16, 1.0, 0.75, 0.65, 0.35, 0.20], 0.00008, 0.5)
        r = detect_at(e2_weak, RATE, 0.4)
        self.assertEqual(r.midi, 40, r)
        self.assertLessEqual(abs(cents_off(r.hz, 82.41)), 3.0, r)

        # 2. Missing-f1 E2
        e2_missing = guitar_harmonics(82.41, [0.0, 1.0, 0.70, 0.50, 0.30, 0.15], 0.00005, 0.5)
        r = detect_at(e2_missing, RATE, 0.4)
        self.assertEqual(r.midi, 40, r)
        self.assertLessEqual(abs(cents_off(r.hz, 82.41)), 3.0, r)

        # 3. High E4 with sympathetic open E2 resonance
        e4_symp = guitar_harmonics(329.63, [0.45, 0.22, 0.12, 0.06], 0.00025, 1.6)
        symp_e2 = guitar_harmonics(82.41, [0.18, 0.04], 0.00008, 0.4)
        mixed = array("f", (a + b for a, b in zip(e4_symp, symp_e2)))
        r = detect_at(mixed, RATE, 0.4)
        self.assertEqual(r.midi, 64, r)
        self.assertLessEqual(abs(cents_off(r.hz, 329.63)), 3.0, r)

        # 4. High E4 with 50 Hz mains hum
        e4_hum = guitar_harmonics(329.63, [0.20, 0.10, 0.06], 0.00025, 1.4)
        hum50 = sine(50.0, 1.0, RATE, 0.10)
        mixed_hum = array("f", (a + b for a, b in zip(e4_hum, hum50)))
        r = detect_at(mixed_hum, RATE, 0.4)
        self.assertEqual(r.midi, 64, r)
        self.assertLessEqual(abs(cents_off(r.hz, 329.63)), 3.0, r)

        # 5. Guitar G3 with strong 2nd harmonic (392 Hz), stiffness inharmonicity, and 50 Hz hum
        g3 = guitar_harmonics(196.0, [0.32, 0.65, 0.30, 0.18, 0.10], 0.00035, 1.0)
        hum_g3 = sine(50.0, 1.0, RATE, 0.08)
        mixed_g3 = array("f", (a + b for a, b in zip(g3, hum_g3)))
        r = detect_at(mixed_g3, RATE, 0.4)
        self.assertEqual(r.midi, 55, r)
        self.assertLessEqual(abs(cents_off(r.hz, 196.0)), 4.0, r)

        # 6. Guitar range mode (61.7..440 Hz): all 6 open strings with 50 Hz hum, and pure 50 Hz rejected
        hum_room = sine(50.0, 1.0, RATE, 0.08)
        guitar_strings = [
            ("E2", 82.41, 40, [0.20, 1.0, 0.75, 0.55, 0.30]),
            ("A2", 110.00, 45, [0.35, 0.95, 0.65, 0.40, 0.25]),
            ("D3", 146.83, 50, [0.55, 0.85, 0.50, 0.30, 0.15]),
            ("G3", 196.00, 55, [0.45, 0.80, 0.35, 0.20, 0.10]),
            ("B3", 246.94, 59, [0.75, 0.45, 0.25, 0.12, 0.06]),
            ("E4", 329.63, 64, [0.80, 0.35, 0.18, 0.08, 0.04]),
        ]
        for name, target_hz, want_midi, harms in guitar_strings:
            sig = guitar_harmonics(target_hz, harms, 0.00012, 0.9)
            mix = array("f", (a + b for a, b in zip(sig, hum_room)))
            d = tuner.PitchDetector(RATE, 440.0, min_hz=61.7, max_hz=440.0)
            end = int(0.4 * RATE)
            d.push(mix[end - d.window:end])
            r = d.analyze()
            self.assertEqual(r.midi, want_midi, f"{name}: {r}")
            self.assertLessEqual(abs(cents_off(r.hz, target_hz)), 3.0, f"{name}: {r}")

        d = tuner.PitchDetector(RATE, 440.0, min_hz=61.7, max_hz=440.0)
        d.push(hum_room[:d.window])
        self.assertIsNone(d.analyze().hz, "50 Hz hum must be rejected in guitar mode")


# ---------------------------------------------------------------- session

class Log(tuner.TunerSink):
    def __init__(self):
        self.readings = []
        self.stops = []

    def reading(self, r):
        self.readings.append(r)

    def stopped(self, reason):
        self.stops.append(reason)


class ScriptBackend(Backend):
    """Puts a fixed list of items (blocks, ``None``, :class:`SourceError`) and stops."""

    def __init__(self, items, fmt=Format(RATE, 1)):
        self.items = items
        self.fmt = fmt
        self.stopped = 0

    def start(self, blocks):
        for b in self.items:
            blocks.put(b)
        return self.fmt

    def stop(self):
        self.stopped += 1


class SessionTest(unittest.TestCase):
    def test_session_reads_then_reports_source_end(self):
        f = Format(RATE, 1)
        x = sine(246.94, 0.5)
        be = FakeBackend([x[i:i + 1024] for i in range(0, len(x), 1024)], f, pace=0.0)
        blocks = queue.Queue(maxsize=64)
        be.start(blocks)
        log = Log()
        self.assertIsNone(tuner.run_session(be, blocks, f, 440.0, queue.Queue(), log))
        self.assertEqual(log.stops, ["source_ended"])
        self.assertGreaterEqual(len(log.readings), 10)
        self.assertEqual(log.readings[-1].midi, 59)

    def test_session_stops_on_request_without_event(self):
        f = Format(RATE, 1)
        be = FakeBackend([array("f", bytes(4096))] * 10_000, f, pace=0.002)
        blocks = queue.Queue(maxsize=64)
        be.start(blocks)
        ctl = queue.Queue()
        log = Log()
        res = {}
        th = threading.Thread(target=lambda: res.update(m=tuner.run_session(be, blocks, f, 440.0, ctl, log)))
        th.start()
        time.sleep(0.1)
        ctl.put(("stop", 7))
        th.join(5.0)
        self.assertFalse(th.is_alive())
        self.assertEqual(res["m"], ("stop", 7))
        self.assertEqual(log.stops, [])
        self.assertTrue(all(r.hz is None for r in log.readings))
        self.assertTrue(be._stop.is_set(), "the backend was stopped")

    def test_source_error_and_failures_report_error(self):
        be = ScriptBackend([sine(110.0, 0.1), tuner.SourceError("device gone")])
        blocks = queue.Queue()
        be.start(blocks)
        log = Log()
        tuner.run_session(be, blocks, be.fmt, 440.0, queue.Queue(), log)
        self.assertEqual(log.stops, ["error"])
        self.assertGreaterEqual(be.stopped, 1)
        # A block the meter cannot read ends the session with "error", backend stopped.
        be = ScriptBackend([object()])
        blocks = queue.Queue()
        be.start(blocks)
        log = Log()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            tuner.run_session(be, blocks, be.fmt, 440.0, queue.Queue(), log)
        self.assertIn("tuner session failed", err.getvalue())
        self.assertEqual(log.stops, ["error"])
        self.assertGreaterEqual(be.stopped, 1)

    def test_microphone_pipeline_is_not_the_monitor(self):
        """The real pipeline (built, never started): default source, mono 48 kHz."""
        from engine.decode import gst
        Gst = gst()
        if Gst.ElementFactory.find("pipewiresrc") is None:
            self.skipTest("pipewiresrc is missing")
        pipe, sink = tuner.tuner_pipeline("pipewiresrc")
        try:
            props = pipe.get_by_name("src").get_property("stream-properties")
            self.assertEqual(props.get_value("node.name"), "chords-tuner")
            self.assertFalse(props.has_field("stream.capture.sink"))
            self.assertTrue(sink.get_property("emit-signals"))
            self.assertTrue(sink.get_property("drop"))
            self.assertFalse(sink.get_property("sync"))
            self.assertEqual(sink.get_property("max-buffers"), 8)
        finally:
            pipe.set_state(Gst.State.NULL)


# ---------------------------------------------------------------- tones

def rms(x) -> float:
    return math.sqrt(math.fsum(v * v for v in x) / max(1, len(x)))


def dominant_hz(x, start: int, lo: float, hi: float) -> float:
    """Strongest spectral peak (Hz) of ``x[start:start + 1 s]`` (Hann window,
    zero-padded to 2^17, parabolic interpolation), searched in ``lo..hi``."""
    n = RATE
    size = 1 << 17
    seg = x[start:start + n]
    frame = [complex(seg[i] * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / n))) for i in range(len(seg))]
    frame += [0j] * (size - len(frame))
    spec = tuner.ComplexFft(size).forward(frame)
    bin_hz = RATE / size
    a, b = int(lo / bin_hz), int(hi / bin_hz)
    mag = [abs(v) for v in spec[:b + 2]]
    k = max(range(a, b), key=mag.__getitem__)
    left, c, right = mag[k - 1], mag[k], mag[k + 1]
    d = left - 2.0 * c + right
    shift = 0.5 * (left - right) / d if abs(d) > 1e-12 else 0.0
    return (k + shift) * bin_hz


class SynthesisTest(unittest.TestCase):
    def test_tones_are_finite_bounded_and_exact_length(self):
        for inst in tone.INSTRUMENTS:
            for hz in (tone.MIN_HZ, 82.41, 440.0, tone.MAX_HZ):
                for secs in (tone.MIN_DURATION, tone.DEFAULT_DURATION):
                    x = tone.synthesize(inst, hz, secs, RATE)
                    self.assertIsInstance(x, array)
                    self.assertEqual(x.typecode, "f")
                    self.assertEqual(len(x), round(secs * RATE), f"{inst} {hz} {secs}")
                    self.assertTrue(math.isfinite(math.fsum(x)), f"{inst} {hz}")
                    self.assertTrue(-1.0 <= min(x) and max(x) <= 1.0, f"{inst} {hz}")
                    peak = max(max(x), -min(x))
                    self.assertLess(abs(peak - tone.TONE_PEAK), 1e-4, f"{inst} {hz}: peak {peak}")
                    self.assertGreater(rms(x), 0.02, f"{inst} {hz} {secs}")
                    # Smooth edges: starts and ends at (near) zero.
                    self.assertTrue(abs(x[0]) < 0.02 and abs(x[-1]) < 0.02, f"{inst} {hz} edges")
        self.assertEqual(len(tone.synthesize("violin", 440.0, 1.0, 44100)), 44100)
        with self.assertRaises(ValueError):
            tone.synthesize("kazoo", 440.0, 1.0)

    def test_dominant_frequency_is_the_requested_note(self):
        for inst in tone.INSTRUMENTS:
            for hz in (30.87, 41.2, 82.41, 196.0, 329.63, 440.0, 659.25):
                x = tone.synthesize(inst, hz, 1.4, RATE)
                got = dominant_hz(x, int(0.3 * RATE), 20.0, 5000.0)
                self.assertLess(abs(cents_off(got, hz)), 15.0, f"{inst} {hz}: dominant {got:.2f} Hz")

    def test_fundamental_is_exact_for_the_tuner(self):
        for inst in ("guitar", "bass"):
            for hz in (30.87, 41.2, 82.41, 196.0, 329.63, 440.0, 659.25):
                x = tone.synthesize(inst, hz, 1.5, RATE)
                for at in (0.4, 1.2):
                    r = detect_at(x, RATE, at)
                    self.assertLessEqual(abs(cents_off(r.hz, hz)), 2.5, f"{inst} {hz} at {at}: {r}")

    def test_guitar_decays_and_violin_sustains(self):
        g = tone.synthesize("guitar", 196.0, 2.2, RATE)
        early, late = rms(g[4800:14400]), rms(g[86400:96000])
        self.assertLess(late, 0.5 * early, f"guitar {early} -> {late}")
        v = tone.synthesize("violin", 196.0, 2.2, RATE)
        # Bow swell: quiet start, full after 120 ms, steady in the middle.
        self.assertLess(rms(v[:960]), 0.3 * rms(v[9600:19200]))
        a, b = rms(v[19200:38400]), rms(v[67200:86400])
        self.assertLess(abs(a / b - 1.0), 0.15, f"violin {a} vs {b}")

    def test_low_rate_outputs_stay_safe(self):
        for inst in tone.INSTRUMENTS:
            for hz in (tone.MIN_HZ, 440.0, 1500.0, 1900.0, tone.MAX_HZ):
                x = tone.synthesize(inst, hz, 0.5, 8000)
                self.assertEqual(len(x), 4000, f"{inst} {hz}")
                self.assertTrue(math.isfinite(math.fsum(x)) and -1.0 <= min(x) and max(x) <= 1.0, f"{inst} {hz}")
        # Bass reinforces its 2nd harmonic only below Nyquist: at 1900 Hz on
        # an 8 kHz output it would alias to 3800 Hz.
        x = tone.bass(1900.0, 0.5, 8000)

        def spec(f):
            re = math.fsum(v * math.cos(2 * math.pi * f * i / 8000) for i, v in enumerate(x))
            im = math.fsum(v * math.sin(2 * math.pi * f * i / 8000) for i, v in enumerate(x))
            return math.hypot(re, im) / len(x)

        self.assertLess(spec(3800.0), 0.02)
        # Violin harmonics above 0.45·rate are left out.
        v = tone.violin(1000.0, 0.5, 8000)
        self.assertTrue(math.isfinite(math.fsum(v)))


class ToneStateTest(unittest.TestCase):
    def test_replacing_and_stopping_fade_without_clicks(self):
        st = tone.ToneState(RATE)
        st.start(array("f", [0.5] * 48000))
        out = st.render(1000)
        self.assertTrue(all(v == 0.5 for v in out))
        # Replacing: the old tone fades out over 10 ms (480 frames) under the new one.
        st.start(array("f", [0.25] * 48000))
        out = st.render(1000)
        self.assertLess(abs(out[0] - 0.75), 1e-3, out[0])
        self.assertTrue(all(abs(out[i] - out[i + 1]) < 0.01 for i in range(999)), "step in the crossfade")
        self.assertLess(abs(out[999] - 0.25), 1e-6)
        self.assertEqual(st.fading, [])
        # Stop: fades out, reports True once, then False.
        self.assertTrue(st.stop())
        self.assertFalse(st.stop())
        self.assertTrue(st.is_active() and not st.is_playing())
        out = st.render(1000)
        self.assertTrue(all(abs(out[i] - out[i + 1]) < 0.01 for i in range(999)))
        self.assertEqual(out[999], 0.0)
        self.assertFalse(st.is_active())
        # A finished tone is not "playing" any more.
        st.start(array("f", [0.1] * 100))
        st.render(200)
        self.assertFalse(st.is_playing())
        self.assertFalse(st.stop())
        # Many quick replacements stay bounded, the mix stays in −1…1.
        for _ in range(20):
            st.start(array("f", [0.9] * 48000))
        self.assertLessEqual(len(st.fading), 4)
        out = st.render(100)
        self.assertTrue(-1.0 <= min(out) and max(out) <= 1.0)


# ---------------------------------------------------------------- tone thread

class Lines:
    def __init__(self):
        self.lines = []
        self.lock = threading.Lock()
        self.out = Out(self._write)

    def _write(self, s):
        with self.lock:
            self.lines.append(json.loads(s))

    def get(self):
        with self.lock:
            return list(self.lines)

    def wait(self, n, timeout=10.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if len(self.get()) >= n:
                return self.get()
            time.sleep(0.005)
        raise AssertionError(f"only {self.get()}")


class NullDevice(tone.ToneDevice):
    """A silent output paced by the clock; ``fail`` makes ``open`` fail."""

    def __init__(self, log=None, fail=None):
        self.log = log if log is not None else {"opens": 0, "closes": 0, "frames": 0}
        self.fail = fail if fail is not None else [False]
        self.pending_error = None
        self.t0 = None

    def open(self):
        self.log["opens"] += 1
        if self.fail[0]:
            self.fail[0] = False
            self.pending_error = "device vanished"  # as a half-built stream can
            raise EngineError("no_audio_device", "no audio output device")
        self.t0 = time.monotonic()
        self.written = 0
        return RATE

    def is_open(self):
        return self.t0 is not None

    def free_frames(self):
        due = int((time.monotonic() - self.t0 + tone.AHEAD_S) * RATE)
        return max(0, due - self.written)

    def write(self, pcm):
        self.written += len(pcm)
        self.log["frames"] += len(pcm)

    def poll_error(self):
        e, self.pending_error = self.pending_error, None
        return e

    def close(self):
        if self.t0 is not None:
            self.log["closes"] += 1
        self.t0 = None


class TonePlayerTest(unittest.TestCase):
    def test_tone_thread_plays_stops_and_shuts_down(self):
        lines = Lines()
        tp = tone.TonePlayer(lines.out, lambda: NullDevice())
        tp.send("play", 1, tone.ToneRequest(82.41, "guitar", 2.2))
        tp.send("stop", 2)
        tp.send("stop", 3)
        tp.send("stop", None)
        tp.shutdown()
        tp.shutdown()
        self.assertFalse(tp.is_alive())
        self.assertEqual(lines.get(), [
            {"id": 1, "ok": True, "hz": 82.41, "instrument": "guitar", "duration": 2.2},
            {"id": 2, "ok": True, "stopped": True},
            {"id": 3, "ok": True, "stopped": False},
        ])

    def test_tone_thread_reports_a_missing_device(self):
        lines = Lines()
        tp = tone.TonePlayer(lines.out, lambda: NullDevice(fail=[True]))
        tp.send("play", 1, tone.ToneRequest(440.0, "violin", 1.0))
        tp.send("stop", 2)
        tp.shutdown()
        got = lines.get()
        self.assertEqual(got[0]["error"]["code"], "no_audio_device")
        self.assertIs(got[1]["stopped"], False)

    def test_stale_error_after_a_failed_open_does_not_kill_the_next_tone(self):
        lines = Lines()
        log = {"opens": 0, "closes": 0, "frames": 0}
        tp = tone.TonePlayer(lines.out, lambda: NullDevice(log, fail=[True]))
        req = tone.ToneRequest(440.0, "violin", 2.0)
        tp.send("play", 1, req)
        tp.send("play", 2, req)
        lines.wait(2)
        time.sleep(0.1)  # the run loop has polled for errors since play 2
        tp.send("stop", 3)
        tp.shutdown()
        got = lines.get()
        self.assertEqual(got[0]["error"]["code"], "no_audio_device")
        self.assertIs(got[1]["ok"], True)
        self.assertEqual(got[2], {"id": 3, "ok": True, "stopped": True})
        self.assertEqual((log["opens"], log["closes"]), (2, 1))  # closed once, at shutdown

    def test_replacing_a_tone_and_idle_close(self):
        lines = Lines()
        log = {"opens": 0, "closes": 0, "frames": 0}
        tp = tone.TonePlayer(lines.out, lambda: NullDevice(log))
        tp.send("play", 1, tone.ToneRequest(196.0, "guitar", 0.2))
        tp.send("play", 2, tone.ToneRequest(220.0, "bass", 0.2))
        lines.wait(2)
        # Both tones end, then the output closes after a second of silence.
        t0 = time.monotonic()
        while log["closes"] == 0 and time.monotonic() - t0 < 5.0:
            time.sleep(0.02)
        self.assertEqual((log["opens"], log["closes"]), (1, 1))
        self.assertGreater(log["frames"], 0.2 * RATE)
        tp.send("stop", 3)
        tp.shutdown()
        self.assertEqual(lines.get()[2], {"id": 3, "ok": True, "stopped": False})

    def test_gstreamer_output_with_fakesink(self):
        """The real appsrc pipeline into a silent fakesink: paced, closes cleanly."""
        dev = tone.GstToneDevice("fakesink")
        self.assertEqual(dev.open(), tone.TONE_RATE)
        try:
            self.assertTrue(dev.is_open())
            free = dev.free_frames()
            self.assertEqual(free, int(tone.TONE_RATE * tone.AHEAD_S))
            st = tone.ToneState(tone.TONE_RATE)
            st.start(tone.synthesize("guitar", 110.0, 0.3))
            pushed = 0
            t0 = time.monotonic()
            while time.monotonic() - t0 < 0.4:
                f = dev.free_frames()
                if f >= 480:
                    dev.write(st.render(480))
                    pushed += 480
                else:
                    time.sleep(0.005)
            self.assertIsNone(dev.poll_error())
            # Paced by the sink's clock: about real time plus the lead, not as fast as possible.
            self.assertLess(pushed, int(0.4 * tone.TONE_RATE) + 2 * int(tone.TONE_RATE * tone.AHEAD_S) + 2000)
            self.assertGreater(pushed, int(0.2 * tone.TONE_RATE))
        finally:
            dev.close()
        self.assertFalse(dev.is_open())
        self.assertEqual(dev.free_frames(), 0)


# ---------------------------------------------------------------- engine

class FailingBackend(Backend):
    def start(self, blocks):
        raise EngineError("no_audio_device", "no microphone")

    def stop(self):
        pass


class TunerFactory:
    """Each tuner_start gets the next scripted backend (default: a long, paced silence)."""

    def __init__(self, *backends):
        self.backends = list(backends)
        self.made = []

    def __call__(self):
        if self.backends:
            be = self.backends.pop(0)
        else:
            be = FakeBackend([array("f", bytes(4 * 1024))] * 100_000, Format(RATE, 1), pace=0.005)
        self.made.append(be)
        return be


def tone_blocks(hz=246.94, secs=0.6):
    x = sine(hz, secs)
    return [x[i:i + 1024] for i in range(0, len(x), 1024)]


class EngineTunerToneTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("tuner")
        self.h = None

    def tearDown(self):
        if self.h is not None:
            self.h.engine.close(2.0)
        rmtree(self.dir)

    def harness(self, tuner_factory=None, capture_script=None):
        box = {"script": capture_script or []}

        def capture_factory():
            s, box["script"] = box["script"], []
            return FakeBackend(s, Format(8000, 2), pace=0.005)

        self.h = Harness(backend_factory=capture_factory, tuner_backend_factory=tuner_factory or TunerFactory())
        self.sent = []
        real_send = self.h.engine.player.send

        def spy(*msg):
            self.sent.append(msg[0])
            real_send(*msg)

        self.h.engine.player.send = spy
        return self.h

    def code(self, rid):
        return self.h.reply(rid, timeout=10.0).get("error", {}).get("code")

    def test_tuner_start_reads_and_reports_source_end(self):
        f = TunerFactory(FakeBackend(tone_blocks(), Format(RATE, 1), pace=0.0))
        h = self.harness(f)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertEqual(h.reply(1, 10.0), {"id": 1, "ok": True, "rate": 48000, "a4_hz": 440.0})
        self.assertIn("pause_quiet", self.sent)
        stopped = h.wait_event("tuner_stopped", 10.0)
        self.assertEqual(stopped[0], {"event": "tuner_stopped", "reason": "source_ended"})
        ev = h.events("tuner")
        self.assertGreaterEqual(len(ev), 10)
        for e in ev:
            self.assertEqual(set(e), {"event", "hz", "midi", "cents", "clarity", "rms"})
            self.assertNotIn("-0.0", json.dumps(e))
        self.assertEqual(ev[-1]["midi"], 59)
        self.assertLessEqual(abs(cents_off(ev[-1]["hz"], 246.94)), 2.5)
        # The reply came before every event.
        idx = [i for i, v in enumerate(h.lines) if v.get("id") == 1][0]
        self.assertTrue(all(h.lines.index(e) > idx for e in ev))
        # The slot is free again: stop says false, a new start works.
        t0 = time.monotonic()
        while h.engine.tuner_active() and time.monotonic() - t0 < 5.0:
            time.sleep(0.01)
        h.send({"id": 2, "cmd": "tuner_stop"})
        self.assertEqual(h.reply(2), {"id": 2, "ok": True, "stopped": False})
        h.send({"id": 3, "cmd": "tuner_start", "a4_hz": 442})
        self.assertEqual(h.reply(3, 10.0), {"id": 3, "ok": True, "rate": 48000, "a4_hz": 442.0})
        h.send({"id": 4, "cmd": "tuner_stop"})
        self.assertEqual(h.reply(4, 10.0), {"id": 4, "ok": True, "stopped": True})

    def test_tuner_start_validates_a4(self):
        h = self.harness()
        for rid, v in ((1, 414.9), (2, 466.1), (3, "440"), (4, True), (5, 0), (6, [440])):
            h.send({"id": rid, "cmd": "tuner_start", "a4_hz": v})
            self.assertEqual(self.code(rid), "bad_request", v)
        self.assertFalse(h.engine.tuner_active())
        for rid, v in ((7, 415), (8, 466.0)):
            h.send({"id": rid, "cmd": "tuner_start", "a4_hz": v})
            self.assertEqual(h.reply(rid, 10.0)["a4_hz"], float(v))
            h.send({"id": rid + 100, "cmd": "tuner_stop"})
            self.assertIs(h.reply(rid + 100, 10.0)["stopped"], True)

    def test_tuner_busy_rules_and_idempotent_stop(self):
        h = self.harness(capture_script=[stereo_tone(0.05, 0.3)] * 2000)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "tuner_start"})
        self.assertEqual(self.code(2), "busy")
        h.send({"id": 3, "cmd": "capture_start", "dest_dir": self.dir})
        self.assertEqual(self.code(3), "busy")
        self.assertFalse(h.engine.capturing())
        h.wait_event("tuner", 10.0)
        h.send({"id": 4, "cmd": "tuner_stop"})
        h.send({"id": 5, "cmd": "tuner_stop"})
        self.assertEqual(h.reply(4, 10.0), {"id": 4, "ok": True, "stopped": True})
        # 1.4.16: a stop sent while the first is pending is answered with it, once the microphone is
        # closed (never an early "false")
        self.assertEqual(h.reply(5), {"id": 5, "ok": True, "stopped": True})
        # No tuner event after the stop reply.
        time.sleep(0.15)
        idx = [i for i, v in enumerate(h.lines) if v.get("id") == 4][0]
        self.assertFalse([v for v in h.lines[idx:] if v.get("event") == "tuner"])
        self.assertEqual(h.events("tuner_stopped"), [])
        h.send({"id": 6, "cmd": "tuner_stop"})
        self.assertIs(h.reply(6)["stopped"], False)
        # Listen running → tuner_start is busy.
        h.send({"id": 7, "cmd": "capture_start", "dest_dir": self.dir, "stop_on_silence": False})
        self.assertTrue(h.reply(7, 10.0)["ok"])
        h.send({"id": 8, "cmd": "tuner_start"})
        self.assertEqual(self.code(8), "busy")
        self.assertFalse(h.engine.tuner_active())
        h.send({"id": 9, "cmd": "capture_cancel"})
        self.assertTrue(h.reply(9, 10.0)["ok"])

    def test_tuner_stop_closes_the_microphone(self):
        f = TunerFactory()
        h = self.harness(f)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "tuner_stop"})
        self.assertIs(h.reply(2, 10.0)["stopped"], True)
        self.assertTrue(f.made[0]._stop.is_set())
        self.assertFalse(h.engine.tuner_active())

    def test_tuner_without_microphone(self):
        f = TunerFactory(FailingBackend())
        h = self.harness(f)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertEqual(self.code(1), "no_audio_device")
        t0 = time.monotonic()
        while h.engine.tuner_active() and time.monotonic() - t0 < 5.0:
            time.sleep(0.01)
        self.assertFalse(h.engine.tuner_active())
        h.send({"id": 2, "cmd": "tuner_start"})
        self.assertTrue(h.reply(2, 10.0)["ok"])

    def test_play_tone_validation(self):
        h = self.harness()
        bad = [{}, {"hz": 24.9}, {"hz": 2000.1}, {"hz": "440"}, {"hz": None}, {"hz": True},
               {"hz": 440, "instrument": "kazoo"}, {"hz": 440, "instrument": 5},
               {"hz": 440, "duration": 0.19}, {"hz": 440, "duration": 5.01}, {"hz": 440, "duration": "2"}]
        for rid, params in enumerate(bad, 1):
            h.send({"id": rid, "cmd": "play_tone", **params})
            self.assertEqual(self.code(rid), "bad_request", params)
        self.assertIsNone(h.engine._tone, "no tone thread for rejected requests")
        # stop_tone before any tone: false, still no thread.
        h.send({"id": 50, "cmd": "stop_tone"})
        self.assertEqual(h.reply(50), {"id": 50, "ok": True, "stopped": False})
        self.assertIsNone(h.engine._tone)

    def test_play_tone_and_idempotent_stop_through_fakesink(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "play_tone", "hz": 82.41})
        self.assertEqual(h.reply(1, 10.0), {"id": 1, "ok": True, "hz": 82.41, "instrument": "guitar",
                                            "duration": 2.2})
        h.send({"id": 2, "cmd": "play_tone", "hz": 659.25, "instrument": "violin", "duration": 0.5})
        self.assertEqual(h.reply(2, 10.0), {"id": 2, "ok": True, "hz": 659.25, "instrument": "violin",
                                            "duration": 0.5})
        h.send({"id": 3, "cmd": "play_tone", "hz": 25, "instrument": "bass", "duration": 5})
        self.assertEqual(h.reply(3, 10.0), {"id": 3, "ok": True, "hz": 25.0, "instrument": "bass",
                                            "duration": 5.0})
        h.send({"id": 4, "cmd": "stop_tone"})
        h.send({"id": 5, "cmd": "stop_tone"})
        self.assertEqual(h.reply(4, 10.0), {"id": 4, "ok": True, "stopped": True})
        self.assertEqual(h.reply(5, 10.0), {"id": 5, "ok": True, "stopped": False})
        self.assertFalse([v for v in h.lines if v.get("event") == "playback_error"])

    def test_play_tone_works_while_tuning(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "play_tone", "hz": 110, "instrument": "bass"})
        self.assertTrue(h.reply(2, 10.0)["ok"])
        self.assertTrue(h.engine.tuner_active())

    def test_capture_and_play_stop_the_tone(self):
        h = self.harness(capture_script=[stereo_tone(0.05, 0.3)] * 2000)
        # play stops a tone (the play itself answers no_track: nothing loaded).
        h.send({"id": 1, "cmd": "play_tone", "hz": 196, "duration": 5})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "play"})
        self.assertEqual(self.code(2), "no_track")
        h.send({"id": 3, "cmd": "stop_tone"})
        self.assertIs(h.reply(3, 10.0)["stopped"], False)
        # capture_start stops a tone and pauses the song.
        h.send({"id": 4, "cmd": "play_tone", "hz": 196, "duration": 5})
        self.assertTrue(h.reply(4, 10.0)["ok"])
        self.sent.clear()
        h.send({"id": 5, "cmd": "capture_start", "dest_dir": self.dir, "stop_on_silence": False})
        self.assertTrue(h.reply(5, 10.0)["ok"])
        self.assertIn("pause_quiet", self.sent)
        h.send({"id": 6, "cmd": "stop_tone"})
        self.assertIs(h.reply(6, 10.0)["stopped"], False)
        # Listen running → play_tone is busy.
        h.send({"id": 7, "cmd": "play_tone", "hz": 440})
        self.assertEqual(self.code(7), "busy")
        h.send({"id": 8, "cmd": "capture_cancel"})
        self.assertTrue(h.reply(8, 10.0)["ok"])
        h.send({"id": 9, "cmd": "play_tone", "hz": 440})
        self.assertTrue(h.reply(9, 10.0)["ok"])

    def test_quit_stops_tuner_and_tone(self):
        f = TunerFactory()
        h = self.harness(f)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "play_tone", "hz": 440, "instrument": "violin", "duration": 5})
        self.assertTrue(h.reply(2, 10.0)["ok"])
        sess = h.engine._tuner
        tp = h.engine._tone
        self.assertEqual(h.send({"id": 3, "cmd": "quit"}), eng.QUIT)
        self.assertEqual(h.reply(3), {"id": 3, "ok": True})
        self.assertFalse(sess.thread.is_alive())
        self.assertFalse(tp.is_alive())
        self.assertFalse(h.engine.tuner_active())
        self.assertTrue(f.made[0]._stop.is_set(), "the microphone backend was stopped")
        self.assertEqual(h.events("tuner_stopped"), [], "a requested stop is not an unexpected end")
        # After quit nothing new starts.
        h.send({"id": 4, "cmd": "tuner_start"})
        self.assertEqual(self.code(4), "busy")
        h.send({"id": 5, "cmd": "play_tone", "hz": 440})
        self.assertEqual(self.code(5), "busy")
        h.engine.close(1.0)  # idempotent

    def test_close_on_eof_stops_everything(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "play_tone", "hz": 82.41})
        self.assertTrue(h.reply(2, 10.0)["ok"])
        sess, tp = h.engine._tuner, h.engine._tone
        h.engine.close(2.0)
        self.assertFalse(sess.thread.is_alive())
        self.assertFalse(tp.is_alive())
        self.assertFalse(h.engine.tuner_active())


# ---------------------------------------------------------------- review fixes

def on_write(h, hook):
    """Calls ``hook(value)`` just before each line of ``h`` is written."""
    real = h.engine.out._write

    def w(line):
        hook(json.loads(line))
        real(line)

    h.engine.out._write = w


class GatedBackend(FakeBackend):
    """A paced source that ends (``None``) on :meth:`end`; its first ``stop``
    blocks until ``release`` is set (the window between the source ending and
    ``tuner_stopped``)."""

    def __init__(self):
        super().__init__([array("f", bytes(4 * 1024))] * 100_000, Format(RATE, 1), pace=0.005)
        self.in_stop = threading.Event()
        self.release = threading.Event()
        self._gated = False

    def end(self):
        self._stop.set()  # the feeder stops; the session sees the end below
        self._blocks_ref.put(None)

    def start(self, blocks):
        self._blocks_ref = blocks
        return super().start(blocks)

    def stop(self):
        if not self._gated:
            self._gated = True
            self.in_stop.set()
            self.release.wait(5.0)
        super().stop()


class FakeMsg:
    def __init__(self, type_, err=None):
        self.type = type_
        self.err = err

    def parse_error(self):
        return self.err, None


class FakeBus:
    def __init__(self, msg):
        self.msg = msg

    def timed_pop_filtered(self, _timeout, _types):
        m, self.msg = self.msg, None
        return m


class FakePipe:
    def __init__(self, msg):
        self.bus = FakeBus(msg)

    def get_bus(self):
        return self.bus


class ReviewFixesTunerTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("tuner-fix")
        self.h = None

    def tearDown(self):
        if self.h is not None:
            self.h.engine.close(2.0)
        rmtree(self.dir)

    def test_quit_closes_tuner_and_tone_before_replying(self):
        self.h = h = Harness(tuner_backend_factory=TunerFactory(), tone_device_factory=lambda: NullDevice())
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "play_tone", "hz": 440, "duration": 5})
        self.assertTrue(h.reply(2, 10.0)["ok"])
        sess, tp = h.engine._tuner, h.engine._tone
        seen = []
        on_write(h, lambda v: v.get("id") == 3 and seen.append((sess.thread.is_alive(), tp.is_alive())))
        self.assertEqual(h.send({"id": 3, "cmd": "quit"}), eng.QUIT)
        self.assertEqual(seen, [(False, False)], "both threads ended before the quit reply")

    def test_failed_start_frees_the_slot_before_the_error_reply(self):
        self.h = h = Harness(tuner_backend_factory=TunerFactory(FailingBackend()))
        seen = []
        on_write(h, lambda v: v.get("id") == 1 and seen.append(h.engine.tuner_active()))
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertEqual(h.reply(1, 10.0)["error"]["code"], "no_audio_device")
        self.assertEqual(seen, [False])

    def test_tuner_stopped_goes_out_after_the_slot_is_free(self):
        f = TunerFactory(FakeBackend(tone_blocks(), Format(RATE, 1), pace=0.0))
        self.h = h = Harness(tuner_backend_factory=f)
        seen = []
        retry = []

        def hook(v):
            if v.get("event") == "tuner_stopped":
                seen.append(h.engine.tuner_active())

        on_write(h, hook)
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.wait_event("tuner_stopped", 10.0)
        self.assertEqual(seen, [False])
        # A client reacting at once is not busy.
        retry.append(h.send({"id": 2, "cmd": "tuner_start"}))
        self.assertTrue(h.reply(2, 10.0)["ok"])

    def test_stop_racing_the_source_end_gets_true_and_no_event(self):
        be = GatedBackend()
        self.h = h = Harness(tuner_backend_factory=TunerFactory(be))
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        be.end()
        self.assertTrue(be.in_stop.wait(5.0))
        # The session saw the end and is closing the microphone: now the stop.
        h.send({"id": 2, "cmd": "tuner_stop"})
        be.release.set()
        self.assertEqual(h.reply(2, 10.0), {"id": 2, "ok": True, "stopped": True})
        time.sleep(0.1)
        self.assertEqual(h.events("tuner_stopped"), [], "the stop was requested: no unexpected end")
        self.assertFalse(h.engine.tuner_active())

    def test_start_waits_for_a_stopping_session(self):
        be = GatedBackend()
        self.h = h = Harness(tuner_backend_factory=TunerFactory(be))
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "tuner_stop"})
        self.assertTrue(be.in_stop.wait(5.0))  # closing the microphone takes a moment
        threading.Timer(0.2, be.release.set).start()
        h.send({"id": 3, "cmd": "tuner_start"})
        self.assertIs(h.reply(2, 10.0)["stopped"], True)
        self.assertEqual(h.reply(3, 10.0), {"id": 3, "ok": True, "rate": 48000, "a4_hz": 440.0})

    def test_watch_bus_uses_its_pipe_and_keeps_the_end_on_a_full_queue(self):
        Gst = tuner.gst()
        for msg, kind in ((FakeMsg(Gst.MessageType.EOS), type(None)),
                          (FakeMsg(Gst.MessageType.ERROR, None), tuner.SourceError)):
            be = tuner.GstTunerBackend()
            blocks = queue.Queue(maxsize=3)
            for _ in range(3):
                blocks.put(array("f", [0.0]))
            be._blocks = blocks
            be.pipe = None  # stop() has already run
            be._watch_bus(FakePipe(msg))
            got = []
            while not blocks.empty():
                got.append(blocks.get_nowait())
            self.assertEqual(len(got), 3)
            self.assertIsInstance(got[-1], kind)

    def test_put_terminal_drops_audio_not_the_end(self):
        q = queue.Queue(maxsize=2)
        q.put(1)
        q.put(2)
        tuner.put_terminal(q, None)
        self.assertEqual([q.get_nowait(), q.get_nowait()], [2, None])

    def test_meter_downmix_survives_infinities(self):
        m = tuner.TunerMeter(Format(RATE, 2))
        block = array("f", [math.inf, -math.inf, math.nan, 0.1] * 4096)
        m.push(block)  # no ValueError from fsum
        x = sine(246.94, 0.3)
        stereo = array("f", [v for s in x for v in (s, s)])
        r = m.push(stereo)
        self.assertTrue(r)
        self.assertEqual(r[-1].midi, 59)


class FlakyDevice(NullDevice):
    """``write`` raises once after ``boom[0]`` is set."""

    def __init__(self, boom, log=None):
        super().__init__(log)
        self.boom = boom

    def write(self, pcm):
        if self.boom[0]:
            self.boom[0] = False
            raise RuntimeError("boom")
        super().write(pcm)


class ReviewFixesToneTest(unittest.TestCase):
    def setUp(self):
        self.real_synth = tone.synthesize

    def tearDown(self):
        tone.synthesize = self.real_synth

    def test_an_unexpected_failure_does_not_kill_the_tone_thread(self):
        lines = Lines()
        boom = [False]
        tp = tone.TonePlayer(lines.out, lambda: FlakyDevice(boom))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tp.send("play", 1, tone.ToneRequest(440.0, "violin", 1.0))
            self.assertTrue(lines.wait(1)[0]["ok"])
            boom[0] = True
            t0 = time.monotonic()
            while boom[0] and time.monotonic() - t0 < 5.0:
                time.sleep(0.01)
            self.assertFalse(boom[0], "the write failed")
            time.sleep(0.05)
            self.assertTrue(tp.is_alive())
            self.assertIn("boom", err.getvalue())
            tp.send("play", 2, tone.ToneRequest(220.0, "violin", 1.0))
            self.assertTrue(lines.wait(2)[1]["ok"])
            tp.shutdown()

    def test_a_dead_tone_thread_answers_and_the_engine_replaces_it(self):
        lines = Lines()

        def broken():
            raise RuntimeError("no device class")

        with contextlib.redirect_stderr(io.StringIO()):
            tp = tone.TonePlayer(lines.out, broken)
            tp._thread.join(2.0)
        self.assertFalse(tp.is_alive())
        tp.send("play", 1, tone.ToneRequest(440.0))
        tp.send("stop", 2)
        got = lines.wait(2)
        self.assertEqual(got[0]["error"]["code"], "internal")
        self.assertEqual(got[1], {"id": 2, "ok": True, "stopped": False})
        # Through the engine: stop_tone answers false at once, play_tone starts a new thread.
        h = Harness(tone_device_factory=lambda: NullDevice())
        try:
            h.engine._tone = tp
            h.send({"id": 10, "cmd": "stop_tone"})
            self.assertEqual(h.reply(10, 1.0), {"id": 10, "ok": True, "stopped": False})
            h.send({"id": 11, "cmd": "play_tone", "hz": 440})
            self.assertTrue(h.reply(11, 10.0)["ok"])
            self.assertIsNot(h.engine._tone, tp)
            self.assertTrue(h.engine._tone.is_alive())
        finally:
            h.engine.close(2.0)

    def test_shutdown_is_bounded_and_starts_nothing_new(self):
        calls = []

        def slow(*a):
            calls.append(a)
            time.sleep(3.0)
            return self.real_synth(*a)

        tone.synthesize = slow
        lines = Lines()
        log = {"opens": 0, "closes": 0, "frames": 0}
        tp = tone.TonePlayer(lines.out, lambda: NullDevice(log))
        tp.send("play", 1, tone.ToneRequest(440.0))
        tp.send("play", 2, tone.ToneRequest(220.0))
        time.sleep(0.1)
        t0 = time.monotonic()
        tp.shutdown(1.0)
        self.assertLess(time.monotonic() - t0, 1.2)
        self.assertFalse(tp.is_alive())
        self.assertEqual((log["opens"], log["closes"]), (1, 1), "closed before shutdown returned")
        self.assertEqual(len(calls), 1)
        got = lines.wait(2)
        self.assertEqual([g["error"]["code"] for g in got], ["cancelled", "cancelled"])

    def test_shutdown_answers_the_pending_note_and_cancels_the_backlog(self):
        calls = []

        def slowish(*a):
            calls.append(a)
            time.sleep(0.3)
            return self.real_synth(*a)

        tone.synthesize = slowish
        lines = Lines()
        log = {"opens": 0, "closes": 0, "frames": 0}
        tp = tone.TonePlayer(lines.out, lambda: NullDevice(log))
        tp.send("play", 1, tone.ToneRequest(440.0, "violin", 1.0))
        tp.send("play", 2, tone.ToneRequest(220.0, "violin", 1.0))
        tp.send("stop", 3)
        time.sleep(0.05)
        tp.shutdown(2.0)
        self.assertFalse(tp.is_alive())
        got = lines.wait(3)
        self.assertTrue(got[0]["ok"])
        self.assertEqual(got[1]["error"]["code"], "cancelled")
        self.assertEqual(got[2], {"id": 3, "ok": True, "stopped": True})
        self.assertEqual(len(calls), 1, "no synthesis for the backlog")
        self.assertEqual((log["opens"], log["closes"]), (1, 1))

    def test_stream_error_during_synthesis_is_reported(self):
        devs = []

        def make():
            devs.append(NullDevice())
            return devs[-1]

        def failing_meanwhile(*a):
            r = self.real_synth(*a)
            devs[0].pending_error = "stream died"
            return r

        tone.synthesize = failing_meanwhile
        lines = Lines()
        tp = tone.TonePlayer(lines.out, make)
        with contextlib.redirect_stderr(io.StringIO()):
            tp.send("play", 1, tone.ToneRequest(440.0, "violin", 1.0))
            got = lines.wait(1)
            tp.shutdown()
        self.assertEqual(got[0]["error"]["code"], "no_audio_device")


if __name__ == "__main__":
    unittest.main()
