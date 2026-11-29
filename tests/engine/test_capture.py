"""Listen logic without a real device (synthetic blocks; audiotestsrc for the
GStreamer backend — never the desktop's sound)."""

import math
import os
import queue
import stat
import threading
import time
import unittest
from array import array
from unittest import mock

from engine import capture, decode
from engine.capture import Format, Level, Recorder, Stop
from engine.protocol import EngineError

from .helpers import FakeBackend, rmtree, temp_dir


def tone(secs, rate, amp):
    out = array("f")
    for i in range(int(secs * rate)):
        v = amp * math.sin(2 * math.pi * 440.0 * i / rate)
        out.append(v)
        out.append(v)
    return out


class RecorderTest(unittest.TestCase):
    def test_levels_come_five_times_a_second(self):
        r = Recorder(1000, 2, 60.0, True)
        ev = r.push(tone(2.0, 1000, 0.5))
        levels = [e for e in ev if isinstance(e, Level)]
        self.assertEqual(len(levels), 10)
        self.assertLess(abs(levels[0].rms - 0.3535), 0.02)
        self.assertFalse(levels[0].silent)
        self.assertAlmostEqual(levels[0].seconds, 0.2, places=9)

    def test_odd_block_sizes_give_the_same_windows(self):
        r = Recorder(1000, 2, 60.0, True)
        x = tone(2.0, 1000, 0.5)
        ev = []
        for i in range(0, len(x), 2 * 37):
            ev += r.push(x[i:i + 2 * 37])
        self.assertEqual(len([e for e in ev if isinstance(e, Level)]), 10)

    def test_stops_after_ten_seconds_of_silence_following_sound(self):
        rate = 1000
        r = Recorder(rate, 2, 900.0, True)
        ev = r.push(tone(15.0, rate, 0.0))  # leading silence never stops
        self.assertFalse(any(isinstance(e, Stop) for e in ev))
        r.push(tone(3.0, rate, 0.5))
        ev = r.push(tone(12.0, rate, 0.0))
        self.assertIn(Stop("silence"), ev)
        self.assertLess(abs(r.seconds() - 28.0), 0.25)
        pcm = r.finish()
        secs = len(pcm) / 2 / rate
        self.assertLess(abs(secs - 4.5), 0.25, secs)  # 0.5 s lead + 3 s + 1 s tail

    def test_silence_stop_can_be_switched_off(self):
        r = Recorder(1000, 2, 900.0, False)
        r.push(tone(1.0, 1000, 0.5))
        ev = r.push(tone(20.0, 1000, 0.0))
        self.assertFalse(any(isinstance(e, Stop) for e in ev))

    def test_stops_at_max_seconds(self):
        r = Recorder(1000, 2, 5.0, True)
        ev = r.push(tone(8.0, 1000, 0.5))
        self.assertIn(Stop("max_seconds"), ev)
        self.assertEqual(r.frames(), 5000)
        self.assertEqual(Recorder(10, 1, 9000.0, True).max_frames, 72000)

    def test_non_finite_capture_samples_are_sanitized(self):
        r = Recorder(1000, 2, 60.0, True)
        b = tone(1.0, 1000, 0.5)
        b[10] = float("nan")
        b[11] = float("inf")
        b[12] = 3.0
        r.push(b)
        pcm = r.finish()
        self.assertTrue(all(math.isfinite(v) and abs(v) <= 1.0 for v in pcm))

    def test_nothing_heard_is_an_error(self):
        r = Recorder(1000, 2, 60.0, True)
        r.push(tone(3.0, 1000, 0.0))
        with self.assertRaises(EngineError) as c:
            r.finish()
        self.assertEqual(c.exception.code, "nothing_captured")

    def test_validate_format(self):
        self.assertEqual(capture.validate_format(Format(48000, 2)), Format(48000, 2))
        for f in (Format(48000, 0), Format(48000, 9), Format(100, 2), Format(500000, 2)):
            with self.assertRaises(EngineError) as c:
                capture.validate_format(f)
            self.assertEqual(c.exception.code, "no_audio_device")


