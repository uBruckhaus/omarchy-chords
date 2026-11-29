"""Port of the FakeEngine / protocol / YouTubeVideo / capture-event tests (engine_ai_cli_test.dart,
window_additions_test.dart, review3_test.dart). The Dart EngineClient tests ran a mock engine
process; here the same lines go through EngineProtocol (the pure part the UI's bridge uses)."""

import json
import unittest

from chords.engine import (MAX_CAPTURE_SECONDS, CaptureEvent, CaptureStoppedEvent, EngineError, EngineExitedEvent,
                           EngineHello, EngineLoadResult, EngineProgressStage, EngineProtocol, FakeEngine,
                           PositionEvent, ProgressEvent, YouTubeVideo, band_params, decode_analysis, decode_hello,
                           decode_load, decode_melody, decode_videos, melody_params)
from chords.melody import Melody
from chords.song import AnalysisResult, TimedChord
from chords.theory import MusicalKey


def lines(*objs):
    return "".join(json.dumps(o) + "\n" for o in objs)


class FakeEngineTest(unittest.TestCase):
    def test_commands_events_ranges_errors(self):
        engine = FakeEngine()
        progress, positions = [], []
        engine.listen(progress.append, ProgressEvent)
        engine.listen(positions.append, PositionEvent)
        self.assertTrue(engine.hello().youtube)
        engine.load_url("https://youtu.be/dQw4w9WgXcQ", dest_dir="/tmp/x")
        engine.analyse()
        self.assertEqual(engine.melody(beats=[0.0, 0.5, 1.0], key=MusicalKey.parse("Em")), Melody.empty)
        engine.play()
        engine.seek(15.5)
        engine.set_speed(0.75)
        engine.set_loop(10.0, 20.0)
        engine.pause()
        engine.set_loop(None, None)
        stages = {e.stage for e in progress}
        self.assertTrue({EngineProgressStage.download, EngineProgressStage.analyse, EngineProgressStage.melody} <= stages)
        self.assertEqual(positions[-1], PositionEvent(t=15.5, playing=False))
        self.assertEqual(engine.speed, 0.75)
        self.assertIsNone(engine.loop_range)
        with self.assertRaises(ValueError):
            engine.set_speed(0.25)
        # the wide practice range 0.4…1.2 (the protocol's, shared with Maprisma Chords)
        from chords.engine import SPEED_MAX, SPEED_MIN, check_speed
        self.assertEqual((SPEED_MIN, SPEED_MAX), (0.4, 1.2))
        for f in (0.4, 0.5, 1.0, 1.2):
            self.assertEqual(check_speed(f), {"factor": f})
        for f in (0.39, 1.21, float("nan"), float("inf"), True, None):
            with self.assertRaises(ValueError, msg=f):
                check_speed(f)
        engine.set_speed(1.2)
        self.assertEqual(engine.speed, 1.2)
        engine.set_speed(0.75)
        with self.assertRaises(ValueError):
            engine.set_loop(10.0, 5.0)
        engine.next_error = EngineError("youtube_unavailable", "Video private")
        with self.assertRaises(EngineError) as ctx:
            engine.load_url("https://youtu.be/dQw4w9WgXcQ", dest_dir="/tmp/x")
        self.assertEqual(ctx.exception.code, "youtube_unavailable")
        self.assertEqual(engine.commands[0], {"cmd": "hello"})
        self.assertEqual(engine.commands[1], {"cmd": "load", "url": "https://youtu.be/dQw4w9WgXcQ", "dest_dir": "/tmp/x"})
        engine.dispose()
        with self.assertRaises(EngineError):
            engine.hello()

    def test_capture_commands_and_events(self):
        fake = FakeEngine()
        events = []
        fake.listen(events.append)
        fake.capture_start(dest_dir="/tmp/x")
        self.assertTrue(fake.capturing)
        fake.emit_capture(1.0, 0.5)
        fake.emit_capture_stopped(seconds=1.0)
        self.assertEqual(fake.capture_stop().duration, 30.0)
        fake.capture_cancel()
        self.assertEqual(events, [CaptureEvent(1.0, 0.5, False), CaptureStoppedEvent("silence", 1.0)])
        self.assertEqual([c["cmd"] for c in fake.commands], ["capture_start", "capture_stop", "capture_cancel"])
        self.assertEqual(fake.commands[0]["max_seconds"], MAX_CAPTURE_SECONDS)
        with self.assertRaises(ValueError):
            fake.capture_start(dest_dir="/tmp/x", max_seconds=MAX_CAPTURE_SECONDS + 1)

    def test_recording_pauses_playback_dispose_ends_it(self):
        fake = FakeEngine()
        fake.play()
        fake.capture_start(dest_dir="/tmp")
        self.assertEqual((fake.playing, fake.capturing), (False, True))
        fake.dispose()
        self.assertFalse(fake.capturing)

    def test_exited_event(self):
        fake = FakeEngine()
        got = []
        cancel = fake.listen(got.append)
        fake.capture_start(dest_dir="/tmp")
        fake.emit_exited(3)
        self.assertEqual(got, [EngineExitedEvent(3)])
        self.assertFalse(fake.capturing)
        cancel()
        fake.emit_exited(4)
        self.assertEqual(len(got), 1)


