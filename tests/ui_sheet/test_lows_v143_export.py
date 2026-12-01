"""1.4.3 Low: exports write off the GTK main loop. Export PDF (+ .cho), Notes PDF, Library › Rhythms ›
Export JSON and the Rhythm page's Export write in a worker thread; the loop keeps running while the
disk is stuck, and the notice comes back on the loop."""
from __future__ import annotations

import asyncio
import os
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.ui_sheet.helpers import SHEET_TEXT, GLibLoop, TempHome, add_sheet, make_model


class ExportOffLoopTest(unittest.TestCase):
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

    def test_sheet_export_writes_in_a_worker_thread(self):
        import ui.model as um
        from ui.pdf_export import export_sheet
        self.open_sheet()
        threads = []
        real = um.core.write_new_private_at

        def spy(dir_fd, name, data):
            threads.append(threading.current_thread() is threading.main_thread())
            return real(dir_fd, name, data)
        with mock.patch("ui.model.core.write_new_private_at", side_effect=spy):
            task = export_sheet(self.model)
            self.assertIsInstance(task, asyncio.Task)
            path = self.loop.run(task)
        self.assertTrue(path.endswith("Easy Song.pdf"))
        self.assertEqual(threads, [False, False])          # the .pdf and the .cho, never on the loop
        self.assertTrue(any("Easy Song.pdf" in t for t in self.notices), self.notices)

    def test_loop_keeps_running_while_the_disk_is_stuck(self):
        from ui.pdf_export import export_sheet
        self.open_sheet()
        release = threading.Event()
        import ui.model as um
        real = um.core.open_export_folder

        def stuck(folder):
            release.wait(10)          # a hung network folder
            return real(folder)
        ticks = []

        async def tick():
            for _ in range(5):
                ticks.append(1)
                await asyncio.sleep(0.01)
        with mock.patch("ui.model.core.open_export_folder", side_effect=stuck):
            task = export_sheet(self.model)
            self.loop.run(tick())                     # the loop runs while the write waits
            self.assertEqual(len(ticks), 5)
            self.assertFalse(task.done())
            release.set()
            self.assertIsNotNone(self.loop.run(task))

    def test_failed_export_says_so_on_the_loop(self):
        from ui.pdf_export import export_sheet
        self.open_sheet()
        folder = self.services.export_dir
        os.makedirs(os.path.dirname(folder), exist_ok=True)
        elsewhere = os.path.join(self.home.dir, "elsewhere")
        os.mkdir(elsewhere)
        os.symlink(elsewhere, folder)                  # hostile: the export folder is a link
        self.assertIsNone(self.loop.run(export_sheet(self.model)))
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertTrue(any(t.startswith("The PDF could not be saved") for t in self.notices), self.notices)

    def test_nothing_open_resolves_none(self):
        from ui.pdf_export import export_sheet
        self.assertIsNone(self.loop.run(export_sheet(self.model)))

    def test_notes_writer_is_plain_file_work(self):
        """The Notes PDF writer reads the title when it is made, not in the worker."""
        self.open_sheet()
        write = self.model.export_notes_writer(b"%PDF-1.4 n", "Lead line")
        self.model.current = None                      # the song closes before the worker runs
        path = self.loop.run(asyncio.to_thread(write))
        self.assertEqual(os.path.basename(path), "Easy Song – Lead line.pdf")

    def test_rhythm_exports_write_in_a_worker_thread(self):
        from chords.rhythm import BUILT_IN_RHYTHM_PRESETS
        import ui.library_page as lp
        import ui.rhythm_page as rp
        preset = BUILT_IN_RHYTHM_PRESETS[0]
        fake = SimpleNamespace(model=self.model)
        seen = []
        real_lib, real_page = lp.export_rhythm_file, rp.write_export_file

        def lib_spy(*a):
            seen.append(threading.current_thread() is threading.main_thread())
            return real_lib(*a)

        def page_spy(*a):
            seen.append(threading.current_thread() is threading.main_thread())
            return real_page(*a)
        out = os.path.join(self.home.dir, "g.rhythm.json")
        with mock.patch.object(lp, "export_rhythm_file", side_effect=lib_spy), \
                mock.patch.object(rp, "write_export_file", side_effect=page_spy):
            dest = self.loop.run(lp.LibraryPage.export_rhythm(fake, preset))
            ok = self.loop.run(rp.RhythmPage.export_to_path(fake, out, preset))
        self.assertTrue(dest.endswith(".rhythm.json"))
        self.assertTrue(ok)
        self.assertEqual(seen, [False, False])
        # hostile target: a FIFO is refused in the worker, the loop never blocks, the notice says so
        fifo = os.path.join(self.home.dir, "pipe.rhythm.json")
        os.mkfifo(fifo)
        self.assertFalse(self.loop.run(asyncio.wait_for(rp.RhythmPage.export_to_path(fake, fifo, preset), 5)))
        self.assertEqual(self.notices[-1], "Could not export the rhythm preset.")


if __name__ == "__main__":
    unittest.main()
