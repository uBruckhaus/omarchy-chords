"""Fix round 3 of the 1.2.0 review (agy on a13d345): the Library list in memory follows changes made
from outside (chords-core, Maprisma Chords on the same library) when the window comes back (focus,
shown again, a second start), throttled and never during an import; a row of a song deleted outside
goes on any action and never opens or exports the song open before (or a deleted one still in memory);
category_not_found in words. Model tests run without a display; window tests on a private
gtk4-broadwayd."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.ui_shell.helpers import ROOT, TempHome, make_services
from tests.ui_shell import test_library_groups as groups
from tests.ui_shell.test_library_groups import DISPLAY, add_songs, run

NO_LONGER = "This song is no longer in the library. It may have been deleted elsewhere."


def cli(lib, *words):
    """chords-core on the same library folder, as a separate process (as from a terminal)."""
    r = subprocess.run([sys.executable, "-I", str(ROOT / "chords" / "cli.py"), *words, "--library-dir", lib.root_dir],
                       capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def outside(lib):
    """Another SongLibrary on the same folder (Maprisma Chords, the CLI)."""
    from chords.library import SongLibrary
    return SongLibrary(lib.root_dir)


class ModelCacheR3Test(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self):
        from ui.model import ChordsModel
        self.services = make_services()
        m = ChordsModel(self.services)
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n.text))
        return m

    def ids(self, m):
        return [e.id for e in m.entries]

    def counted(self, m):
        calls = []
        real = m.refresh

        def refresh(*a, **k):
            calls.append(k)
            return real(*a, **k)
        m.refresh = refresh
        return calls

    def test_throttled_with_one_trailing_read(self):
        async def go():
            m = self.model()
            m.OUTSIDE_REFRESH_GAP = 0.08
            calls = self.counted(m)
            for _ in range(6):                       # focus flickering between windows
                m.refresh_from_outside()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0], {"sizes": False})
            song = add_songs(outside(m.library), 1)[0]
            await asyncio.sleep(0.15)
            self.assertEqual(len(calls), 2)          # one more at the end of the gap
            self.assertIn(song.id, self.ids(m))
            await asyncio.sleep(0.15)
            self.assertEqual(len(calls), 2)          # and no more without a new return
            m.refresh_from_outside()
            self.assertEqual(len(calls), 3)          # the gap is over: at once
            m.dispose()
            self.assertIsNone(m._outside_handle)
            m.refresh_from_outside()
            self.assertEqual(len(calls), 3)          # a closed window reads nothing
        run(go())

    def test_no_read_while_an_import_holds_the_library(self):
        async def go():
            from ui.model import ImportJob
            m = self.model()
            m.OUTSIDE_REFRESH_GAP = 0.05
            calls = self.counted(m)
            self.assertTrue(m._start_job(ImportJob("Big file")))
            calls.clear()
            song = add_songs(outside(m.library), 1)[0]
            m.refresh_from_outside()
            m.refresh_from_outside()                 # the trailing one waits for the gap
            await asyncio.sleep(0.12)
            self.assertEqual(calls, [])
            self.assertNotIn(song.id, self.ids(m))
            m._end_job()                             # the import's end reads it
            self.assertIn(song.id, self.ids(m))
            # a category delete holds it too
            m._category_deletes.add("c-000000000000")
            calls.clear()
            await asyncio.sleep(0.06)
            m.refresh_from_outside()
            self.assertEqual(calls, [])
            m._category_deletes.clear()
            m.dispose()
        run(go())

    def test_ghost_rows_go_on_any_action(self):
        async def go():
            m = self.model()
            keep, *ghosts = add_songs(m.library, 6)
            m.refresh()
            other = outside(m.library)
            for g in ghosts:
                other.delete(g.id)
            self.assertEqual(len(m.entries), 6)       # not read yet: ghost rows
            # a click on the row (Practice is the same open)
            self.assertFalse(await m.open(ghosts[0].id))
            self.assertIsNone(m.current_id)
            self.assertEqual(self.notices, [NO_LONGER])
            self.assertEqual(self.ids(m), [keep.id])
            for action in (lambda g: m.delete(g.id), lambda g: m.toggle_favourite(g.id),
                           lambda g: m.remove_audio(g.id)):
                g = ghosts.pop()
                m.all_entries = [*m.all_entries, g]       # the row shown again from an older read
                m.refresh(rescan=False)
                self.assertIn(g.id, self.ids(m))
                action(g)
                self.assertEqual(self.ids(m), [keep.id])
            g = ghosts.pop()
            m.all_entries = [*m.all_entries, g]
            m.refresh(rescan=False)
            await m.reanalyse(g.id)                       # Find the chords again
            self.assertEqual(self.ids(m), [keep.id])
            self.assertIsNone(m.job)
            self.assertEqual(self.notices, [NO_LONGER])    # only the open says why
            m.dispose()
        run(go())

    def test_the_open_song_deleted_outside_is_not_opened_again(self):
        async def go():
            m = self.model()
            a, b = add_songs(m.library, 2)
            self.assertTrue(await m.open(a.id))
            self.assertIsNotNone(m.base)
            outside(m.library).delete(a.id)
            self.assertFalse(await m.open(a.id))          # its stale row: the song closes
            self.assertEqual((m.current_id, m.current, m.base), (None, None, None))
            self.assertEqual(self.ids(m), [b.id])
            # a different song open: a ghost row never leaves it, and never opens it instead
            self.assertTrue(await m.open(b.id))
            c = add_songs(m.library, 1)[0]
            m.refresh()
            outside(m.library).delete(c.id)
            self.assertFalse(await m.open(c.id))
            self.assertEqual(m.current_id, b.id)
            m.dispose()
        run(go())

    def test_open_reads_a_song_added_outside(self):
        async def go():
            m = self.model()
            add_songs(m.library, 1)
            new = add_songs(outside(m.library), 1)[0]
            self.assertNotIn(new.id, self.ids(m))
            self.assertTrue(await m.open(new.id))
            self.assertIn(new.id, self.ids(m))
            m.dispose()
        run(go())

    def test_opened_needs_a_real_open(self):
        from ui.model import opened

        async def go():
            m = self.model()
            a, b = add_songs(m.library, 2)
            t = m.open(a.id)
            await t
            self.assertTrue(opened(t, m, a.id))
            self.assertFalse(opened(t, m, b.id))
            outside(m.library).delete(b.id)
            t = m.open(b.id)
            await t
            self.assertFalse(opened(t, m, b.id))

            async def boom():
                raise RuntimeError("x")
            t = asyncio.ensure_future(boom())
            await asyncio.sleep(0)
            self.assertFalse(opened(t, m, a.id))
            m.dispose()
        run(go())

    def test_category_not_found_in_words(self):
        from chords import i18n
        from chords.library import LibraryError
        from ui.labels import error_text
        e = LibraryError("category_not_found", "No such category: c-000000000000")
        self.assertEqual(error_text(e), "This category no longer exists. It may have been deleted elsewhere.")
        self.assertEqual(error_text(LibraryError("not_found", "Library entry not found: x")), NO_LONGER)
        self.assertEqual(error_text(LibraryError("not_found", 'Trashed entry "x" is unreadable')),
                         'Trashed entry "x" is unreadable')
        i18n.configure_language("de")
        try:
            self.assertEqual(error_text(e), "Diese Kategorie gibt es nicht mehr. Vielleicht wurde sie anderswo gelöscht.")
            self.assertEqual(error_text(LibraryError("not_found", "Library entry not found: x")),
                             "Dieser Song ist nicht mehr in der Bibliothek. Vielleicht wurde er anderswo gelöscht.")
        finally:
            i18n.configure_language("en")
        # a category deleted outside, then chosen in Categories… from the old list
        m = self.model()
        song = add_songs(m.library, 1)[0]
        cat = m.add_category("Campfire")
        outside(m.library).delete_category(cat.id)
        m.set_categories(song.id, [cat.id])
        self.assertEqual(self.notices, ["This category no longer exists. It may have been deleted elsewhere."])
        self.assertEqual(m.categories, [])                # and the list knows it now
        m.dispose()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WindowCacheR3Test(unittest.TestCase):
    # the Library page's window runner (not imported by name: its tests would run here again)
    setUpClass = groups.LibraryPageGroupsTest.setUpClass
    tearDownClass = groups.LibraryPageGroupsTest.tearDownClass
    setUp = groups.LibraryPageGroupsTest.setUp
    tearDown = groups.LibraryPageGroupsTest.tearDown
    run_app = groups.LibraryPageGroupsTest.run_app
    texts = staticmethod(groups.LibraryPageGroupsTest.texts)

    @staticmethod
    def active(app, on: bool):
        """notify::is-active as the compositor sends it (broadway gives no focus changes)."""
        app.window.is_active = lambda: on
        app._activated()

    def test_cli_style_change_shows_after_a_focus_switch(self):
        def prepare(s):
            add_songs(s.library, 3, artist=lambda i: "Oasis")

        async def check(app, page):
            m = app.model
            m.OUTSIDE_REFRESH_GAP = 0.05
            song = m.all_entries[0]
            self.assertIsNone(song.style)
            self.active(app, True)                        # focus without having been away: no read
            cli(m.library, "library", "style", song.id, "rock")
            await asyncio.sleep(0.02)
            self.assertIsNone(next(e for e in m.all_entries if e.id == song.id).style)
            self.active(app, False)                       # to the terminal …
            self.active(app, True)                        # … and back
            self.assertEqual(next(e for e in m.all_entries if e.id == song.id).style, "rock")
            self.assertEqual([f.key for f in m.facets["styles"]], ["rock"])     # the Style drop-down
            m.set_group_by("style")
            await asyncio.sleep(0.05)
            self.assertIn("Rock", self.texts(page.widget))
            # a song added from the CLI while the window is hidden shows when it comes back
            await asyncio.sleep(0.1)
            app.hide_window()
            out = cli(m.library, "library", "add", "--title", "From the terminal", "--artist", "Crew")
            self.assertIn("From the terminal", out)
            app.show_window()
            self.assertIn("From the terminal", [e.title for e in m.entries])
        self.run_app(check, prepare)

    def test_second_start_with_a_song_added_outside(self):
        async def check(app, page):
            m = app.model
            self.assertEqual(m.entries, [])
            new = add_songs(outside(m.library), 1)[0]
            req = Path(os.environ["XDG_RUNTIME_DIR"]) / "chords-request"
            req.write_bytes(b"--song\0" + new.id.encode() + b"\0")
            os.chmod(req, 0o600)
            app.hide_window()
            app.on_signal()
            for _ in range(20):
                await asyncio.sleep(0.02)
                if app.home.section == "sheet":
                    break
            self.assertEqual(m.current_id, new.id)
            self.assertEqual(app.home.section, "sheet")
            self.assertEqual([e.id for e in m.entries], [new.id])      # the Library knows it too
        self.run_app(check)

    def test_ghost_rows_never_open_or_export(self):
        def prepare(s):
            add_songs(s.library, 2)

        async def check(app, page):
            m = app.model
            a, b = sorted(m.all_entries, key=lambda e: e.title)
            export_dir = Path(m.services.export_dir)
            # the open song deleted outside: its row neither opens nor exports the copy in memory
            page.open_song(a.id, "sheet")
            await asyncio.sleep(0.1)
            self.assertEqual((m.current_id, app.home.section), (a.id, "sheet"))
            app.home.open("library")
            await asyncio.sleep(0.05)
            outside(m.library).delete(a.id)
            for action in ("export", "export-notes", "practice", "open"):
                page.action(a, action)
                await asyncio.sleep(0.1)
                self.assertEqual(app.home.section, "library", action)
                self.assertIsNone(m.current_id, action)
            self.assertFalse(export_dir.exists() and any(export_dir.iterdir()))
            self.assertEqual([e.id for e in m.entries], [b.id])
            # another song open: a ghost row leaves it open and opens nothing
            page.open_song(b.id, "sheet")
            await asyncio.sleep(0.1)
            app.home.open("library")
            c = add_songs(m.library, 1)[0]
            m.refresh()
            outside(m.library).delete(c.id)
            page.action(c, "export")
            page.action(c, "open")
            await asyncio.sleep(0.1)
            self.assertEqual((m.current_id, app.home.section), (b.id, "library"))
            self.assertFalse(export_dir.exists() and any(export_dir.iterdir()))
            self.assertEqual([e.id for e in m.entries], [b.id])
            # star, Delete, Remove audio and Find the chords again on a ghost row remove it
            for action in ("favourite", "delete", "remove-audio", "reanalyse"):
                g = add_songs(m.library, 1)[0]
                m.refresh()
                outside(m.library).delete(g.id)
                page.action(g, action)
                await asyncio.sleep(0.05)
                self.assertEqual([e.id for e in m.entries], [b.id], action)
        self.run_app(check, prepare)


if __name__ == "__main__":
    unittest.main()
