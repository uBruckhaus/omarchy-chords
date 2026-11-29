"""Fix round 2 (docs/review/agy-recheck-r1.md), window-shell part: one test per fix. Temporary HOME
only; the window tests run offscreen on a private gtk4-broadwayd (never the user's desktop)."""
from __future__ import annotations

import asyncio
import os
import queue
import stat
import threading
import time
import unittest
import warnings
from pathlib import Path
from types import MethodType, SimpleNamespace

from tests.ui_shell.helpers import FakeAi, TempHome, broadway_display, make_services, settle

DISPLAY = broadway_display()


class LauncherWorkerTest(unittest.TestCase):
    """NM8: one launcher worker, the newest wish wins."""

    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def stub(self):
        from ui.app import ChordsApp
        st = SimpleNamespace(offscreen=False, model=None, _launcher_lock=threading.Lock(), _launcher_want=None,
                             _launcher_running=False, _launcher_thread=None)
        for name in ("sync_launcher_entry", "_launcher_worker", "wait_launcher_entry"):
            setattr(st, name, MethodType(getattr(ChordsApp, name), st))
        return st

    def test_nm8_quick_toggles_run_one_at_a_time_and_end_at_the_last(self):
        from ui import launcher_entry
        calls, busy, most = [], [0], [0]
        lock = threading.Lock()
        real = launcher_entry.sync

        def slow(enabled, _plugin, env=None):
            with lock:
                busy[0] += 1
                most[0] = max(most[0], busy[0])
            time.sleep(0.15)
            calls.append(enabled)
            with lock:
                busy[0] -= 1
            return {"desktop": "absent", "icon": "absent"}
        launcher_entry.sync = slow
        try:
            st = self.stub()
            for v in (True, False, True, False, True, False):
                st.sync_launcher_entry(v)
            self.assertTrue(st.wait_launcher_entry(5))
        finally:
            launcher_entry.sync = real
        self.assertEqual(most[0], 1, "never two syncs at once")
        self.assertEqual(calls[-1], False, "the last setting wins")
        self.assertLessEqual(len(calls), 2, "wishes made meanwhile are coalesced")

    def test_nm8_real_files_follow_the_last_setting(self):
        from ui import launcher_entry
        st = self.stub()
        for i in range(12):
            st.sync_launcher_entry(i % 2 == 0)
        self.assertTrue(st.wait_launcher_entry(10))
        self.assertFalse(launcher_entry.desktop_path().exists())
        st.sync_launcher_entry(False)
        st.sync_launcher_entry(True)
        self.assertTrue(st.wait_launcher_entry(10))
        self.assertTrue(launcher_entry.desktop_path().exists())
        self.assertTrue(str(launcher_entry.desktop_path()).startswith(self.home.dir))


class StartWordsTest(unittest.TestCase):
    def test_nm9_queued_words_are_appended_as_they_are(self):
        from ui.app import start_words
        self.assertEqual(start_words(["--page", "practice", "--last"], "", ["--page", "settings"]),
                         ["--page", "practice", "--last", "--page", "settings"])
        self.assertEqual(start_words([], "library", ["--page", "settings"]),
                         ["--page", "library", "--page", "settings"])
        self.assertEqual(start_words(["--page", "help"], "library", []), ["--page", "help"])


class ModelRoundTwoTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, services=None):
        from ui.model import ChordsModel
        m = ChordsModel(services or make_services())
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n.text))
        m.on_open_page = lambda _p: None
        return m

    def test_nm10_search_filter_and_sort_scan_the_library_once(self):
        async def go():
            m = self.model()
            await m.import_text("{title: Alpha}\n{artist: Ann}\n[G]a [C]b")
            await m.import_text("{title: Beta}\n{artist: Bob}\n[G]a [D]b")
            await m.import_text("{title: Gamma}\n[Em]a [C]b")
            lib = m.library
            scans = []
            real = lib.list

            def counting(*a, **k):
                scans.append((a, k))
                return real(*a, **k)
            lib.list = counting
            for q in ("a", "al", "alp", "b", ""):
                m.set_query(q)
                want = [e.id for e in real(search=q, sort=m.sort)]
                self.assertEqual([e.id for e in m.entries], want, q)
            from chords.library import LibrarySort
            for s in (LibrarySort.title_asc, LibrarySort.title_desc, LibrarySort.last_played_desc,
                      LibrarySort.added_desc):
                m.set_sort(s)
                self.assertEqual([e.id for e in m.entries], [e.id for e in real(sort=s)], s)
            m.toggle_favourite(m.entries[0].id)    # a library change: one scan
            n = len(scans)
            self.assertEqual(n, 1)
            m.set_filter(favourites=True)
            self.assertEqual(len(m.entries), 1)
            self.assertEqual(len(scans), n, "a filter chip filters in memory")
            lib.list = real
        asyncio.run(go())

    def test_l8_ai_click_during_the_helper_check_waits_for_it(self):
        async def go():
            services = make_services()
            gate = threading.Event()

            def states():
                gate.wait(5)
                return [{"id": "claude", "name": "Claude Code", "ready": True}]
            services.ai_helper_states = states
            m = self.model(services)
            m.refresh_ai_helpers()
            await settle(5)
            self.assertIsNone(m.ai_helpers)
            self.assertTrue(m.ai_possible)
            task = m.ask_ai_for_song("Song – Artist")
            await asyncio.sleep(0.1)
            gate.set()
            await task
            await settle(40)
            self.assertFalse(any("Ask AI is off" in t for t in self.notices), self.notices)
            self.assertEqual(services.ai.calls[0], ("lookup", "Song", "Artist"))
        asyncio.run(go())

    def test_l8_ai_off_still_says_so_after_the_check(self):
        async def go():
            m = self.model()
            await m.ask_ai_for_song("Song – Artist")
            self.assertIn("Ask AI is off", self.notices[-1])
        asyncio.run(go())

    def test_l8_export_notes_name_fits_the_name_limit(self):
        async def go():
            m = self.model()
            await m.import_text("{title: %s}\n[G]a [C]b" % ("漢字" * 40))
            path = m.export_notes(b"%PDF-1.4\n", "🎸 Gitarre " * 20)
            name = os.path.basename(path)
            self.assertLessEqual(len(name.encode("utf-8")), 255)
            self.assertTrue(name.endswith(".pdf"))
            again = os.path.basename(m.export_notes(b"%PDF-1.4\n", "🎸 Gitarre " * 20))
            self.assertIn("(2)", again)
            self.assertLessEqual(len(again.encode("utf-8")), 255)
        asyncio.run(go())

    def test_l9_cancel_during_a_step_refuses_its_result(self):
        from ui.core_bridge import EngineError
        from ui.model import ImportJob, _CancellableEngine
        job = ImportJob("x")

        class Sync:
            def analyse(self):
                job.cancelled = True      # Cancel pressed while the analysis ran
                return {"chords": []}
        eng = _CancellableEngine(Sync(), job)
        with self.assertRaises(EngineError) as cm:
            eng.analyse()
        self.assertEqual(cm.exception.code, "cancelled")


class EngineStdinTest(unittest.TestCase):
    def test_l7_stdin_is_never_closed_inside_a_write(self):
        import sys
        from ui.core_bridge import EngineClient

        class SlowPipe:
            def __init__(self):
                self.events = []
                self.closed = False

            def write(self, _d):
                self.events.append("write")
                time.sleep(0.3)
                if self.closed:
                    raise ValueError("write to closed file")
                self.events.append("written")

            def flush(self):
                pass

            def close(self):
                self.events.append("close")
                self.closed = True
        c = EngineClient([sys.executable])
        proc = SimpleNamespace(stdin=SlowPipe(), stdout=None)
        c._proc = proc
        c._writer = queue.SimpleQueue()
        t = threading.Thread(target=c._writer_loop, args=(proc, c._writer, None), daemon=True)
        t.start()
        c._writer.put((b"x\n", None))
        time.sleep(0.05)
        c._on_exit(proc, 0)
        t.join(2)
        ev = proc.stdin.events
        self.assertEqual(ev[:3], ["write", "written", "close"], ev)
        self.assertFalse(t.is_alive())


class LauncherStateTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_l8_a_folder_swapped_in_is_foreign_not_a_crash(self):
        from ui import launcher_entry
        path = Path(self.home.dir) / "swapped"
        path.mkdir()
        real = launcher_entry.os.lstat
        fake = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, os.getuid(), os.getgid(), 10, 0, 0, 0))
        launcher_entry.os.lstat = lambda p, *a, **k: fake if Path(p) == path else real(p, *a, **k)
        try:
            self.assertEqual(launcher_entry._state(path), ("foreign", None))
        finally:
            launcher_entry.os.lstat = real


class MainPolicyTest(unittest.TestCase):
    def test_l8_main_restores_the_event_loop_policy(self):
        import ui.app as appmod
        seen = []

        class Stub:
            def __init__(self, words=None):
                pass

            def run(self, _argv):
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    seen.append(type(asyncio.get_event_loop_policy()).__name__)
                return 0
        real = appmod.ChordsApp
        appmod.ChordsApp = Stub
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                before = asyncio.get_event_loop_policy()
                self.assertEqual(appmod.main([]), 0)
                after = asyncio.get_event_loop_policy()
        finally:
            appmod.ChordsApp = real
        self.assertEqual(seen, ["GLibEventLoopPolicy"])
        self.assertIs(before, after)


