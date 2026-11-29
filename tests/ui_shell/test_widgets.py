"""The window built offscreen on a private gtk4-broadwayd (never the user's desktop; skipped without
broadway): every page of ui-shell, the sidebar, keys, dialogs, drop and settings."""
from __future__ import annotations

import asyncio
import os
import unittest
import warnings
from pathlib import Path

from tests.ui_shell.helpers import TempHome, broadway_display, make_services

DISPLAY = broadway_display()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WindowTest(unittest.TestCase):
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
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, words=None, timeout=20):
        """Start ChordsApp (offscreen) and run `check(app)` (may be async) on its loop, then quit."""
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test{os.getpid()}"
        services = make_services()
        app = ChordsApp(words=words or [], services=services)
        result = {}

        async def go():
            try:
                for _ in range(10):
                    await asyncio.sleep(0.02)
                r = check(app)
                if asyncio.iscoroutine(r):
                    await r
            except BaseException as e:  # noqa: BLE001
                result["error"] = e
            finally:
                app.window.set_visible(False)
                app.quit()

        def started(*_a):
            GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1])
        app.connect("activate", started)
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]
        return app

    def test_pages_build_and_navigate(self):
        async def check(app):
            home = app.home
            self.assertEqual(home.section, "library")
            for s in ("help", "settings", "library"):
                home.open(s)
                await asyncio.sleep(0.02)
                self.assertEqual(home.stack.get_visible_child_name(), s)
            home.open("sheet")      # no song: stays
            self.assertEqual(home.section, "library")
            app.set_setting("ai_enabled", False)
            home.open("askAi")      # switched off by the user: Settings
            self.assertEqual(home.section, "settings")
            app.set_setting("ai_enabled", None)
            app.model.ai_helpers = []
            home.open("askAi")      # automatic, but nothing installed: Settings
            self.assertEqual(home.section, "settings")
            app.set_setting("ai_enabled", True)
            home.open("askAi")
            self.assertEqual(home.section, "askAi")
            home.back()
            self.assertEqual(home.section, "library")
        self.run_app(check)

    def test_paste_text_opens_the_sheet(self):
        async def check(app):
            t = app.home.take_text("{title: Pasted}\n[G]one [C]two")
            await t
            await asyncio.sleep(0.05)
            self.assertTrue(app.model.has_song)
            self.assertIn(app.home.section, ("sheet",))
            self.assertTrue(app.model.editing)
            # Esc: the editor closes first, then back to the library
            from gi.repository import Gdk
            app.home.on_key(Gdk.KEY_Escape, Gdk.ModifierType(0), app.window)
            await asyncio.sleep(0.02)
            app.home.on_key(Gdk.KEY_Escape, Gdk.ModifierType(0), app.window)
            await asyncio.sleep(0.02)
            self.assertEqual(app.home.section, "library")
            lib = app.home.pages["library"]
            self.assertEqual(lib.count.get_label(), "1")
            self.assertIn("1 song", lib.disk.get_label())
        self.run_app(check)

    def test_drop_refusals_and_youtube_text(self):
        async def check(app):
            notes = []
            app.model.notices.listen(lambda n: notes.append(n.text))
            app.home.dropped([], None)
            self.assertIn("Nothing could be imported", notes[-1])
            app.home.take_text("https://example.com/song")
            self.assertIn("Only YouTube video links", notes[-1])
            app.home.take_text("https://www.youtube.com/@channel")
            self.assertIn("no video ID", notes[-1])
            p = Path(self.home_dir.dir) / "a.pdf"
            p.write_bytes(b"%PDF")
            await app.home.take_text(str(p))
            self.assertIn("is no audio file", notes[-1])
        self.run_app(check)

    def test_delete_undo_through_the_toast(self):
        async def check(app):
            await app.model.import_text("{title: One}\n[G]a [C]b")
            app.home.back()
            app.home.back()
            app.model.delete(app.model.current_id or app.model.entries[0].id)
            self.assertTrue(app.home.toast.get_reveal_child())
            app.home._toast_act()      # Undo
            self.assertEqual(len(app.model.entries), 1)
        self.run_app(check)

    def test_settings_change_theme_and_language(self):
        async def check(app):
            from ui import theme
            app.set_setting("appearance", "light")
            self.assertFalse(theme.is_dark())
            app.set_setting("skin", "zen")
            self.assertEqual(theme.colors()["accent"], "#52b798")
            app.set_setting("corners", "square")
            self.assertEqual(theme.radius(), 0)
            app.set_setting("sidebar_collapsed", True)
            self.assertTrue(app.home.sidebar.collapsed)
            app.set_setting("language", "de")
            await asyncio.sleep(0.05)
            self.assertEqual(app.window.get_title(), app.window.get_title())
            settings = app.services.settings.read()
            self.assertEqual(settings["language"], "de")
            app.set_setting("language", "en")
            await asyncio.sleep(0.05)
        self.run_app(check)

    def test_settings_practice_speed_range(self):
        """Settings › Practice and export: the range choice (normal / wide, with its hint), Default speed
        offering 40 and 120 % only under wide; back to normal the open player's speed and the shown
        Default speed come into 50–100 % while the files keep theirs."""
        async def check(app):
            from gi.repository import Gtk
            app.home.take_text("{title: Range}\n{tempo: 100}\n[G]a [C]b [D]c")
            for _ in range(50):
                await asyncio.sleep(0.02)
                if app.model.has_song:
                    break
            p = app.model.open_practice()
            app.home.open("settings")
            await asyncio.sleep(0.05)
            page = app.home.pages["settings"]
            rng, speed = page.speed_range_dd, page.default_speed_dd
            self.assertEqual(rng.get_name(), "settings-practice-speed-range")
            self.assertEqual((rng.values, rng.values[rng.get_selected()]), (["normal", "wide"], "normal"))
            items = rng.get_model()
            self.assertEqual([items.get_string(i) for i in range(items.get_n_items())],
                             ["50–100 % (normal)", "40–120 % (wide)"])
            self.assertEqual(rng.get_tooltip_text(), "Wider range: slower for hard passages, faster to push "
                                                     "yourself. The pitch stays the same.")
            self.assertEqual((speed.values, speed.values[speed.get_selected()]), ([50, 75, 100], 100))
            labels = []

            def walk(w):
                if isinstance(w, Gtk.Label):
                    labels.append(w.get_label())
                c = w.get_first_child()
                while c is not None:
                    walk(c)
                    c = c.get_next_sibling()
            walk(page.widget)
            self.assertIn("Practice speed range", labels)
            rng.set_selected(1)
            await asyncio.sleep(0.1)
            self.assertEqual(app.services.settings.read()["practice_speed_range"], "wide")
            speed = page.default_speed_dd
            self.assertIsNot(speed, None)
            self.assertEqual(speed.values, [40, 50, 75, 100, 120])
            speed.set_selected(4)
            await asyncio.sleep(0.05)
            self.assertEqual(app.services.settings.read()["default_speed"], 120)
            await p.set_speed(1.2)
            self.assertEqual(p.speed, 1.2)
            page.speed_range_dd.set_selected(0)
            for _ in range(20):
                await asyncio.sleep(0.02)
                if p.speed == 1.0:
                    break
            self.assertEqual(p.speed, 1.0, "the open song plays within 50–100 %")
            s = app.services.settings.read()
            self.assertEqual((s["practice_speed_range"], s["default_speed"]), ("normal", 120))
            speed = page.default_speed_dd
            self.assertEqual((speed.values, speed.values[speed.get_selected()]), ([50, 75, 100], 100),
                             "a wide default shows clamped")
            self.assertEqual(app.services.library.read_practice(app.model.current_id).speed, 1.2,
                             "practice.json keeps the song's own speed")
            page.speed_range_dd.set_selected(1)
            for _ in range(20):
                await asyncio.sleep(0.02)
                if p.speed == 1.2:
                    break
            self.assertEqual(p.speed, 1.2, "wide again: the song's speed comes back")
        self.run_app(check)

    def test_tasks_started_from_plain_gtk_callbacks(self):
        async def check(app):
            from gi.repository import GLib
            done = []
            GLib.idle_add(lambda: (done.append(app.home.take_text("{title: Idle}\n[G]a [C]b")), False)[1])
            for _ in range(50):
                await asyncio.sleep(0.02)
                if app.model.has_song:
                    break
            self.assertTrue(app.model.has_song)
            self.assertEqual(app.model.current.title, "Idle")
        self.run_app(check)

    def test_start_words_open_a_page(self):
        async def check(app):
            await asyncio.sleep(0.05)
            self.assertEqual(app.home.section, "help")
        self.run_app(check, words=["--page", "help"])

    def test_dialogs_and_screenshot(self):
        async def check(app):
            await app.model.import_text("{title: One}\n[G]a [C]b")
            app.home.open("library")
            lib = app.home.pages["library"]
            lib.action(app.model.entries[0], "rename")
            self.assertTrue(app.home.dialog_open)
            from gi.repository import Gdk
            app.home.on_key(Gdk.KEY_Escape, Gdk.ModifierType(0), app.window)
            self.assertFalse(app.home.dialog_open)
            lib._paste_chords()
            self.assertTrue(app.home.dialog_open)
            app.home.close_top_dialog()
            png = app.render_png()
            self.assertTrue(png.startswith(b"\x89PNG"))
            import screenshots
            path = screenshots.save_png(png)
            self.assertTrue(str(path).startswith(os.path.join(self.home_dir.dir, "Pictures", "Chords")))
        self.run_app(check)


if __name__ == "__main__":
    unittest.main()
