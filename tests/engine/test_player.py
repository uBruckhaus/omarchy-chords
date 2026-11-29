"""Player tests: playback goes to ``fakesink`` (sync=true, real time, silent)."""

import json
import os
import threading
import time
import unittest

from engine import mixer
from engine.decode import gst
from engine.player import Player
from engine.protocol import Out

from .helpers import rmtree, sine, temp_dir, write_wav


def _have(*names):
    try:
        Gst = gst()
    except Exception:  # noqa: BLE001
        return False
    return all(Gst.ElementFactory.find(n) is not None for n in names)


HAVE = _have("playbin3", "fakesink", "scaletempo", "equalizer-nbands", "audiopanorama")


class Log:
    def __init__(self):
        self.lines = []
        self.lock = threading.Lock()

    def write(self, s):
        with self.lock:
            self.lines.append(json.loads(s))

    def reply(self, rid, timeout=10.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            with self.lock:
                for v in self.lines:
                    if v.get("id") == rid and "event" not in v:
                        return v
            time.sleep(0.005)
        raise AssertionError(f"no reply {rid}")

    def events(self, name):
        with self.lock:
            return [v for v in self.lines if v.get("event") == name]


@unittest.skipUnless(HAVE, "GStreamer playbin3/fakesink/scaletempo missing")
class PlayerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = temp_dir("player")
        cls.wav = os.path.join(cls.dir, "tone.wav")
        write_wav(cls.wav, sine(2.0, 22050, 440.0, 0.3, channels=2), 2, 22050)

    @classmethod
    def tearDownClass(cls):
        rmtree(cls.dir)

    def setUp(self):
        self.log = Log()
        self.p = Player(Out(self.log.write), sink_factory="fakesink")

    def tearDown(self):
        self.p.shutdown()

    def test_commands_without_track(self):
        for i, msg in enumerate((("play",), ("pause",), ("seek", 1.0), ("loop", (0.1, 0.5)))):
            self.p.send(msg[0], i, *msg[1:])
            self.assertEqual(self.log.reply(i)["error"]["code"], "no_track", msg)
        self.p.send("speed", 9, 0.75)
        self.assertEqual(self.log.reply(9)["factor"], 0.75)

    def test_seek_before_play_moves_only_the_position(self):
        self.p.send("set_track", 1, self.wav, 2.0)
        self.p.send("seek", 1, 2.5)
        self.assertEqual(self.log.reply(1)["position"], 2.0)
        self.p.send("seek", 2, 0.5)
        self.assertEqual(self.log.reply(2)["position"], 0.5)
        ev = self.log.events("position")[-1]
        self.assertEqual(ev, {"event": "position", "t": 0.5, "playing": False})
        self.assertIsNone(self.p.pipeline, "no output opened before play")

    def test_play_reports_positions_and_ends(self):
        self.p.send("set_track", 1, self.wav, 2.0)
        self.p.send("seek", 1, 1.4)
        self.log.reply(1)
        self.p.send("play", 2)
        self.assertEqual(self.log.reply(2)["position"], 1.4)
        t0 = time.monotonic()
        while not self.log.events("ended"):
            self.assertLess(time.monotonic() - t0, 5.0, "no ended")
            time.sleep(0.01)
        elapsed = time.monotonic() - t0
        self.assertGreater(elapsed, 0.35)
        pos = self.log.events("position")
        playing = [e for e in pos if e["playing"]]
        self.assertGreaterEqual(len(playing), 10, "about every 30 ms")
        self.assertEqual(pos[-1], {"event": "position", "t": 2.0, "playing": False})
        # From the end, play restarts at 0.
        self.p.send("play", 3)
        self.assertEqual(self.log.reply(3)["position"], 0.0)
        self.p.send("pause", 4)
        r = self.log.reply(4)
        self.assertLess(r["position"], 0.5)
        self.assertFalse(self.log.events("playback_error"))

    def test_loop_stays_between_a_and_b_and_slow_speed_is_slower(self):
        self.p.send("set_track", 1, self.wav, 2.0)
        self.p.send("loop", 1, (0.2, 0.6))
        self.assertEqual(self.log.reply(1)["loop"], {"a": 0.2, "b": 0.6})
        self.p.send("play", 2)
        self.assertEqual(self.log.reply(2)["position"], 0.2)
        time.sleep(1.2)
        ts = [e["t"] for e in self.log.events("position") if e["playing"]]
        self.assertTrue(all(0.2 - 1e-3 <= t <= 0.6 + 0.05 for t in ts), ts)
        self.assertFalse(self.log.events("ended"))
        # Clearing the loop plays on to the end.
        self.p.send("loop", 3, None)
        self.assertIsNone(self.log.reply(3)["loop"])
        self.p.send("seek", 4, 0.0)
        self.log.reply(4)
        self.p.send("speed", 5, 0.5)
        self.log.reply(5)
        n = len(self.log.events("position"))
        time.sleep(0.8)
        ts = [e["t"] for e in self.log.events("position")[n:] if e["playing"]]
        self.assertTrue(ts)
        self.assertLess(ts[-1], 0.6, f"half speed: {ts[-1]}")
        self.assertGreater(ts[-1], 0.2)

    def test_fast_speed_runs_ahead_of_the_clock_and_loops(self):
        """Speed 1.2 (the wide practice range): the position runs ~1.2× the wall clock, the A–B loop
        still jumps from B back to A, and the slowest 0.4 is taken too."""
        stamped = []
        write = self.log.write

        def stamp(s):
            write(s)
            stamped.append((time.monotonic(), json.loads(s)))
        self.p.out = Out(stamp)
        wav = os.path.join(self.dir, "long.wav")
        if not os.path.exists(wav):
            write_wav(wav, sine(4.0, 22050, 440.0, 0.3, channels=2), 2, 22050)
        self.p.send("set_track", 1, wav, 4.0)
        self.p.send("speed", 1, 1.2)
        self.assertEqual(self.log.reply(1)["factor"], 1.2)
        self.p.send("play", 2)
        self.log.reply(2)
        time.sleep(2.0)
        pos = [(w, v["t"]) for w, v in stamped if v.get("event") == "position" and v["playing"]]
        moving = [(w, t) for w, t in pos if 0.3 <= t <= 2.2]
        self.assertGreater(len(moving), 10, pos)
        (w1, t1), (w2, t2) = moving[0], moving[-1]
        self.assertGreater(w2 - w1, 1.0)
        rate = (t2 - t1) / (w2 - w1)
        self.assertTrue(1.1 <= rate <= 1.32, f"position per second at 1.2×: {rate:.3f}")
        # the A–B loop at 1.2×: back from B to A, never past B, no end
        self.p.send("loop", 3, (0.2, 0.6))
        self.log.reply(3)
        n = len(stamped)
        time.sleep(1.5)
        ts = [v["t"] for _w, v in stamped[n:] if v.get("event") == "position" and v["playing"]]
        self.assertTrue(ts)
        self.assertTrue(all(0.2 - 1e-3 <= t <= 0.6 + 0.06 for t in ts), ts)
        wraps = sum(1 for a, b in zip(ts, ts[1:]) if b < a - 0.1)
        self.assertGreaterEqual(wraps, 2, ts)
        self.assertFalse(self.log.events("ended"))
        self.p.send("speed", 4, 0.4)
        self.assertEqual(self.log.reply(4)["factor"], 0.4)
        self.assertFalse(self.log.events("playback_error"))

    def test_bad_loop_is_refused(self):
        self.p.send("set_track", 1, self.wav, 2.0)
        self.p.send("loop", 1, (1.98, 5.0))
        self.assertEqual(self.log.reply(1)["error"]["code"], "bad_request")

    def test_a_missing_output_answers_no_audio_device(self):
        p = Player(Out(self.log.write), sink_factory="no-such-sink-element")
        try:
            p.send("set_track", 1, self.wav, 2.0)
            p.send("play", 77)
            self.assertEqual(self.log.reply(77)["error"]["code"], "no_audio_device")
        finally:
            p.shutdown()

    def test_mix_plan_drives_the_equalizer(self):
        self.p.send("set_track", 7, self.wav, 2.0)
        analysis = {"melody": {"notes": [{"start": 0.0, "end": 2.0, "midi": 69, "instrument": "violin"}]},
                    "band": {"bass": [{"start": 0.0, "end": 2.0, "midi": 45}], "drums": []}}
        plan = mixer.build_plan(["violin", "bass"], 22050, analysis, self.wav, None, 22050)
        self.p.send("set_mix", 7, 1, plan)
        self.p.send("set_mix", 7, 0, None)  # an older one never wins
        self.p.send("play", 1)
        self.log.reply(1)
        time.sleep(0.3)
        eq = self.p.eq
        self.assertEqual(eq.get_child_by_index(0).get_property("gain"), -24.0)
        self.assertAlmostEqual(eq.get_child_by_index(1).get_property("freq"), 440.0, places=0)
        self.assertEqual(eq.get_child_by_index(1).get_property("gain"), -18.0)
        self.p.send("set_mix", 7, 2, None)
        time.sleep(0.2)
        self.assertEqual(eq.get_child_by_index(0).get_property("gain"), 0.0)
        self.assertEqual(eq.get_child_by_index(1).get_property("gain"), 0.0)


class MixPlanTest(unittest.TestCase):
    def test_bands_follow_notes_drums_and_bass(self):
        analysis = {"melody": {"notes": [{"start": 1.0, "end": 1.5, "midi": 57},
                                         {"start": 3.0, "end": 3.5, "midi": 64, "instrument": "Violin"}]},
                    "band": {"bass": [{"start": 0.0, "end": 0.4, "midi": 40}],
                             "drums": [{"time": 2.0, "kind": "kick"}]}}
        plan = mixer.build_plan(["guitar", "drums"], 44100, analysis, "/nonexistent/a.wav", None, 22050)
        self.assertTrue(plan.time_varying)
        low, high, peaks = plan.bands_at(1.2)
        self.assertEqual(low, 0.0)
        self.assertEqual(high, 0.0)
        self.assertEqual(len(peaks), 7)  # harmonics 1–7 of A3
        self.assertAlmostEqual(peaks[0][0], 220.0, places=0)
        self.assertEqual(plan.bands_at(3.2)[2], ())  # the violin is not muted
        self.assertEqual(plan.bands_at(2.01)[1], -9.0)  # near the kick: hats down
        self.assertEqual(plan.bands_at(2.2), (0.0, 0.0, ()))
        bass = mixer.build_plan(["bass"], 44100, analysis, "/x/a.wav", None, 22050)
        self.assertEqual(bass.bands_at(0.2)[0], -24.0)
        self.assertEqual(len(bass.bands_at(0.2)[2]), 3)
        self.assertIsNone(mixer.build_plan([], 44100, analysis, "/x/a.wav", None, 22050))

    def test_normalise_and_stems(self):
        self.assertEqual(mixer.normalise_muted(["Violin", " bass ", "future", "violin", "lead"]),
                         ["violin", "bass", "lead"])
        d = temp_dir("stems")
        try:
            os.makedirs(os.path.join(d, "stems"))
            for n in ("drums", "bass", "vocals"):
                open(os.path.join(d, "stems", f"{n}.wav"), "wb").close()
            self.assertEqual(mixer.available_stems(os.path.join(d, "audio.m4a")), ["drums", "bass", "vocals"])
        finally:
            rmtree(d)

    def test_panned_guitarist_side_is_turned_down(self):
        from array import array
        rate = 1000
        st = array("f")
        for i in range(2 * rate):  # guitar1 left in 0–1 s, guitar2 right in 1–2 s
            st.extend((0.5, 0.0) if i < rate else (0.0, 0.5))
        analysis = {"melody": {"notes": [{"start": 0.0, "end": 1.0, "midi": 60, "instrument": "guitar1"},
                                         {"start": 1.0, "end": 2.0, "midi": 62, "instrument": "guitar2"}]}}
        p1 = mixer.build_plan(["guitar1"], 44100, analysis, "/x/a.wav", st, rate)
        self.assertGreater(p1.pan, 0.5)   # left side down
        p2 = mixer.build_plan(["guitar2"], 44100, analysis, "/x/a.wav", st, rate)
        self.assertLess(p2.pan, -0.5)     # right side down
        both = mixer.build_plan(["guitar1", "guitar2"], 44100, analysis, "/x/a.wav", st, rate)
        self.assertEqual(both.pan, 0.0)


if __name__ == "__main__":
    unittest.main()


class _FakeBand:
    def __init__(self):
        self.props = {"gain": 0.0, "freq": 1000.0, "bandwidth": 100.0}

    def set_property(self, k, v):
        self.props[k] = v

    def get_property(self, k):
        return self.props[k]


class _FakeEq:
    def __init__(self):
        from engine.player import EQ_BANDS
        self.bands = [_FakeBand() for _ in range(EQ_BANDS)]

    def get_child_by_index(self, i):
        return self.bands[i]


class _FakeBuf:
    pts = 500_000_000


class _FakeInfo:
    def get_buffer(self):
        return _FakeBuf()


class _FakePad:
    def get_sticky_event(self, *_a):
        return None


@unittest.skipUnless(_have("equalizer-nbands"), "GStreamer missing")
class EqProbeRaceTest(unittest.TestCase):
    """agy H3 / CR L7: a set_mix that lands while the streaming-thread probe
    is computing bands of the old plan must win; the old cuts never stick."""

    def test_unmute_during_probe_leaves_the_equalizer_flat(self):
        p = Player(Out(Log().write), sink_factory="fakesink")
        self.addCleanup(p.shutdown, 1.0)
        p.track_id = 3
        p.eq = _FakeEq()

        class Plan:
            time_varying = True
            pan = 0.0
            calls = 0

            def bands_at(self, _t):
                Plan.calls += 1
                # The user unmutes everything right now (player thread).
                p._handle(("set_mix", 3, 9, None))
                return (-24.0, 0.0, [(440.0, 50.0, -18.0)])

        plan = Plan()
        p.mix = plan
        p._eq_probe(_FakePad(), _FakeInfo())
        self.assertEqual(Plan.calls, 1)
        self.assertIsNone(p.mix)
        self.assertIsNone(p._eq_state)
        self.assertEqual(p.eq.get_child_by_index(0).get_property("gain"), 0.0)
        self.assertEqual(p.eq.get_child_by_index(1).get_property("gain"), 0.0)

    def test_probe_applies_bands_of_the_current_plan(self):
        p = Player(Out(Log().write), sink_factory="fakesink")
        self.addCleanup(p.shutdown, 1.0)
        p.eq = _FakeEq()

        class Plan:
            time_varying = True
            pan = 0.0

            def bands_at(self, _t):
                return (-24.0, 0.0, [(440.0, 50.0, -18.0)])

        p.mix = Plan()
        p._eq_probe(_FakePad(), _FakeInfo())
        self.assertEqual(p.eq.get_child_by_index(0).get_property("gain"), -24.0)
        self.assertEqual(p.eq.get_child_by_index(1).get_property("gain"), -18.0)
