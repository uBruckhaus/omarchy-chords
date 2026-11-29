"""The neural tagger's input in the engine: ``decode.stream_mono`` (the file
again at 32 kHz, block by block), the per-track tag cache ``track_tag`` (port
of ``Track::get_or_compute_tag``) and the ``hello.tagger`` field."""

import importlib.util
import io
import json
import math
import os
import struct
import subprocess
import threading
import time
import unittest
from array import array
from unittest import mock

from engine import decode, engine as eng
from engine.protocol import EngineError

from .helpers import rmtree, sine, temp_dir, write_wav, write_wav_raw
from .test_main import MAIN, PY, env


def _importable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_ORT = _importable("onnxruntime") and _importable("numpy")


def zero_crossings(x) -> int:
    return sum(1 for a, b in zip(x, x[1:]) if a <= 0.0 < b)


class StreamMonoTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("stream")

    def tearDown(self):
        rmtree(self.dir)

    def wav(self, secs=3.0, rate=44100, channels=2, freq=500.0):
        p = os.path.join(self.dir, f"s{rate}-{channels}.wav")
        write_wav(p, sine(secs, rate, freq, 0.4, channels), channels, rate)
        return p

    def collect(self, gen) -> array:
        out = array("f")
        try:
            for b in gen:
                self.assertIsInstance(b, bytes)
                self.assertEqual(len(b) % 4, 0)
                out.frombytes(b)
        finally:
            gen.close()
        return out

    def test_stereo_44k_becomes_mono_32k(self):
        x = self.collect(decode.stream_mono(self.wav(), 32000, 60.0))
        self.assertAlmostEqual(len(x) / 32000, 3.0, delta=0.01)
        self.assertAlmostEqual(zero_crossings(x) / 3.0, 500.0, delta=3.0)
        peak = max(abs(v) for v in x[32000:64000])
        self.assertAlmostEqual(peak, 0.4, delta=0.02)  # (L + R) / 2 of equal channels

    def test_max_seconds_cuts_the_stream(self):
        x = self.collect(decode.stream_mono(self.wav(secs=4.0), 32000, 1.5))
        self.assertEqual(len(x), 48000)

    def test_fifo_and_missing_files_are_refused(self):
        fifo = os.path.join(self.dir, "fifo")
        os.mkfifo(fifo)
        for path, code in ((fifo, "io"), (os.path.join(self.dir, "nope.wav"), "io")):
            with self.assertRaises(EngineError) as cm:
                self.collect(decode.stream_mono(path, 32000, 10.0))
            self.assertEqual(cm.exception.code, code)

    def test_cancel_and_early_close(self):
        ev = threading.Event()
        gen = decode.stream_mono(self.wav(secs=5.0), 32000, 60.0, ev)
        next(gen)
        ev.set()
        with self.assertRaises(EngineError) as cm:
            for _ in gen:
                pass
        self.assertEqual(cm.exception.code, "cancelled")
        gen2 = decode.stream_mono(self.wav(secs=5.0), 32000, 60.0)
        next(gen2)
        gen2.close()  # stops the pipeline, never hangs


def gst_file(path: str, desc: str, elements) -> bool:
    """Write a test file with a gst-launch description (False when an element is missing)."""
    Gst = decode.gst()
    if any(Gst.ElementFactory.find(e) is None for e in elements):
        return False
    pipe = Gst.parse_launch(desc.format(out=path))
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    return msg is not None and msg.type == Gst.MessageType.EOS


_VIDEO = "videotestsrc num-buffers={n} ! video/x-raw,width=64,height=48,framerate=10/1"
_AUDIO = ("audiotestsrc num-buffers=100 samplesperbuffer=1024 wave=sine freq={f} volume=0.4 "
          "! audio/x-raw,rate=44100,channels=1 ! audioconvert ! vorbisenc")


