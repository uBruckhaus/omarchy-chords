"""Offscreen GTK4 tests for the Rhythm Practice page (``ui/rhythm_page.py``): wide and narrow layouts,
preset switching, Play/Stop, deterministic Tap Tempo, the step sequencer (pad cycling, mutes, live
2-bar highlight), meter / subdivision / bars, Save As, export, the Web Rhythm Packs & Import dialog,
and leaving the page. Runs on a private gtk4-broadwayd in a temporary HOME (never the user's
desktop or files)."""
from __future__ import annotations

import asyncio
import json
import os
import unittest
import warnings

from tests.ui_shell.helpers import FakeEngine, TempHome, broadway_display, make_services

DISPLAY = broadway_display()


class RhythmEngine(FakeEngine):
    """FakeEngine plus the rhythm trainer commands."""

    def __init__(self):
        super().__init__()
        self.rhythm_running = False
        self.previews: list[str] = []
        self.preview_kits: list[str | None] = []
        self.updates: list[dict] = []
        self.start_params: dict | None = None

    async def rhythm_start(self, **kw):
        self._check("rhythm_start")
        self.start_params = kw
        self.rhythm_running = True

    async def rhythm_update(self, **kw):
        self._check("rhythm_update")
        self.updates.append(kw)
        return True

    async def rhythm_stop(self):
        self._check("rhythm_stop")
        self.rhythm_running = False

    async def rhythm_preview_hit(self, *, kind, velocity=0.85, chord_freqs=None, kit=None):
        self._check("rhythm_preview_hit", kind=kind)
        self.previews.append(kind)
        self.preview_kits.append(kit)

    def emit_tick(self, *, bar: int, step: int, beat: int = 1, counting_in: bool = False, bpm: float = 100.0):
        from chords.engine import RhythmTickEvent
        self.events.add(RhythmTickEvent(playing=True, counting_in=counting_in, bar=bar, beat=beat, step=step,
                                        step_progress=0.25, bpm=bpm))


async def pump(n: int = 6, dt: float = 0.02) -> None:
    for _ in range(n):
        await asyncio.sleep(dt)


def button_text(btn) -> str:
    from ui.rhythm_page import _button_text
    return _button_text(btn)