class WavTest(unittest.TestCase):
    def test_wav_is_written_atomically_and_decodes(self):
        d = temp_dir("wav")
        try:
            pcm = tone(1.0, 48000, 0.5)
            p = capture.write_wav(d, pcm, 2, 48000)
            self.assertEqual(p, os.path.join(d, capture.AUDIO_FILE))
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            self.assertEqual(os.path.getsize(p), 44 + 48000 * 2 * 2)
            dec = decode.decode_file(p)
            self.assertEqual((dec.sample_rate, dec.channels, dec.frames()), (48000, 2, 48000))
            with open(p, "rb") as f:
                f.seek(44 + 4 * 100)
                v = int.from_bytes(f.read(2), "little", signed=True) / 32767.0
            self.assertLess(abs(v - pcm[200]), 1e-3)
            self.assertEqual(os.listdir(d), [capture.AUDIO_FILE], "no temp files left behind")
            # A symlink at the target is replaced, not followed.
            victim = os.path.join(d, "victim.txt")
            with open(victim, "wb") as f:
                f.write(b"keep")
            os.remove(p)
            os.symlink(victim, p)
            capture.write_wav(d, pcm, 2, 48000)
            with open(victim, "rb") as f:
                self.assertEqual(f.read(), b"keep")
            self.assertFalse(stat.S_ISLNK(os.lstat(p).st_mode))
            # A symlinked directory is refused.
            link = os.path.join(d, "linkdir")
            os.symlink(d, link)
            with self.assertRaises(EngineError) as c:
                capture.write_wav(link, pcm, 2, 48000)
            self.assertEqual(c.exception.code, "io")
        finally:
            rmtree(d)

    def test_clipped_samples_are_clamped(self):
        b = capture.pcm16_bytes(array("f", [1.5, -1.5, 0.0, 0.5]), 1, 8000)
        vals = [int.from_bytes(b[i:i + 2], "little", signed=True) for i in range(0, len(b), 2)]
        self.assertEqual(len(vals), 4)
        self.assertGreaterEqual(vals[0], 32766)
        self.assertLessEqual(vals[1], -32767)
        self.assertEqual(vals[2], 0)
        self.assertLess(abs(vals[3] - 16384), 2)


class SpoolTest(unittest.TestCase):
    """CR M5 / agy M5: Listen writes 16-bit PCM to a private temp file while it
    records; the trimmed range is copied into audio.wav."""

    def test_spooled_recording_keeps_nothing_in_memory_and_saves_the_trim(self):
        d = temp_dir("spool")
        try:
            rate = 1000
            spool = capture.PcmSpool(d, 2, rate)
            r = Recorder(rate, 2, 900.0, True, spool)
            r.push(tone(2.0, rate, 0.0))
            x = tone(3.0, rate, 0.5)
            r.push(x)
            r.push(tone(2.0, rate, 0.0))
            self.assertEqual(len(r.samples), 0, "no float copy in RAM")
            self.assertEqual(os.path.getsize(spool.path), 7 * rate * 2 * 2)
            self.assertEqual(os.stat(spool.path).st_mode & 0o777, 0o600)
            out = r.finish()
            self.assertIsInstance(out, capture.Spooled)
            self.assertEqual(len(out), int(4.5 * rate) * 2)  # 0.5 s lead + 3 s + 1 s tail
            fd, tmp = capture.save_spooled(d, out, rate)
            os.close(fd)
            out.discard()
            self.assertFalse(os.path.exists(spool.path))
            with open(tmp, "rb") as f:
                data = f.read()
            self.assertEqual(data[:44], capture.wav_header(len(data) - 44, 2, rate))
            # Frame 0.5 s after the lead start = first frame of the tone.
            off = 44 + int(0.5 * rate) * 4 + 100 * 4
            v = int.from_bytes(data[off:off + 2], "little", signed=True) / 32767.0
            self.assertLess(abs(v - x[200]), 1e-3)
            os.unlink(tmp)
        finally:
            rmtree(d)

    def test_save_honours_cancel_and_leaves_no_temp(self):
        d = temp_dir("spool2")
        try:
            spool = capture.PcmSpool(d, 2, 1000)
            r = Recorder(1000, 2, 900.0, True, spool)
            r.push(tone(2.0, 1000, 0.5))
            out = r.finish()
            ev = threading.Event()
            ev.set()
            with self.assertRaises(EngineError) as c:
                capture.save_spooled(d, out, 1000, ev)
            self.assertEqual(c.exception.code, "cancelled")
            out.discard()
            self.assertEqual(os.listdir(d), [])
        finally:
            rmtree(d)

    def test_more_than_two_channels_keep_left_and_right(self):
        d = temp_dir("spool3")
        try:
            spool = capture.PcmSpool(d, 3, 1000)
            spool.write(array("f", [0.5, -0.5, 0.9] * 10))
            spool.close()
            with open(spool.path, "rb") as f:
                data = f.read()
            self.assertEqual(len(data), 10 * 2 * 2)
            vals = array("h")
            vals.frombytes(data)
            self.assertEqual(list(vals[:2]), [round(0.5 * 32767), round(-0.5 * 32767)])
            spool.discard()
        finally:
            rmtree(d)


