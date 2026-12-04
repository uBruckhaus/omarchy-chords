"""Tests for the 1.3.0 review round 2 (agy), window side: a stale tuner or rhythm start never stops a
newer session, an engine that died leaves no stop to send (no new engine started for it), imports
finishing after the window closed do nothing, and the Sheet export folder is private and never a
link. Temporary HOME only; no window needed."""
from __future__ import annotations

import asyncio
import os
import stat
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services
from tests.ui_shell.test_rhythm_review_r1_ui import _run
from tests.ui_shell.test_rhythm_page import RhythmEngine


class RoundTwoModelTests(unittest.TestCase):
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

    def test_a_stale_failed_tuner_start_does_not_stop_the_newer_session(self):
        from chords.engine import EngineError

        async def go():
            gate = asyncio.Event()

            class Eng(FakeEngine):
                n = 0

                async def tuner_start(self, *, a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None):
                    self._check("tuner_start", a4_hz=a4_hz, min_hz=min_hz, max_hz=max_hz)
                    Eng.n += 1
                    if Eng.n == 1:
                        await gate.wait()
                        raise EngineError("timeout", "slow")
            eng = Eng()
            m = self.model(eng)
            first = asyncio.ensure_future(m.start_tuner())
            for _ in range(10):
                await asyncio.sleep(0)
            await m.stop_tuner_session()
            await m.start_tuner()
            self.assertTrue(m.tuner_listening)
            mark = len(eng.calls)
            gate.set()
            await asyncio.wait_for(first, 2)
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertNotIn("tuner_stop", [c for c, _p in eng.calls[mark:]])
            self.assertTrue(m.tuner_listening)
            m.dispose()
        _run(go())

    def test_after_the_engine_died_leaving_the_tuner_sends_nothing(self):
        from chords.engine import EngineExitedEvent

        async def go():
            eng = FakeEngine()
            m = self.model(eng)
            await m.start_tuner()
            self.assertTrue(m.tuner_listening)
            eng.events.add(EngineExitedEvent(code=1))
            for _ in range(10):
                await asyncio.sleep(0)
            mark = len(eng.calls)
            await m.stop_tuner_session()
            self.assertNotIn("tuner_stop", [c for c, _p in eng.calls[mark:]])
            m.dispose()
        _run(go())

    def test_a_stale_rhythm_start_does_not_stop_the_newer_one(self):
        async def go():
            gate = asyncio.Event()

            class Eng(RhythmEngine):
                n = 0

                async def rhythm_start(self, **kw):
                    Eng.n += 1
                    if Eng.n == 1:
                        await gate.wait()
                    await super().rhythm_start(**kw)
            eng = Eng()
            m = self.model(eng)
            first = asyncio.ensure_future(m.start_rhythm())
            for _ in range(10):
                await asyncio.sleep(0)
            await m.stop_rhythm()
            await m.start_rhythm()
            self.assertTrue(m.rhythm_playing)
            mark = len(eng.calls)
            gate.set()
            await asyncio.wait_for(first, 2)
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertNotIn("rhythm_stop", [c for c, _p in eng.calls[mark:]])
            self.assertTrue(m.rhythm_playing)
            m.dispose()
        _run(go())

    def test_an_import_finishing_after_dispose_returns_nothing(self):
        from chords.rhythm import BUILT_IN_RHYTHM_PRESETS

        async def go():
            m = self.model(FakeEngine())
            lib = m.rhythm_library
            real = lib.import_presets

            def slow(items):
                import time
                time.sleep(0.2)
                return real(items)
            lib.import_presets = slow
            task = asyncio.ensure_future(m.import_rhythm_presets_async([BUILT_IN_RHYTHM_PRESETS[0]]))
            await asyncio.sleep(0.05)
            m.dispose()
            self.assertEqual(await asyncio.wait_for(task, 3), [])
        _run(go())

    def test_sheet_export_folder_is_private_and_never_a_link(self):
        m = self.model(FakeEngine())
        folder = m.services.export_dir
        # Existing 0o755 user directory is allowed and NOT silently chmodded (Marketplace rule 10a).
        os.makedirs(folder, mode=0o755)
        os.chmod(folder, 0o755)
        path = m.export(b"%PDF-1.4 test")
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertNotEqual(m.export(b"%PDF-1.4 again"), path)          # numbered, never over it
        # Group-writable export folder is refused with an actionable chmod 700 message and untouched.
        os.chmod(folder, 0o775)
        try:
            with self.assertRaises(PermissionError) as ctx:
                m.export(b"%PDF-1.4 shared")
            self.assertIn("chmod 700", str(ctx.exception))
            self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o775)
        finally:
            os.chmod(folder, 0o700)
        # Symlinked export folder is refused.
        real = os.path.join(self.home.dir, "elsewhere")
        os.mkdir(real)
        os.rename(folder, folder + ".old")
        os.symlink(real, folder)
        with self.assertRaises(OSError):
            m.export(b"%PDF-1.4 link")
        with self.assertRaises(OSError):
            m.export_notes(b"%PDF-1.4 link", "Guitar")
        self.assertEqual(os.listdir(real), [])
        m.dispose()

    def test_sheet_export_rolls_back_pdf_when_cho_fails(self):
        from unittest import mock
        from chords.files import write_new_private_at as real_write

        async def go():
            m = self.model(FakeEngine())
            await m.import_text("{title: Rollback Song}\n[G]Hello")
            folder = m.services.export_dir
            calls = []

            def flaky_write(dir_fd, filename, data):
                calls.append(filename)
                if filename.endswith(".cho"):
                    raise OSError(28, "No space left on device")
                return real_write(dir_fd, filename, data)

            with mock.patch("ui.model.core.write_new_private_at", side_effect=flaky_write):
                with self.assertRaises(OSError):
                    m.export(b"%PDF-1.4 rollback")
            self.assertEqual(calls, ["Rollback Song.pdf", "Rollback Song.cho"])
            # The PDF must have been rolled back via dir_fd + inode check.
            self.assertEqual(os.listdir(folder), [])
            m.dispose()

        _run(go())


if __name__ == "__main__":
    unittest.main()
