"""Engine dispatch tests (port of the ``engine.rs`` tests). The analysis is a
fake with the contract's API (the real one is tested in tests/analysis);
playback goes to fakesink; Listen uses a synthetic backend."""

import json
import os
import sys
import time
import unittest
from unittest import mock

from engine import engine as eng

from .helpers import (Harness, fake_analysis, fake_harness, rmtree, sine, stereo_tone, temp_dir, write_const_wav,
                      write_wav)


class EngineBase(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("eng")
        self.h = None
        self.fake = fake_analysis()
        p = mock.patch.object(eng, "_analysis_module", lambda: self.fake)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        if self.h is not None:
            self.h.send({"id": "cleanup-cancel", "cmd": "cancel"})
            self.h.close()
        rmtree(self.dir)

    def harness(self, **kw):
        self.h = Harness(**kw)
        return self.h

    def song(self, name="song.wav", secs=8.5, rate=44100):
        p = os.path.join(self.dir, name)
        write_wav(p, sine(secs, rate, 196.0, 0.4), 1, rate)
        return p

    def code(self, rid):
        return self.h.reply(rid).get("error", {}).get("code")


class DispatchTest(EngineBase):
    def test_hello_unknown_and_bad_lines(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "hello"})
        r = h.reply(1)
        self.assertTrue(r["ok"])
        self.assertIs(r["youtube"], True)
        self.assertEqual(r["version"], eng.VERSION)
        with open(os.path.join(eng._REPO_ROOT, "manifest.json")) as f:
            self.assertEqual(r["version"], json.load(f)["version"])
        self.assertEqual(r["formats"], ["wav", "flac", "mp3", "ogg", "oga", "m4a", "mp4", "aac"])
        h.send({"id": 2, "cmd": "fly"})
        self.assertEqual(self.code(2), "unknown_cmd")
        h.send("garbage")
        self.assertTrue(any(v.get("id") is None and v.get("error", {}).get("code") == "bad_request"
                            for v in h.lines))
        n = len(h.lines)
        h.send("   ")
        self.assertEqual(len(h.lines), n, "blank lines are ignored")
        h.send({"id": "abc", "cmd": "hello"})
        self.assertTrue(h.reply("abc")["ok"])

    def test_commands_without_track(self):
        h = self.harness()
        for rid, cmd in ((1, "analyse"), (11, "melody"), (12, "band"), (13, "analyze"), (2, "play"), (14, "pause")):
            h.send({"id": rid, "cmd": cmd})
            self.assertEqual(self.code(rid), "no_track", cmd)
        h.send({"id": 3, "cmd": "seek", "position": 3})
        self.assertEqual(self.code(3), "no_track")
        h.send({"id": 4, "cmd": "speed", "factor": 0.75})
        self.assertTrue(h.reply(4)["ok"])
        h.send({"id": 5, "cmd": "speed", "factor": 1.5})
        self.assertEqual(self.code(5), "bad_request")
        # the wide practice range 0.4…1.2 (shared with Maprisma Chords' engine), nothing beyond it
        for rid, f in ((51, 0.4), (52, 1.2)):
            h.send({"id": rid, "cmd": "speed", "factor": f})
            self.assertTrue(h.reply(rid)["ok"], f)
        for rid, f in ((53, 0.39), (54, 1.21)):
            h.send({"id": rid, "cmd": "speed", "factor": f})
            self.assertEqual(self.code(rid), "bad_request", f)
        h.send({"id": 6, "cmd": "cancel"})
        self.assertIs(h.reply(6)["cancelled"], False)
        h.send({"id": 7, "cmd": "seek"})
        self.assertEqual(self.code(7), "bad_request")
        h.send({"id": 8, "cmd": "loop", "a": 2})
        self.assertEqual(self.code(8), "bad_request")
        h.send({"id": 9, "cmd": "loop", "a": 3, "b": 2})
        self.assertEqual(self.code(9), "bad_request")
        h.send({"id": 10, "cmd": "set_mix", "muted": ["violin"]})
        self.assertEqual(self.code(10), "no_track")
        h.send({"id": 15, "cmd": "stems_status"})
        self.assertEqual(h.reply(15), {"id": 15, "ok": True, "available": False, "stems": []})

    def test_load_errors(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": "/nonexistent/song.mp3"})
        self.assertEqual(self.code(1), "io")
        h.send({"id": 2, "cmd": "load", "url": "http://www.youtube.com/watch?v=dQw4w9WgXcQ", "dest_dir": "/tmp"})
        self.assertEqual(self.code(2), "bad_request")
        h.send({"id": 3, "cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ"})
        self.assertEqual(self.code(3), "bad_request")
        h.send({"id": 4, "cmd": "load"})
        self.assertEqual(self.code(4), "bad_request")
        h.send({"id": 5, "cmd": "load", "path": "/a.wav", "url": "https://youtu.be/dQw4w9WgXcQ"})
        self.assertEqual(self.code(5), "bad_request")
        h.send({"id": 6, "cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ", "dest_dir": "rel/dir"})
        self.assertEqual(self.code(6), "bad_request")
        h.send({"id": 7, "cmd": "load", "path": "/a.wav", "max_seconds": 30})
        self.assertEqual(self.code(7), "bad_request")
        h.send({"id": 8, "cmd": "load", "path": 5})
        self.assertEqual(self.code(8), "bad_request")
        p = os.path.join(self.dir, "x.mp3")
        with open(p, "wb") as f:
            f.write(bytes([7]) * 5000)
        h.send({"id": 9, "cmd": "load", "path": p})
        self.assertEqual(self.code(9), "unsupported_format")

    def test_load_analyse_seek_loop(self):
        h = self.harness()
        p = self.song()
        h.send({"id": 1, "cmd": "load", "path": p, "dest_dir": self.dir})
        r = h.reply(1)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["sample_rate"], 44100)
        self.assertEqual(r["channels"], 1)
        self.assertLess(abs(r["duration"] - 8.5), 0.01)
        self.assertTrue(r["audio_path"].endswith("song.wav"))
        self.assertTrue(os.path.isabs(r["audio_path"]))
        self.assertNotIn("title", r)
        self.assertNotIn("reused", r)
        self.assertTrue(any(e["stage"] == "decode" and e["fraction"] == 1.0 for e in h.events("progress")))

        h.send({"id": 2, "cmd": "analyse"})
        a = h.reply(2)
        self.assertTrue(a["ok"], a)
        self.assertEqual(a["key"]["root"], "G")
        self.assertEqual(a["melody"]["capture"], "max")
        call = self.fake.calls[-1]
        self.assertEqual(call[0], "analyse")
        self.assertEqual(call[2], 22050)
        self.assertLess(abs(call[1] - 8.5 * 22050), 64)
        self.assertFalse(call[3], "mono track: no stereo")
        self.assertTrue(any(e["stage"] == "analyse" for e in h.events("progress")))
        # Second analyse is served from the cache.
        n = len(self.fake.calls)
        h.send({"id": 3, "cmd": "analyse"})
        self.assertEqual(h.reply(3)["chords"], a["chords"])
        self.assertEqual(len(self.fake.calls), n)
        # Another capture level runs again.
        h.send({"id": 31, "cmd": "analyse", "capture": "high"})
        self.assertEqual(h.reply(31)["melody"]["capture"], "high")
        self.assertEqual(self.fake.calls[-1][4], "high")
        # melody uses the cached beats and key.
        h.send({"id": 30, "cmd": "melody"})
        m = h.reply(30)
        self.assertTrue(m["ok"], m)
        self.assertEqual(m["sections"][0]["start"], 0.0)
        self.assertEqual(self.fake.calls[-1], ("melody", [0.5, 1.0, 1.5], {"root": "G", "mode": "major"}))
        h.send({"id": 32, "cmd": "band"})
        self.assertTrue(h.reply(32)["ok"])
        self.assertEqual(self.fake.calls[-1], ("band", [0.5, 1.0, 1.5]))

        h.send({"id": 4, "cmd": "seek", "position": 2.5})
        s = h.reply(4)
        self.assertTrue(s["ok"])
        self.assertLess(abs(s["position"] - 2.5), 1e-3)
        ev = h.wait_event("position")[-1]
        self.assertIs(ev["playing"], False)
        self.assertLess(abs(ev["t"] - 2.5), 1e-3)
        h.send({"id": 5, "cmd": "loop", "a": 1.0, "b": 3.0})
        self.assertEqual(h.reply(5)["loop"], {"a": 1.0, "b": 3.0})
        h.send({"id": 6, "cmd": "loop", "a": None, "b": None})
        self.assertIsNone(h.reply(6)["loop"])
        h.send({"id": 7, "cmd": "seek", "position": 99})
        self.assertLess(abs(h.reply(7)["position"] - 8.5), 0.01)
        h.send({"id": 8, "cmd": "play"})
        self.assertTrue(h.reply(8)["ok"])
        h.send({"id": 9, "cmd": "pause"})
        self.assertTrue(h.reply(9)["ok"])

    def test_load_reply_has_the_genre_of_a_tagged_file_only(self):
        from .helpers import gst_encode
        p = os.path.join(self.dir, "tagged.flac")
        if not gst_encode(p, "flac", seconds=1.0, genre="Bossa Nova"):
            self.skipTest("flacenc is missing")
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": p, "dest_dir": self.dir})
        r = h.reply(1)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["genre"], "Bossa Nova")
        h.send({"id": 2, "cmd": "load", "path": self.song(), "dest_dir": self.dir})
        r = h.reply(2)
        self.assertTrue(r["ok"], r)
        self.assertNotIn("genre", r)

    def test_busy_and_cancel(self):
        h = self.harness()
        p = os.path.join(self.dir, "long.wav")
        write_const_wav(p, 600.0, 44100)
        h.send({"id": 1, "cmd": "load", "path": p})
        h.send({"id": 2, "cmd": "load", "path": p})
        self.assertEqual(self.code(2), "busy")
        h.send({"id": 21, "cmd": "analyse"})
        self.assertEqual(self.code(21), "busy")
        h.send({"id": 22, "cmd": "melody"})
        self.assertEqual(self.code(22), "busy")
        h.send({"id": 3, "cmd": "cancel"})
        self.assertIs(h.reply(3)["cancelled"], True)
        self.assertEqual(self.code(1), "cancelled")
        # The slot is free again.
        h.send({"id": 4, "cmd": "analyse"})
        self.assertEqual(self.code(4), "no_track")

    def test_cancel_during_analysis(self):
        self.fake = fake_analysis(delay=3.0)
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": self.song(secs=2.0)})
        self.assertTrue(h.reply(1)["ok"])
        h.send({"id": 2, "cmd": "analyse"})
        time.sleep(0.2)
        h.send({"id": 3, "cmd": "cancel"})
        self.assertIs(h.reply(3)["cancelled"], True)
        self.assertEqual(self.code(2), "cancelled")
        self.assertIsNone(h.engine._track.analysis, "a cancelled analysis never lands")

    def test_cancelled_job_never_commits(self):
        h = self.harness()
        job = h.engine.begin_job()
        job.cancel.set()  # the job finished its work, then cancel arrived before the commit
        committed = []
        with self.assertRaises(eng.EngineError) as c:
            h.engine.finish_job(job, 1, lambda v: committed.append(v))
        self.assertEqual(c.exception.code, "cancelled")
        self.assertFalse(committed)
        self.assertIsNone(h.engine._job)

    def test_failing_job_replies_internal_and_frees_the_slot(self):
        h = self.harness()
        job = h.engine.begin_job()

        def boom(_j):
            raise RuntimeError("boom")

        h.engine.spawn_job("t", job, 77, boom, lambda v: {})
        self.assertEqual(self.code(77), "internal")
        h.send({"id": 78, "cmd": "analyse"})
        self.assertEqual(self.code(78), "no_track")

    def test_missing_analysis_module_answers_internal(self):
        mock.patch.stopall()
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": self.song(secs=1.0)})
        self.assertTrue(h.reply(1)["ok"])
        with mock.patch.dict(sys.modules, {"engine.analysis": None}):
            h.send({"id": 2, "cmd": "analyse"})
            r = h.reply(2)
        self.assertEqual(r["error"]["code"], "internal")
        self.assertIn("analysis", r["error"]["message"])
        h.send({"id": 3, "cmd": "seek", "position": 0.1})
        self.assertTrue(h.reply(3)["ok"], "the slot is free again")

    def test_analysis_exception_and_cancelled_mapping(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": self.song(secs=1.0)})
        h.reply(1)
        self.fake.analyse = lambda *a, **k: (_ for _ in ()).throw(ValueError("bad shape"))
        h.send({"id": 2, "cmd": "analyse"})
        self.assertEqual(self.code(2), "internal")
        self.fake.analyse_melody = lambda *a, **k: (_ for _ in ()).throw(self.fake.Cancelled())
        h.send({"id": 3, "cmd": "melody"})
        self.assertEqual(self.code(3), "cancelled")

    def test_quit_replies_and_stops(self):
        h = self.harness()
        self.assertEqual(h.send({"id": 9, "cmd": "quit"}), eng.QUIT)
        self.assertTrue(h.reply(9)["ok"])

    def test_nan_wav_does_not_wedge_the_engine(self):
        import math
        from array import array
        from .helpers import write_wav_raw
        h = self.harness()
        v = array("f", (math.sin(i * 0.05) * 0.5 for i in range(44100)))
        v[10] = float("nan")
        p = os.path.join(self.dir, "nan.wav")
        write_wav_raw(p, v.tobytes(), 1, 44100, 3, 32)
        h.send({"id": 1, "cmd": "load", "path": p})
        self.assertTrue(h.reply(1)["ok"])
        h.send({"id": 2, "cmd": "analyse"})
        self.assertTrue(h.reply(2)["ok"])

    def test_melody_and_band_params(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": self.song(secs=2.0)})
        self.assertTrue(h.reply(1)["ok"])
        bad = [
            {"cmd": "melody", "beats": "nope"},
            {"cmd": "melody", "beats": [-1.0]},
            {"cmd": "melody", "beats": [True]},
            {"cmd": "melody", "beats": list(range(5001))},
            {"cmd": "melody", "key": {"root": "H", "mode": "minor"}},
            {"cmd": "melody", "key": {"root": "E", "mode": "dorian"}},
            {"cmd": "melody", "capture": "turbo"},
            {"cmd": "analyse", "capture": 42},
            {"cmd": "band", "chords": "x"},
            {"cmd": "band", "chords": [{"start": 1, "end": 0, "label": "G"}]},
            {"cmd": "band", "sections": [{"start": 0, "end": 1, "kind": "chorus"}]},
            {"cmd": "band", "tuning_cents": 60},
        ]
        for i, b in enumerate(bad, start=100):
            h.send({"id": i, **b})
            self.assertEqual(self.code(i), "bad_request", b)
        h.send({"id": 6, "cmd": "melody", "beats": [1.0, 0.5, 0.0, 0.5], "key": {"root": "Bb", "mode": "major"}})
        m = h.reply(6)
        self.assertTrue(m["ok"], m)
        self.assertEqual(m["capture"], "max")
        self.assertEqual(self.fake.calls[-1], ("melody", [0.0, 0.5, 1.0], {"root": "Bb", "mode": "major"}))
        self.assertTrue(any(e["stage"] == "melody" for e in h.events("progress")))
        h.send({"id": 7, "cmd": "melody", "capture": "standard"})
        self.assertEqual(h.reply(7)["capture"], "standard")
        h.send({"id": 8, "cmd": "band", "beats": [0.25], "chords": [{"start": 0, "end": 1, "label": "G"}],
                "sections": [{"start": 0, "end": 2, "kind": "solo"}], "tuning_cents": -3})
        self.assertTrue(h.reply(8)["ok"])
        self.assertEqual(self.fake.calls[-1], ("band", [0.25]))

    def test_optional_analysis_kwargs_are_passed_when_accepted(self):
        got = {}

        def analyse_band(x, rate, *, beats, cancel, progress, chords=None, sections=None, tuning_cents=None):
            got.update(chords=chords, sections=sections, tuning=tuning_cents)
            return {"is_band": False, "instruments": [], "bass": [], "drums": []}

        self.fake.analyse_band = analyse_band
        h = self.harness()
        h.send({"id": 1, "cmd": "load", "path": self.song(secs=1.0)})
        h.reply(1)
        h.send({"id": 2, "cmd": "band", "chords": [{"start": 0.5, "end": 1, "label": "G"}], "tuning_cents": 4})
        self.assertTrue(h.reply(2)["ok"])
        self.assertEqual(got["chords"], [{"start": 0.5, "end": 1.0, "label": "G", "confidence": 1.0}])
        self.assertEqual(got["tuning"], 4.0)
        self.assertIsNone(got["sections"])

    def test_set_mix_mutes_valid_channels_and_ignores_unknown_names(self):
        h = self.harness()
        h.send({"id": 2, "cmd": "load", "path": self.song(secs=2.0)})
        self.assertTrue(h.reply(2)["ok"])
        h.send({"id": 3, "cmd": "set_mix", "muted": "violin"})
        self.assertEqual(self.code(3), "bad_request")
        h.send({"id": 31, "cmd": "set_mix", "muted": [1]})
        self.assertEqual(self.code(31), "bad_request")
        h.send({"id": 4, "cmd": "set_mix", "muted": ["violin", "bass", "future_instrument", "lead"]})
        r4 = h.reply(4)
        self.assertTrue(r4["ok"], r4)
        self.assertEqual(r4["muted"], ["violin", "bass", "lead"])
        self.assertIn(r4.get("mode"), ("dsp", None))
        h.send({"id": 5, "cmd": "set_mix", "muted": []})
        r5 = h.reply(5)
        self.assertTrue(r5["ok"])
        self.assertEqual(r5["muted"], [])

    def test_youtube_search_params(self):
        h = self.harness()
        h.send({"id": 1, "cmd": "youtube_search"})
        self.assertEqual(self.code(1), "bad_request")
        h.send({"id": 2, "cmd": "youtube_search", "query": "   "})
        self.assertEqual(self.code(2), "bad_request")
        h.send({"id": 3, "cmd": "youtube_search", "query": 5})
        self.assertEqual(self.code(3), "bad_request")
        seen = []

        def fake_search(q, limit, max_seconds):
            seen.append((q, limit, max_seconds))
            from engine.youtube import SearchVideo
            return [SearchVideo("dQw4w9WgXcQ", "T", "C", "3:33", 213, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")]

        with mock.patch.object(eng.youtube, "search", fake_search):
            h.send({"id": 4, "cmd": "youtube_search", "query": " take five ", "limit": 40.7, "max_seconds": 600})
            r = h.reply(4)
        self.assertEqual(seen, [("take five", 12, 600.0)])
        self.assertEqual(r["videos"][0]["duration_seconds"], 213)
        self.assertEqual(set(r["videos"][0]), {"id", "title", "channel", "duration_text", "duration_seconds", "url"})

    def test_youtube_load_reuses_audio_offline(self):
        h = self.harness()
        song_dir = os.path.join(self.dir, "lib", "song")
        os.makedirs(song_dir)
        write_wav(os.path.join(song_dir, "audio.m4a"), sine(1.0, 22050), 1, 22050)  # WAV bytes, any name decodes
        h.send({"id": 1, "cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ", "dest_dir": song_dir + "/"})
        r = h.reply(1)
        self.assertTrue(r["ok"], r)
        self.assertIs(r["reused"], True)
        self.assertEqual(r["audio_path"], os.path.join(song_dir, "audio.m4a"))
        self.assertTrue(any(e["stage"] == "download" and e["fraction"] == 1.0 for e in h.events("progress")))


class CaptureEngineTest(EngineBase):
    def test_capture_records_saves_and_loads(self):
        script = [stereo_tone(0.1, 0.5) for _ in range(30)] + [stereo_tone(0.1, 0.0) for _ in range(2000)]
        h = self.h = fake_harness(script)
        d = os.path.join(self.dir, "cap")
        h.send({"id": 1, "cmd": "capture_stop"})
        self.assertEqual(self.code(1), "not_capturing")
        h.send({"id": 2, "cmd": "capture_start", "dest_dir": d, "max_seconds": 60})
        self.assertEqual(h.reply(2), {"id": 2, "ok": True, "rate": 8000, "channels": 2})
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        h.send({"id": 3, "cmd": "capture_start", "dest_dir": d})
        self.assertEqual(self.code(3), "busy")
        h.send({"id": 4, "cmd": "play"})
        self.assertEqual(self.code(4), "busy")
        # Auto-stop after 10 s of silence following the 3 s of sound.
        stopped = h.wait_event("capture_stopped", timeout=30)
        self.assertEqual(stopped[0]["reason"], "silence")
        levels = h.events("capture")
        self.assertGreaterEqual(len(levels), 60)
        self.assertIs(levels[0]["silent"], False)
        self.assertGreater(levels[0]["level_rms"], 0.3)
        self.assertIs(levels[-1]["silent"], True)
        h.send({"id": 5, "cmd": "capture_stop"})
        r = h.reply(5)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["source"], "capture")
        self.assertEqual(r["sample_rate"], 8000)
        self.assertLess(abs(r["duration"] - 4.0), 0.25, r)
        wav = os.path.join(d, "audio.wav")
        self.assertTrue(os.path.isfile(wav))
        self.assertEqual(os.stat(wav).st_mode & 0o777, 0o600)
        self.assertEqual(r["audio_path"], wav)
        h.send({"id": 6, "cmd": "seek", "position": 1.0})
        self.assertTrue(h.reply(6)["ok"], "it is the current track now")
        h.send({"id": 7, "cmd": "capture_cancel"})
        self.assertEqual(self.code(7), "not_capturing")

    def test_capture_cancel_and_bad_params(self):
        h = self.h = fake_harness([stereo_tone(0.1, 0.5) for _ in range(5000)])
        d = os.path.join(self.dir, "cap2")
        h.send({"id": 1, "cmd": "capture_start"})
        self.assertEqual(self.code(1), "bad_request")
        h.send({"id": 2, "cmd": "capture_start", "dest_dir": d, "max_seconds": 7201})
        self.assertEqual(self.code(2), "bad_request")
        h.send({"id": 3, "cmd": "capture_start", "dest_dir": "rel/dir"})
        self.assertEqual(self.code(3), "bad_request")
        h.send({"id": 31, "cmd": "capture_start", "dest_dir": d, "stop_on_silence": "yes"})
        self.assertEqual(self.code(31), "bad_request")
        h.send({"id": 32, "cmd": "capture_start", "dest_dir": d, "max_seconds": 0.1})
        self.assertEqual(self.code(32), "bad_request")
        h.send({"id": 4, "cmd": "capture_start", "dest_dir": d, "stop_on_silence": False})
        self.assertTrue(h.reply(4)["ok"])
        time.sleep(0.05)
        h.send({"id": 5, "cmd": "capture_cancel"})
        self.assertIs(h.reply(5)["cancelled"], True)
        self.assertFalse(os.path.exists(os.path.join(d, "audio.wav")))
        self.assertEqual(os.listdir(d), [], "the spool is removed on cancel")

    def test_cancel_while_saving_leaves_no_audio_file(self):
        # agy M5: capture_stop honours `cancel` while it saves and decodes;
        # nothing is committed and no temp file is left behind.
        script = [stereo_tone(0.1, 0.5) for _ in range(20)]
        h = self.h = fake_harness(script)
        d = os.path.join(self.dir, "cap-cancel")
        real = eng.decode.decode_file_with_limit
        entered = []

        def slow_decode(path, max_seconds, cancel=None, progress=None):
            entered.append(path)
            t0 = time.monotonic()
            while cancel is not None and not cancel.is_set() and time.monotonic() - t0 < 10:
                time.sleep(0.005)
            return real(path, max_seconds, cancel, progress)

        with mock.patch.object(eng.decode, "decode_file_with_limit", slow_decode):
            h.send({"id": 1, "cmd": "capture_start", "dest_dir": d, "stop_on_silence": False})
            self.assertTrue(h.reply(1)["ok"])
            h.wait_event("capture_stopped", timeout=10)  # source_ended
            h.send({"id": 2, "cmd": "capture_stop"})
            t0 = time.monotonic()
            while not entered:
                self.assertLess(time.monotonic() - t0, 10)
                time.sleep(0.005)
            self.assertFalse(os.path.exists(os.path.join(d, "audio.wav")), "not committed before decode")
            h.send({"id": 3, "cmd": "cancel"})
            self.assertIs(h.reply(3)["cancelled"], True)
            self.assertEqual(self.code(2), "cancelled")
        self.assertEqual(os.listdir(d), [], "no audio.wav, no spool, no temp")
        h.send({"id": 4, "cmd": "seek", "position": 0.0})
        self.assertEqual(self.code(4), "no_track")

    def test_listen_spools_to_disk_while_recording(self):
        # CR M5: the recording is on disk while it runs, not in RAM.
        h = self.h = fake_harness([stereo_tone(0.1, 0.5) for _ in range(3000)], pace=0.002)
        d = os.path.join(self.dir, "cap-spool")
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": d, "stop_on_silence": False})
        self.assertTrue(h.reply(1)["ok"])
        time.sleep(0.3)
        parts = [n for n in os.listdir(d) if n.endswith(".part")]
        self.assertEqual(len(parts), 1, os.listdir(d))
        self.assertGreater(os.path.getsize(os.path.join(d, parts[0])), 0)
        self.assertEqual(os.stat(os.path.join(d, parts[0])).st_mode & 0o777, 0o600)
        h.send({"id": 2, "cmd": "capture_stop"})
        r = h.reply(2)
        self.assertTrue(r["ok"], r)
        self.assertEqual(sorted(os.listdir(d)), ["audio.wav"], "spool removed after saving")
        self.assertGreater(r["duration"], 0.2)

    def test_nothing_captured(self):
        h = self.h = fake_harness([stereo_tone(0.1, 0.0) for _ in range(20)])
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": os.path.join(self.dir, "c3")})
        self.assertTrue(h.reply(1)["ok"])
        h.wait_event("capture_stopped")  # source_ended
        h.send({"id": 2, "cmd": "capture_stop"})
        self.assertEqual(self.code(2), "nothing_captured")
        h.send({"id": 3, "cmd": "analyse"})
        self.assertEqual(self.code(3), "no_track", "the slot is free again")

    def test_failed_backend_start(self):
        class Bad:
            def start(self, blocks):
                time.sleep(0.2)
                raise eng.EngineError("no_audio_device", "PipeWire is not running")

            def stop(self):
                pass

        h = self.harness(backend_factory=lambda: Bad())
        d = os.path.join(self.dir, "cap-fail")
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": d})
        h.send({"id": 2, "cmd": "capture_cancel"})
        h.send({"id": 3, "cmd": "capture_stop"})
        self.assertEqual(self.code(1), "no_audio_device")
        self.assertFalse(h.reply(2)["ok"])
        self.assertFalse(h.reply(3)["ok"])
        h.send({"id": 4, "cmd": "analyse"})
        self.assertEqual(self.code(4), "no_track")

    def test_crashing_backend_does_not_wedge(self):
        class Boom:
            def start(self, blocks):
                raise RuntimeError("backend crash")

            def stop(self):
                pass

        h = self.harness(backend_factory=lambda: Boom())
        d = os.path.join(self.dir, "cap-panic")
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": d})
        self.assertEqual(self.code(1), "internal")
        h.send({"id": 2, "cmd": "capture_start", "dest_dir": d})
        self.assertEqual(self.code(2), "internal", "not busy")

    def test_failing_spool_is_the_start_error_and_stops_the_backend(self):
        """agy NM5: the spool is made before ``ok``; when it fails, the live
        backend is stopped and the slot is free again."""
        from engine import capture
        from engine.capture import Format

        stops = []

        class Live:
            def start(self, blocks):
                return Format(48000, 2)

            def stop(self):
                stops.append(1)

        def no_spool(*_a, **_kw):
            raise eng.EngineError("io", "cannot write: No space left on device")

        h = self.harness(backend_factory=lambda: Live())
        with mock.patch.object(capture, "PcmSpool", no_spool):
            h.send({"id": 1, "cmd": "capture_start", "dest_dir": os.path.join(self.dir, "full")})
            self.assertEqual(self.code(1), "io")
        self.assertEqual(stops, [1])
        h.send({"id": 2, "cmd": "capture_stop"})
        self.assertEqual(self.code(2), "not_capturing", "the capture slot is free")

    def test_crashing_session_after_ok_stops_the_backend(self):
        from engine import capture
        from engine.capture import Format

        stops = []

        class Live:
            def start(self, blocks):
                return Format(48000, 2)

            def stop(self):
                stops.append(1)

        h = self.harness(backend_factory=lambda: Live())
        d = os.path.join(self.dir, "crash")
        with mock.patch.object(capture, "_session_loop", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stderr"):
            h.send({"id": 1, "cmd": "capture_start", "dest_dir": d})
            self.assertTrue(h.reply(1)["ok"])
            t0 = time.monotonic()
            while not stops:
                self.assertLess(time.monotonic() - t0, 5)
                time.sleep(0.005)
        self.assertEqual(os.listdir(d), [], "no spool left")
        h.send({"id": 2, "cmd": "capture_start", "dest_dir": d})
        self.assertTrue(h.reply(2)["ok"], "the slot is free again")
        h.send({"id": 3, "cmd": "capture_cancel"})
        h.reply(3)

    def test_zero_channel_capture_format_is_refused(self):
        from engine.capture import Format

        class Zero:
            def start(self, blocks):
                return Format(48000, 0)

            def stop(self):
                pass

        h = self.harness(backend_factory=lambda: Zero())
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": os.path.join(self.dir, "z")})
        self.assertEqual(self.code(1), "no_audio_device")

    def test_second_stop_is_answered_and_saving_blocks_loads(self):
        h = self.h = fake_harness([stereo_tone(0.1, 0.5) for _ in range(20000)])
        d = os.path.join(self.dir, "cap-2stop")
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": d, "max_seconds": 900})
        self.assertTrue(h.reply(1)["ok"])
        time.sleep(0.3)
        h.send({"id": 2, "cmd": "capture_stop"})
        h.send({"id": 3, "cmd": "capture_stop"})
        h.send({"id": 4, "cmd": "capture_cancel"})
        self.assertEqual(h.reply(2)["source"], "capture")
        for rid in (3, 4):
            self.assertIn(self.code(rid), ("busy", "not_capturing"), rid)

    def test_capture_stop_waits_for_a_running_load(self):
        h = self.h = fake_harness([stereo_tone(0.1, 0.5) for _ in range(20000)])
        d = os.path.join(self.dir, "cap-load")
        os.makedirs(d)
        p = os.path.join(d, "long.wav")
        write_const_wav(p, 600.0, 44100)
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": d})
        self.assertTrue(h.reply(1)["ok"])
        h.send({"id": 2, "cmd": "load", "path": p})
        h.send({"id": 3, "cmd": "capture_stop"})
        self.assertEqual(self.code(3), "busy")
        h.send({"id": 4, "cmd": "cancel"})
        h.reply(2)
        h.send({"id": 5, "cmd": "capture_stop"})
        self.assertEqual(h.reply(5)["source"], "capture")

    def test_symlinked_dest_dir_with_trailing_slash_is_refused(self):
        h = self.h = fake_harness([])
        os.makedirs(os.path.join(self.dir, "outside"))
        os.symlink(os.path.join(self.dir, "outside"), os.path.join(self.dir, "link"))
        h.send({"id": 1, "cmd": "capture_start", "dest_dir": f"{self.dir}/link/"})
        self.assertEqual(self.code(1), "io")
        with open(os.path.join(self.dir, "outside", "audio.m4a"), "wb") as f:
            f.write(b"x")
        h.send({"id": 2, "cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ", "dest_dir": f"{self.dir}/link/."})
        self.assertEqual(self.code(2), "io")
        h.send({"id": 3, "cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ", "dest_dir": f"{self.dir}/a/../b"})
        self.assertEqual(self.code(3), "io")


if __name__ == "__main__":
    unittest.main()