class LogSink(capture.SessionSink):
    def __init__(self):
        self.log = []
        self.result = None

    def level(self, seconds, rms, silent):
        self.log.append(f"level {silent}")

    def auto_stopped(self, reason, seconds):
        self.log.append(f"auto {reason}")

    def finished(self, rid, result):
        self.result = None if isinstance(result, EngineError) else len(result[0])
        self.log.append("finished")

    def cancelled(self, rid):
        self.log.append("cancelled")


class SessionTest(unittest.TestCase):
    def test_session_auto_stops_then_saves_on_stop(self):
        f = Format(1000, 2)
        script = [tone(2.0, 1000, 0.5)] + [tone(1.0, 1000, 0.0) for _ in range(12)]
        be = FakeBackend(script, f)
        blocks = queue.Queue(64)
        be.start(blocks)
        ctl = queue.Queue()
        sink = LogSink()
        th = threading.Thread(target=capture.run_session, args=(be, blocks, f, 900.0, True, ctl, sink))
        th.start()
        t0 = time.monotonic()
        while not any(s.startswith("auto") for s in sink.log):
            self.assertLess(time.monotonic() - t0, 10)
            time.sleep(0.005)
        self.assertIn("auto silence", sink.log)
        ctl.put(("stop", 1))
        th.join(5)
        self.assertEqual(sink.result, 3000 * 2)  # no lead available: 2 s + 1 s tail

    def test_session_cancel_discards(self):
        f = Format(1000, 2)
        be = FakeBackend([tone(0.1, 1000, 0.5) for _ in range(1000)], f, pace=0.002)
        blocks = queue.Queue(64)
        be.start(blocks)
        ctl = queue.Queue()
        sink = LogSink()
        th = threading.Thread(target=capture.run_session, args=(be, blocks, f, 900.0, True, ctl, sink))
        th.start()
        time.sleep(0.05)
        ctl.put(("cancel", 2))
        th.join(5)
        self.assertIn("cancelled", sink.log)
        self.assertIsNone(sink.result)

    def test_source_end_is_reported(self):
        f = Format(1000, 2)
        be = FakeBackend([tone(1.0, 1000, 0.5)], f)
        blocks = queue.Queue(64)
        be.start(blocks)
        ctl = queue.Queue()
        sink = LogSink()
        th = threading.Thread(target=capture.run_session, args=(be, blocks, f, 900.0, True, ctl, sink))
        th.start()
        t0 = time.monotonic()
        while "auto source_ended" not in sink.log:
            self.assertLess(time.monotonic() - t0, 10)
            time.sleep(0.005)
        ctl.put(("stop", 3))
        th.join(5)
        self.assertEqual(sink.result, 1000 * 2)