def pad_text(pad) -> str:
    return pad.get_child().get_label()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class RhythmPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        os.environ["OMARCHY_CHORDS_TEST"] = "1"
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
        from ui.model import ChordsModel
        self.engine = RhythmEngine()
        self.services = make_services(engine=self.engine)
        self.model = ChordsModel(self.services)
        self.model.on_open_page = lambda _p: None
        self.notes: list[str] = []
        self.model.notices.listen(lambda n: self.notes.append(n.text))

    def tearDown(self):
        try:
            self.model.dispose()
        finally:
            self.home_dir.__exit__(None, None, None)

    # --- harness -------------------------------------------------------------------------------------
    def run_ui(self, check, *, size=(1280, 860), timeout=30, **page_kw):
        from gi.repository import Gtk
        from ui.rhythm_page import RhythmPage
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            # the GLib policy's one loop for the main thread (it runs the GTK main context)
            loop = asyncio.get_event_loop_policy().get_event_loop()
        m = self.model

        async def go():
            win = Gtk.Window(title="rhythm-test")
            win.add_css_class("chords-window")
            win.set_default_size(*size)
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
            root.add_css_class("chords-root")
            page = RhythmPage(m, **page_kw)
            root.append(page)
            win.set_child(root)
            win.present()
            try:
                await pump(10)
                await check(page, win)
            finally:
                page.dispose()
                win.destroy()
                await pump(2)

        loop.run_until_complete(asyncio.wait_for(go(), timeout))

    # --- layout --------------------------------------------------------------------------------------
    def test_renders_wide_fill_layout_with_full_sequencer(self):
        async def check(page, win):
            from gi.repository import Gtk
            p = self.model.active_rhythm
            self.assertGreater(page._body.get_width(), 0)
            self.assertTrue(page._wide)
            self.assertTrue(page._fill_page)
            self.assertEqual(page._panes.get_orientation(), Gtk.Orientation.HORIZONTAL)
            for lane in ("strum", "kick", "snare", "hat", "click"):
                self.assertEqual(len(page._pads[lane]), len(p.steps))
            self.assertEqual(len(page._head_cells), len(p.steps))
            self.assertEqual(page._subtitle_lbl.get_label(),
                             f"{p.name} · {p.time_signature_label} · {round(p.bpm)} BPM")
            self.assertEqual(page._bpm_lbl.get_label(), str(round(p.bpm)))
            self.assertFalse(page._error_box.get_visible())
            self.assertFalse(page._header.back_button.get_visible())   # no on_back
            # the stage gets its fair half of the row (not squeezed by the controls)
            self.assertGreaterEqual(page._stage_card.get_width(), 0.4 * page._panes.get_width())
            self.assertGreater(page._stage.get_height(), 200)
        self.run_ui(check, size=(1280, 860))

    def test_renders_narrow_stacked_layout_that_fits_and_scrolls(self):
        async def check(page, win):
            from gi.repository import Gtk
            self.assertEqual(win.get_width(), 420, "the window keeps its narrow width")
            self.assertFalse(page._wide)
            self.assertFalse(page._fill_page)
            self.assertEqual(page._panes.get_orientation(), Gtk.Orientation.VERTICAL)
            min_w, _nat, _b1, _b2 = page.measure(Gtk.Orientation.HORIZONTAL, -1)
            self.assertLessEqual(min_w, 420, "the page never demands more than a narrow window")
            self.assertEqual(page._scroller.get_policy(), (Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC))
            # back on a wide body (hysteresis: 800 is not wide enough to enter, 860 is)
            self.assertEqual(page.layout_for(830, 900), (False, False))
            self.assertEqual(page.layout_for(900, 900), (True, True))
            page._wide = True                       # as if it were wide: 800..859 stays wide
            self.assertEqual(page.layout_for(820, 500), (True, False))
            self.assertEqual(page.layout_for(790, 900), (False, False))
            page._wide = False
        self.run_ui(check, size=(420, 700))

    # --- presets & transport -------------------------------------------------------------------------
    def test_preset_switching_from_dropdown_and_model(self):
        async def check(page, win):
            m = self.model
            presets = m.rhythms
            self.assertGreaterEqual(len(presets), 2)
            dd = page._preset_dd
            self.assertEqual(list(dd.values), [p.id for p in presets])
            target = presets[1]
            dd.set_selected(dd.values.index(target.id))        # a user pick
            await pump()
            self.assertEqual(m.active_rhythm.id, target.id)
            self.assertEqual(page._stage_title.get_label(), target.name)
            self.assertIn(target.name, page._subtitle_lbl.get_label())
            # the model changing the preset moves the drop-down without re-entering it
            m.select_rhythm(presets[2].id)
            await pump()
            self.assertIs(page._preset_dd, dd, "same preset list: the drop-down is kept")
            self.assertEqual(dd.values[dd.get_selected()], presets[2].id)
            self.assertEqual(page._meter_dd.values[page._meter_dd.get_selected()],
                             presets[2].time_signature_label)
        self.run_ui(check)

    def test_play_stop_toggle_button_and_space(self):
        async def check(page, win):
            from gi.repository import Gdk
            m = self.model
            self.assertEqual(button_text(page._play_btn), "Play")
            page._play_btn.emit("clicked")
            await pump()
            self.assertTrue(m.rhythm_playing)
            self.assertTrue(self.engine.rhythm_running)
            self.assertEqual(self.engine.start_params["bpm"], m.active_rhythm.bpm)
            self.assertEqual(button_text(page._play_btn), "Stop")
            self.assertTrue(page._play_btn.has_css_class("rhythm-running"))
            win.set_focus(None)
            self.assertTrue(page.on_key(Gdk.KEY_space, 0))
            await pump()
            self.assertFalse(m.rhythm_playing)
            self.assertFalse(self.engine.rhythm_running)
            self.assertEqual(button_text(page._play_btn), "Play")
            # Space is left alone while typing (or with Ctrl)
            self.assertFalse(page.on_key(Gdk.KEY_space, Gdk.ModifierType.CONTROL_MASK))
        self.run_ui(check)

    def test_tap_tempo_is_deterministic_with_injected_clock(self):
        clock = [0.0]

        async def check(page, win):
            from gi.repository import Gdk
            m = self.model
            self.assertIsNone(page.tap_tempo())           # one tap: no tempo yet
            for t in (0.5, 1.0, 1.5):
                clock[0] = t
                bpm = page.tap_tempo()
            self.assertEqual(bpm, 120.0)
            self.assertEqual(m.active_rhythm.bpm, 120.0)
            await pump()
            self.assertEqual(page._bpm_lbl.get_label(), "120")
            self.assertEqual(round(page._bpm_scale.get_value()), 120)
            # a long pause starts a new measurement; 750 ms apart = 80 BPM (T key)
            win.set_focus(None)
            clock[0] = 10.0
            self.assertTrue(page.on_key(Gdk.KEY_t, 0))
            clock[0] = 10.75
            self.assertTrue(page.on_key(Gdk.KEY_T, 0))
            self.assertEqual(m.active_rhythm.bpm, 80.0)
            # absurdly fast taps are ignored (< 150 ms), the clamp holds at 240
            clock[0] = 20.0
            page.tap_tempo()
            clock[0] = 20.05
            self.assertIsNone(page.tap_tempo())
            clock[0] = 20.25
            self.assertEqual(page.tap_tempo(), 240.0)       # 200 ms = 300 BPM, clamped
            self.assertTrue(m.rhythm_dirty)
        self.run_ui(check, now=lambda: clock[0])

    # --- sequencer -----------------------------------------------------------------------------------
    def test_sequencer_pads_cycle_every_lane_in_place_and_mute(self):
        async def check(page, win):
            from chords.rhythm import RhythmStep, StrumStroke
            m = self.model
            # a blank step 0 so every lane starts from silence
            m.update_rhythm_step(0, RhythmStep())
            await pump()
            self.engine.previews.clear()
            pads_before = {lane: list(page._pads[lane]) for lane in page._pads}

            strum = page._pads["strum"][0]
            seen = []
            for _ in range(4):
                strum.emit("clicked")
                await pump(2)
                seen.append((m.active_rhythm.steps[0].strum, pad_text(strum)))
            self.assertEqual(seen, [(StrumStroke.DOWN, "D"), (StrumStroke.UP, "U"),
                                    (StrumStroke.MUTE, "X"), (StrumStroke.REST, "")])
            self.assertTrue(strum.get_child() is not None)

            expect = {"kick": ([0.85, 1.0, 0.0], ["•", "●", ""]),
                      "snare": ([0.85, 1.0, 0.0], ["•", "●", ""]),
                      "hat": ([0.55, 0.9, 0.0], ["·", "×", ""]),
                      "click": ([0.65, 1.0, 0.0], ["·", "!", ""])}
            for lane, (values, glyphs) in expect.items():
                pad = page._pads[lane][0]
                for want_v, want_g in zip(values, glyphs):
                    pad.emit("clicked")
                    await pump(2)
                    self.assertAlmostEqual(getattr(m.active_rhythm.steps[0], lane), want_v, places=3)
                    self.assertEqual(pad_text(pad), want_g, lane)
            await pump()
            self.assertEqual(self.engine.previews,
                             ["strum_d", "strum_u", "strum_x", "kick", "kick", "snare", "snare",
                              "hat", "hat", "click", "click"])
            self.assertTrue(m.rhythm_dirty)
            # no widget was rebuilt for an edit
            for lane, pads in pads_before.items():
                self.assertEqual([id(p) for p in page._pads[lane]], [id(p) for p in pads], lane)

            # mute toggles the lane (and back)
            page._pads["kick"][0].emit("clicked")
            await pump()
            mute = page._mute_buttons["kick"]
            mute.emit("clicked")
            await pump()
            self.assertTrue(m.rhythm_mutes["kick"])
            self.assertTrue(mute.has_css_class("rhythm-muted"))
            self.assertTrue(page._pads["kick"][0].has_css_class("rhythm-muted"))
            self.assertEqual(mute.get_tooltip_text(), "Unmute Kick")
            mute.emit("clicked")
            await pump()
            self.assertFalse(m.rhythm_mutes["kick"])
            self.assertFalse(page._pads["kick"][0].has_css_class("rhythm-muted"))
            self.assertEqual(mute.get_tooltip_text(), "Mute Kick")
        self.run_ui(check)

    def test_live_tick_highlights_active_step_across_two_bars(self):
        async def check(page, win):
            m = self.model
            m.set_rhythm_bars(2)
            await pump()
            p = m.active_rhythm
            per_bar = p.steps_per_bar
            self.assertEqual(p.bars, 2)
            self.assertEqual(len(page._pads["strum"]), 2 * per_bar)
            self.assertTrue(page._head_cells[per_bar].has_css_class("rhythm-downbeat"))
            self.assertTrue(page._pads["strum"][per_bar].get_margin_start() > 0, "bar separator")
            self.assertEqual(page._bars_buttons[2].has_css_class("chords-filled"), True)
            pads_before = list(page._pads["strum"])

            await m.start_rhythm()
            await pump(2)
            self.assertTrue(m.rhythm_playing)
            self.assertEqual(page.active_step, 0)        # the first tick (bar 1, step 0)

            self.engine.emit_tick(bar=2, step=1)
            self.assertEqual(page.active_step, per_bar + 1)
            self.assertTrue(page._head_cells[per_bar + 1].has_css_class("rhythm-active"))
            self.assertTrue(page._pads["snare"][per_bar + 1].has_css_class("rhythm-active"))
            self.assertFalse(page._head_cells[0].has_css_class("rhythm-active"))

            # a full-pattern step counter normalises too; bar 3 wraps to the first bar
            self.engine.emit_tick(bar=3, step=2)
            self.assertEqual(page.active_step, 2)
            self.assertFalse(page._head_cells[per_bar + 1].has_css_class("rhythm-active"))
            self.engine.emit_tick(bar=1, step=1, counting_in=True)
            self.assertEqual(page.active_step, -1)

            self.engine.emit_tick(bar=2, step=per_bar - 1)
            self.assertEqual(page.active_step, 2 * per_bar - 1)
            await m.stop_rhythm()
            await pump()
            self.assertEqual(page.active_step, -1)
            self.assertEqual([id(x) for x in page._pads["strum"]], [id(x) for x in pads_before])
        self.run_ui(check)

    def test_meter_subdivision_and_bars_change_the_grid(self):
        async def check(page, win):
            m = self.model
            page._sub_buttons[4].emit("clicked")
            await pump()
            p = m.active_rhythm
            self.assertEqual(p.subdivision, 4)
            self.assertEqual(len(page._pads["hat"]), p.beats_per_bar * 4 * p.bars)
            self.assertTrue(page._sub_buttons[4].has_css_class("chords-filled"))
            self.assertEqual([h.get_label() for h in page._head_cells[:4]], ["1", "e", "&", "a"])

            page._sub_buttons[3].emit("clicked")
            await pump()
            self.assertEqual([h.get_label() for h in page._head_cells[:3]], ["1", "&", "a"])

            dd = page._meter_dd
            dd.set_selected(dd.values.index("3/4"))
            await pump()
            p = m.active_rhythm
            self.assertEqual((p.beats_per_bar, p.beat_unit), (3, 4))
            self.assertEqual(len(page._pads["click"]), 3 * p.subdivision * p.bars)
            self.assertIn("3/4", page._subtitle_lbl.get_label())

            page._bars_buttons[2].emit("clicked")
            await pump()
            self.assertEqual(m.active_rhythm.bars, 2)
            self.assertEqual(len(page._pads["click"]), 2 * 3 * m.active_rhythm.subdivision)
            page._bars_buttons[1].emit("clicked")
            await pump()
            self.assertEqual(m.active_rhythm.bars, 1)
        self.run_ui(check)

    def test_groove_controls_swing_count_in_volume_chord_and_speed_trainer(self):
        async def check(page, win):
            m = self.model
            page._swing_scale.set_value(0.3)
            await pump()
            self.assertAlmostEqual(m.active_rhythm.swing, 0.3, places=2)
            self.assertEqual(page._swing_lbl.get_label(), "30%")

            page._count_buttons[2].emit("clicked")
            await pump()
            self.assertEqual(m.rhythm_count_in_bars, 2)
            page._count_buttons[1].emit("clicked")
            await pump()
            self.assertEqual(page._count_lbl.get_label(), "Count-in: 1 bar")

            page._vol_scale.set_value(0.5)
            await pump()
            self.assertAlmostEqual(m.rhythm_volume, 0.5, places=2)
            self.assertEqual(page._vol_lbl.get_label(), "50%")

            dd = page._chord_dd
            dd.set_selected(dd.values.index("Am"))
            await pump()
            self.assertEqual(m.rhythm_chord, "Am")

            self.assertFalse(page._ramp_controls.get_visible())
            page._ramp_switch.set_active(True)
            await pump()
            self.assertTrue(m.rhythm_ramp_enabled)
            self.assertTrue(page._ramp_controls.get_visible())
            page._ramp_every_buttons[8].emit("clicked")
            page._ramp_step_buttons[10].emit("clicked")
            await pump()
            page._ramp_max_spin.set_value(180)
            await pump()
            self.assertEqual((m.rhythm_ramp_bars, m.rhythm_ramp_step_bpm, m.rhythm_ramp_max_bpm), (8, 10, 180))
            page._ramp_switch.set_active(False)
            await pump()
            self.assertFalse(m.rhythm_ramp_enabled)
            self.assertFalse(page._ramp_controls.get_visible())
            page._ramp_switch.set_active(True)           # remembers "every 8 bars"
            await pump()
            self.assertEqual(m.rhythm_ramp_bars, 8)

            page._bpm_plus.emit("clicked")
            await pump()
            self.assertEqual(page._bpm_lbl.get_label(), str(round(m.active_rhythm.bpm)))

            m.rhythm_error = "Could not start rhythm playback."
            m.notify_listeners()
            await pump()
            self.assertTrue(page._error_box.get_visible())
            self.assertEqual(page._error_lbl.get_label(), "Could not start rhythm playback.")
        self.run_ui(check)

    # --- save / export -------------------------------------------------------------------------------
    def test_save_as_dialog_then_in_place_save_and_export(self):
        async def check(page, win):
            from chords.rhythm import parse_rhythm_import_json
            m = self.model
            built_in = m.active_rhythm
            self.assertTrue(built_in.is_built_in)
            self.assertEqual(button_text(page._save_btn), "Save As")
            page._save_btn.emit("clicked")
            await pump()
            dlg = page.save_dialog
            self.assertIsNotNone(dlg)
            self.assertEqual(page.save_entry.get_text(), f"{built_in.name} (Custom)")
            # an empty name is refused
            page.save_entry.set_text("   ")
            page.save_entry.emit("activate")
            await pump(2)
            self.assertIs(page.save_dialog, dlg)
            page.save_entry.set_text("My Test Groove")
            page.save_entry.emit("activate")
            await pump()
            self.assertIsNone(page.save_dialog)
            saved = m.active_rhythm
            self.assertEqual(saved.name, "My Test Groove")
            self.assertFalse(saved.is_built_in)
            self.assertFalse(m.rhythm_dirty)
            self.assertIn(saved.id, [p.id for p in m.rhythms])
            self.assertIn("Saved rhythm preset “My Test Groove”.", self.notes)

            # an edited user preset saves in place
            page.cycle_step(1, "kick")
            await pump()
            self.assertTrue(m.rhythm_dirty)
            self.assertTrue(page._edited_lbl.get_visible())
            self.assertEqual(button_text(page._save_btn), "Save")
            page._save_btn.emit("clicked")
            await pump()
            self.assertIsNone(page.save_dialog)
            self.assertEqual(m.active_rhythm.id, saved.id)
            self.assertFalse(m.rhythm_dirty)
            self.assertEqual(button_text(page._save_btn), "Save As")

            # Escape closes the Save As dialog without saving
            page._save_btn.emit("clicked")
            await pump()
            from gi.repository import Gdk
            self.assertTrue(_press_escape(page.save_dialog, Gdk))
            await pump()
            self.assertIsNone(page.save_dialog)

            out = os.path.join(self.home_dir.dir, "groove.rhythm.json")
            self.assertTrue(await page.export_to_path(out))
            with open(out, encoding="utf-8") as f:
                raw = f.read()
            self.assertEqual(json.loads(raw)["name"], "My Test Groove")
            self.assertEqual(parse_rhythm_import_json(raw)[0].name, "My Test Groove")
            self.assertIn(f"Exported rhythm to {out}", self.notes)
            # never written through a symlink
            link = os.path.join(self.home_dir.dir, "link.rhythm.json")
            os.symlink(os.path.join(self.home_dir.dir, "elsewhere.json"), link)
            self.assertFalse(await page.export_to_path(link))
            self.assertFalse(os.path.exists(os.path.join(self.home_dir.dir, "elsewhere.json")))
        self.run_ui(check)

    # --- web packs dialog ----------------------------------------------------------------------------
    def test_web_packs_dialog_adds_curated_pack_and_rejects_http(self):
        async def check(page, win):
            from gi.repository import Gdk
            from chords.rhythm import CURATED_WEB_RHYTHM_PACKS
            m = self.model
            page._web_btn.emit("clicked")
            await pump()
            dwin = page.packs_dialog
            self.assertIsNotNone(dwin)
            self.assertTrue(dwin.get_modal())
            dlg = dwin.rhythm_dialog
            self.assertEqual(len(CURATED_WEB_RHYTHM_PACKS), 4)
            self.assertEqual(set(dlg.pack_buttons), {p.id for p in CURATED_WEB_RHYTHM_PACKS})

            pack = CURATED_WEB_RHYTHM_PACKS[0]
            before = len(m.rhythms)
            dlg.pack_buttons[pack.id].emit("clicked")
            await pump()
            self.assertEqual(len(m.rhythms), before + len(pack.preview_presets))
            names = {p.name for p in m.rhythms if not p.is_built_in}
            self.assertTrue({p.name for p in pack.preview_presets} <= names)
            self.assertIn(pack.id, dlg.installed)
            self.assertEqual(button_text(dlg.pack_buttons[pack.id]), "Added")
            self.assertIn(f"Added {len(pack.preview_presets)} rhythm presets from “{pack.name}”.", self.notes)
            # the page's preset list follows the library
            self.assertIn(m.active_rhythm.id, page._preset_dd.values)

            dlg.url_entry.set_text("http://example.com/pack.json")
            self.assertFalse(dlg.start_download())
            self.assertEqual(dlg.status_lbl.get_label(), "Enter a valid https:// rhythm preset URL.")
            self.assertTrue(dlg.status_lbl.has_css_class("chords-error"))
            dlg.url_entry.set_text("https://user:pw@example.com/pack.json")
            self.assertFalse(dlg.start_download())
            self.assertFalse(dlg.downloading)

            self.assertTrue(_press_escape(dwin, Gdk))
            await pump()
            self.assertTrue(dlg.closed)
            self.assertIsNone(page.packs_dialog)
        self.run_ui(check)

    def test_web_packs_download_runs_on_a_worker_thread(self):
        async def check(page, win):
            import threading
            import ui.rhythm_page as rp
            from chords.rhythm import BUILT_IN_RHYTHM_PRESETS, RhythmError
            m = self.model
            dwin = rp.show_web_rhythm_packs_dialog(win, m)
            dlg = dwin.rhythm_dialog
            threads = []
            real = rp.fetch_rhythm_presets_from_url

            def fake_fetch(url):
                threads.append((url, threading.current_thread() is threading.main_thread()))
                return [BUILT_IN_RHYTHM_PRESETS[1].copy_with(id="web_dl_test", name="Downloaded Groove")]
            rp.fetch_rhythm_presets_from_url = fake_fetch
            try:
                dlg.url_entry.set_text("https://example.com/pack.rhythm.json")
                self.assertTrue(dlg.start_download())
                self.assertFalse(dlg.download_btn.get_sensitive())
                for _ in range(100):
                    if not dlg.downloading:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(threads, [("https://example.com/pack.rhythm.json", False)])
                self.assertIn("Downloaded Groove", [p.name for p in m.rhythms])
                self.assertEqual(dlg.status_lbl.get_label(), "Imported 1 rhythm preset(s) from web.")
                self.assertEqual(dlg.url_entry.get_text(), "")

                def failing(url):
                    raise RhythmError("network", "Connection failed")
                rp.fetch_rhythm_presets_from_url = failing
                dlg.url_entry.set_text("https://example.com/missing.json")
                self.assertTrue(dlg.start_download())
                for _ in range(100):
                    if not dlg.downloading:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(dlg.status_lbl.get_label(), "Could not download rhythm presets from that URL.")
                self.assertTrue(dlg.download_btn.get_sensitive())
            finally:
                rp.fetch_rhythm_presets_from_url = real
                dlg.close()
        self.run_ui(check, size=(900, 700))

    def test_web_packs_file_import_is_symlink_safe_and_capped(self):
        async def check(page, win):
            import ui.rhythm_page as rp
            from chords.rhythm import MAX_RHYTHM_DOWNLOAD_BYTES, export_preset_json
            m = self.model
            dwin = rp.show_web_rhythm_packs_dialog(win, m)
            dlg = dwin.rhythm_dialog
            d = self.home_dir.dir
            good = os.path.join(d, "good.rhythm.json")
            with open(good, "w", encoding="utf-8") as f:
                f.write(export_preset_json(m.active_rhythm.copy_with(name="From File")))
            saved = await dlg.import_file(good)
            self.assertEqual([p.name for p in saved], ["From File"])
            self.assertEqual(m.active_rhythm.name, "From File")

            link = os.path.join(d, "link.rhythm.json")
            os.symlink(good, link)
            self.assertEqual(await dlg.import_file(link), [])
            self.assertEqual(self.notes[-1], "Could not read the selected file.")

            big = os.path.join(d, "big.rhythm.json")
            with open(big, "wb") as f:
                f.write(b" " * (MAX_RHYTHM_DOWNLOAD_BYTES + 1))
            self.assertEqual(await dlg.import_file(big), [])
            self.assertEqual(self.notes[-1], "That rhythm file is too large.")

            bad = os.path.join(d, "bad.rhythm.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write('{"name": 5}')
            self.assertEqual(await dlg.import_file(bad), [])
            self.assertEqual(self.notes[-1], "That file is not a valid rhythm preset JSON.")

            self.assertEqual(await dlg.import_file(d), [])           # a directory is no regular file
            self.assertEqual(self.notes[-1], "Could not read the selected file.")
            dlg.close()
        self.run_ui(check, size=(900, 700))

    # --- lifecycle -----------------------------------------------------------------------------------
    def test_on_hidden_stops_playback_and_never_restarts_while_hidden(self):
        async def check(page, win):
            from gi.repository import Gdk
            m = self.model
            await m.start_rhythm()
            await pump(2)
            self.assertTrue(m.rhythm_playing)
            page.on_hidden()
            await pump()
            self.assertTrue(page._hidden)
            self.assertFalse(m.rhythm_playing)
            self.assertFalse(self.engine.rhythm_running)
            self.assertEqual(page._tick_id, 0)
            self.assertEqual(page.active_step, -1)
            win.set_focus(None)
            self.assertFalse(page.on_key(Gdk.KEY_space, 0))
            page._toggle_play()
            await pump()
            self.assertFalse(m.rhythm_playing)

            m.select_rhythm(m.rhythms[1].id)              # changes while hidden wait for on_shown
            await pump()
            self.assertNotEqual(page._stage_title.get_label(), m.active_rhythm.name)
            page.on_shown()
            self.assertFalse(page._hidden)
            self.assertEqual(page._stage_title.get_label(), m.active_rhythm.name)

            page.dispose()
            self.assertNotIn(page._on_rhythm, m.rhythm_listeners)
            m.select_rhythm(m.rhythms[2].id)              # a disposed page ignores the model
            await pump()
        self.run_ui(check)

    def test_window_hide_show_wakes_the_page_and_closes_its_dialogs(self):
        """Regression: ChordsHome.reset_for_close hid the page; the window coming back must wake
        it (on_window_shown), and hiding closes the Save As / packs dialogs."""
        async def check(page, win):
            from types import SimpleNamespace
            from ui.home import ChordsHome
            m = self.model
            home = SimpleNamespace(pages={"rhythm": page}, section="rhythm")
            page.show_save_as_dialog()
            page._open_web_packs()
            await pump(2)
            self.assertIsNotNone(page.save_dialog)
            self.assertIsNotNone(page.packs_dialog)
            packs = page.packs_dialog
            page.reset_for_close()
            await pump(2)
            self.assertTrue(page._hidden)
            self.assertIsNone(page.save_dialog)
            self.assertIsNone(page.packs_dialog)
            self.assertTrue(packs.rhythm_dialog.closed)
            ChordsHome.on_window_shown(home)
            self.assertFalse(page._hidden)
            page._toggle_play()                       # Play works again
            await pump()
            self.assertTrue(m.rhythm_playing)
            self.assertTrue(self.engine.rhythm_running)
        self.run_ui(check)

    def test_export_refuses_fifo_and_directory_targets_without_blocking(self):
        async def check(page, win):
            fifo = os.path.join(self.home_dir.dir, "pipe.rhythm.json")
            os.mkfifo(fifo)
            # no reader: a blocking open would hang the main thread here
            self.assertFalse(await page.export_to_path(fifo))
            self.assertFalse(await page.export_to_path(self.home_dir.dir + os.sep))
            self.assertFalse(await page.export_to_path(os.path.join(self.home_dir.dir, "nope") + os.sep))
            # an existing longer file is truncated to the export
            out = os.path.join(self.home_dir.dir, "g.rhythm.json")
            with open(out, "w", encoding="utf-8") as f:
                f.write("x" * 100_000)
            self.assertTrue(await page.export_to_path(out))
            with open(out, encoding="utf-8") as f:
                json.loads(f.read())
        self.run_ui(check)

    def test_with_capo_keeps_the_time_signature(self):
        from chords.song import Song, TimeSignature
        from ui.model import with_capo
        s = Song(title="t", capo=2, time_signature=TimeSignature(3, 4))
        self.assertEqual(with_capo(s, 0).time_signature, TimeSignature(3, 4))

    def test_rhythm_file_import_rejects_invalid_utf8_and_open_words_takes_plain_json(self):
        from types import SimpleNamespace
        from chords.rhythm import BUILT_IN_RHYTHM_PRESETS, export_preset_json
        from ui.home import ChordsHome
        notes, imported, opened = [], [], []
        model = SimpleNamespace(notice=notes.append,
                                import_rhythm_presets=lambda ps: imported.extend(ps) or [p.id for p in ps],
                                select_rhythm=lambda *_a, **_k: None)
        home = SimpleNamespace(model=model, open=opened.append)
        bad = os.path.join(self.home_dir.dir, "bad.rhythm.json")
        good = export_preset_json(BUILT_IN_RHYTHM_PRESETS[0]).encode("utf-8")
        name = BUILT_IN_RHYTHM_PRESETS[0].name.encode("utf-8")
        broken = good.replace(name, name + b"\xff", 1)     # invalid UTF-8 inside a JSON string
        self.assertNotEqual(broken, good)
        with open(bad, "wb") as f:
            f.write(broken)
        self.assertTrue(ChordsHome._try_import_rhythm_file(home, bad))
        self.assertEqual(imported, [])
        self.assertIn("That file is not a valid rhythm preset JSON.", notes)
        plain_bad = os.path.join(self.home_dir.dir, "bad.json")
        os.replace(bad, plain_bad)
        self.assertFalse(ChordsHome._try_import_rhythm_file(home, plain_bad))   # falls through to the importer

        # open_words: a plain .json rhythm file is a rhythm import too (the drop / Ctrl+O / paste rule)
        plain = os.path.join(self.home_dir.dir, "groove.json")
        with open(plain, "wb") as f:
            f.write(good)
        calls = []
        home2 = SimpleNamespace(model=SimpleNamespace(), _try_import_rhythm_file=lambda p: calls.append(p) or True)
        ChordsHome.open_words(home2, [plain])
        self.assertEqual(calls, [plain])

    def test_https_url_check_refuses_empty_credentials(self):
        from ui.rhythm_page import _valid_https_url
        self.assertIsNone(_valid_https_url("https://@example.com/p.json"))
        self.assertIsNone(_valid_https_url("https://:@example.com/p.json"))
        self.assertIsNone(_valid_https_url("https://u:p@example.com/p.json"))
        self.assertEqual(_valid_https_url("https://example.com/p.json"), "https://example.com/p.json")

    def test_preview_hit_follows_the_master_volume(self):
        m = self.model
        seen: list[float] = []

        async def hit(*, kind, velocity=0.85, chord_freqs=None, kit=None):
            seen.append(velocity)
        self.engine.rhythm_preview_hit = hit

        async def check(page, win):
            m.rhythm_volume = 0.5
            await m.preview_rhythm_hit("kick", velocity=0.8)
            self.assertAlmostEqual(seen[-1], 0.4)
            m.rhythm_volume = 0.0
            await m.preview_rhythm_hit("kick", velocity=0.8)
            self.assertEqual(len(seen), 1)            # silent: no audio at all
        self.run_ui(check)

    def test_percussion_kit_selector_previews_and_live_updates(self):
        m = self.model

        async def check(page, win):
            await pump(4)
            dd = page._kit_dd
            self.assertIsNotNone(dd)
            self.assertEqual(dd.get_name(), "rhythm-kit-dropdown")
            self.assertEqual(
                list(dd.values),
                ["acoustic", "cajon", "latin", "jazz", "electronic", "woodblock",
                 "tabla", "djembe", "darbuka", "taiko"],
            )
            self.assertEqual(m.rhythm_kit, "acoustic")

            # Stopped: selecting Cajon previews snare with kit='cajon'
            dd.set_selected(dd.values.index("cajon"))
            await pump(4)
            self.assertEqual(m.rhythm_kit, "cajon")
            self.assertEqual(self.engine.preview_kits[-1], "cajon")

            # Stopped: selecting Tabla previews with kit='tabla'
            dd.set_selected(dd.values.index("tabla"))
            await pump(4)
            self.assertEqual(m.rhythm_kit, "tabla")
            self.assertEqual(self.engine.preview_kits[-1], "tabla")

            # Playing: selecting Jazz Brushes sends live rhythm_update(kit='jazz')
            await m.start_rhythm()
            await pump(3)
            self.assertEqual(self.engine.start_params.get("kit"), "tabla")
            self.engine.updates.clear()
            dd.set_selected(dd.values.index("jazz"))
            await pump(4)
            self.assertEqual(m.rhythm_kit, "jazz")
            self.assertTrue(any(u.get("kit") == "jazz" for u in self.engine.updates))
        self.run_ui(check)


def _press_escape(window, Gdk) -> bool:
    """Sends Escape to the window's key controllers (as a key press would)."""
    from gi.repository import Gtk
    ctrls = window.observe_controllers()
    for i in range(ctrls.get_n_items()):
        c = ctrls.get_item(i)
        if isinstance(c, Gtk.EventControllerKey):
            if c.emit("key-pressed", Gdk.KEY_Escape, 9, 0):
                return True
    return False


if __name__ == "__main__":
    unittest.main()