class ProtocolTest(unittest.TestCase):
    def test_requests_have_ids_and_lines(self):
        proto = EngineProtocol()
        rid, line = proto.request("hello")
        rid2, line2 = proto.request("seek", {"position": 1.5})
        self.assertEqual((rid, rid2), (1, 2))
        self.assertTrue(line.endswith("\n") and "\n" not in line[:-1])
        self.assertEqual(json.loads(line2), {"id": 2, "cmd": "seek", "position": 1.5})

    def test_replies_events_and_errors(self):
        proto = EngineProtocol()
        out = proto.feed(lines(
            {"id": 1, "ok": True, "version": "0.1.0-mock", "formats": ["wav", "mp3", "m4a"], "youtube": True},
            {"event": "progress", "stage": "decode", "fraction": 0.5},
            {"event": "progress", "stage": "decode", "fraction": 7},
            {"event": "progress", "stage": "nope", "fraction": 0.5},
            {"event": "position", "t": 1.25, "playing": True},
            {"id": 2, "ok": False, "error": {"code": "unsupported_format", "message": "Cannot decode xyz"}},
        ))
        self.assertEqual(out[0][0:2], ("reply", 1))
        hello = decode_hello(out[0][2])
        self.assertEqual((hello.version, "m4a" in hello.formats), ("0.1.0-mock", True))
        self.assertEqual(out[1], ("event", ProgressEvent(EngineProgressStage.decode, 0.5)))
        self.assertEqual(out[2], ("event", ProgressEvent(EngineProgressStage.decode, 1.0)))
        self.assertEqual(out[3], ("event", PositionEvent(1.25, True)))
        self.assertEqual(out[4][1], 2)
        self.assertIsInstance(out[4][2], EngineError)
        self.assertEqual(out[4][2].code, "unsupported_format")
        self.assertEqual(len(out), 5)

    def test_malformed_replies_become_protocol_errors(self):
        proto = EngineProtocol()
        out = proto.feed(lines(
            {"id": 1, "ok": False, "error": {"code": 7, "message": 99}},
            {"event": "progress", "stage": "decode", "fraction": "half"},
            {"event": "position", "t": "bad", "playing": 1},
            {"id": 2, "ok": "yes"},
            {"id": 3, "ok": False},
            {"id": 4, "ok": False, "error": "boom"},
            {"id": "x", "ok": True},
        ))
        self.assertEqual([(o[1], o[2].code) for o in out], [(1, "protocol"), (2, "protocol"), (3, "engine_error"),
                                                            (4, "protocol")])
        with self.assertRaises(EngineError) as ctx:
            decode_load({"id": 5, "ok": True, "title": 123, "duration": 10.0, "sample_rate": 22050, "audio_path": "/a"})
        self.assertEqual(ctx.exception.code, "protocol")
        with self.assertRaises(EngineError) as ctx:
            decode_analysis({"id": 6, "ok": True, "tempo_bpm": 120.0,
                             "chords": [{"start": 5.0, "end": 2.0, "label": "G", "confidence": 0.9}]})
        self.assertEqual(ctx.exception.code, "protocol")
        with self.assertRaises(EngineError):
            decode_melody({"id": 7, "ok": True, "notes": "not-a-list", "sections": []})
        loaded = decode_load({"id": 8, "ok": True, "title": "Recovered", "duration": 10.0, "sample_rate": 22050,
                              "audio_path": "/d/audio.m4a"})
        self.assertEqual(loaded, EngineLoadResult(title="Recovered", duration=10.0, sample_rate=22050,
                                                  audio_path="/d/audio.m4a"))
        for bad in ({"duration": -1, "sample_rate": 1, "audio_path": ""}, {"duration": 1, "sample_rate": 0, "audio_path": ""},
                    {"duration": float("nan"), "sample_rate": 1, "audio_path": ""}):
            with self.assertRaises(EngineError):
                EngineLoadResult.from_json(bad)
        with self.assertRaises(EngineError):
            EngineHello.from_json({"formats": ["wav", 3]})

    def test_good_analyse_and_melody_replies(self):
        analysis = decode_analysis({
            "id": 1, "ok": True, "key": {"root": "G", "mode": "major", "confidence": 0.93}, "tempo_bpm": 110.0,
            "beats": [0.0, 0.545, 1.09], "downbeats": [0.0],
            "chords": [{"start": 0.0, "end": 2.0, "label": "G", "confidence": 0.95},
                       {"start": 2.0, "end": 4.0, "label": "Em", "confidence": 0.89}]})
        self.assertEqual(analysis.key.key, MusicalKey.parse("G"))
        self.assertEqual([c.label for c in analysis.chords], ["G", "Em"])
        melody = decode_melody({"id": 2, "ok": True,
                                "notes": [{"start": 1.0, "end": 1.5, "midi": 64, "cents": 0.0, "velocity": 0.8,
                                           "confidence": 0.9}],
                                "sections": [{"start": 0.0, "end": 4.0, "kind": "solo"}]})
        self.assertEqual(melody.notes[0].midi, 64)
        self.assertEqual(melody.solo_sections[0].end, 4.0)

    def test_oversized_lines_are_dropped_not_buffered(self):
        proto = EngineProtocol(max_line_chars=256)
        self.assertEqual(proto.feed("x" * 1000), [])
        self.assertLessEqual(proto.buffered_stdout_chars, 256)
        out = proto.feed("x" * 1000 + "\n" + json.dumps({"id": 1, "ok": True, "title": "After Huge Line",
                                                         "duration": 12.0, "sample_rate": 22050, "audio_path": "/a"}))
        self.assertEqual(out, [])
        out = proto.feed("\r\n")
        self.assertEqual(decode_load(out[0][2]).title, "After Huge Line")

    def test_capture_events(self):
        proto = EngineProtocol()
        out = proto.feed(lines(
            {"event": "capture", "seconds": 0.2, "level_rms": 0.4, "silent": False},
            {"event": "capture", "seconds": "x", "level_rms": 0.4},
            {"event": "capture", "seconds": 0.4, "level_rms": 7, "silent": True},
            {"event": "capture_stopped", "reason": "silence", "seconds": 0.4},
        ))
        self.assertEqual([o[1] for o in out], [CaptureEvent(0.2, 0.4, False), CaptureEvent(0.4, 1.0, True),
                                               CaptureStoppedEvent("silence", 0.4)])

    def test_malformed_capture_events_are_dropped(self):
        proto = EngineProtocol()
        out = proto.feed(lines(
            {"event": "capture", "seconds": 1.0, "level_rms": "bad", "silent": "yes"},
            {"event": "capture", "seconds": -5.0, "level_rms": 0.5, "silent": False},
            {"event": "capture", "seconds": 1.0, "level_rms": 0.5},
            {"event": "capture_stopped", "reason": 123, "seconds": "bad"},
            {"event": "capture_stopped", "reason": "because", "seconds": 2.0},
            {"event": "capture", "seconds": 2.0, "level_rms": 0.5, "silent": False},
            {"event": "capture_stopped", "reason": "source_ended", "seconds": 2.0},
        ))
        self.assertEqual([o[1] for o in out], [CaptureEvent(2.0, 0.5, False), CaptureStoppedEvent("source_ended", 2.0)])

    def test_request_param_builders(self):
        params = melody_params(beats=[0.0, 0.5454, 1.0915], key=MusicalKey.parse("Em"), capture="max")
        self.assertEqual(params, {"beats": [0.0, 0.545, 1.092], "key": {"root": "E", "mode": "minor"}, "capture": "max"})
        self.assertEqual(melody_params(beats=[0.0, -1.0]), {})
        chords = [TimedChord(start=i * 1.0, end=i + 1.0, label="G", confidence=0.9) for i in range(1200)]
        big = band_params(beats=[0.0, 1.0], chords=chords)
        self.assertNotIn("chords", big)
        self.assertEqual(big["beats"], [0.0, 1.0])
        small = band_params(chords=chords[:2])
        self.assertEqual(small["chords"][1], {"start": 1.0, "end": 2.0, "label": "G", "confidence": 0.9})

    def test_tempo_alternatives(self):
        a = AnalysisResult.from_json({"tempo_bpm": 140.0, "tempo_alternatives": [70.0, 280.0, "x", 35, 120]})
        self.assertEqual(list(a.tempo_alternatives), [70.0, 120.0])
        again = AnalysisResult.from_json(json.loads(json.dumps(a.to_json())))
        self.assertEqual(again, a)
        self.assertEqual(list(AnalysisResult.from_json({"tempo_bpm": 90.0}).tempo_alternatives), [])
        self.assertEqual(list(AnalysisResult.from_json({"tempo_bpm": 90.0, "tempo_alternatives": "bad"}).tempo_alternatives), [])


