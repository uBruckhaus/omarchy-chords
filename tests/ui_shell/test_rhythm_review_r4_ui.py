"""1.3.2 (agy round 4): the last stop paths go through the live engine too: the recording's cancel
right after it started, the recording's stop, and Practice's pause never start a new engine process
for an engine that ended. Temporary HOME only."""
from __future__ import annotations

import asyncio
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services, settle
from tests.ui_shell.test_rhythm_review_r1_ui import _run


class SwitchableEngine(FakeEngine):
    """A FakeEngine whose process can 'end' (EngineClient.is_running turns False)."""

    def __init__(self):
        super().__init__()
        self.alive = True

    @property
    def is_running(self) -> bool:
        return self.alive


class LastStopPathsTests(unittest.TestCase):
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
        self.notes = []
        m.notices.listen(lambda n: self.notes.append(n.text))
        return m

    def calls(self, eng):
        return [c for c, _p in eng.calls]

    def test_cancel_during_capture_start_skips_an_engine_that_ended(self):
        for alive_after_start in (True, False):
            async def go():
                class Eng(SwitchableEngine):
                    async def capture_start(self, **kw):
                        self._check("capture_start")
                        m.job.cancelled = True         # Cancel pressed while the recording started
                        self.alive = alive_after_start
                eng = Eng()
                m = self.model(eng)
                await m.start_listening()
                await settle(20)
                self.assertEqual("capture_cancel" in self.calls(eng), alive_after_start)
                m.dispose()
            _run(go())

    def test_stop_listening_on_an_engine_that_ended_sends_nothing(self):
        async def go():
            eng = SwitchableEngine()
            m = self.model(eng)
            await m.start_listening()
            self.assertTrue(m.job.started)
            eng.alive = False                           # the process ended, its event not seen yet
            mark = len(eng.calls)
            await m.stop_listening()
            await settle(40)
            self.assertNotIn("capture_stop", self.calls(eng)[mark:])
            self.assertIsNone(m.job)
            self.assertEqual(m.library.list(), [])
            m.dispose()
        _run(go())

    def test_practice_pause_skips_an_engine_that_ended(self):
        from ui.model import PracticeController

        async def go():
            for alive in (True, False):
                eng = SwitchableEngine()
                m = self.model(eng)
                m._engine = eng
                p = PracticeController(model=m, speed=1.0, strum="")
                p.has_audio = True
                p.playing = True
                eng.alive = alive
                await p.pause()
                await settle(5)
                self.assertFalse(p.playing)
                self.assertEqual("pause" in self.calls(eng), alive)
                self.assertIsNone(p.error)
                p.dispose()
                m.dispose()
        _run(go())


if __name__ == "__main__":
    unittest.main()
