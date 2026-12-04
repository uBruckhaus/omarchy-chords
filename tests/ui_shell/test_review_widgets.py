"""Review fixes (group U1) in the real window, offscreen on a private gtk4-broadwayd (never the user's
desktop; skipped without broadway): page keys, the sidebar, the automatic rail, Ctrl+?, F12 with a
dialog, notifications while hidden, the suggested-videos card, the skin drop-down, and the toggle race
of chords-toggle + chords_app.py in a temporary HOME."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path

from tests.ui_shell.helpers import ROOT, TempHome, broadway_display, make_services, use_glib_policy

DISPLAY = broadway_display()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class ReviewWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk  # noqa: F401
        use_glib_policy(cls)          # put back after the class: asyncio.run works in later modules

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        os.environ.pop("CHORDS_NOTIFY_LOG", None)
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, words=None, timeout=20):
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test{os.getpid()}"
        app = ChordsApp(words=words or [], services=make_services())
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

        app.connect("activate", lambda *_a: GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1]))
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]
        return app

    def test_page_keys_and_sidebar_focus(self):
        async def check(app):
            from gi.repository import Gdk
            home = app.home
            notes = []
            app.model.notices.listen(lambda n: notes.append(n.text))
            ctrl = Gdk.ModifierType.CONTROL_MASK
            self.assertTrue(home.on_key(Gdk.KEY_4, ctrl, app.window))
            self.assertEqual(home.section, "tuner")
            self.assertTrue(home.on_key(Gdk.KEY_5, ctrl, app.window))
            self.assertEqual(home.section, "rhythm")
            self.assertTrue(home.on_key(Gdk.KEY_7, ctrl, app.window))
            self.assertEqual(home.section, "help")
            self.assertTrue(home.on_key(Gdk.KEY_8, ctrl, app.window))
            self.assertEqual(home.section, "settings")
            home.on_key(Gdk.KEY_2, ctrl, app.window)        # no song: says why, stays
            self.assertEqual(home.section, "settings")
            self.assertIn("Open a song from the Library first", notes[-1])
            home.on_key(Gdk.KEY_1, ctrl, app.window)
            self.assertEqual(home.section, "library")
            sb = home.sidebar
            self.assertTrue(all(e.get_focusable() for e in sb.entries.values()))
            self.assertEqual(sb.entries["sheet"].get_tooltip_text(), "Open a song from the Library first.")
            self.assertIn("Ctrl+1", sb.entries["library"].get_tooltip_text())
            # the light/dark entry's label is short; the long-press hint is in the tooltip
            app.set_setting("appearance", "dark")
            self.assertNotIn("hold", sb.appearance.name_label.get_label())
            self.assertIn("hold", sb.appearance.get_tooltip_text())
            # Ctrl+? : Help, at the shortcuts; the list has every key
            home.on_key(Gdk.KEY_question, ctrl, app.window)
            self.assertEqual(home.section, "help")
            from ui.help_page import SHORTCUTS
            keys = [k for k, _d in SHORTCUTS()]
            for k in ("P / N", "Ctrl+O", "Ctrl+1…8", "Ctrl+?", "Ctrl+W"):
                self.assertIn(k, keys)
        self.run_app(check)

    def test_narrow_window_shows_the_rail_without_saving(self):
        async def check(app):
            sb = app.home.sidebar
            self.assertFalse(sb.collapsed)
            app.home._width_changed(700)
            self.assertTrue(sb.collapsed)
            self.assertIsNot(app.services.settings.read().get("sidebar_collapsed"), True)
            sb._toggle_rail()                    # "Show the sidebar": open for now
            self.assertFalse(sb.collapsed)
            app.home._width_changed(1200)
            self.assertFalse(sb.collapsed)
            app.home._width_changed(700)
            self.assertTrue(sb.collapsed)
        self.run_app(check)

    def test_quick_add_enter_searches_and_import_card_has_open_file(self):
        async def check(app):
            m = app.model
            app.set_setting("ai_enabled", True)
            m.ai_helpers = [{"id": "x", "name": "X", "ready": True, "kind": "agent", "tokens": "plan"}]
            asked = []
            m.ask_ai_for_song = lambda w, **_kw: asked.append(w)
            lib = app.home.pages["library"]
            lib.ask_field.set_text("Wonderwall Oasis")
            lib._field_changed()
            self.assertTrue(lib.ai_hint.get_visible())
            # 1.4.10: the hint names where the title goes and warns that the helper may pass it on
            self.assertIn("Ask AI sends the title to X.", lib.ai_hint.get_label())
            self.assertIn("X may pass your question on to other services", lib.ai_hint.get_label())
            lib.ask_field.emit("activate")
            await asyncio.sleep(0.02)
            self.assertEqual(asked, [])
            self.assertEqual(m.query, "Wonderwall Oasis")
            self.assertTrue(lib.open_btn.get_visible())
        self.run_app(check)

    def test_drop_ignores_drags_from_this_window(self):
        def check(app):
            class Inside:
                def get_drag(self):
                    return object()

            class Outside:
                def get_drag(self):
                    return None
            self.assertFalse(app.home.is_outside_drop(Inside()))
            self.assertTrue(app.home.is_outside_drop(Outside()))
        self.run_app(check)

    def test_f12_works_with_a_dialog_open(self):
        async def check(app):
            await app.model.import_text("{title: One}\n[G]a [C]b")
            app.home.open("library")
            app.home.pages["library"].action(app.model.entries[0], "rename")
            self.assertTrue(app.home.dialog_open)
            app.take_screenshot()
            pics = Path(self.home_dir.dir) / "Pictures" / "Chords"
            self.assertTrue(any(p.suffix == ".png" for p in pics.iterdir()))
            self.assertTrue(app._shooting, "blocked while its note is open")
            app.home.close_top_dialog()          # the note dialog
            self.assertFalse(app._shooting)
        self.run_app(check)

    def test_hidden_window_notifies_the_desktop(self):
        log = Path(self.home_dir.dir) / "notify.log"
        os.environ["CHORDS_NOTIFY_LOG"] = str(log)

        async def check(app):
            app.window.set_visible(False)
            app.model.notice("Could not read audio file")
            app.model._finished("My Song")
            app.window.set_visible(True)
            app.model.notice("seen in the window")
            lines = [json.loads(x) for x in log.read_text().splitlines()]
            self.assertEqual(lines[0], ["Chords", "Could not read audio file"])
            self.assertIn("My Song", lines[1][0])
            self.assertEqual(len(lines), 2)
        self.run_app(check)

    def test_suggested_videos_card_stops_listening_when_dropped(self):
        async def check(app):
            from gi.repository import Gtk
            from ui.suggested_videos import SuggestedVideosCard
            m = app.model
            box = Gtk.Box()
            app.home.pages["library"].list.append(box)
            card = SuggestedVideosCard(m, query_fallback="x")
            box.append(card.widget)
            await asyncio.sleep(0.05)
            self.assertIn(card.refresh, m._listeners)
            box.remove(card.widget)
            await asyncio.sleep(0.05)
            self.assertNotIn(card.refresh, m._listeners)
        self.run_app(check)

    def test_skin_dropdown_and_settings_shown(self):
        async def check(app):
            app.home.open("settings")
            page = app.home.pages["settings"]
            from ui.settings_page import skin_dropdown
            got = []
            dd = skin_dropdown("zen", got.append)
            self.assertEqual(dd.get_selected(), dd.values.index("zen"))
            dd.set_selected(dd.values.index("cozy"))
            self.assertEqual(got, ["cozy"])
            app.services.settings.set("keep_audio", False)
            app.home.open("library")
            app.home.open("settings")           # shown(): the rows from the saved settings again
            self.assertTrue(page.ready)
        self.run_app(check)


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class ToggleRaceTest(unittest.TestCase):
    """CR M2 / agy H1: a second toggle while the window starts must not kill it."""

    def test_double_toggle_keeps_one_window(self):
        import shutil
        with TempHome() as home:
            # A copy of the plugin in the temporary HOME: chords-toggle's process scan matches the
            # canonical script path, so it can only ever find this copy, never a Chords window the
            # user has open. Every signal below is also sent only after checking the process's HOME.
            plugin = Path(home.dir) / "plugin"
            shutil.copytree(ROOT, plugin, symlinks=False,
                            ignore=shutil.ignore_patterns(".git", "tests", "docs", "__pycache__", "*.png"))
            env = dict(os.environ)
            env.pop("CHORDS_OFFSCREEN", None)
            env.update(GDK_BACKEND="broadway", BROADWAY_DISPLAY=os.environ["BROADWAY_DISPLAY"],
                       CHORDS_NO_ANIMATION="1", CHORDS_APP_ID=f"org.omarchy.chords.race{os.getpid()}")
            env.pop("WAYLAND_DISPLAY", None)
            env.pop("DISPLAY", None)
            # GTK finds the private broadwayd through its runtime directory (private, 0700)
            env["XDG_RUNTIME_DIR"] = os.environ["CHORDS_BROADWAY_RUNTIME"]
            toggle = str(plugin / "chords-toggle")
            pid_file = Path(env["XDG_RUNTIME_DIR"]) / "chords.pid"
            for stale in ("chords.pid", "chords-status.json", "chords-request"):
                (Path(env["XDG_RUNTIME_DIR"]) / stale).unlink(missing_ok=True)

            def ours(pid: int) -> bool:
                try:
                    environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                    cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    return False
                return f"HOME={home.dir}".encode() in environ and str(plugin).encode() in cmd

            subprocess.run([toggle], env=env, timeout=20, check=True)
            subprocess.run([toggle], env=env, timeout=20, check=True)     # at once: SIGUSR1 while it starts
            pid = int(pid_file.read_text().split(":")[0])
            self.assertTrue(ours(pid), "the toggle started the copy in the temporary HOME")
            try:
                for _ in range(10):                  # more signals during the start
                    if ours(pid):
                        os.kill(pid, signal.SIGUSR1)
                    time.sleep(0.05)
                time.sleep(3.0)
                self.assertTrue(ours(pid), "the starting window survived SIGUSR1")
                running = subprocess.run(["pgrep", "-u", str(os.getuid()), "-f", str(plugin / "chords_app.py")],
                                         capture_output=True, text=True).stdout.split()
                self.assertEqual([p for p in running if ours(int(p))], [str(pid)], "one window")
                self.assertEqual(int(pid_file.read_text().split(":")[0]), pid)
                self.assertEqual(stat_mode(pid_file), 0o600)
            finally:
                if ours(pid):
                    os.kill(pid, signal.SIGTERM)
                for _ in range(100):
                    if not Path(f"/proc/{pid}").exists() or _zombie(pid):
                        break
                    time.sleep(0.05)
            self.assertFalse(Path(f"/proc/{pid}").exists() and not _zombie(pid), "TERM ends it")
            self.assertFalse(pid_file.exists(), "its PID file is removed")


def stat_mode(p: Path) -> int:
    import stat
    return stat.S_IMODE(os.stat(p).st_mode)


def _zombie(pid: int) -> bool:
    try:
        st = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return st[st.rfind(")") + 2:].split()[0] == "Z"


if __name__ == "__main__":
    unittest.main()
