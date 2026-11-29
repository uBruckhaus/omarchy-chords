"""U1 second shift: the managed app-launcher entry (temp HOME only, never the real
~/.local/share/applications), helper notes in the interface language, the instrument-detection line,
the settings cache, file:// words from %U, and in the offscreen window: the bar icon's status file
(playing, busy), Ctrl+O and the Settings › Window launcher switch."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time
import unittest
import warnings
from pathlib import Path

from tests.ui_shell.helpers import ROOT, FakeEngine, TempHome, broadway_display, make_services


class LauncherEntryTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")
        from ui import launcher_entry
        self.le = launcher_entry
        self.desktop = launcher_entry.desktop_path()
        self.icon = launcher_entry.icon_path()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_paths_are_in_the_temporary_home(self):
        self.assertTrue(str(self.desktop).startswith(self.home.dir))
        self.assertTrue(str(self.icon).startswith(self.home.dir))
        self.assertEqual(self.desktop.name, "org.omarchy.chords.desktop")
        self.assertEqual(self.icon.relative_to(self.le.data_home()).as_posix(),
                         "icons/hicolor/scalable/apps/org.omarchy.chords.svg")

    def test_create(self):
        r = self.le.sync(True, ROOT)
        self.assertEqual(r, {"desktop": "created", "icon": "created"})
        text = self.desktop.read_text()
        toggle = os.path.realpath(ROOT / "chords-toggle")
        self.assertTrue(text.startswith("# Managed by ubruckhaus.chords"))
        lines = text.splitlines()
        self.assertIn("Name=Chords", lines)
        self.assertIn("Name[de]=Akkorde", lines)
        self.assertIn(f"TryExec={toggle}", lines)
        self.assertTrue(any(x.startswith("Exec=") and x.endswith(" %U") for x in lines))
        self.assertIn("Icon=org.omarchy.chords", lines)
        self.assertIn("StartupWMClass=org.omarchy.chords", lines)
        self.assertIn("Categories=Audio;Music;Education;", lines)
        self.assertIn("MimeType=audio/mpeg;audio/flac;audio/x-flac;audio/ogg;audio/wav;audio/x-wav;audio/mp4;"
                      "audio/x-m4a;", lines)
        self.assertTrue(any(x.startswith("Keywords=") for x in lines))
        for p in (self.desktop, self.icon):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o644)
        self.assertIn(b"Managed by ubruckhaus.chords", self.icon.read_bytes())
        self.assertIn(b"<svg", self.icon.read_bytes())
        self.assertEqual(self.le.sync(True, ROOT), {"desktop": "unchanged", "icon": "unchanged"})
        # no temp files left behind
        self.assertEqual(sorted(p.name for p in self.desktop.parent.iterdir()), ["org.omarchy.chords.desktop"])

    def test_update_an_old_managed_entry(self):
        self.desktop.parent.mkdir(parents=True)
        self.desktop.write_text("# Managed by ubruckhaus.chords\n[Desktop Entry]\nName=Old\nExec=/gone/chords-toggle\n")
        os.chmod(self.desktop, 0o600)
        self.assertEqual(self.le.sync(True, ROOT)["desktop"], "updated")
        self.assertNotIn("Name=Old", self.desktop.read_text())
        self.assertEqual(stat.S_IMODE(os.stat(self.desktop).st_mode), 0o644)

    def test_an_unmanaged_file_is_never_touched(self):
        for p in (self.desktop, self.icon):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("[Desktop Entry]\nName=Mine\n")
        before = self.desktop.read_text()
        self.assertEqual(self.le.sync(True, ROOT), {"desktop": "skipped", "icon": "skipped"})
        self.assertEqual(self.le.sync(False, ROOT), {"desktop": "skipped", "icon": "skipped"})
        self.assertEqual(self.desktop.read_text(), before)
        self.assertTrue(self.icon.exists())

    def test_a_link_is_never_followed_or_replaced(self):
        target = Path(self.home.dir) / "elsewhere.desktop"
        target.write_text("# Managed by ubruckhaus.chords\n")
        self.desktop.parent.mkdir(parents=True)
        self.desktop.symlink_to(target)
        self.assertEqual(self.le.sync(True, ROOT)["desktop"], "skipped")
        self.assertEqual(self.le.sync(False, ROOT)["desktop"], "skipped")
        self.assertTrue(self.desktop.is_symlink())
        self.assertEqual(target.read_text(), "# Managed by ubruckhaus.chords\n")

    def test_off_removes_both(self):
        self.le.sync(True, ROOT)
        self.assertEqual(self.le.sync(False, ROOT), {"desktop": "removed", "icon": "removed"})
        self.assertFalse(self.desktop.exists())
        self.assertFalse(self.icon.exists())
        self.assertEqual(self.le.sync(False, ROOT), {"desktop": "absent", "icon": "absent"})

    def test_exec_quotes_a_path_with_spaces(self):
        text = self.le.desktop_text('/home/u/my plugins/a"b$c/chords-toggle')
        line = next(x for x in text.splitlines() if x.startswith("Exec="))
        self.assertEqual(line, 'Exec="/home/u/my plugins/a\\\\"b\\\\$c/chords-toggle" %U')
        with self.assertRaises(ValueError):
            self.le.desktop_text("relative/chords-toggle")
        with self.assertRaises(ValueError):
            self.le.desktop_text("/a\nb")

    def test_managed_present(self):
        self.assertFalse(self.le.managed_present())
        self.desktop.parent.mkdir(parents=True)
        self.desktop.write_text("[Desktop Entry]\nName=Mine\n")
        self.assertFalse(self.le.managed_present(), "someone else's file")
        self.desktop.unlink()
        self.le.sync(True, ROOT)
        self.assertTrue(self.le.managed_present())

    def test_the_setting_is_asked_once(self):
        """Opt-in: None (not asked yet) by default; Add stores True, Not now / off stores False."""
        from chords.settings import SETTING_DEFAULTS, SettingsStore
        self.assertIsNone(SETTING_DEFAULTS["launcher_entry"])
        store = SettingsStore(env=dict(os.environ))
        self.assertIsNone(store.read()["launcher_entry"])
        store.set("launcher_entry", True)
        self.assertIs(store.read()["launcher_entry"], True)
        store.set("launcher_entry", False)
        self.assertIs(store.read()["launcher_entry"], False)
        with self.assertRaises(ValueError):
            store.set("launcher_entry", "yes")


class NotesTaggerSettingsTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        from chords import i18n
        i18n.configure_language("en")
        self.home.__exit__(None, None, None)

    def test_helper_notes_are_translated_sentence_by_sentence(self):
        from chords import i18n
        from ui.labels import HELPER_NOTE_TEMPLATES, HELPER_NOTES, helper_note
        i18n.configure_language("de")
        de = i18n.catalog_for("de")
        for s in HELPER_NOTES + HELPER_NOTE_TEMPLATES:
            self.assertIn(s, de, s)
        out = helper_note("No tools: it only reads the question. Not tried with Ask AI yet.")
        self.assertEqual(out, f"{de['No tools: it only reads the question.']} {de['Not tried with Ask AI yet.']}")
        out = helper_note("Not signed in: run `codex login` in a terminal.")
        self.assertIn("`codex login`", out)
        self.assertNotIn("Not signed in", out)
        self.assertEqual(helper_note("Something plugin_ai says new."), "Something plugin_ai says new.")
        self.assertEqual(helper_note(None), "")

    def test_plugin_ai_notes_are_all_known(self):
        """Every fixed note in plugin_ai's catalog is translatable (a new one fails here)."""
        import plugin_ai
        from ui.labels import HELPER_NOTES
        for facts in plugin_ai.HELPERS.values():
            if facts.note:
                self.assertIn(facts.note, HELPER_NOTES)

    def test_instrument_tagger_from_hello(self):
        from ui.model import ChordsModel

        class Neural(FakeEngine):
            async def hello_raw(self):
                return {"version": "0.1.0", "tagger": "neural"}

        async def go():
            m = ChordsModel(make_services(Neural()))
            self.assertIsNone(m.instrument_tagger)
            self.assertEqual(await m.check_tagger(), "neural")
            old = ChordsModel(make_services(FakeEngine()))      # no hello_raw / no field
            self.assertEqual(await old.check_tagger(), "approximate")

            class Odd(FakeEngine):
                async def hello_raw(self):
                    return {"tagger": "<b>x</b>"}
            odd = ChordsModel(make_services(Odd()))
            self.assertEqual(await odd.check_tagger(), "approximate")
        asyncio.run(go())

    def test_settings_are_cached_until_the_file_changes(self):
        from ui.model import ChordsModel
        m = ChordsModel(make_services())
        store = m.services.settings
        reads = []
        real = store.read
        store.read = lambda: (reads.append(1), real())[1]
        a = m.settings
        b = m.settings
        self.assertEqual(len(reads), 1)
        a["language"] = "xx"                      # a fresh dict each time
        self.assertNotEqual(m.settings["language"], "xx")
        store.set("note_names", "german")
        self.assertEqual(m.settings["note_names"], "german")
        self.assertEqual(len(reads), 2)
        self.assertEqual(b["note_names"], "letters")

    def test_import_copies_on_a_worker_with_the_import_limit(self):
        """CR M3: library.add runs off the loop, with Settings' maximum import length and Cancel."""
        import threading
        from ui.model import ChordsModel
        main = threading.current_thread()
        seen = {}

        async def go():
            m = ChordsModel(make_services())
            m.on_open_page = lambda _p: None
            m.services.settings.set("max_import_minutes", 60)
            real = m.library.add

            def add(**kw):
                seen["thread"] = threading.current_thread()
                seen["minutes"] = kw.get("max_import_minutes")
                seen["cancel"] = kw.get("cancel")
                return real(**kw)
            m.library.add = add
            p = Path(self.home.dir) / "song.mp3"
            p.write_bytes(b"ID3" + b"\0" * 128)
            await m.import_file(str(p))
        asyncio.run(go())
        self.assertIsNot(seen["thread"], main)
        self.assertEqual(seen["minutes"], 60)
        self.assertTrue(hasattr(seen["cancel"], "is_set"))

    def test_u2_requests_count_in_setting_and_notes_export(self):
        from chords.settings import SETTING_DEFAULTS, SettingsStore
        self.assertIs(SETTING_DEFAULTS["practice_count_in"], False)
        store = SettingsStore(env=dict(os.environ))
        store.set("practice_count_in", True)
        self.assertIs(store.read()["practice_count_in"], True)
        with self.assertRaises(ValueError):
            store.set("practice_count_in", 1)
        from ui.model import ChordsModel

        async def go():
            m = ChordsModel(make_services())
            m.on_open_page = lambda _p: None
            await m.import_text("{title: A/B}\n[G]a")
            await m.open(m.entries[0].id)
            p1 = m.export_notes(b"%PDF-1.4 x", "Lead line")
            p2 = m.export_notes(b"%PDF-1.4 y", "Lead line")
            return p1, p2
        p1, p2 = asyncio.run(go())
        self.assertTrue(p1.endswith("A B – Lead line.pdf"), p1)
        self.assertTrue(p2.endswith("A B – Lead line (2).pdf"), p2)
        self.assertEqual(stat.S_IMODE(os.stat(p1).st_mode), 0o600)
        from chords import i18n
        i18n.configure_language("en")
        from ui.help_page import SHORTCUTS
        keys = [k for k, _d in SHORTCUTS()]
        for k in ("[ / ]", "L", "Shift+L", "Home / R"):
            self.assertIn(k, keys)

    def test_open_words_takes_a_file_uri(self):
        from ui.home import file_path
        p = Path(self.home.dir) / "my song.mp3"
        p.write_bytes(b"ID3" + b"\0" * 64)
        self.assertEqual(file_path(p.as_uri()), str(p))
        self.assertIsNone(file_path("file:///a%00b"))


