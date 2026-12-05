"""1.4.17 (#16363 review, Medium on 9937d34): when the engine neither confirms `tuner_stop` nor is
confirmed gone after the kill, the window never says the microphone is off. No exit is synthesized,
the tuner stays on (`tuner_listening`) with an error, and a new start is blocked. Only a confirmed stop,
the engine closing the microphone itself, or a real (reaped) engine exit clears it. No window, no
display, temporary HOME only."""
from __future__ import annotations

import asyncio
import subprocess
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services

STUCK = "Could not stop the microphone: the engine did not exit. Close Chords to end it."


def _run(coro):
    return asyncio.run(coro)


async def _spin(n: int = 20):
    for _ in range(n):
        await asyncio.sleep(0)


class StuckEngine(FakeEngine):
    """`tuner_stop` times out and the kill is not confirmed (`kill_result`: False, or an exception)."""

    def __init__(self, kill_result=False):
        super().__init__()
        from chords.engine import EngineError
        self.fail["tuner_stop"] = EngineError("timeout", "no answer")
        self.kill_result = kill_result

    def kill_process(self):
        self.calls.append(("kill", {}))
        if isinstance(self.kill_result, BaseException):
            raise self.kill_result
        return self.kill_result


class NoKillEngine(FakeEngine):
    """A stand-in without `kill_process`: nothing can confirm that it ended."""

    def __init__(self):
        super().__init__()
        from chords.engine import EngineError
        self.fail["tuner_stop"] = EngineError("timeout", "no answer")


