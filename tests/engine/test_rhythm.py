"""Rhythm trainer: offline rendering of the sequencer and its sound bank,
the rhythm thread with a silent clock-paced device, and the engine's JSON
commands. No audio hardware is used."""

from __future__ import annotations

import math
import time
import unittest

from engine import rhythm, tone
from engine.protocol import EngineError
from tests.engine.helpers import Harness

RATE = 8000  # low rate: fast synthesis, exact step lengths at 120 BPM


def cfg(**kw) -> rhythm.RhythmConfig:
    p = {"bpm": 120, "beats_per_bar": 4, "subdivision": 2,
         "steps": [{"kick": 1.0, "hat": 0.5} if i % 4 == 0 else {"hat": 0.5} for i in range(8)]}
    p.update(kw)
    return rhythm.parse_start(p)


def state(rate: int = RATE) -> rhythm.RhythmState:
    st = rhythm.RhythmState(rate)
    st.set_bank(rhythm.Bank.new(rate))
    return st


def render_snaps(st: rhythm.RhythmState, secs: float, chunk: int = 100) -> list:
    """Render ``secs`` in chunks; the snapshot after each chunk."""
    out = []
    for _ in range(int(secs * st.rate) // chunk):
        st.render(chunk)
        out.append(dict(st.snapshot))
    return out


def triggers(st: rhythm.RhythmState, sound: str) -> list[int]:
    return [f for f, s, _g in st.trace if s == sound]


class BankTest(unittest.TestCase):
    def test_every_sound_is_finite_bounded_and_strums_follow_the_chord(self):
        bank = rhythm.Bank.new(RATE, (110.0, 164.81, 220.0))
        self.assertEqual(set(bank.pcm), set(rhythm.SOUNDS))
        for name, pcm in bank.pcm.items():
            self.assertTrue(len(pcm) > 0, name)
            self.assertTrue(all(math.isfinite(v) for v in pcm), name)
            self.assertLessEqual(max(abs(v) for v in pcm), 0.91, name)
            self.assertLess(abs(pcm[-1]), 0.01, f"{name} ends with a click")
        # The mute is a short chuck; down / up ring.
        self.assertLess(len(bank.get("strum_x")), len(bank.get("strum_u")))
        self.assertLess(len(bank.get("strum_u")), len(bank.get("strum_d")))
        # Down strums start on the low string, up strums on the high one.
        d = rhythm.strum("D", [110.0, 880.0], RATE)
        u = rhythm.strum("U", [110.0, 880.0], RATE)
        self.assertNotEqual(list(d[:300]), list(u[:300]))
        # A new chord re-renders only the strums.
        other = bank.with_strums((98.0,), rhythm.strum_sounds((98.0,), RATE))
        self.assertIs(other.get("kick"), bank.get("kick"))
        self.assertIsNot(other.get("strum_d"), bank.get("strum_d"))

    def test_all_ten_drum_kits_are_distinct_finite_and_bounded(self):
        self.assertEqual(
            rhythm.DRUM_KITS,
            ("acoustic", "cajon", "latin", "jazz", "electronic", "woodblock",
             "tabla", "djembe", "darbuka", "taiko"),
        )
        drum_names = ("kick", "snare", "hat_closed", "hat_open", "click_accent", "click_beat", "click_sub")
        banks = {}
        for kit in rhythm.DRUM_KITS:
            bank = rhythm.Bank.new(RATE, kit=kit)
            self.assertEqual(bank.kit, kit)
            self.assertEqual(set(bank.pcm), set(rhythm.SOUNDS))
            for name in drum_names:
                pcm = bank.get(name)
                self.assertTrue(len(pcm) > 0, f"{kit}.{name}")
                self.assertTrue(all(math.isfinite(v) for v in pcm), f"{kit}.{name}")
                peak = max(abs(v) for v in pcm)
                self.assertGreater(peak, 0.2, f"{kit}.{name} silent")
                self.assertLessEqual(peak, 0.91, f"{kit}.{name} too loud")
                self.assertLess(abs(pcm[-1]), 0.01, f"{kit}.{name} ends with a click")
            # Cache hit returns the exact same drum dict.
            self.assertIs(rhythm.drum_sounds(RATE, kit), rhythm.drum_sounds(RATE, kit))
            banks[kit] = bank

        # Every pair of kits produces distinct waveforms for every drum & click voice.
        kits = list(rhythm.DRUM_KITS)
        for i, k1 in enumerate(kits):
            for k2 in kits[i + 1:]:
                for name in drum_names:
                    self.assertNotEqual(list(banks[k1].get(name)[:200]), list(banks[k2].get(name)[:200]),
                                        f"{k1} vs {k2} identical on {name}")

        # Swapping drums keeps the strums shared.
        swapped = banks["acoustic"].with_drums("jazz", rhythm.drum_sounds(RATE, "jazz"))
        self.assertEqual(swapped.kit, "jazz")
        self.assertIs(swapped.get("strum_d"), banks["acoustic"].get("strum_d"))
        self.assertIsNot(swapped.get("kick"), banks["acoustic"].get("kick"))

        with self.assertRaises(ValueError):
            rhythm.drum_sounds(RATE, "kazoo")

    def test_soft_limit(self):
        self.assertEqual(rhythm.soft_limit(0.5), 0.5)
        self.assertEqual(rhythm.soft_limit(-0.8), -0.8)
        self.assertLess(rhythm.soft_limit(1.0), 1.0)
        self.assertLessEqual(rhythm.soft_limit(5.0), 1.0)
        self.assertGreaterEqual(rhythm.soft_limit(-5.0), -1.0)
        self.assertLess(rhythm.soft_limit(1.2), rhythm.soft_limit(1.5))  # monotonic
        self.assertGreater(rhythm.soft_limit(0.9), 0.8)
        for bad in (math.nan, math.inf, -math.inf):
            self.assertEqual(rhythm.soft_limit(bad), 0.0)


class SequencerTest(unittest.TestCase):
    def test_steps_fire_on_their_exact_frames(self):
        st = state()
        st.start(cfg())
        out = []
        for _ in range(40):
            out.extend(st.render(400))  # 2 s
        # 120 BPM, 2 steps per beat: 2000 frames per step; kick every 4 steps.
        self.assertEqual(triggers(st, "kick"), [0, 8000])
        self.assertEqual(triggers(st, "hat_closed"), [i * 2000 for i in range(8)])
        self.assertTrue(all(math.isfinite(v) and -1.0 <= v <= 1.0 for v in out))
        self.assertGreater(max(abs(v) for v in out), 0.3)

    def test_swing_lengthens_even_and_shortens_odd_steps(self):
        st = state()
        st.start(cfg(swing=0.5))
        for _ in range(21):
            st.render(400)  # one bar (1 s) and the first step of the next
        hats = triggers(st, "hat_closed")
        self.assertEqual(hats[:5], [0, 3000, 4000, 7000, 8000])
        # A 3-step bar: the unpaired last step stays plain (the bar keeps its length).
        st = state()
        st.start(cfg(beats_per_bar=3, subdivision=1, swing=0.5, steps=[{"hat": 1.0}] * 3))
        for _ in range(40):
            st.render(400)
        self.assertEqual(triggers(st, "hat_closed")[:4], [0, 6000, 8000, 12000])

    def test_count_in_clicks_every_beat_in_bar_zero(self):
        st = state()
        st.start(cfg(count_in_bars=1, mutes={"click": True}))
        snaps = render_snaps(st, 2.5)
        # Count-in: 4 beats of 4000 frames, accent first (played though the click is muted).
        self.assertEqual(triggers(st, "click_accent"), [0])
        self.assertEqual(triggers(st, "click_beat"), [4000, 8000, 12000])
        self.assertEqual(triggers(st, "kick")[0], 16000)
        counting = [s for s in snaps if s["counting_in"]]
        self.assertTrue(counting)
        self.assertTrue(all(s["bar"] == 0 and 0 <= s["step"] < 8 for s in counting))
        self.assertEqual(sorted({s["beat"] for s in counting}), [1, 2, 3, 4])
        after = [s for s in snaps if not s["counting_in"]]
        self.assertEqual(after[0]["bar"], 1)
        self.assertEqual(after[0]["step"], 0)

    def test_bpm_ramp_moves_towards_the_maximum_every_n_bars(self):
        st = state()
        st.start(cfg(bpm=100, ramp_bars=1, ramp_step_bpm=10, ramp_max_bpm=125))
        bpms = []
        for s in render_snaps(st, 9.0, 200):
            if not bpms or bpms[-1] != s["bpm"]:
                bpms.append(s["bpm"])
        self.assertEqual(bpms, [100.0, 110.0, 120.0, 125.0])
        # No ramp without bars or step.
        st = state()
        st.start(cfg(bpm=100, ramp_bars=0, ramp_step_bpm=10))
        self.assertEqual({s["bpm"] for s in render_snaps(st, 6.0, 400)}, {100.0})

    def test_multi_bar_pattern_numbers_steps_across_its_bars(self):
        st = state()
        # 2 bars of 8 steps (4/4 in eighths): 16 steps.
        st.start(cfg(bpm=240, steps=[{"hat": 1.0}] * 16))
        snaps = render_snaps(st, 6.0, 100)
        steps = [s["step"] for s in snaps]
        self.assertEqual(sorted(set(steps)), list(range(16)))
        order = [steps[0]] + [b for a, b in zip(steps, steps[1:]) if a != b]
        self.assertEqual(order[:18], list(range(16)) + [0, 1])
        bars = [s["bar"] for s in snaps]
        self.assertEqual(bars[0], 1)
        self.assertGreaterEqual(max(bars), 5)
        self.assertTrue(all(s["playing"] and not s["counting_in"] for s in snaps))
        tick = rhythm.tick_json(snaps[3])
        self.assertEqual(set(tick), {"event", "playing", "counting_in", "bar", "beat", "step", "step_progress", "bpm"})
        self.assertEqual(tick["event"], "rhythm_tick")

    def test_stop_fades_out_and_previews_do_not_resurrect_it(self):
        st = state()
        st.start(cfg(steps=[{"strum": "D", "kick": 1.0}] + [{}] * 7))
        st.render(800)
        self.assertTrue(st.stop())
        self.assertFalse(st.stop())
        fade = st.fade_frames()
        tail = st.render(fade + 200)
        self.assertGreater(max(abs(v) for v in tail[:fade // 2]), 0.0)
        self.assertTrue(all(v == 0.0 for v in tail[fade + 1:]), "sound after the 10 ms fade")
        # The fade is gradual: no jump at the stop.
        self.assertTrue(all(abs(b - a) < 0.5 for a, b in zip(tail, tail[1:])))
        self.assertFalse(st.is_active())
        # A preview after the stop only adds its own voice.
        n_trace = len(st.trace)
        st.preview("snare", 0.7)
        self.assertFalse(st.is_playing())
        self.assertEqual(st.trace[n_trace][1:], ("snare", 0.7))
        self.assertGreater(max(abs(v) for v in st.render(400)), 0.1)
        self.assertFalse(st.is_playing())
        self.assertEqual(st.snapshot["playing"], False)
        # A preview while a stop fades: the fading voices keep fading.
        st = state()
        st.start(cfg(steps=[{"strum": "D"}] * 8))
        st.render(100)
        st.stop()
        st.preview("kick", 1.0)
        fading = [v for v in st.voices if v.active() and v.sound == "strum_d"]
        self.assertTrue(fading and all(v.fade is not None for v in fading))
        self.assertFalse(st.is_playing())

    def test_restart_fades_the_old_pattern(self):
        st = state()
        st.start(cfg(steps=[{"strum": "D"}] * 8))
        st.render(500)
        st.start(cfg(steps=[{"kick": 1.0}] * 8))
        old = [v for v in st.voices if v.sound == "strum_d" and v.active()]
        self.assertTrue(old and all(v.fade is not None for v in old))
        st.render(500)
        self.assertEqual(st.snapshot["step"], 0)

    def test_chokes_and_voice_pool(self):
        st = state()
        st.preview("hat_open", 1.0)
        st.render(50)
        st.preview("hat_closed", 1.0)
        open_hat = [v for v in st.voices if v.sound == "hat_open" and v.active()]
        self.assertTrue(open_hat and open_hat[0].fade is not None, "open hat not choked")
        st.preview("strum_d", 1.0)
        st.preview("strum_u", 1.0)
        downs = [v for v in st.voices if v.sound == "strum_d" and v.active()]
        self.assertTrue(downs and downs[0].fade is not None, "strum not choked")
        for _ in range(60):
            st.preview("kick", 1.0)
            st.render(10)
        self.assertLessEqual(sum(v.active() for v in st.voices), rhythm.MAX_VOICES)
        self.assertEqual(len(st.voices), rhythm.MAX_VOICES)
        out = st.render(400)
        self.assertTrue(all(math.isfinite(v) and abs(v) <= 1.0 for v in out))

    def test_mutes_and_volume(self):
        st = state()
        st.start(cfg(mutes={"kick": True}, volume=0.5))
        st.render(4000)
        self.assertEqual(triggers(st, "kick"), [])
        self.assertTrue(all(g == 0.25 for _f, s, g in st.trace if s == "hat_closed"))

    def test_live_update_keeps_the_place(self):
        st = state()
        st.start(cfg())
        st.render(3000)  # 1.5 steps in: step 1, half way
        self.assertEqual(st.snapshot["step"], 1)
        self.assertAlmostEqual(st.snapshot["step_progress"], 0.5, places=3)
        self.assertTrue(st.update({"bpm": 60.0, "mutes": {"hat": True}}))
        self.assertEqual(st.snapshot["step"], 1)
        self.assertAlmostEqual(st.snapshot["step_progress"], 0.5, places=3)
        self.assertEqual(st.snapshot["bpm"], 60.0)
        n = len(triggers(st, "hat_closed"))
        st.render(6000)
        self.assertEqual(len(triggers(st, "hat_closed")), n, "muted hat still plays")
        # New steps, subdivision and meter: the bar keeps its place.
        u = rhythm.parse_update({"steps": [{"snare": 1.0}] * 3, "beats_per_bar": 3, "subdivision": 1})
        self.assertTrue(st.update(u))
        self.assertEqual(st.seq.spb(), 3)
        self.assertEqual(st.snapshot["bar"], 1)
        st.render(16000)
        self.assertTrue(triggers(st, "snare"))
        # Not playing: nothing to update.
        st.stop()
        self.assertFalse(st.update({"bpm": 100.0}))

    def test_update_during_the_count_in_stays_in_the_count_in(self):
        st = state()
        st.start(cfg(count_in_bars=2))
        st.render(4500)
        self.assertTrue(st.update({"subdivision": 4}))
        self.assertTrue(st.snapshot["counting_in"])
        self.assertEqual(st.snapshot["bar"], 0)
        self.assertEqual(st.seq.count_in, 2 * 16)


class ValidationTest(unittest.TestCase):
    def test_start_parameters(self):
        self.assertEqual(rhythm.MAX_SWING, 0.5)
        c = rhythm.parse_start({"bpm": 90, "beats_per_bar": 7, "beat_unit": 8, "subdivision": 3, "swing": 0.5,
                                "count_in_bars": 2, "volume": 0.4, "ramp_bars": 4, "ramp_step_bpm": 5,
                                "ramp_max_bpm": 140, "mutes": {"strum": True}, "chord_freqs": [110, 220],
                                "steps": [{"strum": "U", "kick": True, "click": 0.3}, {"strum": ""}, {}]})
        self.assertEqual((c.beats_per_bar, c.beat_unit, c.subdivision, c.count_in_bars), (7, 8, 3, 2))
        self.assertEqual(c.steps[0].strum, "U")
        self.assertEqual(c.steps[0].kick, 1.0)
        self.assertEqual(c.mutes["strum"], True)
        self.assertEqual(c.mutes["kick"], False)
        self.assertEqual(c.chord_freqs, (110.0, 220.0))
        self.assertEqual(c.reply()["total_steps"], 3)
        bad = [
            {},
            {"bpm": 120},
            {"steps": [{}]},
            {"bpm": 300, "steps": [{}]},
            {"bpm": 29, "steps": [{}]},
            {"bpm": True, "steps": [{}]},
            {"bpm": 120, "steps": []},
            {"bpm": 120, "steps": [{}] * 193},
            {"bpm": 120, "steps": [{"strum": "Z"}]},
            {"bpm": 120, "steps": [{"kick": 1.5}]},
            {"bpm": 120, "steps": ["x"]},
            {"bpm": 120, "steps": [{}], "beats_per_bar": 13},
            {"bpm": 120, "steps": [{}], "beats_per_bar": 1},
            {"bpm": 120, "steps": [{}], "beats_per_bar": 4.5},
            {"bpm": 120, "steps": [{}], "beat_unit": 6},
            {"bpm": 120, "steps": [{}], "subdivision": 5},
            {"bpm": 120, "steps": [{}], "swing": 0.55},
            {"bpm": 120, "steps": [{}], "swing": 0.7},
            {"bpm": 120, "steps": [{}], "count_in_bars": 3},
            {"bpm": 120, "steps": [{}], "volume": 1.5},
            {"bpm": 120, "steps": [{}], "ramp_bars": 17},
            {"bpm": 120, "steps": [{}], "ramp_step_bpm": 21},
            {"bpm": 120, "steps": [{}], "ramp_max_bpm": 250},
            {"bpm": 120, "steps": [{}], "mutes": {"cowbell": True}},
            {"bpm": 120, "steps": [{}], "mutes": {"kick": 1}},
            {"bpm": 120, "steps": [{}], "chord_freqs": []},
            {"bpm": 120, "steps": [{}], "chord_freqs": [10]},
            {"bpm": 120, "steps": [{}], "chord_freqs": [110] * 7},
            {"bpm": 120, "steps": [{}], "kit": "kazoo"},
            {"bpm": 120, "steps": [{}], "kit": 123},
            {"bpm": 120, "steps": [{}], "kit": ""},
        ]
        for p in bad:
            with self.assertRaises(EngineError, msg=str(p)) as e:
                rhythm.parse_start(p)
            self.assertEqual(e.exception.code, "bad_request")
        self.assertEqual(rhythm.parse_start({"bpm": 120, "steps": [{}]}).kit, "acoustic")
        for kit in rhythm.DRUM_KITS:
            self.assertEqual(rhythm.parse_start({"bpm": 120, "steps": [{}], "kit": kit}).kit, kit)
            self.assertEqual(rhythm.parse_update({"kit": kit})["kit"], kit)
        with self.assertRaises(EngineError) as e:
            rhythm.parse_update({"kit": "invalid_kit"})
        self.assertEqual(e.exception.code, "bad_request")

    def test_preview_parameters(self):
        p = rhythm.parse_preview({"kind": "strum_d", "chord_freqs": [110, 165], "volume": 0.5, "kit": "cajon"})
        self.assertEqual((p.sound, p.volume, p.chord_freqs, p.kit), ("strum_d", 0.5, (110.0, 165.0), "cajon"))
        self.assertEqual(rhythm.parse_preview({"kind": "hat"}).sound, "hat_closed")
        self.assertIsNone(rhythm.parse_preview({"kind": "hat"}).kit)
        for bad in ({}, {"kind": "cowbell"}, {"kind": "kick", "volume": 2}, {"kind": "kick", "chord_freqs": "x"},
                    {"kind": "kick", "kit": "kazoo"}, {"kind": "kick", "kit": 42}):
            with self.assertRaises(EngineError):
                rhythm.parse_preview(bad)


# ---------------------------------------------------------------- rhythm thread

class NullDevice(tone.ToneDevice):
    """A silent output paced by the clock; ``fail`` makes ``open`` fail,
    ``errors`` delivers a stream error on the next poll."""

    def __init__(self, log=None, fail=False):
        self.log = log if log is not None else {"opens": 0, "closes": 0, "frames": 0, "peak": 0.0}
        self.fail = fail
        self.error = None
        self.t0 = None

    def open(self):
        self.log["opens"] += 1
        if self.fail:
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
        if pcm:
            self.log["peak"] = max(self.log["peak"], max(abs(v) for v in pcm))

    def poll_error(self):
        e, self.error = self.error, None
        return e

    def close(self):
        if self.t0 is not None:
            self.log["closes"] += 1
        self.t0 = None


def wait_for(what: str, cond, timeout: float = 10.0) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


START = {"cmd": "rhythm_start", "bpm": 240, "beats_per_bar": 4, "subdivision": 2, "count_in_bars": 1,
         "steps": [{"strum": "D", "kick": 1}, {"hat": 0.5}, {"strum": "U", "snare": 1}, {"hat": 0.5}] * 2}


class _Out:
    def __init__(self):
        self.replies, self.errors, self.events = [], [], []

    def reply_ok(self, rid, data):
        self.replies.append((rid, data))

    def reply_err(self, rid, e):
        self.errors.append((rid, e))

    def send(self, ev):
        self.events.append(ev)


def bare_player() -> rhythm.RhythmPlayer:
    """A RhythmPlayer's request handling without its thread (``_handle`` called directly)."""
    from collections import deque
    import queue
    p = object.__new__(rhythm.RhythmPlayer)
    p.out = _Out()
    p.q = queue.Queue()
    p.device = NullDevice()
    p.state = rhythm.RhythmState()
    p.token = 0
    p._idle_since = None
    p._last_tick = None
    p._history = deque(maxlen=128)
    return p


class RhythmPlayerRaceTest(unittest.TestCase):
    def test_stop_makes_a_running_strum_render_stale(self):
        p = bare_player()
        p._handle(("start", 1, cfg()))
        bank = p.state.bank
        stale = p.token
        p._handle(("stop", 2, "stopped"))
        self.assertGreater(p.token, stale)
        p._handle(("strums_done", stale, bank.rate, (98.0, 147.0), {"strum_d": bank.get("strum_d")}))
        self.assertIs(p.state.bank, bank, "a late render overwrote the bank after the stop")

    def test_preview_while_playing_never_swaps_the_bank_synchronously(self):
        p = bare_player()
        p._handle(("start", 1, cfg()))
        bank, token = p.state.bank, p.token
        calls = []
        real = rhythm.strum_sounds
        rhythm.strum_sounds = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            p._handle(("preview", 2, rhythm.parse_preview({"kind": "strum_d", "chord_freqs": [98.0, 147.0]})))
        finally:
            rhythm.strum_sounds = real
        self.assertEqual(calls, [], "strums synthesized on the rhythm thread during playback")
        self.assertIs(p.state.bank, bank)
        self.assertEqual(p.token, token)
        self.assertEqual(p.out.replies[-1], (2, {"played": True}))

    def test_preview_bank_switch_while_stopped_makes_older_renders_stale(self):
        p = bare_player()
        p._handle(("start", 1, cfg()))
        p._handle(("stop", None, "stopped"))
        stale = p.token
        p._handle(("preview", 2, rhythm.parse_preview({"kind": "strum_d", "chord_freqs": [98.0, 147.0]})))
        self.assertEqual(p.state.bank.chord, (98.0, 147.0))
        self.assertGreater(p.token, stale)

    def test_nested_ramp_is_still_read(self):
        u = rhythm.parse_update({"ramp": {"bars": 4, "step_bpm": 5, "max_bpm": 140}})
        self.assertEqual((u["ramp_bars"], u["ramp_step_bpm"], u["ramp_max_bpm"]), (4, 5.0, 140.0))
        self.assertEqual(rhythm.parse_update({"ramp": None})["ramp_bars"], 0)
        # the flat keys win
        self.assertEqual(rhythm.parse_update({"ramp": {"bars": 4}, "ramp_bars": 2})["ramp_bars"], 2)
        with self.assertRaises(EngineError):
            rhythm.parse_update({"ramp": "fast"})

    def test_preview_with_kit_respects_active_playback_safety(self):
        p = bare_player()
        p._handle(("start", 1, cfg(kit="acoustic")))
        bank = p.state.bank
        # Remove ("woodblock") from cache temporarily to prove preview never synthesizes while playing.
        with rhythm._CACHE_LOCK:
            saved = rhythm._DRUM_CACHE.pop((bank.rate, "woodblock"), None)
        calls = []
        real = rhythm.drum_sounds
        rhythm.drum_sounds = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            p._handle(("preview", 2, rhythm.parse_preview({"kind": "kick", "kit": "woodblock"})))
        finally:
            rhythm.drum_sounds = real
            if saved is not None:
                with rhythm._CACHE_LOCK:
                    rhythm._DRUM_CACHE[(bank.rate, "woodblock")] = saved
        self.assertEqual(calls, [], "drums synthesized on the rhythm thread during playback")
        self.assertIs(p.state.bank, bank)
        self.assertEqual(p.out.replies[-1], (2, {"played": True}))
        # While stopped, preview with a kit switches the bank cleanly.
        p._handle(("stop", 3, "stopped"))
        p._handle(("preview", 4, rhythm.parse_preview({"kind": "kick", "kit": "cajon"})))
        self.assertEqual(p.state.bank.kit, "cajon")
        self.assertEqual(p.out.replies[-1], (4, {"played": True}))

    def test_stop_makes_a_running_drum_render_stale(self):
        p = bare_player()
        p._handle(("start", 1, cfg(kit="acoustic")))
        bank = p.state.bank
        stale_drum_token = getattr(p, "_drum_token", 0)
        p._handle(("stop", 2, "stopped"))
        p._handle(("drums_done", stale_drum_token, bank.rate, "jazz", rhythm.drum_sounds(bank.rate, "jazz")))
        self.assertIs(p.state.bank, bank, "a late drum render overwrote the bank after stop")


class EngineRhythmTest(unittest.TestCase):
    def setUp(self):
        self.devs = []

        def factory():
            d = NullDevice()
            self.devs.append(d)
            return d

        self.h = Harness(rhythm_device_factory=factory, tone_device_factory=lambda: NullDevice())

    def tearDown(self):
        self.h.engine.close(2.0)

    def test_start_ticks_update_preview_and_stop(self):
        h = self.h
        h.send({"id": 1, **START})
        r = h.reply(1, 10.0)
        self.assertIs(r["ok"], True, r)
        self.assertEqual((r["bpm"], r["total_steps"]), (240, 8))
        # Count-in ticks in bar 0, then bar 1 and 2 of the pattern.
        wait_for("bar 2", lambda: any(t["bar"] == 2 for t in h.events("rhythm_tick")))
        ticks = h.events("rhythm_tick")
        self.assertTrue(any(t["counting_in"] and t["bar"] == 0 for t in ticks))
        self.assertTrue(all(t["playing"] is True for t in ticks))
        self.assertTrue(all(0 <= t["step"] < 8 for t in ticks))
        self.assertTrue(all(0.0 <= t["step_progress"] <= 1.0 for t in ticks))
        self.assertGreater(self.devs[0].log["peak"], 0.1)
        # Live update.
        h.send({"id": 2, "cmd": "rhythm_update", "bpm": 180, "mutes": {"strum": True},
                "chord_freqs": [110.0, 164.81, 220.0]})
        self.assertEqual(h.reply(2, 10.0), {"id": 2, "ok": True, "updated": True})
        wait_for("180 BPM", lambda: h.events("rhythm_tick")[-1]["bpm"] == 180.0)
        self.assertGreaterEqual(h.events("rhythm_tick")[-1]["bar"], 2, "restarted")
        h.send({"id": 3, "cmd": "rhythm_update", "swing": 0.9})
        self.assertEqual(h.reply(3)["error"]["code"], "bad_request")
        h.send({"id": 4, "cmd": "rhythm_preview_hit", "kind": "hat_open", "volume": 0.5})
        self.assertEqual(h.reply(4, 10.0), {"id": 4, "ok": True, "played": True})
        h.send({"id": 5, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(5, 10.0), {"id": 5, "ok": True, "stopped": True})
        wait_for("rhythm_stopped", lambda: h.events("rhythm_stopped"))
        self.assertEqual(h.events("rhythm_stopped"), [{"event": "rhythm_stopped", "reason": "stopped"}])
        n = len(h.events("rhythm_tick"))
        h.send({"id": 6, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(6, 10.0)["stopped"], False)
        h.send({"id": 7, "cmd": "rhythm_update", "bpm": 100})
        self.assertEqual(h.reply(7, 10.0)["updated"], False)
        # A preview never restarts the stopped sequencer.
        h.send({"id": 8, "cmd": "rhythm_preview_hit", "kind": "strum_d", "chord_freqs": [98.0, 147.0]})
        self.assertIs(h.reply(8, 10.0)["ok"], True)
        time.sleep(0.2)
        self.assertEqual(len(h.events("rhythm_tick")), n, "ticks after the stop")

    def test_commands_without_a_running_rhythm(self):
        h = self.h
        h.send({"id": 1, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(1), {"id": 1, "ok": True, "stopped": False})
        h.send({"id": 2, "cmd": "rhythm_update", "bpm": 100})
        self.assertEqual(h.reply(2), {"id": 2, "ok": True, "updated": False})
        h.send({"id": 3, "cmd": "rhythm_start", "bpm": 120})
        self.assertEqual(h.reply(3)["error"]["code"], "bad_request")
        h.send({"id": 4, "cmd": "rhythm_preview_hit", "kind": "cowbell"})
        self.assertEqual(h.reply(4)["error"]["code"], "bad_request")
        self.assertEqual(self.devs, [], "an output was opened for nothing")

    def test_song_and_reference_tone_replace_the_rhythm(self):
        h = self.h
        h.send({"id": 1, **START})
        self.assertIs(h.reply(1, 10.0)["ok"], True)
        h.send({"id": 2, "cmd": "play"})
        self.assertEqual(h.reply(2)["error"]["code"], "no_track")
        wait_for("rhythm_stopped", lambda: h.events("rhythm_stopped"))
        self.assertEqual(h.events("rhythm_stopped")[-1]["reason"], "replaced")
        h.send({"id": 3, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(3, 10.0)["stopped"], False)
        h.send({"id": 4, **START})
        self.assertIs(h.reply(4, 10.0)["ok"], True)
        h.send({"id": 5, "cmd": "play_tone", "hz": 110, "duration": 0.5})
        self.assertIs(h.reply(5, 10.0)["ok"], True)
        wait_for("second rhythm_stopped", lambda: len(h.events("rhythm_stopped")) == 2)
        h.send({"id": 6, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(6, 10.0)["stopped"], False)

    def test_audio_error_stops_the_rhythm_and_update_reports_it(self):
        h = self.h
        h.send({"id": 1, **START})
        self.assertIs(h.reply(1, 10.0)["ok"], True)
        wait_for("ticks", lambda: len(h.events("rhythm_tick")) > 2)
        self.devs[0].error = "device unplugged"
        wait_for("audio_error", lambda: h.events("rhythm_stopped"))
        self.assertEqual(h.events("rhythm_stopped"), [{"event": "rhythm_stopped", "reason": "audio_error"}])
        h.send({"id": 2, "cmd": "rhythm_update", "bpm": 100})
        self.assertEqual(h.reply(2, 10.0)["updated"], False)
        # The next start reopens the output.
        h.send({"id": 3, **START})
        self.assertIs(h.reply(3, 10.0)["ok"], True)
        self.assertEqual(self.devs[0].log["opens"], 2)

    def test_missing_output_device_fails_start_and_preview(self):
        h = Harness(rhythm_device_factory=lambda: NullDevice(fail=True))
        try:
            h.send({"id": 1, **START})
            self.assertEqual(h.reply(1, 10.0)["error"]["code"], "no_audio_device")
            h.send({"id": 2, "cmd": "rhythm_preview_hit", "kind": "kick"})
            self.assertEqual(h.reply(2, 10.0)["error"]["code"], "no_audio_device")
            h.send({"id": 3, "cmd": "rhythm_update", "bpm": 100})
            self.assertEqual(h.reply(3, 10.0)["updated"], False)
        finally:
            h.engine.close(2.0)

    def test_quit_stops_the_rhythm_before_replying(self):
        h = self.h
        h.send({"id": 1, **START})
        self.assertIs(h.reply(1, 10.0)["ok"], True)
        wait_for("ticks", lambda: len(h.events("rhythm_tick")) > 3)
        self.assertEqual(h.send({"id": 2, "cmd": "quit"}), "quit")
        self.assertIs(h.reply(2)["ok"], True)
        self.assertFalse(h.engine._rhythm.is_alive())
        self.assertEqual(self.devs[0].log["closes"], 1)
        with h.lock:
            at = next(i for i, v in enumerate(h.lines) if v.get("id") == 2)
            after = [v for v in h.lines[at + 1:] if v.get("event", "").startswith("rhythm")]
        self.assertEqual(after, [])
        n = len(h.events("rhythm_tick"))
        time.sleep(0.1)
        self.assertEqual(len(h.events("rhythm_tick")), n, "ticks after quit")
        self.assertEqual(h.events("rhythm_stopped"), [])
        h.send({"id": 3, **START})
        self.assertEqual(h.reply(3)["error"]["code"], "busy")

    def test_kit_start_live_update_preview_and_invalid_kit(self):
        h = self.h
        h.send({"id": 1, **START, "kit": "cajon"})
        r = h.reply(1, 10.0)
        self.assertIs(r["ok"], True, r)
        self.assertEqual(r["kit"], "cajon")
        wait_for("bar 1", lambda: any(t["bar"] >= 1 for t in h.events("rhythm_tick")))
        self.assertGreater(self.devs[0].log["peak"], 0.1)

        # Live kit swap via rhythm_update keeps playback running without stopping.
        h.send({"id": 2, "cmd": "rhythm_update", "kit": "jazz"})
        self.assertEqual(h.reply(2, 10.0), {"id": 2, "ok": True, "updated": True})
        wait_for("bank swapped to jazz", lambda: h.engine._rhythm.state.bank.kit == "jazz")
        self.assertEqual(h.events("rhythm_stopped"), [])

        # Live swap to tabla (world percussion kit).
        h.send({"id": 3, "cmd": "rhythm_update", "kit": "tabla"})
        self.assertEqual(h.reply(3, 10.0), {"id": 3, "ok": True, "updated": True})
        wait_for("bank swapped to tabla", lambda: h.engine._rhythm.state.bank.kit == "tabla")

        # Preview with another kit while playing succeeds safely without swapping the active bank.
        h.send({"id": 4, "cmd": "rhythm_preview_hit", "kind": "kick", "kit": "taiko", "volume": 0.6})
        self.assertEqual(h.reply(4, 10.0), {"id": 4, "ok": True, "played": True})
        self.assertEqual(h.engine._rhythm.state.bank.kit, "tabla")

        # Invalid kits are rejected with bad_request on start, update, and preview.
        h.send({"id": 5, "cmd": "rhythm_update", "kit": "kazoo"})
        self.assertEqual(h.reply(5)["error"]["code"], "bad_request")
        h.send({"id": 6, "cmd": "rhythm_preview_hit", "kind": "kick", "kit": "kazoo"})
        self.assertEqual(h.reply(6)["error"]["code"], "bad_request")

        # Stop, then preview with kit switches bank cleanly and never restarts sequencer.
        h.send({"id": 7, "cmd": "rhythm_stop"})
        self.assertEqual(h.reply(7, 10.0), {"id": 7, "ok": True, "stopped": True})
        wait_for("rhythm_stopped", lambda: h.events("rhythm_stopped"))
        h.send({"id": 8, "cmd": "rhythm_preview_hit", "kind": "snare", "kit": "darbuka"})
        self.assertEqual(h.reply(8, 10.0), {"id": 8, "ok": True, "played": True})
        self.assertEqual(h.engine._rhythm.state.bank.kit, "darbuka")

        h.send({"id": 9, **START, "kit": "bogus"})
        self.assertEqual(h.reply(9)["error"]["code"], "bad_request")


class MelodyMeterTest(unittest.TestCase):
    def test_time_signature_parsing(self):
        from engine.engine import beats_per_bar_of
        self.assertEqual(beats_per_bar_of("5/4"), 5)
        self.assertEqual(beats_per_bar_of("6/8"), 6)
        self.assertEqual(beats_per_bar_of("3/4"), 3)
        for bad in (None, 5, "", "4", "x/4", "0/4", "4/3", "17/4", "٥/4", "4/4/4"):
            self.assertIsNone(beats_per_bar_of(bad), bad)


if __name__ == "__main__":
    unittest.main()