class StreamMonoStreamsTest(unittest.TestCase):
    """agy NM6: only the first audio stream is used, every other pad goes to a
    fakesink, and a file without audio fails at once."""

    def setUp(self):
        self.dir = temp_dir("streams")

    def tearDown(self):
        rmtree(self.dir)

    def collect(self, path) -> array:
        out = array("f")
        gen = decode.stream_mono(path, 32000, 60.0)
        try:
            for b in gen:
                out.frombytes(b)
        finally:
            gen.close()
        return out

    def test_video_only_file_fails_at_once(self):
        p = os.path.join(self.dir, "cover.mkv")
        if not gst_file(p, _VIDEO.format(n=1) + " ! jpegenc ! matroskamux ! filesink location={out}",
                        ("jpegenc", "matroskamux")):
            self.skipTest("jpegenc/matroskamux missing")
        t0 = time.monotonic()
        with self.assertRaises(EngineError) as cm:
            self.collect(p)
        self.assertEqual(cm.exception.code, "unsupported_format")
        self.assertLess(time.monotonic() - t0, 5.0, "no 30 s start timeout")

    def test_audio_next_to_video_is_decoded(self):
        p = os.path.join(self.dir, "av.mkv")
        if not gst_file(p, "matroskamux name=m ! filesink location={out} "
                           + _VIDEO.format(n=30) + " ! theoraenc ! m. " + _AUDIO.format(f=500) + " ! m.",
                        ("theoraenc", "vorbisenc", "matroskamux")):
            self.skipTest("theoraenc/vorbisenc/matroskamux missing")
        x = self.collect(p)
        self.assertAlmostEqual(len(x) / 32000, 100 * 1024 / 44100, delta=0.05)

    def test_two_audio_streams_give_one(self):
        p = os.path.join(self.dir, "aa.mkv")
        if not gst_file(p, "matroskamux name=m ! filesink location={out} "
                           + _AUDIO.format(f=500) + " ! m. " + _AUDIO.format(f=1500) + " ! m.",
                        ("vorbisenc", "matroskamux")):
            self.skipTest("vorbisenc/matroskamux missing")
        x = self.collect(p)
        secs = 100 * 1024 / 44100
        self.assertAlmostEqual(len(x) / 32000, secs, delta=0.05, msg="one stream, not both")
        zc = zero_crossings(x[3200:-3200]) / (len(x[3200:-3200]) / 32000)
        self.assertTrue(abs(zc - 500) < 10 or abs(zc - 1500) < 10, zc)  # never a mix of both

    def test_audio_stream_without_samples_fails_at_once(self):
        p = os.path.join(self.dir, "empty.wav")
        write_wav_raw(p, b"", 1, 44100, 1, 16)
        t0 = time.monotonic()
        with self.assertRaises(EngineError) as cm:
            self.collect(p)
        self.assertEqual(cm.exception.code, "unsupported_format")
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_samples_are_cleaned_and_clamped(self):
        """agy L4: NaN/Inf → 0 and 1e30 → ±1 before the tagger sees them."""
        p = os.path.join(self.dir, "loud.wav")
        vals = [1e30, -1e30, float("nan"), float("inf"), 0.25, -0.25] * 8000  # 32-bit float WAV at 32 kHz
        write_wav_raw(p, struct.pack(f"<{len(vals)}f", *vals), 1, 32000, 3, 32)
        x = self.collect(p)
        self.assertGreater(len(x), 40000)
        self.assertTrue(all(math.isfinite(v) and -1.0 <= v <= 1.0 for v in x))
        self.assertEqual(max(x), 1.0)
        self.assertEqual(min(x), -1.0)


class TrackTagTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("tag")

    def tearDown(self):
        rmtree(self.dir)

    def track(self, secs: float, path: str | None = None) -> eng.Track:
        x = sine(secs, 22050, 330.0, 0.3)
        if path is not None:
            write_wav(path, x, 1, 22050)
        return eng.Track(mono=array("f", x), stereo=None, stereo_rate=22050, duration=secs, sample_rate=22050,
                         channels=1, audio_path=path or os.path.join(self.dir, "gone.wav"))

    def test_short_tracks_have_no_tag(self):
        self.assertIsNone(eng.track_tag(self.track(11.9), threading.Event()))

    def test_the_tag_is_computed_once_per_track(self):
        from engine.analysis import tagger
        t = self.track(13.0)
        calls = []
        real = tagger.tag_audio

        def counting(*a):
            calls.append(1)
            return real(*a)

        with mock.patch.object(tagger, "_KIND", "approximate"), mock.patch.object(tagger, "tag_audio", counting):
            a = eng.track_tag(t, threading.Event())
            b = eng.track_tag(t, threading.Event())
        self.assertIs(a, b)
        self.assertEqual(len(calls), 1)
        self.assertFalse(a.neural)

    @unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime not installed")
    def test_neural_tag_reads_the_file_at_32k(self):
        p = os.path.join(self.dir, "song.wav")
        t = self.track(13.0, p)
        seen = []
        real = decode.stream_mono

        def spy(path, rate, max_seconds, cancel=None):
            seen.append((path, rate, max_seconds))
            return real(path, rate, max_seconds, cancel)

        with mock.patch.object(decode, "stream_mono", spy):
            tag = eng.track_tag(t, threading.Event())
        self.assertEqual(seen, [(p, 32000, 13.0)])
        self.assertTrue(tag.neural)
        self.assertEqual([(w.start, w.end) for w in tag.windows], [(0.0, 10.0)])

    @unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime not installed")
    def test_a_missing_file_falls_back_to_the_analysis_copy(self):
        t = self.track(13.0)  # audio_path does not exist
        with mock.patch("sys.stderr"):
            tag = eng.track_tag(t, threading.Event())
        self.assertTrue(tag.neural)  # the 22 050 Hz copy, upsampled
        self.assertEqual(len(tag.windows), 1)

    @unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime not installed")
    def test_cancel_while_the_file_decodes_is_a_cancel_not_a_failure(self):
        """agy NM7: a cancel during the 32 kHz decode propagates as Cancelled
        and is not logged as a tagger failure."""
        from engine.analysis import tagger
        from engine.analysis.spectrum import Cancelled
        t = self.track(13.0, os.path.join(self.dir, "c.wav"))
        ev = threading.Event()

        def cancelling(path, rate, max_seconds, cancel=None):
            yield b"\0" * 4000
            ev.set()
            raise EngineError("cancelled", "cancelled")

        err = io.StringIO()
        with mock.patch.object(tagger, "_KIND", "neural"), mock.patch.object(decode, "stream_mono", cancelling), \
                mock.patch("sys.stderr", err), mock.patch.object(tagger, "tag_audio") as copy:
            with self.assertRaises(Cancelled):
                eng.track_tag(t, ev)
        self.assertNotIn("failed", err.getvalue())
        copy.assert_not_called()
        self.assertFalse(t.tag_done)

    @unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime not installed")
    def test_a_failing_model_run_falls_back_once_without_a_second_run(self):
        """agy NM7: when ONNX inference fails, the hand-made tagger tags the
        analysis copy directly: no second session, no second resampled run."""
        from engine.analysis import tagger
        from engine.analysis import tagger_neural as T
        t = self.track(13.0, os.path.join(self.dir, "f.wav"))
        sessions = []

        class Broken:
            def get_inputs(self):
                return [type("I", (), {"name": "mel"})()]

            def run(self, *_a):
                raise RuntimeError("inference failed")

        def open_session():
            sessions.append(1)
            return Broken()

        with mock.patch.object(tagger, "_KIND", "neural"), mock.patch.object(T, "open_session", open_session), \
                mock.patch("sys.stderr"):
            tag = eng.track_tag(t, threading.Event())
        self.assertEqual(sessions, [1], "one model run only")
        self.assertIsNotNone(tag)
        self.assertFalse(tag.neural)

    @unittest.skipUnless(HAVE_ORT, "numpy + onnxruntime not installed")
    def test_a_file_without_audio_samples_falls_back_to_the_analysis_copy(self):
        from engine.analysis import tagger
        p = os.path.join(self.dir, "empty.wav")
        t = self.track(13.0)
        t.audio_path = p
        write_wav_raw(p, b"", 1, 22050, 1, 16)
        err = io.StringIO()
        with mock.patch.object(tagger, "_KIND", "neural"), mock.patch("sys.stderr", err):
            tag = eng.track_tag(t, threading.Event())
        self.assertTrue(tag.neural)  # the copy, upsampled
        self.assertIn("using the analysis copy", err.getvalue())

    def test_cancel_raises(self):
        t = self.track(13.0, os.path.join(self.dir, "c.wav"))
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Exception) as cm:
            eng.track_tag(t, ev)
        self.assertIn(type(cm.exception).__name__, ("Cancelled", "EngineError"))
        self.assertFalse(t.tag_done)


class HelloTaggerTest(unittest.TestCase):
    def hello(self, extra=None):
        e = env()
        e.update(extra or {})
        p = subprocess.run([PY, "-I", MAIN], input=b'{"id":1,"cmd":"hello"}\n', capture_output=True,
                           timeout=60, env=e, cwd="/")
        return json.loads(p.stdout.decode().splitlines()[0])

    def test_hello_says_which_tagger_runs(self):
        from engine.analysis import tagger
        r = self.hello()
        self.assertTrue(r["ok"])
        self.assertEqual(r["tagger"], tagger.tagger_kind())
        self.assertEqual(r["tagger"], "neural" if HAVE_ORT else "approximate")
        self.assertEqual(eng.tagger_kind(), r["tagger"])
        # the other fields are unchanged
        self.assertEqual(set(r), {"id", "ok", "version", "formats", "youtube", "tagger"})

    def test_hello_with_the_model_switched_off(self):
        self.assertEqual(self.hello({"CHORDS_TAGGER": "approximate"})["tagger"], "approximate")


if __name__ == "__main__":
    unittest.main()
