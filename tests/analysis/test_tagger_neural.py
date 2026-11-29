"""Tests for the optional EfficientAT tagger on ONNX Runtime (`tagger_neural.py`)
and for the fallback to the hand-made classifier.

The expected front-end numbers are derived here in plain Python from
`tagger.rs` (pre-emphasis 0.97, 800-point Hann centred in 1024, hop 320,
power spectrum, Kaldi mel bank, ``(ln(x + 1e-5) + 4.5) · 0.2``), not from
numpy, so they check the port and not themselves.
"""

from __future__ import annotations

import cmath
import contextlib
import importlib.util
import math
import random
import sys
import threading
import unittest
from array import array
from unittest import mock

from engine.analysis import spectrum, tagger
from engine.analysis.spectrum import Cancelled
from engine.analysis.tagger_mel import MEL_BANDS, MEL_WEIGHTS


def _importable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_ORT = _importable("onnxruntime") and _importable("numpy")
FS = 32_000


def _drum_pattern(seconds: float, rate: int) -> array:
    """Kick (pitch-dropping 60 Hz), snare noise and hi-hat ticks at 120 BPM."""
    rnd = random.Random(1)
    n = int(seconds * rate)
    x = [0.0] * n
    for b in range(int(seconds * 2)):
        t0 = int(b * 0.5 * rate)
        for i in range(int(0.15 * rate)):
            if t0 + i < n:
                t = i / rate
                x[t0 + i] += 0.8 * math.exp(-t * 30) * math.sin(math.tau * (60 + 80 * math.exp(-t * 40)) * t)
        if b % 2 == 1:
            for i in range(int(0.12 * rate)):
                if t0 + i < n:
                    x[t0 + i] += 0.4 * math.exp(-i / rate * 25) * (rnd.random() * 2 - 1)
        for h in (0, int(0.25 * rate)):
            for i in range(int(0.03 * rate)):
                if t0 + h + i < n:
                    x[t0 + h + i] += 0.15 * math.exp(-i / rate * 150) * (rnd.random() * 2 - 1)
    return array("f", x)


@unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime (python-onnxruntime-cpu) not installed")
class TestFrontEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        global np, T
        import numpy as np  # noqa: PLC0415
        from engine.analysis import tagger_neural as T  # noqa: PLC0415

    def test_constants_are_tagger_rs(self) -> None:
        self.assertEqual((T.TAGGER_RATE, T.WIN_SAMPLES, T.HOP_SAMPLES), (32000, 320000, 160000))
        self.assertEqual((T.N_FFT, T.WIN_LEN, T.HOP_LEN, T.N_MELS, T.N_FRAMES), (1024, 800, 320, 128, 1000))
        self.assertEqual(len(MEL_WEIGHTS), 948)
        self.assertEqual(len(MEL_BANDS), 128)
        self.assertEqual(MEL_BANDS[0], (1, 0, 1))
        self.assertEqual(MEL_BANDS[-1], (457, 924, 948))

    def test_hann_is_800_points_centred_in_1024(self) -> None:
        w = T.hann_centered()
        self.assertEqual(w.dtype, np.float32)
        self.assertTrue((w[:112] == 0).all() and (w[912:] == 0).all())
        for i in (0, 1, 250, 399, 799):
            self.assertAlmostEqual(float(w[112 + i]), 0.5 * (1 - math.cos(math.tau * i / 799)), places=6)
        self.assertAlmostEqual(float(w.sum()), 399.5, places=2)  # Σ Hann(N) = (N − 1)/2

    def test_silence_is_the_log_floor(self) -> None:
        mel = T.compute_log_mel(np.zeros(T.WIN_SAMPLES, np.float32))
        self.assertEqual(mel.shape, (128, 1000))
        self.assertEqual(mel.dtype, np.float32)
        floor = (math.log(1e-5) + 4.5) * 0.2  # −1.40259
        self.assertTrue(np.allclose(mel, floor, atol=1e-6))

    def test_sine_matches_the_rust_formula(self) -> None:
        # 1 kHz sits exactly on FFT bin 32 (1000 · 1024 / 32000).
        amp, f0, k0 = 0.5, 1000.0, 32
        x = (amp * np.sin(math.tau * f0 * np.arange(T.WIN_SAMPLES) / FS)).astype(np.float32)
        mel = T.compute_log_mel(x)
        # Plain-Python expectation for frame 500, straight from tagger.rs:
        # frame sample n = padded[500·320 + n] · hann[n], padded[p] = y[p − 512],
        # y[i] = x[i+1] − 0.97·x[i]; then |DFT|², the mel bank and the log.
        off = 500 * 320 - 512
        frame = []
        for n in range(112, 912):
            i = off + n
            y = amp * (math.sin(math.tau * f0 * (i + 1) / FS) - 0.97 * math.sin(math.tau * f0 * i / FS))
            frame.append((n, y * 0.5 * (1 - math.cos(math.tau * (n - 112) / 799))))
        power = []
        for k in range(513):
            c = sum(v * cmath.exp(-2j * math.pi * k * n / 1024) for n, v in frame)
            power.append(c.real * c.real + c.imag * c.imag)
        want = []
        for start, w0, w1 in MEL_BANDS:
            acc = sum(w * power[start + j] for j, w in enumerate(MEL_WEIGHTS[w0:w1]))
            want.append((math.log(acc + 1e-5) + 4.5) * 0.2)
        got = mel[:, 500]
        self.assertEqual(int(np.argmax(got)), max(range(128), key=lambda m: want[m]))
        self.assertLess(max(abs(float(g) - w) for g, w in zip(got, want)), 2e-3)
        # the peak band holds the 1 kHz bin
        m = int(np.argmax(got))
        start, w0, w1 = MEL_BANDS[m]
        self.assertTrue(start <= k0 < start + (w1 - w0))

    def test_resampler_keeps_a_sine(self) -> None:
        f0 = 1000.0
        x = array("f", [0.5 * math.sin(math.tau * f0 * i / 22050) for i in range(12 * 22050)])
        rs = T._Resampler(np.frombuffer(x, np.float32), 22050)
        self.assertEqual(rs.n_out, 12 * 22050 * 640 // 441)
        y = np.concatenate(list(rs.chunks()))
        self.assertEqual(len(y), rs.n_out)
        t = np.arange(len(y)) / FS
        ref = 0.5 * np.sin(math.tau * f0 * t)
        mid = slice(int(0.5 * FS), len(y) - int(0.5 * FS))  # away from the hard start/end
        self.assertLess(float(np.max(np.abs(y[mid] - ref[mid]))), 2e-3)

    def test_label_groups_are_the_audioset_indices(self) -> None:
        p = np.zeros(527, np.float32)
        p[143] = 0.7   # Acoustic guitar (group max of 140, 141, 143, 144, 139)
        p[140] = 0.2
        p[189] = 0.9   # Bowed string: NOT violin (fires on double bass)
        p[191] = 0.3   # Violin
        p[194] = 0.6   # Double bass
        p[170] = 0.4   # Tabla → percussion
        p[162] = 0.5   # Drum kit
        p[197], p[187], p[196] = 0.11, 0.12, 0.13
        p[155] = 0.8   # Organ → keys
        p[33] = 0.25   # Female singing
        pr = T._probs(p)
        self.assertAlmostEqual(pr.guitar, 0.7, places=6)
        self.assertAlmostEqual(pr.violin, 0.3, places=6)
        self.assertAlmostEqual(pr.bass, 0.6, places=6)
        self.assertAlmostEqual(pr.percussion, 0.4, places=6)
        self.assertAlmostEqual(pr.drums, 0.5, places=6)
        self.assertAlmostEqual((pr.saxophone, pr.trumpet, pr.flute)[0], 0.11, places=6)
        self.assertAlmostEqual(pr.trumpet, 0.12, places=6)
        self.assertAlmostEqual(pr.flute, 0.13, places=6)
        self.assertAlmostEqual(pr.keys, 0.8, places=6)
        self.assertAlmostEqual(pr.singing, 0.25, places=6)
        q = np.full(527, np.nan, np.float32)
        self.assertEqual(T._probs(q).guitar, 0.0)  # NaN never wins (f32::max)


@unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime (python-onnxruntime-cpu) not installed")
class TestModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        global np, T
        import numpy as np  # noqa: PLC0415
        from engine.analysis import tagger_neural as T  # noqa: PLC0415

    def test_model_is_bundled_and_loads(self) -> None:
        self.assertTrue(T.model_available(), T.MODEL_PATH)
        s = T.open_session()
        self.assertIsNotNone(s)
        i = s.get_inputs()[0]
        self.assertEqual(i.name, "mel")
        self.assertEqual(i.shape[1:], [1, 128, "frames"])
        self.assertEqual(s.get_outputs()[0].shape[1], 527)
        self.assertGreaterEqual(T.intra_op_threads(), 1)
        self.assertLessEqual(T.intra_op_threads(), 4)
        self.assertEqual(tagger.tagger_kind(), "neural")

    def test_probabilities_for_a_sine_and_for_drums(self) -> None:
        sine = array("f", [0.2 * math.sin(math.tau * 440.0 * i / FS) for i in range(10 * FS)])
        t = tagger.tag_audio(sine, FS, threading.Event())
        assert t is not None
        self.assertTrue(t.neural)
        self.assertEqual(len(t.windows), 1)
        self.assertEqual((t.windows[0].start, t.windows[0].end), (0.0, 10.0))
        for name in ("guitar", "violin", "flute", "keys", "saxophone", "trumpet", "bass", "drums", "percussion"):
            v = getattr(t, name).max
            self.assertTrue(0.0 <= v <= 1.0, f"{name} {v}")
        self.assertLess(t.drums.max, 0.1)  # a sine is no drum kit

        d = tagger.tag_audio(_drum_pattern(15.0, 22050), 22050, threading.Event())
        assert d is not None
        self.assertTrue(d.neural)
        self.assertGreater(d.drums.max, 0.3, f"drums {d.drums}")
        self.assertGreater(d.drums.max, d.guitar.max)
        self.assertTrue(d.allows_drum_kit())

    def test_windows_follow_tagger_rs(self) -> None:
        sess_runs = []
        real = T.compute_log_mel

        def spy(w):
            sess_runs.append(len(w))
            return real(w)

        cases = {8.0: [(0.0, 8.0)], 10.0: [(0.0, 10.0)], 14.0: [(0.0, 10.0)],
                 25.0: [(0.0, 10.0), (5.0, 15.0), (10.0, 20.0), (15.0, 25.0)]}
        rnd = random.Random(3)
        for secs, want in cases.items():
            n = int(secs * FS)
            x = np.asarray([0.1 * math.sin(i * 0.05) for i in range(n)], np.float32)
            # odd block sizes must give the same windows as one block
            blocks, i = [], 0
            while i < n:
                k = rnd.randint(1, 70000)
                blocks.append(x[i:i + k].tobytes())
                i += k
            with mock.patch.object(T, "compute_log_mel", spy):
                a = T.tag_blocks(blocks, None, n)
            b = T.tag_blocks([x], None, n)
            self.assertEqual([(w.start, w.end) for w in a.windows], want, f"{secs} s")
            self.assertEqual([w.probs for w in a.windows], [w.probs for w in b.windows])
        self.assertTrue(all(n == T.WIN_SAMPLES for n in sess_runs))

    def test_cancel_raises(self) -> None:
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            T.tag_blocks([b"\0" * 4000], ev)
        x = array("f", [0.0]) * (15 * 22050)
        with self.assertRaises(Cancelled):
            tagger.tag_audio(x, 22050, ev)

    def test_input_errors_are_the_callers_and_a_cancel_in_them_is_cancelled(self) -> None:
        """agy NM7: an error of the input iterator (the engine's decode) is
        re-raised unchanged, not logged as a model failure; a cancel while it
        decodes is Cancelled."""
        class DecodeError(Exception):
            pass

        def broken():
            yield b"\0" * 4000
            raise DecodeError("cannot decode")

        with mock.patch("sys.stderr") as err:
            with self.assertRaises(DecodeError):
                T.tag_blocks(broken(), threading.Event())
        self.assertFalse(err.write.called, "not logged as a tagger failure")
        ev = threading.Event()

        def cancelled():
            yield b"\0" * 4000
            ev.set()
            raise DecodeError("cancelled")

        with self.assertRaises(Cancelled):
            T.tag_blocks(cancelled(), ev)

    def test_a_failing_run_returns_none(self) -> None:
        class Broken:
            def get_inputs(self):
                return [type("I", (), {"name": "mel"})()]

            def run(self, *_a):
                raise RuntimeError("inference failed")

        with mock.patch.object(T, "open_session", lambda: Broken()), mock.patch("sys.stderr"):
            self.assertIsNone(T.tag_blocks([b"\0" * 4000], None))

    def test_out_of_range_samples_are_clamped(self) -> None:
        """agy L4: 1e30 samples would overflow the power spectrum to inf/NaN."""
        seen = []
        real = T.compute_log_mel

        def spy(win):
            seen.append(float(np.abs(win).max()))
            out = real(win)
            self.assertTrue(np.isfinite(out).all())
            return out

        loud = np.tile(np.array([1e30, -1e30, 0.5, np.nan], dtype=np.float32), FS * 3)
        with mock.patch.object(T, "compute_log_mel", spy):
            t = T.tag_blocks([loud.tobytes()], None)
        assert t is not None
        self.assertEqual(seen, [1.0])
        self.assertTrue(all(math.isfinite(getattr(t.windows[0].probs, k)) for k in ("drums", "guitar", "bass")))

    def test_model_available_uses_the_loaders_checks(self) -> None:
        """agy L5: a symlink, an empty or an oversized file is not available."""
        import os  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        d = tempfile.mkdtemp(prefix="chords-l5-")
        try:
            real = os.path.join(d, "real.onnx")
            with open(real, "wb") as f:
                f.write(b"x" * 16)
            link = os.path.join(d, "link.onnx")
            os.symlink(T.MODEL_PATH, link)
            empty = os.path.join(d, "empty.onnx")
            open(empty, "wb").close()
            big = os.path.join(d, "big.onnx")
            with open(big, "wb") as f:
                f.truncate(T.MAX_MODEL_BYTES + 1)  # sparse
            fifo = os.path.join(d, "fifo.onnx")
            os.mkfifo(fifo)
            for path, ok in ((real, True), (link, False), (empty, False), (big, False), (fifo, False),
                             (os.path.join(d, "none.onnx"), False)):
                with mock.patch.object(T, "MODEL_PATH", path):
                    self.assertEqual(T.model_available(), ok, path)
                    if not ok and os.path.lexists(path):
                        with self.assertRaises(OSError):
                            T._read_model()  # the loader agrees (and a FIFO never blocks)
        finally:
            import shutil  # noqa: PLC0415
            shutil.rmtree(d, ignore_errors=True)

    def test_progress_inside_a_span(self) -> None:
        got = []
        pt = spectrum.ProgressTracker(lambda _s, f: got.append(f), "band")
        x = array("f", [0.0]) * (40 * 22050)
        with pt.span(0.0, 0.5):
            tagger.tag_audio(x, 22050, None)
        self.assertGreater(len(got), 5)
        self.assertEqual(got, sorted(got))
        self.assertAlmostEqual(got[-1], 0.5)

    def test_a_failing_model_falls_back_to_the_hand_made_tagger(self) -> None:
        x = array("f", [0.2 * math.sin(math.tau * 440.0 * i / 22050) for i in range(13 * 22050)])
        with mock.patch.object(T, "tag_audio", side_effect=RuntimeError("boom")), \
                mock.patch.object(tagger, "_KIND", "neural"), mock.patch("sys.stderr"):
            t = tagger.tag_audio(x, 22050, None)
        assert t is not None
        self.assertFalse(t.neural)


def _without_neural_module() -> contextlib.ExitStack:
    """``tagger_neural`` as if never imported (sys.modules and the package
    attribute, which ``from . import`` would use), restored on exit."""
    import engine.analysis as pkg  # noqa: PLC0415

    if HAVE_ORT:  # load them before the snapshot: numpy cannot be imported twice
        import numpy  # noqa: F401, PLC0415
        import onnxruntime  # noqa: F401, PLC0415
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.dict(sys.modules))
    stack.enter_context(mock.patch.dict(pkg.__dict__))
    sys.modules.pop("engine.analysis.tagger_neural", None)
    pkg.__dict__.pop("tagger_neural", None)
    return stack


