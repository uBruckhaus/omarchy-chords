import math
import os
import struct
import threading
import time
import unittest
from array import array

from engine import decode
from engine.protocol import EngineError

from .helpers import gst_encode, rmtree, sine, temp_dir, write_const_wav, write_wav, write_wav_raw


def code_of(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except EngineError as e:
        return e.code
    return None


def zero_crossings(x) -> int:
    return sum(1 for a, b in zip(x, x[1:]) if a <= 0.0 < b)


class DecodeTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("dec")

    def tearDown(self):
        rmtree(self.dir)

    def p(self, name):
        return os.path.join(self.dir, name)

    def test_decodes_generated_stereo_wav(self):
        rate = 44100
        n = rate * 2
        s = []
        for i in range(n):
            t = i / rate
            s.append(0.5 * math.sin(2 * math.pi * 440 * t))
            s.append(0.25 * math.sin(2 * math.pi * 220 * t))
        write_wav(self.p("tone.wav"), s, 2, rate)
        seen = []
        d = decode.decode_file(self.p("tone.wav"), threading.Event(), seen.append)
        self.assertEqual(d.sample_rate, rate)
        self.assertEqual(d.channels, 2)
        self.assertEqual(d.frames(), n)
        self.assertAlmostEqual(d.duration, 2.0, places=6)
        self.assertEqual(seen[-1], 1.0)
        self.assertIsInstance(d.mono_22050, array)
        self.assertEqual(d.mono_22050.typecode, "f")
        self.assertLess(abs(len(d.mono_22050) - 2 * decode.ANALYSIS_RATE), 64)
        self.assertEqual(d.stereo_rate, decode.STEREO_RATE)
        self.assertEqual(len(d.stereo) % 2, 0)
        self.assertLess(abs(len(d.stereo) // 2 - 2 * decode.STEREO_RATE), 64)
        # Mono is the L/R mean; the 440 Hz left channel keeps its frequency.
        i = 5000
        self.assertAlmostEqual(d.mono_22050[i], (d.stereo[2 * i] + d.stereo[2 * i + 1]) / 2, places=4)
        left = d.stereo[0::2][:decode.STEREO_RATE]
        self.assertLessEqual(abs(zero_crossings(left) - 440), 3)

    def test_mono_wav_has_no_stereo(self):
        write_wav(self.p("m.wav"), sine(1.0, 8000, 1000.0), 1, 8000)
        d = decode.decode_file(self.p("m.wav"))
        self.assertEqual((d.channels, d.sample_rate), (1, 8000))
        self.assertIsNone(d.stereo)
        # Resampling 8 kHz → 22050 Hz keeps the frequency (~1000 crossings per second).
        self.assertLessEqual(abs(zero_crossings(d.mono_22050[: decode.ANALYSIS_RATE]) - 1000), 3)

    def test_flac_ogg_and_m4a(self):
        for enc in ("flac", "ogg", "m4a"):
            path = self.p(f"t.{enc}")
            if not gst_encode(path, enc, seconds=2.0, title="Test Song"):
                continue
            d = decode.decode_file(path)
            self.assertEqual(d.channels, 2, enc)
            self.assertEqual(d.sample_rate, 44100, enc)
            self.assertLess(abs(d.duration - 2.0), 0.1, f"{enc}: {d.duration}")
            self.assertGreater(max(d.mono_22050), 0.1, enc)
            self.assertEqual(d.title, "Test Song", enc)

    def test_genre_tag_is_read_cleaned_and_capped(self):
        long = "x" * 200
        for enc in ("flac", "ogg"):
            path = self.p(f"g.{enc}")
            if not gst_encode(path, enc, seconds=1.0, genre="Hard Rock"):
                continue
            self.assertEqual(decode.decode_file(path).genre, "Hard Rock", enc)
            capped = self.p(f"long.{enc}")
            if gst_encode(capped, enc, seconds=1.0, genre=long):
                self.assertEqual(decode.decode_file(capped).genre, "x" * decode.MAX_GENRE_CHARS, enc)
        write_wav(self.p("plain.wav"), sine(0.5, 8000), 1, 8000)
        self.assertIsNone(decode.decode_file(self.p("plain.wav")).genre)

    def test_clean_tag(self):
        self.assertEqual(decode.clean_tag("\x1b[31mRock\n", 80), "[31mRock")
        self.assertIsNone(decode.clean_tag("  \t ", 80))
        self.assertEqual(decode.clean_tag("Singer / Songwriter", 6), "Singer")
        self.assertIsNone(decode.clean_tag(None, 80))

    def test_clean_tag_is_bounded(self):
        # same result as "remove controls, strip, cut, rstrip" for ordinary values
        for raw, limit in (("  \x00Pop\x7f Rock  ", 80), ("  Folk  ", 80), ("ab  cd", 3), ("a\x85b", 80),
                           ("x" * 200, 80), ("", 80)):
            ref = "".join(c for c in raw if not (ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f)).strip()
            ref = ref[:limit].rstrip() or None
            self.assertEqual(decode.clean_tag(raw, limit), ref, repr(raw))
        # a multi-megabyte tag: only the first MAX_TAG_SCAN_CHARS are read, the scan stops at the limit
        huge = "Rock " * 2_000_000
        t = time.perf_counter()
        self.assertEqual(decode.clean_tag(huge, decode.MAX_GENRE_CHARS), ("Rock " * 16).rstrip())
        self.assertLess(time.perf_counter() - t, 0.05)
        junk = "\x01" * decode.MAX_TAG_SCAN_CHARS + "Rock"
        self.assertIsNone(decode.clean_tag(junk, 80))      # nothing readable in the part looked at
        self.assertIsNone(decode.clean_tag("Rock", 0))

    def test_non_finite_float_samples_are_sanitized(self):
        v = array("f", (math.sin(i * 0.05) * 0.5 for i in range(44100)))
        v[100] = float("nan")
        v[200] = float("inf")
        v[300] = 7.0
        write_wav_raw(self.p("nan.wav"), v.tobytes(), 1, 44100, 3, 32)
        d = decode.decode_file(self.p("nan.wav"))
        self.assertTrue(all(math.isfinite(s) and abs(s) <= 1.0 for s in d.mono_22050))
        self.assertGreater(len(d.mono_22050), 20000)

    def test_sanitize(self):
        a = array("f", [0.5, float("nan"), float("-inf"), 3.0, -2.0, 0.1])
        decode.sanitize(a)
        self.assertEqual(list(a), [0.5, 0.0, 0.0, 1.0, -1.0, array("f", [0.1])[0]])

    def test_absurd_sample_rates_are_rejected_fast(self):
        for rate in (1, 10_000_000):
            p = self.p(f"r{rate}.wav")
            write_wav_raw(p, bytes(20000), 1, rate, 1, 16)
            t = time.monotonic()
            self.assertEqual(code_of(decode.decode_file, p), "unsupported_format", rate)
            self.assertLess(time.monotonic() - t, 2.0)

    def test_default_and_custom_duration_caps_are_exact(self):
        # 1800.5 s at 8 kHz mono exceeds the default 30-minute limit.
        write_const_wav(self.p("long.wav"), 1800.5, 8000)
        t = time.monotonic()
        self.assertEqual(code_of(decode.decode_file, self.p("long.wav")), "too_long")
        self.assertLess(time.monotonic() - t, 10.0)
        write_const_wav(self.p("61s.wav"), 61.0, 8000)
        self.assertEqual(code_of(decode.decode_file_with_limit, self.p("61s.wav"), 60.0), "too_long")
        write_const_wav(self.p("59s.wav"), 59.0, 8000)
        self.assertAlmostEqual(decode.decode_file_with_limit(self.p("59s.wav"), 60.0).duration, 59.0, places=3)

    def test_three_channel_downmix_is_balanced(self):
        write_wav(self.p("3ch.wav"), [0.9] * 3000, 3, 8000)
        d = decode.decode_file(self.p("3ch.wav"))
        self.assertEqual(d.channels, 2)
        self.assertLess(abs(d.stereo[200] - 0.9), 1e-2)
        self.assertLess(abs(d.stereo[201] - 0.9), 1e-2)

    def test_rejects_garbage_file(self):
        with open(self.p("noise.wav"), "wb") as f:
            f.write(b"this is not audio at all, really not")
        self.assertEqual(code_of(decode.decode_file, self.p("noise.wav")), "unsupported_format")
        with open(self.p("x.mp3"), "wb") as f:
            f.write(bytes([7]) * 5000)
        self.assertEqual(code_of(decode.decode_file, self.p("x.mp3")), "unsupported_format")
        open(self.p("empty.wav"), "wb").close()
        self.assertEqual(code_of(decode.decode_file, self.p("empty.wav")), "unsupported_format")

    def test_missing_file_and_folder_are_io_errors(self):
        self.assertEqual(code_of(decode.decode_file, "/nonexistent/x.wav"), "io")
        self.assertEqual(code_of(decode.decode_file, self.dir), "io")

    def test_fifo_is_refused_without_blocking(self):
        # agy M4: a named pipe must not hang the job thread.
        fifo = self.p("pipe.wav")
        os.mkfifo(fifo)
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("code", code_of(decode.decode_file, fifo)),
                             daemon=True)
        t.start()
        t.join(5.0)
        self.assertFalse(t.is_alive(), "decode blocked on a FIFO")
        self.assertEqual(box.get("code"), "io")

    def test_pipeline_is_stopped_before_the_buffers_are_read(self):
        # agy M4: run() stops the streaming threads before it reads mono/stereo.
        path = self.p("st.wav")
        write_wav(path, sine(1.0, 22050, 440.0, 0.3, channels=2), 2, 22050)
        seen = []
        orig = decode.Decoded

        def spy(*a, **kw):
            run = spy.run
            seen.append(run.pipeline.get_state(0)[1])
            return orig(*a, **kw)

        orig_init = decode._DecodeRun.__init__

        def init(self_, *a, **kw):
            orig_init(self_, *a, **kw)
            spy.run = self_

        decode.Decoded = spy
        decode._DecodeRun.__init__ = init
        try:
            d = decode.decode_file(path)
        finally:
            decode.Decoded = orig
            decode._DecodeRun.__init__ = orig_init
        self.assertIsNotNone(d.stereo)
        self.assertEqual(seen, [decode.gst().State.NULL])

    def test_cancel_stops_decoding(self):
        write_wav(self.p("c.wav"), [0.1] * 44100, 1, 44100)
        ev = threading.Event()
        ev.set()
        self.assertEqual(code_of(decode.decode_file, self.p("c.wav"), ev), "cancelled")
        # A cancel during a long decode answers soon.
        write_const_wav(self.p("long.wav"), 600.0, 44100)
        ev = threading.Event()
        threading.Timer(0.2, ev.set).start()
        t = time.monotonic()
        self.assertEqual(code_of(decode.decode_file, self.p("long.wav"), ev), "cancelled")
        self.assertLess(time.monotonic() - t, 5.0)

    def test_wav_header_helper_is_sane(self):
        write_wav(self.p("h.wav"), [0.0] * 10, 1, 8000)
        with open(self.p("h.wav"), "rb") as f:
            b = f.read()
        self.assertEqual(b[:4], b"RIFF")
        self.assertEqual(struct.unpack("<I", b[40:44])[0], 20)


if __name__ == "__main__":
    unittest.main()
