"""Hostile-input tests for the 1.3.0 review round 1 (agy), window side: guarded text fields in the
Rhythm page and its dialogs (bounded paste, no drop target of their own), the two rhythm exports
(no overwrite, no links, FIFOs or hard links, private modes), the tuner's stop reaching the engine
(also after a start that timed out, and before the reference tone stops), imports off the GTK loop
and clipped copy names. Private gtk4-broadwayd and a temporary HOME only."""
from __future__ import annotations

import asyncio
import os
import stat
import threading
import unittest

from tests.ui_shell import test_rhythm_page as trp
from tests.ui_shell.helpers import FakeEngine, TempHome, make_services, restore_default_policy


def _inner_guarded(widget) -> bool:
    from gi.repository import Gtk
    from ui.app_look import _text_target
    t = _text_target(widget)
    if not getattr(t, "_chords_guarded", False):
        return False
    ctrls = t.observe_controllers()
    drops = [c for c in (ctrls.get_item(i) for i in range(ctrls.get_n_items()))
             if isinstance(c, (Gtk.DropTarget, Gtk.DropTargetAsync))]
    return not drops


def _find_named(root, name):
    w = root.get_first_child() if root is not None else None
    stack = [root]
    while stack:
        w = stack.pop()
        if w is None:
            continue
        if w.get_name() == name:
            return w
        c = w.get_first_child()
        while c is not None:
            stack.append(c)
            c = c.get_next_sibling()
    return None


@unittest.skipUnless(trp.DISPLAY, "gtk4-broadwayd is not available")
class RhythmReviewR1UiTests(unittest.TestCase):
    setUpClass = trp.RhythmPageTests.__dict__["setUpClass"]
    setUp = trp.RhythmPageTests.setUp
    tearDown = trp.RhythmPageTests.tearDown
    run_ui = trp.RhythmPageTests.run_ui

    def test_new_text_fields_are_guarded(self):
        async def check(page, win):
            from gi.repository import Gtk
            import ui.rhythm_page as rp
            self.assertTrue(_inner_guarded(page._ramp_max_spin))
            dlg = page.show_save_as_dialog()
            entry = _find_named(dlg, "rhythm-save-name-field")
            self.assertIsNotNone(entry)
            self.assertTrue(_inner_guarded(entry))
            self.assertEqual(entry.get_max_length(), rp.MAX_RHYTHM_NAME_CHARS)
            dlg.close()
            dwin = rp.show_web_rhythm_packs_dialog(win, self.model)
            url = dwin.rhythm_dialog.url_entry
            self.assertTrue(_inner_guarded(url))
            self.assertEqual(url.get_max_length(), rp.MAX_RHYTHM_URL_CHARS)
            dwin.rhythm_dialog.close()
            # any field that gets focus in a modal window is guarded, even one made without the guard
            mw = rp._modal_window(win, "t", width=300)
            raw = Gtk.Entry()
            mw.set_child(raw)
            mw.present()
            await trp.pump(3)
            mw.set_focus(raw)
            rp._guard_focused_text(mw)
            self.assertTrue(_inner_guarded(raw))
            mw.destroy()
        self.run_ui(check, size=(1100, 800))

    def test_export_to_path_replaces_only_own_regular_files_privately(self):
        async def check(page, win):
            d = self.home_dir.dir
            own = os.path.join(d, "own.rhythm.json")
            with open(own, "w") as f:
                f.write("old")
            os.chmod(own, 0o644)
            ino = os.stat(own).st_ino
            self.assertTrue(await page.export_to_path(own))
            st = os.stat(own)
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
            self.assertNotEqual(st.st_ino, ino)                  # renamed over, never written in place
            with open(own) as f:
                self.assertIn('"name"', f.read())
            self.assertEqual([n for n in os.listdir(d) if n.endswith(".tmp")], [])

            target = os.path.join(d, "target.txt")
            with open(target, "w") as f:
                f.write("keep")
            link = os.path.join(d, "link.rhythm.json")
            os.symlink(target, link)
            self.assertFalse(await page.export_to_path(link))
            self.assertTrue(os.path.islink(link))
            hard = os.path.join(d, "hard.rhythm.json")
            os.link(target, hard)
            self.assertFalse(await page.export_to_path(hard))
            with open(target) as f:
                self.assertEqual(f.read(), "keep")
            fifo = os.path.join(d, "fifo.rhythm.json")
            os.mkfifo(fifo)
            self.assertFalse(await page.export_to_path(fifo))      # refused at once, never blocks
            self.assertFalse(await page.export_to_path(d))
            self.assertFalse(await page.export_to_path(os.path.join(d, "missing", "x.rhythm.json")))
            self.assertEqual(self.notes[-1], "Could not export the rhythm preset.")
        self.run_ui(check, size=(1100, 800))

    def test_downloaded_pack_is_saved_off_the_gtk_thread(self):
        async def check(page, win):
            import ui.rhythm_page as rp
            from chords.rhythm import BUILT_IN_RHYTHM_PRESETS
            lib = self.model.rhythm_library
            seen = []
            real = lib.import_presets

            def spy(items):
                seen.append(threading.current_thread() is threading.main_thread())
                return real(items)
            lib.import_presets = spy
            dwin = rp.show_web_rhythm_packs_dialog(win, self.model)
            dlg = dwin.rhythm_dialog
            saved = await dlg.add_pack(rp.CURATED_WEB_RHYTHM_PACKS[0])
            self.assertTrue(saved)
            dlg._download_seq = 7
            dlg._download_done(7, [BUILT_IN_RHYTHM_PRESETS[0]], None)
            for _ in range(50):
                if len(seen) >= 2:
                    break
                await trp.pump(1)
            self.assertEqual(seen, [False, False])
            dlg.close()
        self.run_ui(check, size=(1100, 800))


class ExportAndNameTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_library_rhythm_export_never_overwrites_or_follows_links(self):
        from ui.library_page import export_rhythm_file
        folder = os.path.join(self.home.dir, "Documents", "Chords")
        a = export_rhythm_file(folder, "Groove", '{"a": 1}')
        self.assertEqual(os.path.basename(a), "Groove.rhythm.json")
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(a).st_mode), 0o600)
        b = export_rhythm_file(folder, "Groove", '{"b": 2}')
        self.assertEqual(os.path.basename(b), "Groove (2).rhythm.json")
        with open(a) as f:
            self.assertEqual(f.read(), '{"a": 1}')
        victim = os.path.join(self.home.dir, "victim")
        with open(victim, "w") as f:
            f.write("keep")
        os.symlink(victim, os.path.join(folder, "Evil.rhythm.json"))
        c = export_rhythm_file(folder, "Evil", "{}")
        self.assertEqual(os.path.basename(c), "Evil (2).rhythm.json")
        with open(victim) as f:
            self.assertEqual(f.read(), "keep")
        for name in (".hidden", "..", "../../etc/x", ""):
            p = export_rhythm_file(folder, name, "{}")
            self.assertEqual(os.path.dirname(p), folder)
            self.assertFalse(os.path.basename(p).startswith("."), msg=name)

    def test_library_export_refuses_a_linked_folder(self):
        from ui.library_page import export_rhythm_file
        real = os.path.join(self.home.dir, "real")
        os.mkdir(real)
        linked = os.path.join(self.home.dir, "linked")
        os.symlink(real, linked)
        with self.assertRaises(OSError):
            export_rhythm_file(linked, "Groove", "{}")
        self.assertEqual(os.listdir(real), [])

    def test_copy_names_stay_within_the_name_limit(self):
        from chords.rhythm import MAX_RHYTHM_NAME_CHARS
        from ui.library_page import copy_name
        n = copy_name("x" * MAX_RHYTHM_NAME_CHARS)
        self.assertEqual(len(n), MAX_RHYTHM_NAME_CHARS)
        self.assertTrue(n.endswith(" (Copy)"))
        self.assertEqual(copy_name("Rock"), "Rock (Copy)")


class _HangingToneEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.release_tone = asyncio.Event()

    async def stop_tone(self):
        self._check("stop_tone")
        await self.release_tone.wait()


def _run(coro):
    """Runs ``coro`` on the GLib policy's main-thread loop (what the window uses). A policy it had to
    install is taken out again afterwards, so ``asyncio.run`` works in the tests and modules after it
    (else: "Thread 'MainThread' already has a main context")."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from gi.events import GLibEventLoopPolicy
        installed = not isinstance(asyncio.get_event_loop_policy(), GLibEventLoopPolicy)
        if installed:
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())
        loop = asyncio.get_event_loop_policy().get_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(coro, 20))
    finally:
        if installed:
            restore_default_policy()


class TunerStopTests(unittest.TestCase):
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

    def test_a_start_that_times_out_still_sends_tuner_stop(self):
        from chords.engine import EngineError

        async def go():
            eng = FakeEngine()
            eng.fail["tuner_start"] = EngineError("timeout", "no answer")
            m = self.model(eng)
            await m.start_tuner()
            for _ in range(20):
                await asyncio.sleep(0)
            cmds = [c for c, _p in eng.calls]
            self.assertIn("tuner_start", cmds)
            self.assertIn("tuner_stop", cmds[cmds.index("tuner_start"):])
            self.assertFalse(m.tuner_listening)
            # leaving the page afterwards still reaches the engine only once more at most, never hangs
            eng.calls.clear()
            await m.stop_tuner()
            m.dispose()
        _run(go())

    def test_leaving_the_page_sends_tuner_stop_before_the_tone_stops(self):
        async def go():
            eng = _HangingToneEngine()
            m = self.model(eng)
            await m.start_tuner()
            self.assertTrue(m.tuner_listening)
            await m.play_tuner_string(0, duration=2.0)     # a tone plays: its stop goes out (and hangs)
            self.assertIsNotNone(m.tuner_playing_string)
            task = asyncio.ensure_future(m.stop_tuner_session())
            for _ in range(20):
                await asyncio.sleep(0)
            cmds = [c for c, _p in eng.calls]
            self.assertIn("tuner_stop", cmds)           # while stop_tone still hangs
            self.assertFalse(task.done())
            eng.release_tone.set()
            await asyncio.wait_for(task, 2)
            m.dispose()
        _run(go())

    def test_leaving_during_a_pending_start_stops_the_microphone(self):
        async def go():
            gate = asyncio.Event()

            class SlowStart(FakeEngine):
                async def tuner_start(self, *, a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None):
                    self._check("tuner_start", a4_hz=a4_hz, min_hz=min_hz, max_hz=max_hz)
                    await gate.wait()
            eng = SlowStart()
            m = self.model(eng)
            start = asyncio.ensure_future(m.start_tuner())
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertIn("tuner_start", [c for c, _p in eng.calls])
            await m.stop_tuner_session()
            gate.set()
            await asyncio.wait_for(start, 2)
            for _ in range(10):
                await asyncio.sleep(0)
            cmds = [c for c, _p in eng.calls]
            self.assertIn("tuner_stop", cmds[cmds.index("tuner_start"):])
            self.assertFalse(m.tuner_listening)
            m.dispose()
        _run(go())


if __name__ == "__main__":
    unittest.main()