class TestFallback(unittest.TestCase):
    def test_blocked_onnxruntime_means_the_approximate_tagger(self) -> None:
        with _without_neural_module(), mock.patch.dict(sys.modules, {"onnxruntime": None}), \
                mock.patch.object(tagger, "_KIND", None):
            self.assertEqual(tagger.tagger_kind(), "approximate")
            x = array("f", [0.2 * math.sin(math.tau * 440.0 * i / 22050) for i in range(13 * 22050)])
            t = tagger.tag_audio(x, 22050, None)
            assert t is not None
            self.assertFalse(t.neural)
            self.assertEqual(len(t.windows), 1)
            self.assertNotIn("engine.analysis.tagger_neural", sys.modules)

    def test_blocked_numpy_means_the_approximate_tagger(self) -> None:
        with _without_neural_module(), mock.patch.dict(sys.modules, {"numpy": None}), \
                mock.patch.object(tagger, "_KIND", None):
            self.assertEqual(tagger.tagger_kind(), "approximate")

    def test_env_switch_forces_the_approximate_tagger(self) -> None:
        with mock.patch.dict("os.environ", {"CHORDS_TAGGER": "approximate"}), mock.patch.object(tagger, "_KIND", None):
            self.assertEqual(tagger.tagger_kind(), "approximate")

    def test_same_tag_track_shape_either_way(self) -> None:
        fields = set(tagger.TagTrack.__slots__)
        self.assertEqual(fields, {"windows", "guitar", "violin", "flute", "keys", "saxophone", "trumpet",
                                  "bass", "drums", "percussion", "neural"})


if __name__ == "__main__":
    unittest.main()