class StopCounting(FakeBackend):
    """A FakeBackend that counts its stops."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stops = 0

    def stop(self) -> None:
        self.stops += 1
        super().stop()


class SessionCleanupTest(unittest.TestCase):
    """agy NM5: whatever ends the session, the backend is stopped and the spool removed."""

    def setUp(self):
        self.dir = temp_dir("nm5")

    def tearDown(self):
        rmtree(self.dir)

    def start(self, be, f=Format(1000, 2)):
        blocks = queue.Queue(64)
        be.start(blocks)
        return blocks

    def test_failing_spool_stops_the_backend(self):
        f = Format(1000, 2)
        be = StopCounting([tone(0.1, 1000, 0.5) for _ in range(1000)], f, pace=0.002)
        blocks = self.start(be)
        gone = os.path.join(self.dir, "missing")  # PcmSpool cannot create its .part here
        with self.assertRaises(EngineError):
            capture.run_session(be, blocks, f, 900.0, True, queue.Queue(), LogSink(), spool_dir=gone)
        self.assertGreaterEqual(be.stops, 1)
        self.assertIsNone(be._th, "the feeding thread was joined")

    def test_crashing_session_loop_stops_the_backend_and_drops_the_spool(self):
        f = Format(1000, 2)
        be = StopCounting([tone(0.1, 1000, 0.5) for _ in range(1000)], f, pace=0.002)
        blocks = self.start(be)
        spool = capture.PcmSpool(self.dir, f.channels, f.rate)
        with mock.patch.object(capture, "_session_loop", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                capture.run_session(be, blocks, f, 900.0, True, queue.Queue(), LogSink(), spool=spool)
        self.assertGreaterEqual(be.stops, 1)
        self.assertEqual(os.listdir(self.dir), [], "the spool .part is removed")

    def test_stop_is_not_harmful_after_a_normal_end(self):
        f = Format(1000, 2)
        be = StopCounting([tone(0.1, 1000, 0.5) for _ in range(1000)], f, pace=0.002)
        blocks = self.start(be)
        ctl = queue.Queue()
        sink = LogSink()
        th = threading.Thread(target=capture.run_session, args=(be, blocks, f, 900.0, True, ctl, sink))
        th.start()
        time.sleep(0.05)
        ctl.put(("cancel", 1))
        th.join(5)
        self.assertIn("cancelled", sink.log)
        self.assertGreaterEqual(be.stops, 1)  # the loop's stop plus the idempotent cleanup stop

    def test_real_pipeline_is_set_to_null_when_the_session_crashes(self):
        Gst = decode.gst()
        be = capture.GstBackend(sources=("audiotestsrc",))
        blocks = queue.Queue(64)
        f = be.start(blocks)
        pipe = be.pipe
        self.assertIsNotNone(pipe)
        with mock.patch.object(capture, "_session_loop", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                capture.run_session(be, blocks, f, 900.0, True, queue.Queue(), LogSink(), spool_dir=self.dir)
        self.assertIsNone(be.pipe)
        self.assertIsNone(be._bus_thread)
        self.assertEqual(pipe.get_state(0)[1], Gst.State.NULL)
        self.assertEqual(os.listdir(self.dir), [])


class GstBackendTest(unittest.TestCase):
    def test_pipelines_are_built_for_both_sound_servers(self):
        Gst = decode.gst()
        for name in ("pipewiresrc", "pulsesrc"):
            if Gst.ElementFactory.find(name) is None:
                continue
            pipe, _sink = capture.capture_pipeline(name)
            src = pipe.get_by_name("src")
            if name == "pipewiresrc":
                props = src.get_property("stream-properties")
                self.assertEqual(props.get_value("stream.capture.sink"), "true")  # CR L10: a string
                self.assertEqual(props.get_value("node.name"), capture.NODE_NAME)
            else:
                self.assertEqual(src.get_property("device"), "@DEFAULT_MONITOR@")
            pipe.set_state(Gst.State.NULL)  # never started: nothing is recorded

    def test_live_test_source_delivers_48k_stereo_blocks(self):
        be = capture.GstBackend(sources=("audiotestsrc",))
        blocks = queue.Queue(64)
        f = be.start(blocks)
        try:
            self.assertEqual(f, Format(48000, 2))
            b = blocks.get(timeout=5)
            self.assertIsInstance(b, array)
            self.assertEqual(len(b) % 2, 0)
        finally:
            be.stop()

    def test_missing_sources_answer_no_audio_device(self):
        be = capture.GstBackend(sources=("no-such-source",))
        with self.assertRaises(EngineError) as c:
            be.start(queue.Queue(4))
        self.assertEqual(c.exception.code, "no_audio_device")


if __name__ == "__main__":
    unittest.main()
