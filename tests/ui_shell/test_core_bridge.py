"""ui.core_bridge.EngineClient against a tiny fake engine process (JSON lines on stdin/stdout): ids,
replies, errors, events on the loop, a crash (EngineExitedEvent, pending requests failed, the next
request starts a new engine), a timeout and dispose."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import textwrap
import unittest

from tests.ui_shell.helpers import ROOT  # noqa: F401 - puts the plugin on sys.path

FAKE = textwrap.dedent(r'''
    import json, os, sys, time
    seq = 0
    for line in sys.stdin:
        m = json.loads(line)
        rid, cmd = m.get("id"), m.get("cmd")
        out = sys.stdout
        if cmd == "hello":
            out.write(json.dumps({"id": rid, "ok": True, "version": "0.1.0", "formats": ["wav"], "youtube": True}) + "\n")
        elif cmd == "load":
            out.write(json.dumps({"event": "progress", "stage": "decode", "fraction": 0.5}) + "\n")
            out.write(json.dumps({"event": "progress", "stage": "nonsense", "fraction": 0.5}) + "\n")
            out.write("x" * 100 + "\n")   # garbage is ignored
            out.write(json.dumps({"id": rid, "ok": True, "duration": 3.5, "sample_rate": 22050,
                                  "audio_path": m.get("path", ""), "title": "T"}) + "\n")
        elif cmd == "play":
            out.write(json.dumps({"event": "position", "t": 1.25, "playing": True}) + "\n")
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
        elif cmd == "seek":
            out.write(json.dumps({"id": rid, "ok": False, "error": {"code": "bad_request", "message": "no"}}) + "\n")
        elif cmd == "youtube_search":
            out.write(json.dumps({"id": rid, "ok": True, "videos": [
                {"id": "abc", "title": "Song", "url": "https://www.youtube.com/watch?v=abcdefghijk", "channel": "C",
                 "duration_text": "3:00", "duration_seconds": 180}, {"bad": 1}]}) + "\n")
        elif cmd == "slow":
            time.sleep(5)
        elif cmd == "analyse":
            # a long job that keeps reporting progress for longer than the client's idle limit
            for i in range(8):
                time.sleep(0.1)
                out.write(json.dumps({"event": "progress", "stage": "analyse", "fraction": i / 8}) + "\n")
                out.flush()
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
        elif cmd in ("band", "melody_hang", "youtube_search_hang"):
            pass                                   # never answers, no progress
        elif cmd == "cancel":
            open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cancelled"), "a").write("x")
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
        elif cmd == "echo":
            seq += 1
            out.write(json.dumps({"id": rid, "ok": True, "seq": seq, "n": m.get("n")}) + "\n")
        elif cmd == "huge":
            out.write("x" * 5000 + "\n")
        elif cmd == "events":
            out.write(json.dumps({"event": "ended"}) + "\n")
            out.write(json.dumps({"event": "playback_error",
                                  "error": {"code": "no_audio_device", "message": "gone " * 200}}) + "\n")
            out.write(json.dumps({"event": "playback_error", "error": 7}) + "\n")
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
        elif cmd == "quit" and os.environ.get("FAKE_NO_EXIT"):
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
        elif cmd == "crash":
            out.flush()
            sys.exit(3)
        elif cmd == "quit":
            out.write(json.dumps({"id": rid, "ok": True}) + "\n")
            out.flush()
            sys.exit(0)
        out.flush()
''')


class EngineClientTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="chords-engine-test-")
        self.script = os.path.join(self.dir, "fake_engine.py")
        with open(self.script, "w") as f:
            f.write(FAKE)

    def client(self, **kw):
        from ui.core_bridge import EngineClient
        c = EngineClient([sys.executable, "-I", self.script], **kw)
        self.events = []
        c.events.listen(self.events.append)
        return c

    def test_requests_replies_and_events(self):
        async def go():
            from ui.core_bridge import EngineError, PositionEvent, ProgressEvent
            c = self.client()
            hello = await c.hello()
            self.assertEqual(hello.version, "0.1.0")
            loaded = await c.load_file("/x/a.wav", dest_dir=self.dir, max_seconds=60)
            self.assertEqual(loaded.duration, 3.5)
            self.assertEqual(loaded.title, "T")
            await asyncio.sleep(0.05)
            progress = [e for e in self.events if isinstance(e, ProgressEvent)]
            self.assertEqual(len(progress), 1)
            self.assertEqual(progress[0].stage.name, "decode")
            await c.play()
            await asyncio.sleep(0.05)
            self.assertTrue(any(isinstance(e, PositionEvent) and e.t == 1.25 for e in self.events))
            with self.assertRaises(EngineError) as err:
                await c.seek(1.0)
            self.assertEqual(err.exception.code, "bad_request")
            videos = await c.search_youtube("song")
            self.assertEqual([v.id for v in videos], ["abc"])
            with self.assertRaises(ValueError):
                await c.set_speed(2.0)
            c.dispose_sync()
            self.assertFalse(c.is_running)
        asyncio.run(go())

    def test_crash_fails_pending_and_restarts(self):
        async def go():
            from ui.core_bridge import EngineError, EngineExitedEvent
            c = self.client()
            await c.hello()
            with self.assertRaises(EngineError) as err:
                await c._request("crash")
            self.assertEqual(err.exception.code, "process_exited")
            await asyncio.sleep(0.05)
            self.assertTrue(any(isinstance(e, EngineExitedEvent) and e.code == 3 for e in self.events))
            hello = await c.hello()       # a new engine
            self.assertEqual(hello.version, "0.1.0")
            c.dispose_sync()
        asyncio.run(go())

    def test_timeout_and_spawn_failure(self):
        async def go():
            from ui.core_bridge import EngineClient, EngineError
            c = self.client(default_timeout=0.3)
            with self.assertRaises(EngineError) as err:
                await c._request("slow")
            self.assertEqual(err.exception.code, "timeout")
            c.dispose_sync()
            with self.assertRaises(EngineError) as err:
                await c.hello()
            self.assertEqual(err.exception.code, "disposed")
            bad = EngineClient([os.path.join(self.dir, "missing-engine")])
            with self.assertRaises(EngineError) as err:
                await bad.hello()
            self.assertEqual(err.exception.code, "spawn_failed")
        asyncio.run(go())

    def test_quit_is_no_crash(self):
        async def go():
            from ui.core_bridge import EngineExitedEvent
            c = self.client()
            await c.hello()
            await c.quit()
            await asyncio.sleep(0.1)
            self.assertFalse(any(isinstance(e, EngineExitedEvent) for e in self.events))
        asyncio.run(go())


class EngineClientReviewFixesTest(unittest.TestCase):
    """The review fixes: idle watchdog + cancel on timeout (CR H1), ended/playback_error (agy M1),
    byte cap / NaN / no leaks / stale lines / quit (agy M2), write order (CR L1), oversized reply (CR L2)."""

    setUp = EngineClientTest.setUp
    client = EngineClientTest.client

    def cancelled(self):
        return os.path.exists(os.path.join(self.dir, "cancelled"))

    def test_progress_keeps_a_long_job_alive(self):
        async def go():
            c = self.client(analyse_timeout=0.35)
            reply = await c._request("analyse", {}, c.analyse_timeout)   # runs 0.8 s, progress every 0.1 s
            self.assertTrue(reply["ok"])
            self.assertFalse(self.cancelled())
            c.dispose_sync()
        asyncio.run(go())

    def test_job_timeout_sends_cancel(self):
        async def go():
            from ui.core_bridge import EngineError
            c = self.client(analyse_timeout=0.3)
            with self.assertRaises(EngineError) as err:
                await c._request("band", {}, c.analyse_timeout)
            self.assertEqual(err.exception.code, "timeout")
            for _ in range(50):
                if self.cancelled():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(self.cancelled())
            self.assertEqual(c._pending, {})
            c.dispose_sync()
        asyncio.run(go())

    def test_search_timeout_does_not_cancel_the_job(self):
        async def go():
            from ui.core_bridge import EngineError
            c = self.client()
            with self.assertRaises(EngineError):
                await c._request("youtube_search_hang", {}, 0.2)
            await c.hello()                                   # anything written after it went through
            self.assertFalse(self.cancelled())
            c.dispose_sync()
        asyncio.run(go())

    def test_ended_and_playback_error_events(self):
        async def go():
            from ui.core_bridge import EndedEvent, PlaybackErrorEvent
            c = self.client()
            await c._request("events")
            await asyncio.sleep(0.05)
            self.assertTrue(any(isinstance(e, EndedEvent) for e in self.events))
            errors = [e for e in self.events if isinstance(e, PlaybackErrorEvent)]
            self.assertEqual(len(errors), 2)
            self.assertEqual(errors[0].code, "no_audio_device")
            self.assertLessEqual(len(errors[0].message), 500)
            self.assertEqual((errors[1].code, errors[1].message), ("playback_error", ""))
            c.dispose_sync()
        asyncio.run(go())

    def test_request_cap_counts_utf8_bytes_and_refuses_nan(self):
        async def go():
            from ui.core_bridge import EngineError
            c = self.client()
            with self.assertRaises(EngineError) as err:
                await c._request("echo", {"q": "é" * 33000})          # 33 000 chars, 66 000 bytes
            self.assertEqual(err.exception.code, "bad_request")
            with self.assertRaises(EngineError) as err:
                await c._request("echo", {"n": float("nan")})
            self.assertEqual(err.exception.code, "bad_request")
            with self.assertRaises(ValueError):
                await c.set_loop(1.0, float("inf"))
            self.assertEqual((await c._request("echo", {"q": "é" * 1000}))["seq"], 1)
            c.dispose_sync()
        asyncio.run(go())

    def test_cancelled_request_leaves_nothing_pending(self):
        async def go():
            c = self.client()
            await c.hello()
            task = asyncio.ensure_future(c._request("slow", {}, 10))
            await asyncio.sleep(0.1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(c._pending, {})
            self.assertEqual(c._pending_cmd, {})
            c.dispose_sync()
        asyncio.run(go())

    def test_requests_are_written_in_call_order(self):
        async def go():
            c = self.client()
            replies = await asyncio.gather(*(c._request("echo", {"n": i}) for i in range(60)))
            self.assertEqual([r["seq"] for r in replies], list(range(1, 61)))
            self.assertEqual([r["n"] for r in replies], list(range(60)))
            c.dispose_sync()
        asyncio.run(go())

    def test_oversized_reply_fails_the_request(self):
        async def go():
            from ui.core_bridge import EngineError
            c = self.client(max_line_chars=1000, default_timeout=5)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            with self.assertRaises(EngineError) as err:
                await c._request("huge")
            self.assertEqual(err.exception.code, "reply_too_large")
            self.assertLess(loop.time() - t0, 2)
            self.assertEqual((await c._request("echo"))["seq"], 1)    # the engine goes on
            c.dispose_sync()
        asyncio.run(go())

    def test_lines_of_a_replaced_engine_are_ignored(self):
        async def go():
            c = self.client()
            await c.hello()
            fut = asyncio.get_running_loop().create_future()
            c._pending[999] = fut
            c._on_line(object(), '{"id": 999, "ok": true}')
            self.assertFalse(fut.done())
            c._pending.pop(999)
            c.dispose_sync()
        asyncio.run(go())

    def test_quit_without_exit_still_reports_a_later_crash(self):
        async def go():
            c = self.client(environment=dict(os.environ, FAKE_NO_EXIT="1"))
            await c.hello()
            await c.quit()
            self.assertFalse(c._quitting)
            c.dispose_sync()
        asyncio.run(go())

    def test_reader_survives_a_closed_loop(self):
        import subprocess
        from ui.core_bridge import EngineClient

        class GoneLoop:
            def is_closed(self):
                return False

            def call_soon_threadsafe(self, *_a):
                raise RuntimeError("Event loop is closed")
        c = EngineClient([sys.executable])
        c._loop = GoneLoop()
        proc = subprocess.Popen([sys.executable, "-I", "-c", "print('{}'); print('{}')"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        c._reader(proc)                    # returns, and the process was waited for (no zombie)
        self.assertIsNotNone(proc.returncode)


class SyncEngineTest(unittest.TestCase):
    def test_blocking_calls_from_a_thread(self):
        async def go():
            from ui.core_bridge import SyncEngine

            class Async:
                async def analyse(self, capture=None):
                    await asyncio.sleep(0)
                    return f"analysed {capture}"
            sync = SyncEngine(Async(), asyncio.get_running_loop())
            self.assertEqual(await asyncio.to_thread(sync.analyse, capture="max"), "analysed max")
        asyncio.run(go())


class PidfileRequestTest(unittest.TestCase):
    def test_request_words_are_taken_once(self):
        from tests.ui_shell.helpers import TempHome
        with TempHome() as home:
            import pidfile
            path = os.path.join(os.environ["XDG_RUNTIME_DIR"], "chords-request")
            with open(path, "wb") as f:
                f.write(b"--page\0practice\0--last\0")
            os.chmod(path, 0o600)
            self.assertEqual(pidfile.take_request(), ["--page", "practice", "--last"])
            self.assertEqual(pidfile.take_request(), [])
            self.assertTrue(str(pidfile.status_file()).startswith(home.dir))
            # chords-toggle's writer (sourced: only its functions run, nothing is started)
            import subprocess
            toggle = os.path.join(os.path.dirname(pidfile.__file__), "chords-toggle")
            # $0 is "bash", not the script: sourcing defines the functions and never runs main
            subprocess.run(["bash", "-c", 'source "$1"; write_request "$(resolve_pid_file)" --page sheet "/a b.mp3"',
                            "bash", toggle], check=True, env=dict(os.environ))
            self.assertEqual(pidfile.take_request(), ["--page", "sheet", "/a b.mp3"])


if __name__ == "__main__":
    unittest.main()