class StringsTest(unittest.TestCase):
    def test_nm4_send_rule_is_translated(self):
        from chords import i18n
        text = "Only Ask or Enter sends the question."
        for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
            self.assertIn(text, i18n.catalog_for(lang), lang)
        src = (Path(__file__).resolve().parents[2] / "ui" / "ask_ai_page.py").read_text()
        self.assertNotIn("Only Ask sends the question.", src)
        self.assertIn(text, src)


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class RoundTwoWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk  # noqa: F401
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from gi.events import GLibEventLoopPolicy
            cls._old_policy = asyncio.get_event_loop_policy()
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())

    @classmethod
    def tearDownClass(cls):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(None)

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, timeout=20, services=None):
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test{os.getpid()}"
        app = ChordsApp(words=[], services=services or make_services())
        result = {}

        async def go():
            try:
                for _ in range(10):
                    await asyncio.sleep(0.02)
                await check(app)
            except BaseException as e:  # noqa: BLE001
                result["error"] = e
            finally:
                app.window.set_visible(False)
                app.quit()

        app.connect("activate", lambda *_a: GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1]))
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]

    @staticmethod
    def labels(widget):
        from gi.repository import Gtk
        out = []

        def walk(w):
            if isinstance(w, Gtk.Label):
                out.append(w.get_label())
            c = w.get_first_child()
            while c is not None:
                walk(c)
                c = c.get_next_sibling()
        walk(widget)
        return out

    def test_nm4_ask_ai_page_says_ask_or_enter(self):
        async def check(app):
            app.set_setting("ai_enabled", True)
            app.home.open("askAi")
            await asyncio.sleep(0.05)
            page = app.home.pages["askAi"]
            texts = " ".join(self.labels(page.help_card))
            self.assertIn("Only Ask or Enter sends the question.", texts)
        self.run_app(check)

    def test_nm9_the_later_page_wins(self):
        async def check(app):
            from ui.app import start_words
            app.home.open_words(start_words(["--page", "help"], "", ["--page", "settings"]))
            await asyncio.sleep(0.05)
            self.assertEqual(app.home.section, "settings")
        self.run_app(check)

    def test_nm10_typing_filters_without_scanning(self):
        async def check(app):
            from ui.library_page import SEARCH_DELAY_MS
            m = app.model
            await m.import_text("{title: Alpha}\n[G]a [C]b")
            await m.import_text("{title: Beta}\n[G]a [D]b")
            lib = app.home.pages["library"]
            self.assertEqual(lib.search.get_search_delay(), SEARCH_DELAY_MS)
            scans = []
            real = m.library.list
            m.library.list = lambda *a, **k: (scans.append(1), real(*a, **k))[1]
            try:
                for text in ("a", "al", "alp"):
                    lib.search.set_text(text)
                    await asyncio.sleep(0.01)
                await asyncio.sleep(SEARCH_DELAY_MS / 1000 + 0.3)
                self.assertEqual(m.query, "alp")
                self.assertEqual([e.title for e in m.entries], ["Alpha"])
                lib._fill_chips()
                self.assertEqual(scans, [], "no library scan while typing or for the chips")
            finally:
                m.library.list = real
        self.run_app(check)

    def test_m15_settings_follow_the_sidebar_and_stop_when_disposed(self):
        async def check(app):
            from ui import theme
            app.home.open("settings")
            page = app.home.pages["settings"]
            dd = page.appearance_dd
            app.set_setting("appearance", "dark")
            await asyncio.sleep(0.05)
            self.assertEqual(dd.values[dd.get_selected()], "dark")
            app.set_setting("appearance", "light")
            await asyncio.sleep(0.05)
            self.assertEqual(page.appearance_dd.values[page.appearance_dd.get_selected()], "light")
            self.assertEqual(app.model.settings.get("appearance"), "light", "the row never wrote back")
            page.dispose()
            self.assertNotIn(page._theme_hook, theme._listeners)
            self.assertNotIn(page._theme_hook, app.model._listeners)
            before = page._helpers
            page._helpers_done([{"id": "x"}])
            page._tagger_done()
            self.assertIs(page._helpers, before)
            app.set_setting("appearance", "desktop")
        self.run_app(check)


if __name__ == "__main__":
    unittest.main()