DISPLAY = broadway_display()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WindowStatusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        import gi
        gi.require_version("Gtk", "4.0")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from gi.events import GLibEventLoopPolicy
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())

    @classmethod
    def tearDownClass(cls):
        # later test modules use asyncio.run(): no GLib policy left behind
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(None)
        os.environ.pop("CHORDS_OFFSCREEN", None)

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")
        self.status = Path(self.home_dir.dir) / "run" / "status.json"
        os.environ["CHORDS_STATUS_FILE"] = str(self.status)

    def tearDown(self):
        for k in ("CHORDS_STATUS_FILE", "CHORDS_LAUNCHER"):
            os.environ.pop(k, None)
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, timeout=20):
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test{os.getpid()}"
        app = ChordsApp(words=[], services=make_services())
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

    def read_status(self):
        return json.loads(self.status.read_text())

    def test_status_file_turns_playing_and_busy(self):
        """agy H9: play on a practice player made by open_practice() reaches the bar icon's file."""
        async def check(app):
            m = app.model
            await m.import_text("{title: One}\n[G]a [C]b [D]c")
            app.home.open("practice")
            p = m.practice          # made by the Practice page (open_practice), not announced to the model
            self.assertIsNotNone(p)
            self.assertIs(app._watched_practice, p)
            self.assertIsNotNone(p)
            p.playing = True
            p.notify_listeners()
            await asyncio.sleep(0.4)
            st = self.read_status()
            self.assertTrue(st["playing"])
            self.assertEqual(st["pid"], os.getpid())
            self.assertEqual(st["title"], "One")
            p.playing = False
            p.notify_listeners()
            # B4: an import running shows as busy
            from ui.model import ImportJob
            self.assertTrue(m._start_job(ImportJob("x")))
            m.notify_listeners()
            await asyncio.sleep(0.4)
            st = self.read_status()
            self.assertFalse(st["playing"])
            self.assertTrue(st["busy"])
            m._end_job()
        self.run_app(check)

    def test_ctrl_o_and_open_file_without_a_dialog_while_busy(self):
        """UX B1: Ctrl+O opens the file chooser; while an import runs it explains instead."""
        async def check(app):
            from gi.repository import Gdk
            home = app.home
            calls = []
            real = home.choose_audio_file
            home.choose_audio_file = lambda: calls.append(1)
            self.assertTrue(home.on_key(Gdk.KEY_o, Gdk.ModifierType.CONTROL_MASK, app.window))
            self.assertEqual(calls, [1])
            home.choose_audio_file = real
            notes = []
            app.model.notices.listen(lambda n: notes.append(n.text))
            from ui.model import ImportJob
            app.model._start_job(ImportJob("x"))
            home.choose_audio_file()
            self.assertIn("An import is running", notes[-1])
            app.model._end_job()
            from ui.home import open_audio_filter_patterns
            self.assertIn("*.mp3", open_audio_filter_patterns())
            self.assertIn("*.flac", open_audio_filter_patterns())
        self.run_app(check)

    def test_library_export_notes_entry(self):
        """Library ⋮ Export notes PDF… opens the song and offers U2's instruments (none: a notice)."""
        async def check(app):
            m = app.model
            await m.import_text("{title: One}\n[G]a [C]b")
            lib = app.home.pages["library"]
            notes = []
            m.notices.listen(lambda n: notes.append(n.text))
            lib.action(m.entries[0], "export-notes")
            for _ in range(100):
                if notes:
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(notes, "a notice (no notes) or the instrument dialog")
            import ui.notes_pdf as npdf
            real = npdf.notes_instruments
            npdf.notes_instruments = lambda _m: [("lead", "Lead line")]
            try:
                lib.export_notes(m.entries[0])
                self.assertTrue(app.home.dialog_open)
                app.home.close_top_dialog()
            finally:
                npdf.notes_instruments = real
        self.run_app(check)

    def test_settings_switch_removes_the_launcher_entry(self):
        os.environ["CHORDS_LAUNCHER"] = "1"
        from chords.settings import SettingsStore
        from ui import launcher_entry
        SettingsStore(env=dict(os.environ)).set("launcher_entry", True)     # agreed earlier

        async def check(app):
            desktop = launcher_entry.desktop_path()
            self.assertTrue(str(desktop).startswith(self.home_dir.dir))
            for _ in range(200):
                if desktop.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(desktop.exists(), "kept in sync at start (agreed)")
            self.assertFalse(app.home.pages["library"].launcher_ask.get_visible(), "nothing to ask")
            app.home.open("settings")
            page = app.home.pages["settings"]
            self.assertTrue(page.ready)
            self.assertTrue(page.launcher_switch.get_active())
            page.launcher_switch.set_active(False)          # the switch: False, files removed
            self.assertTrue(app.wait_launcher_entry(5))
            self.assertFalse(desktop.exists())
            self.assertFalse(launcher_entry.icon_path().exists())
            self.assertIs(app.services.settings.read()["launcher_entry"], False)
            # the About line about instrument detection
            self.assertIn("Instrument detection", page.tagger_label.get_label())
        self.run_app(check)

    # --- asked once (opt-in) ------------------------------------------------------------------------
    def _launcher_setting(self, app):
        return app.services.settings.read()["launcher_entry"]

    def test_not_asked_yet_writes_nothing_and_the_library_asks(self):
        """None: nothing written at start, the Library shows the question; Not now stores False,
        hides the card and still writes nothing; Settings shows the switch off."""
        os.environ["CHORDS_LAUNCHER"] = "1"
        from ui import launcher_entry

        async def check(app):
            self.assertTrue(app.wait_launcher_entry(5))
            await asyncio.sleep(0.1)
            self.assertFalse(launcher_entry.desktop_path().exists())
            self.assertFalse(launcher_entry.icon_path().exists())
            self.assertFalse(launcher_entry.data_home().joinpath("applications").exists())
            self.assertIsNone(self._launcher_setting(app))
            lib = app.home.pages["library"]
            self.assertTrue(lib.launcher_ask.get_visible())
            from gi.repository import Gtk
            texts = []

            def walk(w):
                if isinstance(w, Gtk.Label):
                    texts.append(w.get_label())
                child = w.get_first_child()
                while child is not None:
                    walk(child)
                    child = child.get_next_sibling()
            walk(lib.launcher_ask)
            self.assertIn("Show Chords in the app launcher?", texts)
            self.assertIn("Add", texts)
            self.assertIn("Not now", texts)
            app.home.open("settings")
            self.assertFalse(app.home.pages["settings"].launcher_switch.get_active(), "off while not asked")
            app.home.open("library")
            lib.launcher_not_now.emit("clicked")
            self.assertTrue(app.wait_launcher_entry(5))
            self.assertIs(self._launcher_setting(app), False)
            self.assertFalse(lib.launcher_ask.get_visible(), "answered: gone")
            self.assertFalse(launcher_entry.desktop_path().exists())
            self.assertFalse(launcher_entry.icon_path().exists())
            self.assertFalse(launcher_entry.data_home().joinpath("applications").exists(), "Not now writes nothing")
        self.run_app(check)

    def test_declined_writes_nothing_at_start(self):
        os.environ["CHORDS_LAUNCHER"] = "1"
        from chords.settings import SettingsStore
        from ui import launcher_entry
        SettingsStore(env=dict(os.environ)).set("launcher_entry", False)

        async def check(app):
            self.assertTrue(app.wait_launcher_entry(5))
            self.assertFalse(launcher_entry.desktop_path().exists())
            self.assertFalse(app.home.pages["library"].launcher_ask.get_visible())
        self.run_app(check)

    def test_add_writes_the_entry_and_hides_the_card(self):
        os.environ["CHORDS_LAUNCHER"] = "1"
        from ui import launcher_entry

        async def check(app):
            lib = app.home.pages["library"]
            self.assertTrue(lib.launcher_ask.get_visible())
            lib.launcher_add.emit("clicked")
            self.assertTrue(app.wait_launcher_entry(5))
            self.assertIs(self._launcher_setting(app), True)
            self.assertFalse(lib.launcher_ask.get_visible())
            self.assertTrue(launcher_entry.managed_present())
            self.assertTrue(launcher_entry.icon_path().exists())
            app.home.open("settings")
            self.assertTrue(app.home.pages["settings"].launcher_switch.get_active())
        self.run_app(check)

    def test_an_earlier_managed_entry_counts_as_agreed_and_is_not_rewritten(self):
        """A build that wrote the entry without asking (setting still None): True, no question,
        the files stay byte for byte (neither rewritten nor removed)."""
        os.environ["CHORDS_LAUNCHER"] = "1"
        from ui import launcher_entry
        launcher_entry.sync(True, ROOT)
        desktop, icon = launcher_entry.desktop_path(), launcher_entry.icon_path()
        old = desktop.read_bytes() + b"# from an earlier build\n"
        desktop.write_bytes(old)
        before = (os.stat(desktop).st_ino, os.stat(desktop).st_mtime_ns, os.stat(icon).st_ino)

        async def check(app):
            self.assertTrue(app.wait_launcher_entry(5))
            await asyncio.sleep(0.1)
            self.assertIs(self._launcher_setting(app), True)
            self.assertFalse(app.home.pages["library"].launcher_ask.get_visible(), "not asked again")
            self.assertEqual(desktop.read_bytes(), old)
            self.assertEqual((os.stat(desktop).st_ino, os.stat(desktop).st_mtime_ns, os.stat(icon).st_ino), before)
        self.run_app(check)

    def test_a_foreign_entry_is_not_taken_for_agreement(self):
        os.environ["CHORDS_LAUNCHER"] = "1"
        from ui import launcher_entry
        desktop = launcher_entry.desktop_path()
        desktop.parent.mkdir(parents=True)
        desktop.write_text("[Desktop Entry]\nName=Mine\n")

        async def check(app):
            self.assertTrue(app.wait_launcher_entry(5))
            self.assertIsNone(self._launcher_setting(app))
            self.assertTrue(app.home.pages["library"].launcher_ask.get_visible())
            self.assertEqual(desktop.read_text(), "[Desktop Entry]\nName=Mine\n")
        self.run_app(check)


if __name__ == "__main__":
    unittest.main()
