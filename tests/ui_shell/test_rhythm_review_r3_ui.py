"""1.3.1 (agy round 3): a stop, cancel or pause never starts an engine process just to stop
something: stop_tone only for a tone that plays, and none of tuner_stop, stop_tone, rhythm_stop,
cancel or pause goes to an engine whose process is not running. Temporary HOME only."""
from __future__ import annotations

import asyncio
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services
from tests.ui_shell.test_rhythm_page import RhythmEngine
from tests.ui_shell.test_rhythm_review_r1_ui import _run

STOPS = {"tuner_stop", "stop_tone", "rhythm_stop", "cancel", "capture_cancel", "pause"}


class DeadEngine(RhythmEngine):
    """An engine client whose process ended (EngineClient.is_running is False)."""
    is_running = False


class NoEngineRestartForAStopTests(unittest.TestCase):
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
        return m

    def test_stop_tone_only_for_a_tone_that_plays(self):
        async def go():
            eng = FakeEngine()
            m = self.model(eng)
            await m.start_tuner()                       # the engine runs now
            await m.stop_tuner_tone()                   # no tone plays
            self.assertNotIn("stop_tone", [c for c, _p in eng.calls])
            await m.play_tuner_string(0, duration=0.5)
            await m.stop_tuner_tone()
            self.assertIn("stop_tone", [c for c, _p in eng.calls])
            m.dispose()
        _run(go())

    def test_nothing_is_sent_to_an_engine_that_is_not_running(self):
        async def go():
            eng = DeadEngine()
            m = self.model(eng)
            m._engine = eng                              # made earlier, its process gone since
            m.tuner_listening = True
            m._tuner_mic_maybe_open = True
            m.tuner_playing_string = 0
            m.rhythm_playing = True
            await m.stop_tuner_session()
            await m.stop_rhythm()
            m._send_tuner_stop()
            m._melody_task = asyncio.ensure_future(asyncio.sleep(0))   # a melody job to cancel
            await m._stop_melody()
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertEqual([c for c, _p in eng.calls if c in STOPS], [])
            m.dispose()
        _run(go())

    def test_no_engine_is_made_just_to_stop(self):
        async def go():
            made = []
            eng = RhythmEngine()
            m = self.model(eng)
            real = m.services.engine_factory
            m.services.engine_factory = lambda: (made.append(1), real())[1]
            m.tuner_playing_string = 0
            m.rhythm_playing = True
            m.tuner_listening = True
            await m.stop_tuner_session()
            await m.stop_rhythm()
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertEqual(made, [])
            self.assertIsNone(m._engine)
            m.dispose()
        _run(go())


if __name__ == "__main__":
    unittest.main()