class YouTubeVideoTest(unittest.TestCase):
    def test_try_from_json(self):
        ok = YouTubeVideo.try_from_json({"id": "MMFj8uDubsE", "title": "Bob Dylan - Blowin' in the Wind",
                                         "channel": "Bob Dylan", "duration_text": "2:51", "duration_seconds": 171,
                                         "url": "https://www.youtube.com/watch?v=MMFj8uDubsE"})
        self.assertEqual((ok.id, ok.channel, ok.duration_seconds), ("MMFj8uDubsE", "Bob Dylan", 171))
        minimal = YouTubeVideo.try_from_json({"id": "vmDDOFXSgAs", "title": "Take Five",
                                              "url": "https://www.youtube.com/watch?v=vmDDOFXSgAs",
                                              "duration_seconds": "bad"})
        self.assertEqual((minimal.channel, minimal.duration_seconds), ("", 0))
        self.assertIsNone(YouTubeVideo.try_from_json({"id": "", "title": "A", "url": "https://x"}))
        self.assertIsNone(YouTubeVideo.try_from_json({"id": "abc", "title": 123, "url": "https://x"}))
        self.assertIsNone(YouTubeVideo.try_from_json({"id": "abc", "title": "A"}))
        self.assertEqual(YouTubeVideo.try_from_json({"id": "a", "title": "A", "url": "u", "duration_seconds": 2.5}).duration_seconds, 3)
        videos = decode_videos({"videos": [{"id": "a", "title": "A", "url": "u"}, {"id": 1}, "x"]})
        self.assertEqual([v.id for v in videos], ["a"])
        self.assertEqual(decode_videos({"videos": "nope"}), [])


if __name__ == "__main__":
    unittest.main()
