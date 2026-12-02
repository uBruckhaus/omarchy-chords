"""1.4.4 Low: exports write in their own small thread pool (ui/export_worker.py), not asyncio's shared
default one. A hung export folder blocks at most MAX_WRITERS export threads; other off-loop work
still runs, and another export is refused at once with a notice instead of queueing behind them."""
from __future__ import annotations

import asyncio
import threading
import unittest
from unittest import mock

from tests.ui_sheet.helpers import SHEET_TEXT, GLibLoop, TempHome, add_sheet, make_model


class ExportPoolTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        from chords import i18n
        i18n.configure_language("en")
        self.model, self.services = make_model()
        self.notices = []
        self.model.notices.listen(lambda n: self.notices.append(getattr(n, "text", n)))

    def tearDown(self):
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open_sheet(self):
        entry = add_sheet(self.services.library, SHEET_TEXT)
        self.loop.run(self.model.open(entry.id))

    def test_writes_run_in_the_export_pool(self):
        from ui import export_worker
        names = []

        def write():
            names.append(threading.current_thread().name)
            return "ok"
        task = export_worker.write_off_loop(write, lambda r: r, lambda e: e)
        self.assertEqual(self.loop.run(task), "ok")
        self.assertTrue(names[0].startswith("chords-export"), names)
        self.assertFalse(export_worker.busy())

    def test_hung_folder_refuses_more_exports_and_leaves_other_work_alone(self):
        from ui import export_worker
        from ui.pdf_export import export_sheet
        self.open_sheet()
        release = threading.Event()
        started = threading.Semaphore(0)
        import ui.model as um
        real = um.core.open_export_folder

        def stuck(folder):
            started.release()
            release.wait(10)          # a hung network folder
            return real(folder)
        try:
            with mock.patch("ui.model.core.open_export_folder", side_effect=stuck):
                first = export_sheet(self.model)
                second = export_sheet(self.model)
                for _ in range(export_worker.MAX_WRITERS):
                    self.loop.run(asyncio.to_thread(started.acquire, True, 5))
                self.assertTrue(export_worker.busy())
                # other off-loop work (asyncio's default pool) is not stuck behind the exports
                self.assertEqual(self.loop.run(asyncio.wait_for(asyncio.to_thread(lambda: 7), 5)), 7)
                calls = []
                third = export_worker.write_off_loop(lambda: calls.append(1), lambda r: "done",
                                                     lambda e: e)
                refused = self.loop.run(asyncio.wait_for(third, 5))
                self.assertIsInstance(refused, export_worker.ExportBusy)
                self.assertEqual(calls, [])
                # the sheet export itself says so in a notice and resolves None, quickly
                self.assertIsNone(self.loop.run(asyncio.wait_for(export_sheet(self.model), 5)))
                self.assertTrue(any("Another export is still being written" in t for t in self.notices),
                                self.notices)
                self.assertFalse(first.done() or second.done())
        finally:
            release.set()
        self.assertIsNotNone(self.loop.run(first))
        self.assertIsNotNone(self.loop.run(second))
        self.assertFalse(export_worker.busy())
        self.assertIsNotNone(self.loop.run(export_sheet(self.model)))     # works again

    def test_a_failing_write_frees_its_slot(self):
        from ui import export_worker

        def boom():
            raise OSError("disk full")
        for _ in range(export_worker.MAX_WRITERS + 2):
            got = self.loop.run(export_worker.write_off_loop(boom, lambda r: r, lambda e: e))
            self.assertIsInstance(got, OSError)
        self.assertFalse(export_worker.busy())


if __name__ == "__main__":
    unittest.main()