class UnconfirmedStopTests(unittest.TestCase):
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
        self.exits = []
        orig = m._engine_event

        def spy(e):
            if type(e).__name__ == "EngineExitedEvent":
                self.exits.append(e)
            orig(e)
        m._engine_event = spy
        return m

    def assert_stuck_on(self, m, eng):
        self.assertTrue(m.tuner_listening)                 # the microphone indicator stays on
        self.assertFalse(m.tuner_stopping)
        self.assertFalse(m.tuner_busy)                     # the user can try "Stop listening" again
        self.assertEqual(m.tuner_error, STUCK)
        self.assertEqual(self.exits, [])                   # no synthesized EngineExitedEvent
        self.assertIs(m._engine, eng)                      # the engine is not dropped
        self.assertNotIn("dispose", [c for c, _p in eng.calls])
        self.assertFalse(any("audio engine stopped" in n.text for n in self.notices))
        self.assertTrue(m.tuner_mic_stuck)
        # a toast on every page (and a desktop notification while the window is hidden)
        self.assertEqual([n.text for n in self.notices].count(STUCK), 1)

    def stop_unconfirmed(self, eng):
        async def go():
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            self.assertIn("tuner_stop", [c for c, _p in eng.calls])
            self.assert_stuck_on(m, eng)
            # a new start is blocked: no second tuner_start while the microphone may be open
            await m.start_tuner()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 1)
            self.assertTrue(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_kill_not_confirmed_keeps_the_tuner_on(self):
        self.stop_unconfirmed(StuckEngine(kill_result=False))

    def test_kill_raising_keeps_the_tuner_on(self):
        self.stop_unconfirmed(StuckEngine(kill_result=OSError("EPERM")))

    def test_kill_returning_none_is_not_a_confirmation(self):
        self.stop_unconfirmed(StuckEngine(kill_result=None))

    def test_engine_without_kill_keeps_the_tuner_on(self):
        self.stop_unconfirmed(NoKillEngine())

    def test_a_real_engine_exit_clears_it_and_allows_a_start(self):
        async def go():
            from ui.core_bridge import EngineExitedEvent
            eng = StuckEngine()
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            self.assertTrue(m.tuner_listening)
            eng.events.add(EngineExitedEvent(code=-9))     # the reader thread reaped the process
            await _spin()
            self.assertFalse(m.tuner_listening)
            del eng.fail["tuner_stop"]
            await m.start_tuner()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 2)
            self.assertTrue(m.tuner_listening)
            self.assertIsNone(m.tuner_error)
            m.dispose()
        _run(go())

    def test_a_confirmed_second_stop_clears_it(self):
        async def go():
            eng = StuckEngine()
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            self.assertTrue(m.tuner_listening)
            del eng.fail["tuner_stop"]                     # the engine answers this time
            await m.stop_tuner()
            self.assertFalse(m.tuner_listening)
            self.assertFalse(m.tuner_busy)
            self.assertIsNone(m.tuner_error)
            await m.start_tuner()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 2)
            m.dispose()
        _run(go())

    def test_the_engine_closing_the_microphone_clears_it(self):
        async def go():
            eng = StuckEngine()
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            self.assertTrue(m.tuner_listening)
            eng.emit_tuner_stopped()
            await _spin()
            self.assertFalse(m.tuner_listening)
            del eng.fail["tuner_stop"]
            await m.start_tuner()
            self.assertEqual([c for c, _p in eng.calls].count("tuner_start"), 2)
            m.dispose()
        _run(go())

    def test_a_failed_start_whose_stop_is_unconfirmed_shows_the_tuner_on(self):
        async def go():
            from chords.engine import EngineError
            eng = StuckEngine()
            eng.fail["tuner_start"] = EngineError("timeout", "slow")
            m = self.model(eng)
            await m.start_tuner()
            await _spin()
            self.assert_stuck_on(m, eng)
            m.dispose()
        _run(go())

    def test_a_setting_change_while_stuck_does_not_restart(self):
        async def go():
            eng = StuckEngine()
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            m.set_tuner_a4_hz(442)
            await _spin(60)
            cmds = [c for c, _p in eng.calls]
            self.assertEqual(cmds.count("tuner_stop"), 1)
            self.assertEqual(cmds.count("tuner_start"), 1)
            self.assert_stuck_on(m, eng)
            m.dispose()
        _run(go())

    def test_start_rechecks_after_waiting_for_a_stop_that_ends_unconfirmed(self):
        """agy r1 Low: a stop in flight that ends unconfirmed while start_tuner() waits for it."""
        async def go():
            eng = StuckEngine()
            m = self.model(eng)
            gate = asyncio.Event()

            async def pending_stop():
                await gate.wait()
                m._end_engine_for_tuner(eng)
            m._tuner_stop_task = asyncio.ensure_future(pending_stop())
            start = asyncio.ensure_future(m.start_tuner())
            await _spin()
            gate.set()
            await asyncio.wait_for(start, 2)
            self.assertNotIn("tuner_start", [c for c, _p in eng.calls])
            self.assertTrue(m.tuner_listening)
            self.assertFalse(m.tuner_busy)
            self.assertEqual(m.tuner_error, STUCK)
            m.dispose()
        _run(go())

    def test_a_reference_tone_while_stuck_keeps_the_error(self):
        """agy r1 Low: a reference tone never wipes the stuck error (and is not sent to that engine)."""
        async def go():
            eng = StuckEngine()
            m = self.model(eng)
            await m.start_tuner()
            await m.stop_tuner()
            await m.play_tuner_string(0)
            self.assertEqual(m.tuner_error, STUCK)
            self.assertNotIn("play_tone", [c for c, _p in eng.calls])
            self.assertTrue(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_stuck_message_is_translated_in_every_language(self):
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[2] / "translations"
        for code in ("de", "fr", "es", "it", "pt", "nl", "pl"):
            catalog = json.loads((root / f"{code}.json").read_text(encoding="utf-8"))
            self.assertIn(STUCK, catalog, code)
            self.assertNotEqual(catalog[STUCK], STUCK, code)


class AppWiringTests(unittest.TestCase):
    """ui/app.py (GTK, so read as source, never imported): while the stop is unconfirmed, every
    close (window close, Ctrl+W, Esc, the bar icon) quits the app for real, so `dispose_sync` ends the
    engine, and the bar status shows the microphone as in use."""

    @staticmethod
    def function_source(name):
        import ast
        from pathlib import Path
        path = Path(__file__).resolve().parents[2] / "ui" / "app.py"
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(text, node)
        raise AssertionError(name)

    def test_hide_window_quits_while_stuck(self):
        src = self.function_source("hide_window")
        self.assertIn("tuner_mic_stuck", src)
        self.assertIn("self.quit_app()", src)
        # before the window is hidden or the pages are reset
        self.assertLess(src.index("tuner_mic_stuck"), src.index("reset_for_close"))

    def test_status_shows_the_microphone(self):
        src = self.function_source("write_status")
        self.assertIn('"microphone": bool(m and m.microphone_active)', src)

    def test_bar_icon_shows_the_microphone_in_every_language(self):
        import re
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        bar = (root / "BarWidget.qml").read_text(encoding="utf-8")
        self.assertIn("root.microphone = on && data.microphone === true", bar)
        self.assertIn('root.microphone ? root.t("microphone")', bar)
        self.assertRegex(bar, r"active: .*root\.live && \(.*root\.microphone")
        js = (root / "I18n.js").read_text(encoding="utf-8")
        for code in ("en", "de", "fr", "es", "it", "pt", "nl", "pl"):
            table = re.search(r"\n  %s: \{(.*?)\" \}" % code, js, re.S)
            self.assertIsNotNone(table, code)
            self.assertIn("microphone: ", table.group(1), code)

    def test_quit_disposes_the_engine(self):
        self.assertIn("self.model.dispose()", self.function_source("do_shutdown"))


class MicrophoneActiveTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_microphone_active_while_listening_or_stuck(self):
        async def go():
            from ui.model import ChordsModel
            eng = StuckEngine()
            m = ChordsModel(make_services(eng))
            m.on_open_page = lambda _p: None
            self.assertFalse(m.microphone_active)
            await m.start_tuner()
            self.assertTrue(m.microphone_active)
            await m.stop_tuner()
            self.assertTrue(m.microphone_active)          # stuck: still in use
            m.dispose()
        _run(go())


class KillProcessConfirmationTests(unittest.TestCase):
    """`EngineClient.kill_process` is True only for a reaped process (or none ever started)."""

    def client(self):
        from ui.core_bridge import EngineClient
        return EngineClient(["/nonexistent-chords-engine"])

    def test_a_process_that_does_not_end_is_not_confirmed(self):
        c = self.client()

        class Proc:
            def kill(self):
                pass

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("engine", timeout)
        c._proc = Proc()
        self.assertFalse(c.kill_process(wait=0.01))

    def test_after_dispose_nothing_is_confirmed(self):
        # dispose_sync drops `_proc` before its TERM/KILL may have reaped it
        c = self.client()
        c._disposed = True
        self.assertFalse(c.kill_process())


if __name__ == "__main__":
    unittest.main()
