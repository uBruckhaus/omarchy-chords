"""1.4.16 (HANCORE Mediums 2 and 3, window side): a tuner stop stays pending (the tuner still on and
busy) until the engine confirms it, and a stop that fails ends the engine process before the state
clears; engine lines reach the loop through one drain callback at a time with rhythm ticks
coalesced (latest wins); live rhythm updates are coalesced to one request in flight. No window,
no display, temporary HOME only."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services


def _run(coro):
    return asyncio.run(coro)


async def _spin(n: int = 20):
    for _ in range(n):
        await asyncio.sleep(0)


class TunerStopTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, engine):
        from ui.model import ChordsModel
        m = ChordsModel(make_services(engine))
        m.on_open_page = lambda _p: None
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        return m

    def test_stop_stays_pending_until_the_engine_confirms(self):
        async def go():
            gate = asyncio.Event()

            class Eng(FakeEngine):
                async def tuner_stop(self):
                    self._check("tuner_stop")
                    await gate.wait()
            eng = Eng()
            m = self.model(eng)
            await m.start_tuner()
            self.assertTrue(m.tuner_listening)
            stop = asyncio.ensure_future(m.stop_tuner())
            await _spin()
            self.assertIn("tuner_stop", [c for c, _p in eng.calls])
            # not confirmed yet: the window still shows the tuner as on (and busy)
            self.assertTrue(m.tuner_listening)
            self.assertTrue(m.tuner_busy)
            self.assertTrue(m.tuner_stopping)
            # a second stop (leaving the page) waits for the same one, no second request
            second = asyncio.ensure_future(m.stop_tuner_session())
            await _spin()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_stop"), 1)
            # a start meanwhile does nothing (the stop is still on its way)
            await m.start_tuner()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 1)
            # tuner events while stopping never show a reading
            eng.emit_tuner(hz=110.0, midi=45, cents=1.0)
            self.assertIsNone(m.tuner_event)
            gate.set()
            await asyncio.wait_for(stop, 2)
            await asyncio.wait_for(second, 2)
            self.assertFalse(m.tuner_listening)
            self.assertFalse(m.tuner_busy)
            self.assertFalse(m.tuner_stopping)
            self.assertNotIn("kill", [c for c, _p in eng.calls])
            m.dispose()
        _run(go())

    def test_a_failed_stop_ends_the_engine_before_the_state_clears(self):
        from chords.engine import EngineError

        async def go():
            seen = {}

            class Eng(FakeEngine):
                def kill_process(self):
                    self.calls.append(("kill", {}))
                    seen["listening_at_kill"] = m.tuner_listening
                    return True
            eng = Eng()
            eng.fail["tuner_stop"] = EngineError("timeout", "no answer")
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            cmds = [c for c, _p in eng.calls]
            self.assertIn("kill", cmds[cmds.index("tuner_stop"):])
            self.assertTrue(seen["listening_at_kill"])       # the state was still "on" when it went
            self.assertFalse(m.tuner_listening)
            self.assertFalse(m.tuner_busy)
            self.assertTrue(any("audio engine stopped" in n.text for n in self.notices))
            m.dispose()
        _run(go())

    def test_a_failed_stop_without_kill_keeps_the_tuner_on(self):
        """1.4.17 (#16363 review): nothing confirmed the engine ended, so no exit is synthesized and
        the tuner stays on (tests/ui_shell/test_v1417_stop_unconfirmed.py has the details)."""
        from chords.engine import EngineError

        async def go():
            eng = FakeEngine()
            eng.fail["tuner_stop"] = EngineError("process_exited", "gone")
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            self.assertNotIn("dispose", [c for c, _p in eng.calls])
            self.assertIs(m._engine, eng)
            self.assertTrue(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_a_failed_start_stays_busy_until_its_stop_is_confirmed(self):
        from chords.engine import EngineError

        async def go():
            gate = asyncio.Event()

            class Eng(FakeEngine):
                async def tuner_stop(self):
                    self._check("tuner_stop")
                    await gate.wait()
            eng = Eng()
            eng.fail["tuner_start"] = EngineError("timeout", "slow")
            m = self.model(eng)
            start = asyncio.ensure_future(m.start_tuner())
            await _spin()
            self.assertIn("tuner_stop", [c for c, _p in eng.calls])
            self.assertFalse(start.done())
            self.assertTrue(m.tuner_busy)
            gate.set()
            await asyncio.wait_for(start, 2)
            self.assertFalse(m.tuner_busy)
            self.assertFalse(m.tuner_listening)
            self.assertIsNotNone(m.tuner_error)
            m.dispose()
        _run(go())

    def test_leaving_during_the_stop_after_a_failed_start_joins_it(self):
        """agy r1 (b): a stop_tuner while the failed start's own stop waits must join it, never send a
        second tuner_stop (the engine would answer that one before the microphone is closed)."""
        from chords.engine import EngineError

        async def go():
            gate = asyncio.Event()

            class Eng(FakeEngine):
                async def tuner_stop(self):
                    self._check("tuner_stop")
                    await gate.wait()
            eng = Eng()
            eng.fail["tuner_start"] = EngineError("timeout", "slow")
            m = self.model(eng)
            start = asyncio.ensure_future(m.start_tuner())
            await _spin()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_stop"), 1)
            leave = asyncio.ensure_future(m.stop_tuner_session())
            await _spin()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_stop"), 1)   # joined, no second one
            self.assertTrue(m.tuner_busy)                  # not off before the engine confirmed
            self.assertFalse(leave.done())
            gate.set()
            await asyncio.wait_for(leave, 2)
            await asyncio.wait_for(start, 2)
            await _spin()
            self.assertFalse(m.tuner_busy)
            self.assertFalse(m.tuner_stopping)
            self.assertFalse(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_a_failed_stop_after_a_failed_start_ends_the_engine(self):
        from chords.engine import EngineError

        async def go():
            class Eng(FakeEngine):
                def kill_process(self):
                    self.calls.append(("kill", {}))
                    return True
            eng = Eng()
            eng.fail["tuner_start"] = EngineError("timeout", "slow")
            eng.fail["tuner_stop"] = EngineError("timeout", "no answer")
            m = self.model(eng)
            await m.start_tuner()
            await _spin()
            cmds = [c for c, _p in eng.calls]
            self.assertIn("kill", cmds[cmds.index("tuner_stop"):])
            self.assertFalse(m.tuner_busy)
            m.dispose()
        _run(go())


class TunerSettersDuringStopTests(unittest.TestCase):
    """agy (Maprisma port): a tuner setter during a pending stop must never restart (reopen) the
    microphone the user just stopped; it only stores the value."""

    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def gated(self):
        gate = asyncio.Event()

        class Eng(FakeEngine):
            async def tuner_stop(self):
                self._check("tuner_stop")
                await gate.wait()
        eng = Eng()
        from ui.model import ChordsModel
        m = ChordsModel(make_services(eng))
        m.on_open_page = lambda _p: None
        return m, eng, gate

    def test_setters_during_a_pending_stop_store_and_never_restart(self):
        async def go():
            from ui import core_bridge as core
            m, eng, gate = self.gated()
            await m.start_tuner()
            stop = asyncio.ensure_future(m.stop_tuner())
            await _spin()
            self.assertTrue(m.tuner_stopping)
            m.set_tuner_a4_hz(442)
            m.set_tuner_chromatic(True)
            m.set_tuner_locked_string(0)                   # leaves chromatic: also a restart path
            bass = core.TunerInstrument.parse("bass")
            m.set_tuner_instrument(bass)
            other = [p for p in core.presets_for(bass) if p.id != m.tuner_preset.id] \
                if hasattr(core, "presets_for") else []
            if other:
                m.set_tuner_preset(other[0])
            await _spin()
            gate.set()
            await asyncio.wait_for(stop, 2)
            await _spin(60)
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 1)   # never reopened
            self.assertFalse(m.tuner_listening)
            self.assertFalse(m.tuner_busy)
            self.assertEqual(m.tuner_a4_hz, 442)              # the values are kept
            self.assertEqual(m.tuner_instrument, bass)
            m.dispose()
        _run(go())

    def test_a_restart_scheduled_before_the_users_stop_does_not_reopen(self):
        async def go():
            m, eng, gate = self.gated()
            gate.set()
            await m.start_tuner()
            m.set_tuner_a4_hz(445)                         # schedules a restart (listening)
            await m.stop_tuner()                           # the user stops before it ran
            await _spin(60)
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 1)
            self.assertFalse(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_a_setter_while_listening_still_restarts_with_the_new_value(self):
        async def go():
            m, eng, gate = self.gated()
            gate.set()
            await m.start_tuner()
            m.set_tuner_a4_hz(445)
            await _spin(60)
            starts = [p for c, p in eng.calls if c == "tuner_start"]
            self.assertEqual(len(starts), 2)
            self.assertEqual(starts[-1]["a4_hz"], 445.0)
            self.assertTrue(m.tuner_listening)
            m.dispose()
        _run(go())


class RhythmUpdateCoalesceTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_live_updates_keep_one_request_in_flight_and_send_the_latest_values(self):
        async def go():
            gate = asyncio.Event()

            class Eng(FakeEngine):
                async def rhythm_update(self, **kw):
                    self.calls.append(("rhythm_update", kw))
                    await gate.wait()
                    return True
            eng = Eng()
            from ui.model import ChordsModel
            m = ChordsModel(make_services(eng))
            m.on_open_page = lambda _p: None
            self.assertIsNotNone(m.active_rhythm)
            m.rhythm_playing = True
            for i in range(30):
                m.set_rhythm_bpm(80 + i)
                m.set_rhythm_swing(0.01 * (i % 5))
            await _spin(40)
            updates = [p for c, p in eng.calls if c == "rhythm_update"]
            self.assertEqual(len(updates), 1)                  # one in flight, the rest pending
            gate.set()
            await _spin(40)
            updates = [p for c, p in eng.calls if c == "rhythm_update"]
            self.assertEqual(len(updates), 2)                  # the pending parts in one request
            self.assertEqual(updates[-1]["bpm"], 109.0)        # the latest value
            self.assertIsNotNone(updates[-1]["swing"])
            m.dispose()
        _run(go())


FAKE = textwrap.dedent(r'''
    import json, sys
    for line in sys.stdin:
        m = json.loads(line)
        rid, cmd = m.get("id"), m.get("cmd")
        out = sys.stdout
        if cmd == "ticks":
            for i in range(1, 301):
                out.write(json.dumps({"event": "rhythm_tick", "playing": True, "counting_in": False,
                                      "bar": i, "beat": 1, "step": 0, "step_progress": 0.5, "bpm": 100}) + "\n")
            out.write(json.dumps({"event": "rhythm_stopped", "reason": "stopped"}) + "\n")
            out.write(json.dumps({"event": "rhythm_tick", "playing": False, "counting_in": False,
                                  "bar": 999, "beat": 1, "step": 0, "step_progress": 0.0, "bpm": 100}) + "\n")
            out.write(json.dumps({"id": rid, "ok": True, "note": "rhythm_tick in a reply"}) + "\n")
        elif cmd == "tuner_stop":
            pass                                   # never confirms
        elif cmd == "hello":
            out.write(json.dumps({"id": rid, "ok": True, "version": "0.1.0", "formats": [], "youtube": False}) + "\n")
        out.flush()
''')


class EngineLinesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="chords-v1416-")
        self.script = os.path.join(self.dir, "fake_engine.py")
        with open(self.script, "w") as f:
            f.write(FAKE)

    def client(self, **kw):
        from ui.core_bridge import EngineClient
        return EngineClient([sys.executable, "-I", self.script], **kw)

    def test_ticks_are_coalesced_and_one_callback_waits_on_a_busy_loop(self):
        async def go():
            from ui.core_bridge import RhythmStoppedEvent, RhythmTickEvent
            c = self.client()
            got = []
            c.events.listen(got.append)
            loop = asyncio.get_running_loop()
            posts = []
            real = loop.call_soon_threadsafe

            def counting(fn, *args):
                posts.append(fn)
                return real(fn, *args)
            loop.call_soon_threadsafe = counting
            try:
                req = asyncio.ensure_future(c._request("ticks"))
                await _spin(3)
                time.sleep(0.6)                     # the loop is busy while all lines arrive
                self.assertLessEqual(len(posts), 2)  # not one callback per line
                reply = await asyncio.wait_for(req, 3)
            finally:
                loop.call_soon_threadsafe = real
                c.dispose_sync()
            self.assertTrue(reply["ok"])            # a reply naming rhythm_tick is never dropped
            ticks = [e for e in got if isinstance(e, RhythmTickEvent)]
            kinds = [type(e).__name__ for e in got]
            # the tick run collapsed to its latest value, still before the stop; the tick after
            # the stop stays after it
            self.assertEqual(kinds, ["RhythmTickEvent", "RhythmStoppedEvent", "RhythmTickEvent"])
            self.assertEqual(ticks[0].bar, 300)
            self.assertEqual(ticks[1].bar, 999)
            self.assertTrue(any(isinstance(e, RhythmStoppedEvent) for e in got))
        _run(go())

    def test_tuner_stop_is_bounded_and_kill_process_ends_the_engine(self):
        async def go():
            from ui.core_bridge import EngineError, EngineExitedEvent
            c = self.client(default_timeout=10.0)
            got = []
            c.events.listen(got.append)
            c.TUNER_STOP_TIMEOUT = 0.3
            await c.hello()
            t0 = time.monotonic()
            with self.assertRaises(EngineError) as err:
                await c.tuner_stop()
            self.assertEqual(err.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 3.0)
            proc = c._proc
            self.assertTrue(c.kill_process())
            self.assertIsNotNone(proc.poll())        # the process is gone (the microphone with it)
            for _ in range(100):
                if any(isinstance(e, EngineExitedEvent) for e in got):
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(any(isinstance(e, EngineExitedEvent) for e in got))
            self.assertFalse(c.is_disposed)
            await c.hello()                          # the next request starts a new engine
            self.assertIsNot(c._proc, proc)
            c.dispose_sync()
        _run(go())


if __name__ == "__main__":
    unittest.main()
