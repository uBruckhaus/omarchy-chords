"""Offscreen GTK4 + PyCairo tests for the Chords Tuner category page and instrument painters."""
from __future__ import annotations

import asyncio
import os
import unittest
import warnings

import cairo

from chords.theory import NoteNaming
from chords.tuner import TunerDirection, TunerInstrument, default_preset_for, preset_by_id
from tests.ui_shell.helpers import TempHome, broadway_display, make_services
from ui.tuner_painter import InstrumentStageGeometry, TunerAnimState, draw_instrument_stage, draw_tuner_gauge

DISPLAY = broadway_display()


class TunerPainterTests(unittest.TestCase):
    def test_cairo_renders_all_instruments_and_gauge_across_sizes(self):
        anim = TunerAnimState()
        anim.voiced = True
        anim.active_string = 1
        anim.amplitude = 0.85
        anim.phase = 1.4
        anim.bow_progress = 0.35
        anim.lock_glow = 0.8
        anim.ripple = 0.4

        for inst in TunerInstrument:
            preset = preset_by_id("bass_standard_5") if inst == TunerInstrument.bass else default_preset_for(inst)
            for direction in (TunerDirection.flat, TunerDirection.in_tune, TunerDirection.sharp):
                anim.direction = direction
                anim.needle_cents = -22.0 if direction == TunerDirection.flat else (
                    0.0 if direction == TunerDirection.in_tune else 18.0
                )
                for w, h in ((760, 560), (420, 340), (140, 220)):
                    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
                    cr = cairo.Context(surf)
                    draw_instrument_stage(
                        cr,
                        w,
                        h,
                        anim=anim,
                        instrument=inst,
                        preset=preset,
                        naming=NoteNaming.german,
                        tuned_strings={0},
                        locked_string=1,
                        playing_string=None,
                    )
                    g = InstrumentStageGeometry(w, h, inst, len(preset.strings))
                    self.assertEqual(len(g.pegs), len(preset.strings))
                    # Hit testing a peg returns its exact string index.
                    px, py = g.pegs[0]
                    self.assertEqual(g.hit_test(px, py), 0)

                    gsurf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, max(120, h // 3))
                    gcr = cairo.Context(gsurf)
                    draw_tuner_gauge(gcr, w, max(120, h // 3), anim=anim)


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class TunerWindowTests(unittest.TestCase):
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
        from gi.repository import GLib
        from ui.app import ChordsApp
        from tests.ui_shell.helpers import FakeEngine

        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.tunertest{os.getpid()}"
        fake_engine = FakeEngine()
        services = make_services(engine=fake_engine)
        app = ChordsApp(words=words or [], services=services)
        result: dict[str, BaseException] = {}

        async def go():
            try:
                for _ in range(10):
                    await asyncio.sleep(0.02)
                await check(app, fake_engine)
            except BaseException as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                app.window.set_visible(False)
                app.quit()

        app.connect("activate", lambda *_a: GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1]))
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]

    def test_tuner_page_switches_instruments_plays_tones_and_tracks_mic(self):
        async def check(app, eng):
            home = app.home
            m = app.model
            # Opened directly via --page tuner with no song loaded.
            self.assertEqual(home.section, "tuner")
            page = home.pages["tuner"]
            self.assertEqual(m.tuner_instrument, TunerInstrument.guitar)
            self.assertEqual(len(m.tuner_preset.strings), 6)

            # Switch to Violin, Bass (5-string), and Ukulele (Standard + Low-G).
            m.set_tuner_instrument(TunerInstrument.violin)
            self.assertEqual(len(m.tuner_preset.strings), 4)
            self.assertEqual(app.services.settings.read()["tuner_instrument"], "violin")

            m.set_tuner_instrument(TunerInstrument.bass)
            m.set_tuner_preset(preset_by_id("bass_standard_5"))
            self.assertEqual(len(m.tuner_preset.strings), 5)

            m.set_tuner_instrument(TunerInstrument.ukulele)
            self.assertEqual([s.label() for s in m.tuner_preset.strings], ["G4", "C4", "E4", "A4"])
            self.assertEqual(app.services.settings.read()["tuner_instrument"], "ukulele")
            m.set_tuner_preset(preset_by_id("ukulele_low_g"))
            self.assertEqual([s.label() for s in m.tuner_preset.strings], ["G3", "C4", "E4", "A4"])

            # Error banner uses chords-card-error class.
            self.assertTrue(page._error_box.has_css_class("chords-card-error"))

            # Back to Guitar, adjust A4 to 442 then 440, play & stop reference tone.
            m.set_tuner_instrument(TunerInstrument.guitar)
            m.set_tuner_a4_hz(442)
            self.assertEqual(app.services.settings.read()["tuner_a4_hz"], 442)
            m.set_tuner_a4_hz(440)

            await m.play_tuner_string(0, duration=0.5)
            self.assertAlmostEqual(eng.playing_tone_hz, 82.41, delta=0.1)
            await m.stop_tuner_tone()
            self.assertIsNone(eng.playing_tone_hz)
            await asyncio.sleep(0.4)  # wait past 350 ms mic tail

            # Live mic flat / sharp / in-tune flow.
            await m.start_tuner()
            self.assertTrue(m.tuner_listening)
            self.assertTrue(eng.tuning)

            eng.emit_tuner(hz=108.5, midi=45, cents=-23.8, clarity=0.93, rms=0.16)
            await asyncio.sleep(0.02)
            self.assertEqual(page._status_lbl.get_label(), "Too low — tighten")

            eng.emit_tuner(hz=111.5, midi=45, cents=23.4, clarity=0.94, rms=0.18)
            await asyncio.sleep(0.02)
            self.assertEqual(page._status_lbl.get_label(), "Too high — loosen")

            eng.emit_tuner(hz=110.0, midi=45, cents=0.0, clarity=0.97, rms=0.20)
            await asyncio.sleep(0.02)
            self.assertEqual(page._status_lbl.get_label(), "In tune!")
            self.assertEqual(len(m.tuner_tuned_strings), 0)  # 350 ms hold required

            await asyncio.sleep(0.42)
            self.assertIn(1, m.tuner_tuned_strings)

            # Chromatic mode tracks any pitch across the full range without locking to a preset string.
            m.set_tuner_chromatic(True)
            await asyncio.sleep(0.02)
            self.assertTrue(page._chromatic_btn.has_css_class("chords-chip-on"))
            self.assertFalse(page._auto_btn.has_css_class("chords-chip-on"))
            eng.emit_tuner(hz=261.63, midi=60, cents=0.0, clarity=0.96, rms=0.19)  # C4
            await asyncio.sleep(0.02)
            self.assertEqual(page._note_lbl.get_label(), "C4")
            self.assertEqual(page._status_lbl.get_label(), "In tune!")
            m.set_tuner_chromatic(False)

            # Responsive layout toggle wide <-> narrow works cleanly.
            page._apply_layout_mode(wide=False)
            page._apply_layout_mode(wide=True)

            # Leaving Tuner stops the mic automatically.
            home.open("library")
            await asyncio.sleep(0.05)
            self.assertFalse(m.tuner_listening)
            self.assertFalse(eng.tuning)

        self.run_app(check, words=["--page", "tuner"])

    def test_window_hide_then_show_wakes_tuner_and_rhythm_pages(self):
        """Regression: hide_window put the visible page to sleep (`_hidden`) and show_window never
        woke it, so the tuner / rhythm UI stayed frozen until the user switched pages."""
        async def check(app, eng):
            home = app.home
            m = app.model
            page = home.pages["tuner"]
            self.assertFalse(page._hidden)
            app.hide_window()
            await asyncio.sleep(0.02)
            self.assertTrue(page._hidden)
            app.show_window()
            await asyncio.sleep(0.02)
            self.assertFalse(page._hidden)
            # the UI follows the model again
            await m.start_tuner()
            await asyncio.sleep(0.02)
            self.assertIn("Stop listening", _all_labels(page._listen_btn))
            await m.stop_tuner()

            home.open("rhythm")
            await asyncio.sleep(0.05)
            rpage = home.pages["rhythm"]
            self.assertFalse(rpage._hidden)
            dlg = rpage.show_save_as_dialog()
            self.assertIsNotNone(dlg)
            app.hide_window()
            await asyncio.sleep(0.02)
            self.assertTrue(rpage._hidden)
            # hiding never leaves the page's dialogs floating
            self.assertIsNone(rpage.save_dialog)
            self.assertIsNone(rpage.packs_dialog)
            app.show_window()
            await asyncio.sleep(0.02)
            self.assertFalse(rpage._hidden)

        self.run_app(check, words=["--page", "tuner"])

    def test_size_box_reports_through_the_frame_clock_and_releases_it(self):
        async def check(app, eng):
            page = app.home.pages["tuner"]
            box = page.widget
            self.assertTrue(box.get_realized())
            self.assertIsNotNone(box._clock)
            self.assertTrue(box._clock_id)
            page.dispose()
            self.assertIsNone(box._clock)
            self.assertEqual(box._clock_id, 0)

        self.run_app(check, words=["--page", "tuner"])


def _all_labels(widget) -> str:
    from gi.repository import Gtk
    out, stack = [], [widget]
    while stack:
        w = stack.pop()
        if isinstance(w, Gtk.Label):
            out.append(w.get_label() or "")
        elif isinstance(w, Gtk.Button) and w.get_label():
            out.append(w.get_label())
        c = w.get_first_child()
        while c is not None:
            stack.append(c)
            c = c.get_next_sibling()
    return " ".join(out)


if __name__ == "__main__":
    unittest.main()
